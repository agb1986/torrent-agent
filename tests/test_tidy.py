"""Deciding how a download should be named — and when to refuse.

Most of these are about refusing. Once tidying runs unattended, a confident
wrong answer writes a mis-titled show into a real library, Jellyfin fetches
metadata for the wrong programme, and nobody notices until they try to watch
it. An escalation costs a Telegram message.
"""

from __future__ import annotations

import pytest

from torrent_agent import tidy

# Real media is 50MB+, but writing that per test filled a 28GB disk with pytest
# temp dirs. The threshold is scaled down for the tests instead: BIG is over it,
# the 1024-byte "sample" files elsewhere are under it.
_TEST_MIN_BYTES = 32 * 1024
BIG = 64 * 1024


@pytest.fixture(autouse=True)
def _small_media_threshold(monkeypatch):
    monkeypatch.setattr(tidy, "_MIN_MEDIA_BYTES", _TEST_MIN_BYTES)


def _mk(path, size=BIG):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(b"\0" * size)
    return path


@pytest.fixture
def tv_lookups(monkeypatch):
    """TVmaze and TMDB stubbed for a known show."""

    def _install(name="Generation Kill", premiered="2008-07-13", episodes=None, tmdb="17035"):
        monkeypatch.setattr(
            tidy, "tvmaze_show",
            lambda title, year=None: {"id": 1240, "name": name, "premiered": premiered,
                                       "externals": {"imdb": "tt0995832"}},
        )
        monkeypatch.setattr(
            tidy, "tvmaze_episodes",
            lambda sid: episodes if episodes is not None else {
                (1, 1): "Get Some", (1, 2): "The Cradle of Civilization",
                (1, 3): "Screwby", (1, 7): "Bomb in the Garden",
            },
        )
        monkeypatch.setattr(
            tidy, "_resolve_tmdb",
            lambda mt, t, y, imdb: (tmdb, name, 2008 if premiered else None, ""),
        )

    return _install


# --- tvmaze_show year disambiguation ---------------------------------------


def test_tvmaze_show_picks_the_matching_release_year(monkeypatch):
    """A same-titled reboot must not resolve to the original show.

    Regression for the "Frasier" bug: title-only search picked the 1993
    original (tt0106004) over the 2023 revival (tt14124236) the user
    actually asked for, writing the download into the wrong library folder.
    """
    original = {"id": 540, "name": "Frasier", "premiered": "1993-09-16",
                "externals": {"imdb": "tt0106004"}}
    reboot = {"id": 53775, "name": "Frasier", "premiered": "2023-10-12",
              "externals": {"imdb": "tt14124236"}}
    monkeypatch.setattr(
        tidy, "_get_json", lambda url: [{"show": original}, {"show": reboot}],
    )

    assert tidy.tvmaze_show("Frasier", 2023) == reboot
    assert tidy.tvmaze_show("Frasier", 1993) == original
    assert tidy.tvmaze_show("Frasier", None) == original  # first result, unresolved


# --- the happy paths ------------------------------------------------------


def test_bare_episode_numbers_are_treated_as_season_one(tmp_path, tv_lookups):
    # A miniseries often ships E01..E07 with no season token anywhere.
    tv_lookups()
    src = tmp_path / "Generation Kill (1080p x265 Joy)"
    _mk(src / "Generation Kill E01 Get Some (1080p x265 Joy).mkv")
    _mk(src / "Generation Kill E07 Bomb in the Garden (1080p x265 Joy).mkv")

    plan = tidy.plan_for(src)

    assert plan.confident, plan.problems
    assert plan.root.name == "Generation Kill (2008) [tmdbid-17035]"
    targets = sorted(m.target.relative_to(plan.root).as_posix() for m in plan.moves)
    assert targets == [
        "Season 01/S01E01 - Get Some.mkv",
        "Season 01/S01E07 - Bomb in the Garden.mkv",
    ]


def test_junk_files_are_left_behind(tmp_path, tv_lookups):
    tv_lookups()
    src = tmp_path / "Generation Kill"
    _mk(src / "Generation Kill E01 Get Some.mkv")
    (src / "How to play HEVC (THIS FILE).txt").write_text("junk")
    (src / "sample.mkv").write_bytes(b"\0" * 1024)      # too small to be real

    plan = tidy.plan_for(src)

    assert plan.confident
    assert len(plan.moves) == 1
    assert {p.name for p in plan.left_behind} == {
        "How to play HEVC (THIS FILE).txt", "sample.mkv"
    }


def test_a_film_becomes_a_flat_tagged_file(tmp_path, monkeypatch):
    monkeypatch.setattr(
        tidy, "_resolve_tmdb", lambda mt, t, y, imdb: ("13446", "Withnail & I", 1987, "")
    )
    src = tmp_path / "Withnail.and.I.1987.1080p.BluRay.x264-GROUP"
    _mk(src / "Withnail.and.I.1987.1080p.BluRay.x264-GROUP.mkv")

    plan = tidy.plan_for(src)

    assert plan.confident, plan.problems
    assert plan.kind == "film"
    assert plan.root.name == "Withnail & I (1987) [tmdbid-13446].mkv"


def test_a_films_part_number_stays_in_the_title(tmp_path, monkeypatch):
    """`Dune Part Two` must not be looked up as `Dune`.

    guessit splits the part off into its own field, leaving a title TMDB only
    knows from 1984 and 2021 — the ambiguity escalated the whole download.
    """
    asked = []

    def _resolve(mt, title, year, imdb):
        asked.append(title)
        return ("693134", "Dune: Part Two", 2024, "")

    monkeypatch.setattr(tidy, "_resolve_tmdb", _resolve)
    src = tmp_path / "Dune Part Two 2024 1080p BluRay x265 DD 7 1-Pahe in"
    _mk(src / "Dune Part Two 2024 1080p BluRay x265 DD 7 1-Pahe in.mkv")

    plan = tidy.plan_for(src)

    assert asked == ["Dune Part Two"]
    assert plan.confident, plan.problems
    assert plan.root.name == "Dune Part Two (2024) [tmdbid-693134].mkv"


def test_a_disc_split_part_is_not_glued_onto_the_title(tmp_path, monkeypatch):
    """Half a rip is also "part 1", and it is not part of the film's name.

    The year sitting between the title and the part token is what separates
    the two cases; without that check every split release would be looked up
    under a title nothing matches.
    """
    asked = []

    def _resolve(mt, title, year, imdb):
        asked.append(title)
        return ("13446", "Some Film", 2001, "")

    monkeypatch.setattr(tidy, "_resolve_tmdb", _resolve)
    src = tmp_path / "Some.Film.2001.1080p.BluRay.Part.1"
    _mk(src / "Some.Film.2001.1080p.BluRay.Part.1.mkv")

    plan = tidy.plan_for(src)

    assert asked == ["Some Film"]


def test_a_rejoined_title_tmdb_rejects_falls_back_to_the_bare_one(tmp_path, monkeypatch):
    """Rejoining is a claim about where the name ends, and it can be wrong.

    TMDB not knowing "Some Film Part 2" means the part was never part of the
    title — not that the film is unknown — so the bare title gets its turn.
    """
    answers = {"Some Film Part 2": (None, "Some Film Part 2", 2001, "")}
    asked = []

    def _resolve(mt, title, year, imdb):
        asked.append(title)
        return answers.get(title, ("999", "Some Film", 2001, ""))

    monkeypatch.setattr(tidy, "_resolve_tmdb", _resolve)
    src = tmp_path / "Some Film Part 2 2001 1080p BluRay"
    _mk(src / "Some Film Part 2 2001 1080p BluRay.mkv")

    plan = tidy.plan_for(src)

    assert asked == ["Some Film Part 2", "Some Film"]
    assert plan.confident, plan.problems
    assert plan.root.name == "Some Film (2001) [tmdbid-999].mkv"


# --- the refusals ---------------------------------------------------------


def test_ambiguous_tmdb_match_is_not_guessed(tmp_path, monkeypatch):
    monkeypatch.setattr(
        tidy, "_resolve_tmdb",
        lambda mt, t, y, imdb: (None, t, y, "ambiguous TMDB match — candidates: A (1974), B (2004)"),
    )
    src = tmp_path / "The.Wicker.Man.1973.1080p"
    _mk(src / "The.Wicker.Man.1973.1080p.mkv")

    plan = tidy.plan_for(src)

    assert not plan.confident
    assert any("ambiguous" in p for p in plan.problems)


def test_a_film_without_a_year_is_escalated(tmp_path):
    src = tmp_path / "Some.Film.1080p.BluRay.x264"
    _mk(src / "Some.Film.1080p.BluRay.x264.mkv")

    plan = tidy.plan_for(src)

    assert not plan.confident
    assert any("no year" in p for p in plan.problems)


def test_unknown_show_is_escalated(tmp_path, monkeypatch):
    monkeypatch.setattr(tidy, "tvmaze_show", lambda title, year=None: None)
    src = tmp_path / "Obscure.Thing.S01E01.1080p"
    _mk(src / "Obscure.Thing.S01E01.1080p.mkv")

    plan = tidy.plan_for(src)

    assert not plan.confident
    assert any("TVmaze" in p for p in plan.problems)


def test_missing_episode_in_tvmaze_is_escalated(tmp_path, tv_lookups):
    tv_lookups(episodes={(1, 1): "Get Some"})
    src = tmp_path / "Generation Kill"
    _mk(src / "Generation Kill E01 Get Some.mkv")
    _mk(src / "Generation Kill E09 Nonexistent.mkv")

    plan = tidy.plan_for(src)

    assert not plan.confident
    assert any("S01E09" in p for p in plan.problems)


def test_files_disagreeing_on_the_show_are_escalated(tmp_path, tv_lookups):
    tv_lookups()
    src = tmp_path / "mixed"
    _mk(src / "Generation Kill S01E01 Get Some.mkv")
    _mk(src / "Toast.of.London.S01E01.Addictive.Personality.mkv")

    plan = tidy.plan_for(src)

    assert not plan.confident
    assert any("disagree" in p for p in plan.problems)


def test_a_directory_mixing_episodes_and_films_is_escalated(tmp_path):
    src = tmp_path / "mixed"
    _mk(src / "Some.Show.S01E01.1080p.mkv")
    _mk(src / "Withnail.and.I.1987.1080p.BluRay.mkv")

    plan = tidy.plan_for(src)

    assert not plan.confident
    assert any("mixes" in p for p in plan.problems)


def test_a_season_packs_extras_do_not_count_as_films(tmp_path, tv_lookups):
    # Regression for the Veep box set: bonus features named for what they are,
    # which guessit parses as films (and "Deleted scenes Ep 1-5" as episodes of
    # a show called "Deleted scenes"), escalated a pack whose every episode was
    # fine.
    tv_lookups(name="Veep", premiered="2012-04-22", tmdb="2947",
               episodes={(1, 1): "Fundraiser", (2, 2): "Signals"})
    src = tmp_path / "Veep (2012) Season 1-7 S01-S07 (1080p BluRay x265 HEVC 10bit AAC 5.1 Silence)"
    _mk(src / "Season 1" / "Veep (2012) - S01E01 - Fundraiser (1080p BluRay x265 Silence).mkv")
    _mk(src / "Season 2" / "Veep (2012) - S02E02 - Signals (1080p BluRay x265 Silence).mkv")
    _mk(src / "Featurettes" / "Season 1" / "The Making of Veep.mkv")
    _mk(src / "Featurettes" / "Season 2" / "Deleted Scenes" / "Andrew.mkv")
    _mk(src / "Featurettes" / "Season 5" / "Deleted scenes Ep 1-5.mkv")

    plan = tidy.plan_for(src)

    assert plan.confident, plan.problems
    assert len(plan.moves) == 2
    assert {p.name for p in plan.left_behind} == {
        "The Making of Veep.mkv", "Andrew.mkv", "Deleted scenes Ep 1-5.mkv"
    }


def test_extras_dirs_lists_only_the_outermost_extras_folders(tmp_path):
    src = tmp_path / "Extras"          # the release's own name does not count
    _mk(src / "Season 1" / "Show S01E01.mkv")
    _mk(src / "Featurettes" / "Season 2" / "Deleted Scenes" / "Andrew.mkv")
    _mk(src / "Specials" / "Show S00E01.mkv")    # season 0, not an extra
    _mk(src / "Season 1" / "Behind the Scenes" / "Clip.mkv")

    assert tidy.extras_dirs(src) == [
        src / "Featurettes", src / "Season 1" / "Behind the Scenes"
    ]


def test_a_release_of_only_extras_is_escalated(tmp_path):
    src = tmp_path / "Some.Show.Bonus.Disc"
    _mk(src / "Featurettes" / "The Making of Some Show.mkv")

    plan = tidy.plan_for(src)

    assert not plan.confident
    assert any("no media files" in p for p in plan.problems)


def test_no_media_files_is_escalated(tmp_path):
    src = tmp_path / "empty"
    src.mkdir()
    (src / "readme.txt").write_text("nothing here")

    plan = tidy.plan_for(src)
    assert not plan.confident
    assert any("no media files" in p for p in plan.problems)


# --- manga ------------------------------------------------------------------


def test_a_manga_release_is_routed_without_renaming(tmp_path):
    src = tmp_path / "[Group] One Piece v01-v10 [Complete]"
    src.mkdir()
    (src / "One Piece v01.cbz").write_bytes(b"\0" * 1024)
    (src / "One Piece v02.cbz").write_bytes(b"\0" * 1024)

    plan = tidy.plan_for(src)

    assert plan.confident, plan.problems
    assert plan.kind == "manga"
    assert plan.root == src
    assert plan.moves == []  # nothing renamed — transfer moves it as one unit


def test_a_single_manga_file_is_routed(tmp_path):
    src = tmp_path / "One Piece v01.cbz"
    src.write_bytes(b"\0" * 1024)

    plan = tidy.plan_for(src)

    assert plan.confident, plan.problems
    assert plan.kind == "manga"
    assert plan.root == src


def test_a_directory_with_no_media_and_no_manga_is_still_escalated(tmp_path):
    # Regression guard: the manga fallback must not swallow the genuine
    # "nothing recognisable here" case.
    src = tmp_path / "empty"
    src.mkdir()
    (src / "readme.txt").write_text("nothing here")

    plan = tidy.plan_for(src)
    assert not plan.confident
    assert plan.kind == "unknown"


# --- execution ------------------------------------------------------------


def test_execute_refuses_an_unconfident_plan(tmp_path):
    plan = tidy.TidyPlan(kind="tv", problems=["something is unclear"])
    with pytest.raises(ValueError, match="unconfident"):
        tidy.execute(plan)


def test_execute_moves_files_into_place(tmp_path, tv_lookups):
    tv_lookups()
    src = tmp_path / "Generation Kill"
    _mk(src / "Generation Kill E01 Get Some.mkv")

    plan = tidy.plan_for(src)
    tidy.execute(plan)

    landed = plan.root / "Season 01" / "S01E01 - Get Some.mkv"
    assert landed.exists()
    assert not (src / "Generation Kill E01 Get Some.mkv").exists()


# --- absolute (anime) episode numbering ------------------------------------


@pytest.fixture
def anime_lookups(monkeypatch):
    """A long-running show TVmaze numbers by broadcast year, as it does anime."""
    episodes = {(year, n): f"Ep {year}-{n}" for year in (2023, 2024, 2025)
                for n in range(1, 61)}

    def _install(name="Long Show", show_id=1505):
        monkeypatch.setattr(
            tidy, "tvmaze_show",
            lambda title, year=None: {"id": show_id, "name": name,
                                      "premiered": "1999-10-20", "externals": {}},
        )
        monkeypatch.setattr(tidy, "tvmaze_episodes", lambda sid: episodes)
        monkeypatch.setattr(
            tidy, "_resolve_tmdb", lambda mt, t, y, imdb: ("37854", name, 1999, ""),
        )
        return episodes

    return _install


def test_absolute_episode_numbers_map_through_broadcast_order(tmp_path, anime_lookups):
    """Anime ships "Show - 145 - Title", not S2025E25.

    guessit has no concept of absolute numbering and splits that token into
    season 1, episode 45 — which resolves against no show. Before this was
    handled every file in a pack failed the lookup, so five One Piece Egghead
    Island packs downloaded overnight and every one escalated instead of
    filing, for 74GB of downloads nobody could watch.
    """
    anime_lookups()
    src = tmp_path / "Long Show (Arc 145-146) - 2160p"
    _mk(src / "Long Show - 145 - The Winner Takes All - 2160p.mkv")
    _mk(src / "Long Show - 146 - A Forbidden Piece of History - 2160p.mkv")

    plan = tidy.plan_for(src)

    assert plan.confident, plan.problems
    # 145th episode overall: seasons 2023 and 2024 hold 60 each, so 2025 #25.
    assert [m.target.name for m in plan.moves] == [
        "S2025E25 - Ep 2025-25.mkv",
        "S2025E26 - Ep 2025-26.mkv",
    ]
    assert plan.moves[0].target.parent.name == "Season 2025"


def test_round_absolute_numbers_are_not_lost_to_a_zero_episode(tmp_path, anime_lookups):
    """"100" splits into season 1, episode 0 — a number, but a falsy one."""
    anime_lookups()
    src = tmp_path / "Long Show"
    _mk(src / "Long Show - 100 - The Winner Takes All - 2160p.mkv")

    plan = tidy.plan_for(src)

    assert plan.confident, plan.problems
    assert plan.moves[0].target.name == "S2024E40 - Ep 2024-40.mkv"


def test_a_point_five_recap_is_left_in_place_rather_than_colliding(tmp_path, anime_lookups):
    """"145.5" is anime's recap convention, and it rounds onto episode 145.

    Claiming it would file two different files as the same episode. It is not a
    failure either — refusing the whole pack over a recap would strand every
    real episode with it — so it is reported and left behind.
    """
    anime_lookups()
    src = tmp_path / "Long Show"
    _mk(src / "Long Show - 145 - The Winner Takes All - 2160p.mkv")
    _mk(src / "Long Show - 145.5 - A Special Recap - 2160p.mkv")

    plan = tidy.plan_for(src)

    assert plan.confident, plan.problems
    assert [m.target.name for m in plan.moves] == ["S2025E25 - Ep 2025-25.mkv"]
    assert any("recap special" in n for n in plan.notes)
    assert any(p.name.endswith("145.5 - A Special Recap - 2160p.mkv") for p in plan.left_behind)


def test_an_unnumbered_special_is_left_in_place_not_a_reason_to_escalate(tmp_path, tv_lookups):
    """TVmaze files specials without a number, so "S00E01" has nothing to match.

    The Lone Gunmen shipped 13 episodes plus a SPECIALS folder; the specials
    stranded all 13. They are set aside, and the real episodes are filed.
    """
    tv_lookups()
    src = tmp_path / "Generation Kill"
    _mk(src / "Generation Kill - Ep. 01 - Get Some.mkv")
    _mk(src / "SPECIALS" / "Generation Kill - S00 E01 - Behind the Scenes.mkv")

    plan = tidy.plan_for(src)

    assert plan.confident, plan.problems
    assert [m.target.name for m in plan.moves] == ["S01E01 - Get Some.mkv"]
    assert any("special" in n for n in plan.notes)
    assert any(p.name.startswith("Generation Kill - S00 E01") for p in plan.left_behind)


def test_an_explicit_season_episode_never_becomes_an_absolute_number(tmp_path, tv_lookups):
    """S02E05 must not be rebuilt into absolute 205 when TVmaze lacks it.

    The absolute reader works by rejoining the digits guessit split apart, so
    it has to prove those digits really appear as one number in the name —
    otherwise a missing episode silently maps onto an unrelated one instead of
    escalating.
    """
    tv_lookups(episodes={(2, n): f"Ep {n}" for n in range(1, 100) if n != 5})
    src = tmp_path / "Generation Kill"
    _mk(src / "Generation Kill S02E05 Missing.mkv")

    plan = tidy.plan_for(src)

    assert not plan.confident
    assert any("S02E05" in p for p in plan.problems)


def test_a_shared_title_is_settled_by_which_show_the_files_fit(tmp_path, monkeypatch):
    """Two shows named "One Piece": the 1999 anime and the 2023 live-action.

    They score identically on TVmaze and the live-action comes back first, and
    anime releases carry no year to disambiguate on — so the year-matching path
    never runs and the anime resolved to the live-action series' tmdb id. The
    episodes themselves are the evidence: 8 live-action episodes cannot hold
    absolute number 145.
    """
    live = {"id": 46065, "name": "One Piece", "premiered": "2023-08-31", "externals": {}}
    anime = {"id": 1505, "name": "One Piece", "premiered": "1999-10-20", "externals": {}}
    anime_eps = {(year, n): f"Ep {year}-{n}" for year in (2023, 2024, 2025)
                 for n in range(1, 61)}
    lists = {46065: {(1, n): f"Live {n}" for n in range(1, 9)}, 1505: anime_eps}

    monkeypatch.setattr(tidy, "tvmaze_show", lambda title, year=None: live)
    monkeypatch.setattr(tidy, "tvmaze_candidates", lambda title: [live, anime])
    monkeypatch.setattr(tidy, "tvmaze_episodes", lambda sid: lists[sid])
    monkeypatch.setattr(
        tidy, "_resolve_tmdb",
        lambda mt, t, y, imdb: (("37854" if y == 1999 else "111110"), "One Piece", y, ""),
    )

    src = tmp_path / "One Piece (Arc 145-146) - 2160p"
    _mk(src / "One Piece - 145 - The Winner Takes All - 2160p.mkv")

    plan = tidy.plan_for(src)

    assert plan.tmdb_id == "37854"  # the anime, not tt11737520's live-action
    assert plan.year == 1999


def test_the_release_folder_year_beats_a_stray_year_in_the_files(tmp_path, monkeypatch):
    """A UK box set must not be filed as its US remake.

    `Shameless UK 2004 S01-S11 ...` names its year once, on the folder. The
    episode files carry none — except four webisodes under `Mini Episodes/`
    named `Shameless_S2011E01`, which parse as year 2011. That lone number
    was the only year the planner saw, and TVmaze's 2011 Shameless is the US
    remake: a plausible-looking plan for the wrong programme.
    """
    uk = {"id": 746, "name": "Shameless", "premiered": "2004-01-13",
          "externals": {"imdb": "tt0377260"}}
    us = {"id": 150, "name": "Shameless", "premiered": "2011-01-09",
          "externals": {"imdb": "tt1586680"}}
    asked = []

    def fake_show(title, year=None):
        asked.append(year)
        return uk if year == 2004 else us

    monkeypatch.setattr(tidy, "tvmaze_show", fake_show)
    monkeypatch.setattr(tidy, "tvmaze_candidates", lambda title: [us, uk])
    monkeypatch.setattr(
        tidy, "tvmaze_episodes",
        lambda sid: {(1, 1): "Episode 1", (1, 2): "Episode 2"},
    )
    monkeypatch.setattr(
        tidy, "_resolve_tmdb",
        lambda mt, t, y, imdb: (("16171" if y == 2004 else "34307"), "Shameless", y, ""),
    )

    src = tmp_path / "Shameless UK 2004 S01-S11 Complete 1080p ALL4 WEB-DL H264 AAC2.0"
    _mk(src / "S01" / "Shameless_S01E01_Series 1 Episode 1.mkv")
    _mk(src / "S01" / "Shameless_S01E02_Series 1 Episode 2.mkv")

    plan = tidy.plan_for(src)

    assert asked == [2004]
    assert plan.year == 2004
    assert plan.tmdb_id == "16171"


def test_a_tvmaze_outage_is_reported_as_a_lookup_failure_not_a_missing_show(
    tmp_path, monkeypatch
):
    """"TVmaze has no match" is a verdict about the release; an outage is not.

    The lookup used to swallow network errors into an empty result, so a
    transient failure escalated as "no such show" and was never retried —
    the message told the human to check the release, not the connection.
    """
    import urllib.error

    def down(url):
        raise urllib.error.URLError("connection reset")

    monkeypatch.setattr(tidy, "_get_json", down)

    src = tmp_path / "Shameless UK 2004 S01-S11 Complete 1080p"
    _mk(src / "Shameless_S01E01_Series 1 Episode 1.mkv")

    plan = tidy.plan_for(src)

    assert not plan.confident
    assert any("lookup failed" in p for p in plan.problems)
    assert not any("no match" in p for p in plan.problems)
    with pytest.raises(tidy.TVmazeUnavailable):
        tidy.tvmaze_show("Shameless", 2004)


def test_a_bilingual_release_title_resolves_by_its_english_name(tmp_path, monkeypatch):
    """`三体 San Ti Three-Body` matched nothing, so a full 30-episode set escalated.

    TVmaze knows the show only as "Three-Body". The shorter name is accepted
    because the year agrees and every file lands on a real episode.
    """
    show = {"id": 65038, "name": "Three-Body", "premiered": "2023-01-15", "externals": {}}
    monkeypatch.setattr(
        tidy, "tvmaze_show", lambda t, y=None: show if t == "Three-Body" else None
    )
    monkeypatch.setattr(
        tidy, "tvmaze_episodes", lambda sid: {(1, n): f"Episode {n}" for n in (1, 2)}
    )
    monkeypatch.setattr(tidy, "_resolve_tmdb", lambda mt, t, y, imdb: ("1", t, y, ""))

    src = tmp_path / "三体.San.Ti.Three-Body.2023.H264.1080p.eac3.5.1"
    _mk(src / "三体.San.Ti.Three-Body.2023.S01E01.mkv")
    _mk(src / "三体.San.Ti.Three-Body.2023.S01E02.mkv")

    plan = tidy.plan_for(src)

    assert plan.confident, plan.problems
    assert plan.year == 2023


def test_an_alternate_title_that_does_not_fit_the_files_still_escalates(
    tmp_path, monkeypatch
):
    show = {"id": 1, "name": "Three-Body", "premiered": "2023-01-15", "externals": {}}
    monkeypatch.setattr(
        tidy, "tvmaze_show", lambda t, y=None: show if t == "Three-Body" else None
    )
    # Episode 9 does not exist on the candidate, so it is not this show.
    monkeypatch.setattr(tidy, "tvmaze_episodes", lambda sid: {(1, 1): "One"})

    src = tmp_path / "三体.San.Ti.Three-Body.2023.1080p"
    _mk(src / "三体.San.Ti.Three-Body.2023.S01E01.mkv")
    _mk(src / "三体.San.Ti.Three-Body.2023.S01E09.mkv")

    plan = tidy.plan_for(src)

    assert not plan.confident
    assert any("no match" in p for p in plan.problems)


def test_promo_folders_of_other_shows_do_not_stop_a_series_filing(tmp_path, monkeypatch):
    """A Millennium pack bundled 78 files of other programmes under folders
    named "Other Sci-Fi ANIME, HERE" and the like, so the show name was never
    unique. They are advertising for the uploader's other releases: set aside,
    not classified.
    """
    show = {"id": 1, "name": "Millennium", "premiered": "1996-10-25", "externals": {}}
    monkeypatch.setattr(tidy, "tvmaze_show", lambda t, y=None: show)
    monkeypatch.setattr(tidy, "tvmaze_episodes", lambda sid: {(1, 1): "Pilot"})
    monkeypatch.setattr(tidy, "_resolve_tmdb", lambda mt, t, y, imdb: ("4330", t, y, ""))

    src = tmp_path / "MILLENNIUM (1996-1999) - Complete S01-S03"
    _mk(src / "Season 1" / "MILLENNIUM - S01 E01 - Pilot (576p).mp4")
    _mk(src / "Other Sci-Fi ANIME, HERE" / "GUNDAM - S01 E01 - Rise.mp4")
    _mk(src / "Other SCI-FI Movies and TV Shows, HERE" / "ROBOCOP (1987).mp4")

    plan = tidy.plan_for(src)

    assert plan.confident, plan.problems
    assert len(plan.moves) == 1


def test_promo_folders_are_never_deleted_with_the_extras(tmp_path):
    """Extras are deleted after delivery; somebody else's films are not."""
    src = tmp_path / "Release"
    _mk(src / "Extras" / "Featurette.mp4")
    _mk(src / "Other Sci-Fi ANIME, HERE" / "GUNDAM - S01 E01.mp4")

    assert [d.name for d in tidy.extras_dirs(src)] == ["Extras"]


def test_a_show_name_typed_in_two_cases_is_one_name(tmp_path, monkeypatch):
    show = {"id": 1, "name": "Millennium", "premiered": "1996-10-25", "externals": {}}
    asked = []
    monkeypatch.setattr(
        tidy, "tvmaze_show", lambda t, y=None: asked.append(t) or show
    )
    monkeypatch.setattr(
        tidy, "tvmaze_episodes", lambda sid: {(1, 1): "Pilot", (1, 2): "Gehenna"}
    )
    monkeypatch.setattr(tidy, "_resolve_tmdb", lambda mt, t, y, imdb: ("4330", t, y, ""))

    src = tmp_path / "Millennium 1996 S01"
    _mk(src / "MILLENNIUM - S01 E01 - Pilot.mp4")
    _mk(src / "Millennium - S01 E02 - Gehenna.mp4")

    plan = tidy.plan_for(src)

    assert plan.confident, plan.problems
    assert asked[0] in {"MILLENNIUM", "Millennium"}


def _stub_film(monkeypatch):
    asked = []

    def resolve(mt, title, year, imdb):
        asked.append((title, year))
        return "39939", title, year, ""

    monkeypatch.setattr(tidy, "_resolve_tmdb", resolve)
    return asked


def test_a_film_named_for_the_group_takes_its_title_and_year_from_the_folder(
    tmp_path, monkeypatch
):
    """`japhson-st1080p.mkv` says nothing; the folder around it says it all."""
    asked = _stub_film(monkeypatch)
    src = tmp_path / "Super.Troopers.2001.PROPER.1080p.BluRay.x264-Japhson[hotpena]"
    _mk(src / "japhson-st1080p.mkv")

    plan = tidy.plan_for(src)

    assert plan.confident, plan.problems
    assert asked == [("Super Troopers", 2001)]
    assert plan.root.name == "Super Troopers (2001) [tmdbid-39939].mkv"


def test_a_folder_year_is_not_borrowed_for_a_bare_file_or_a_nested_one(
    tmp_path, monkeypatch
):
    _stub_film(monkeypatch)
    # A lone file has no folder to speak for it.
    lone = tmp_path / "japhson-st1080p.mkv"
    _mk(lone)
    assert not tidy.plan_for(lone).confident

    # A file buried in a subfolder is not what the release folder names.
    nested = tmp_path / "Super.Troopers.2001.1080p"
    _mk(nested / "Sample" / "japhson-st1080p.mkv")
    assert not tidy.plan_for(nested).confident


def test_a_files_own_year_beats_the_folders(tmp_path, monkeypatch):
    asked = _stub_film(monkeypatch)
    src = tmp_path / "Dune.Collection.2021.1080p"
    _mk(src / "Dune.Part.Two.2024.1080p.mkv")

    tidy.plan_for(src)

    assert asked[0][1] == 2024


# --- collections: a pack of several different films --------------------------


def _pack(tmp_path, names, name="Harry.Potter.Complete.Collection.2001-2011.1080p.BluRay"):
    root = tmp_path / name
    for n in names:
        _mk(root / n / f"{n}.mkv")
    return root


def _known(table):
    """A _resolve_tmdb that only knows the titles in `table`."""
    seen = []

    def _resolve(mt, title, year, imdb):
        seen.append(title)
        if title in table:
            return table[title], title, year, ""
        return None, title, year, ""

    return _resolve, seen


def test_a_pack_of_different_films_plans_every_film(monkeypatch, tmp_path):
    pack = _pack(tmp_path, ["Goblet.Of.Fire.2005.1080p", "Prisoner.Of.Azkaban.2004.1080p"])
    resolve, _ = _known({
        "Harry Potter and the Goblet Of Fire": "674",
        "Harry Potter and the Prisoner Of Azkaban": "673",
    })
    monkeypatch.setattr(tidy, "_resolve_tmdb", resolve)

    plan = tidy.plan_for(pack)

    assert plan.kind == "films" and plan.confident
    assert [c.tmdb_id for c in plan.children] == ["674", "673"]
    assert len(plan.moves) == 2
    # Delivered from the downloads directory, not from inside the pack folder.
    assert all(c.root.parent == tmp_path for c in plan.children)
    assert plan.children[0].root.name == (
        "Harry Potter and the Goblet Of Fire (2005) [tmdbid-674].mkv"
    )


def test_pack_is_never_planned_as_its_first_film_alone(monkeypatch, tmp_path):
    # The original bug: guesses[0] was planned and the other films silently
    # ignored, with no problem raised.
    pack = _pack(tmp_path, ["Goblet.Of.Fire.2005.1080p", "Prisoner.Of.Azkaban.2004.1080p"])
    monkeypatch.setattr(tidy, "_resolve_tmdb", lambda mt, t, y, i: ("1", t, y, ""))
    plan = tidy.plan_for(pack)
    assert plan.kind == "films" and len(plan.children) == 2


def test_a_feature_and_a_sample_are_still_one_film(monkeypatch, tmp_path):
    root = tmp_path / "Some.Film.2010.1080p"
    _mk(root / "Some.Film.2010.1080p.mkv")
    _mk(root / "Sample" / "Some.Film.2010.1080p.sample.mkv")
    monkeypatch.setattr(tidy, "_resolve_tmdb", lambda mt, t, y, i: ("5", t, y, ""))
    assert tidy.plan_for(root).kind == "film"


def test_a_film_that_does_not_resolve_is_left_out_and_named(monkeypatch, tmp_path):
    pack = _pack(tmp_path, ["Goblet.Of.Fire.2005.1080p", "Mystery.Film.2006.1080p"])
    resolve, _ = _known({"Harry Potter and the Goblet Of Fire": "674"})
    ambiguous = lambda mt, t, y, i: (
        (None, t, y, "ambiguous TMDB match — candidates: A, B")
        if t == "Mystery Film" else resolve(mt, t, y, i)
    )
    monkeypatch.setattr(tidy, "_resolve_tmdb", ambiguous)

    plan = tidy.plan_for(pack)

    assert plan.confident and [c.tmdb_id for c in plan.children] == ["674"]
    assert any("Mystery.Film" in n and "ambiguous" in n for n in plan.notes)


def test_a_film_folder_with_no_feature_is_reported_not_dropped(monkeypatch, tmp_path):
    pack = _pack(tmp_path, ["Goblet.Of.Fire.2005.1080p", "Prisoner.Of.Azkaban.2004.1080p"])
    _mk(pack / "Chamber.Of.Secrets.2002" / "sample.mkv", size=1024)  # under the threshold
    monkeypatch.setattr(tidy, "_resolve_tmdb", lambda mt, t, y, i: ("1", t, y, ""))

    plan = tidy.plan_for(pack)

    assert len(plan.children) == 2
    assert any("Chamber.Of.Secrets" in n and "no feature" in n for n in plan.notes)


def test_a_pack_with_no_identifiable_film_escalates(monkeypatch, tmp_path):
    pack = _pack(tmp_path, ["Aaa.Film.2005.1080p", "Bbb.Film.2004.1080p"])
    monkeypatch.setattr(tidy, "_resolve_tmdb", lambda mt, t, y, i: (None, t, y, "ambiguous"))
    plan = tidy.plan_for(pack)
    assert not plan.confident and plan.problems


def test_franchise_comes_from_the_pack_folder():
    p = tidy._pack_franchise
    from pathlib import Path
    assert p(Path("Harry.Potter.Complete.Collection.2001-2011.1080p.BluRay.x264.DTS-ETRG")) == "Harry Potter"
    assert p(Path("1080p.BluRay")) == ""


def test_franchise_title_not_prefixed_twice():
    assert tidy._franchise_titles("Harry Potter", "Harry Potter and the Goblet") == []
    assert tidy._franchise_titles("", "Goblet Of Fire") == []
    assert tidy._franchise_titles("Harry Potter", "Goblet Of Fire")[0] == (
        "Harry Potter and the Goblet Of Fire"
    )
