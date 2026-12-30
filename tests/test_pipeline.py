"""The unattended path: finished torrent -> tidied -> delivered -> Jellyfin.

The ordering is load-bearing (Deluge first, or tidying breaks a live torrent),
and so is the refusal: an unconfident plan must leave the download untouched
rather than file it somewhere plausible.
"""

from __future__ import annotations

import contextlib

import pytest

from server import pipeline
from torrent_agent.security import ClamAVUnavailable
from torrent_agent.tidy import Move, TidyPlan

CONFIG = {
    "deluge": {"host": "127.0.0.1", "port": 58846},
    "server": {"destinations": {"tv": "/mnt/data/tv", "film": "/mnt/data/film"}},
}


@pytest.fixture
def wired(monkeypatch, tmp_path):
    """Stub Deluge, tidy and transfer; record what each was asked to do."""
    calls = {"removed": [], "executed": [], "delivered": [], "scanned": []}

    class _Client:
        def call(self, method, *args):
            if method == "core.remove_torrent":
                calls["removed"].append(args[0])
                return True
            raise AssertionError(method)

    @contextlib.contextmanager
    def fake_connect(config):
        yield _Client()

    monkeypatch.setattr(pipeline.deluge, "connect", fake_connect)

    import transfer

    monkeypatch.setattr(transfer, "server_is_local", lambda *a, **k: True)
    monkeypatch.setattr(
        transfer, "transfer_local",
        lambda src, dest: calls["delivered"].append((src, dest)) or 0,
    )
    monkeypatch.setattr(
        transfer, "scan_jellyfin", lambda path: calls["scanned"].append(path)
    )
    monkeypatch.setattr(pipeline, "execute", lambda plan: calls["executed"].append(plan))

    # Clean by default — individual tests override to exercise quarantine.
    calls["infected"] = []
    monkeypatch.setattr(pipeline, "clamav_scan", lambda src: calls["infected"])

    # Films would otherwise wait on a real Jellyfin; record the call instead.
    calls["assigned"] = []
    monkeypatch.setattr(
        pipeline.boxsets, "assign",
        lambda tmdb, config: calls["assigned"].append(tmdb),
    )

    source = tmp_path / "downloads" / "Some.Show.S01"
    source.mkdir(parents=True)
    calls["source"] = source
    calls["torrent"] = {
        "id": "abc123",
        "name": "Some.Show.S01",
        "save_path": str(tmp_path / "downloads"),
        "size": 1.0,
    }
    return calls


def _confident_plan(tmp_path):
    root = tmp_path / "Some Show (2010) [tmdbid-99]"
    return TidyPlan(
        kind="tv", name="Some Show", year=2010, tmdb_id="99", root=root,
        moves=[Move(source=tmp_path / "a.mkv", target=root / "Season 01/S01E01 - A.mkv")],
    )


def test_happy_path_runs_every_stage_in_order(wired, monkeypatch, tmp_path):
    plan = _confident_plan(tmp_path)
    monkeypatch.setattr(pipeline, "plan_for", lambda src: plan)

    outcome = pipeline.run(wired["torrent"], CONFIG)

    assert outcome.ok, outcome.message
    assert wired["removed"] == ["abc123"]          # Deluge first
    assert wired["executed"] == [plan]
    assert wired["delivered"] == [(str(plan.root), "/mnt/data/tv")]
    assert wired["scanned"] == ["/mnt/data/tv/Some Show (2010) [tmdbid-99]"]


def _with_extras(source):
    """A delivered pack as tidy leaves it: seasons emptied, extras untouched."""
    (source / "Season 1").mkdir()
    extras = source / "Featurettes" / "Season 2" / "Deleted Scenes"
    extras.mkdir(parents=True)
    (extras / "Andrew.mkv").write_bytes(b"\0" * 1024)
    (source / "Featurettes" / "The Making of.mkv").write_bytes(b"\0" * 1024)


def test_extras_are_deleted_once_delivered(wired, monkeypatch, tmp_path):
    _with_extras(wired["source"])
    monkeypatch.setattr(pipeline, "plan_for", lambda src: _confident_plan(tmp_path))

    outcome = pipeline.run(wired["torrent"], CONFIG)

    assert outcome.ok, outcome.message
    assert not wired["source"].exists()        # emptied, so removed too
    assert outcome.cleanup == ["Deleted 2 extra(s), 0.0 GB"]
    assert "🗑 Deleted 2 extra(s)" in pipeline.format_outcome(outcome)


def test_leftovers_that_are_not_extras_are_kept(wired, monkeypatch, tmp_path):
    _with_extras(wired["source"])
    (wired["source"] / "One Piece - 1088.5 - Recap.mkv").write_bytes(b"\0")
    monkeypatch.setattr(pipeline, "plan_for", lambda src: _confident_plan(tmp_path))

    pipeline.run(wired["torrent"], CONFIG)

    assert (wired["source"] / "One Piece - 1088.5 - Recap.mkv").exists()
    assert not (wired["source"] / "Featurettes").exists()


def test_an_escalated_download_keeps_its_extras(wired, monkeypatch):
    _with_extras(wired["source"])
    monkeypatch.setattr(pipeline, "plan_for",
                        lambda src: TidyPlan(kind="tv", problems=["mixes"]))

    pipeline.run(wired["torrent"], CONFIG)

    assert (wired["source"] / "Featurettes" / "The Making of.mkv").exists()


def test_a_failed_delivery_keeps_its_extras(wired, monkeypatch, tmp_path):
    import transfer

    _with_extras(wired["source"])
    monkeypatch.setattr(pipeline, "plan_for", lambda src: _confident_plan(tmp_path))
    monkeypatch.setattr(transfer, "transfer_local", lambda src, dest: 1)

    outcome = pipeline.run(wired["torrent"], CONFIG)

    assert outcome.stage == "deliver"
    assert (wired["source"] / "Featurettes" / "The Making of.mkv").exists()


def test_an_unconfident_plan_changes_nothing(wired, monkeypatch):
    plan = TidyPlan(kind="tv", problems=["ambiguous TMDB match — A (1974), B (2004)"])
    monkeypatch.setattr(pipeline, "plan_for", lambda src: plan)

    outcome = pipeline.run(wired["torrent"], CONFIG)

    assert not outcome.ok
    assert outcome.stage == "tidy"
    assert wired["executed"] == []
    assert wired["delivered"] == []
    assert "ambiguous" in outcome.details[0]


def test_films_go_to_the_film_destination(wired, monkeypatch, tmp_path):
    plan = _confident_plan(tmp_path)
    plan.kind = "film"
    monkeypatch.setattr(pipeline, "plan_for", lambda src: plan)

    pipeline.run(wired["torrent"], CONFIG)

    assert wired["delivered"][0][1] == "/mnt/data/film"


def test_a_missing_download_stops_before_touching_deluge(wired, monkeypatch):
    wired["torrent"]["name"] = "not-on-disk"

    outcome = pipeline.run(wired["torrent"], CONFIG)

    assert not outcome.ok
    assert outcome.stage == "locate"
    assert wired["removed"] == [], "must not remove a torrent whose files are missing"


def test_a_failed_delivery_is_reported_not_swallowed(wired, monkeypatch, tmp_path):
    import transfer

    plan = _confident_plan(tmp_path)
    monkeypatch.setattr(pipeline, "plan_for", lambda src: plan)
    monkeypatch.setattr(transfer, "transfer_local", lambda src, dest: 1)

    outcome = pipeline.run(wired["torrent"], CONFIG)

    assert not outcome.ok
    assert outcome.stage == "deliver"
    assert wired["scanned"] == [], "must not tell Jellyfin about a failed delivery"


def test_a_jellyfin_failure_does_not_fail_a_delivered_file(wired, monkeypatch, tmp_path):
    import transfer

    plan = _confident_plan(tmp_path)
    monkeypatch.setattr(pipeline, "plan_for", lambda src: plan)

    def boom(path):
        raise OSError("jellyfin down")

    monkeypatch.setattr(transfer, "scan_jellyfin", boom)

    outcome = pipeline.run(wired["torrent"], CONFIG)

    # The files are on the server; a missed scan is a nuisance, not a loss.
    assert outcome.ok


# --- malware gate ----------------------------------------------------------


def test_an_infected_download_is_quarantined_not_tidied(wired, monkeypatch, tmp_path):
    calls = wired
    calls["infected"] = ["/mnt/data/downloads/Some.Show.S01/payload.exe"]
    plan = _confident_plan(tmp_path)
    monkeypatch.setattr(pipeline, "plan_for", lambda src: plan)

    outcome = pipeline.run(calls["torrent"], CONFIG)

    assert not outcome.ok
    assert outcome.stage == "security"
    assert calls["executed"] == [], "an infected download must never reach tidy"
    assert calls["delivered"] == []
    assert not calls["source"].exists(), "the original path should be empty..."
    assert (calls["source"].parent / "quarantine" / calls["source"].name).is_dir(), (
        "...because it moved into quarantine/"
    )


def test_an_infected_download_removes_the_torrent_first(wired, monkeypatch, tmp_path):
    # Same ordering guarantee as every other outcome: Deluge goes first
    # regardless of what happens afterward, or a live torrent keeps seeding
    # from files this pass is about to move.
    calls = wired
    calls["infected"] = ["payload.exe"]
    monkeypatch.setattr(pipeline, "plan_for", lambda src: _confident_plan(tmp_path))

    pipeline.run(calls["torrent"], CONFIG)

    assert calls["removed"] == ["abc123"]


def test_a_missing_scanner_does_not_block_delivery(wired, monkeypatch, tmp_path):
    """ClamAVUnavailable means "couldn't check", not "infected" — must not
    quarantine a clean download just because clamscan isn't installed."""
    calls = wired

    def unavailable(src):
        raise ClamAVUnavailable("clamscan is not installed")

    monkeypatch.setattr(pipeline, "clamav_scan", unavailable)
    plan = _confident_plan(tmp_path)
    monkeypatch.setattr(pipeline, "plan_for", lambda src: plan)

    outcome = pipeline.run(calls["torrent"], CONFIG)

    assert outcome.ok
    assert calls["executed"] == [plan]


def test_the_quarantine_message_does_not_claim_nothing_moved():
    text = pipeline.format_outcome(
        pipeline.Outcome(
            False, "security", "X failed a malware scan — quarantined, not filed.",
            details=["payload.exe"],
        )
    )
    assert "quarantine/" in text
    assert "Left where it is" not in text


def test_the_message_says_nothing_moved_when_it_refuses():
    plan = TidyPlan(kind="tv", problems=["TVmaze has no S01E09"])
    text = pipeline.format_outcome(
        pipeline.Outcome(False, "tidy", "Not sure how to file it.", plan=plan,
                         details=plan.problems)
    )
    assert "Left where it is" in text
    assert "S01E09" in text


# --- container vs host paths ----------------------------------------------


def test_container_paths_are_translated_to_host_paths():
    """Deluge answers with its own view of the filesystem.

    It runs in a container and reports /downloads, which does not exist on the
    host, where the same files live at /mnt/data/downloads. Found the hard way:
    the pipeline refused a real download because the path it was handed did not
    exist — correctly, but for a reason no test had covered.
    """
    cfg = {"deluge": {"path_map": {"/downloads": "/mnt/data/downloads"}}}
    assert pipeline.host_path("/downloads/Show.S01", cfg) == "/mnt/data/downloads/Show.S01"
    assert pipeline.host_path("/downloads", cfg) == "/mnt/data/downloads"


def test_longest_prefix_wins():
    cfg = {
        "deluge": {
            "path_map": {
                "/downloads": "/mnt/data/downloads",
                "/downloads/complete": "/mnt/fast/complete",
            }
        }
    }
    assert pipeline.host_path("/downloads/complete/X", cfg) == "/mnt/fast/complete/X"


def test_unmapped_paths_pass_through_untouched():
    # A native deluged already reports host paths; it should need no config.
    assert pipeline.host_path("/home/me/Downloads/X", {"deluge": {}}) == "/home/me/Downloads/X"


def test_a_failed_jellyfin_scan_is_not_reported_as_notified(wired, monkeypatch, tmp_path):
    """The summary must not claim a scan that did not happen.

    scan_jellyfin catches its own errors and prints a [WARN] rather than
    raising, so "no exception" is not evidence of success — the first real run
    delivered correctly and cheerfully reported "Jellyfin notified" after two
    HTTP 500s.
    """
    import transfer

    plan = _confident_plan(tmp_path)
    monkeypatch.setattr(pipeline, "plan_for", lambda src: plan)
    monkeypatch.setattr(
        transfer, "scan_jellyfin",
        lambda path: print("[WARN] Jellyfin scan failed (500) — transfer itself was fine"),
    )

    outcome = pipeline.run(wired["torrent"], CONFIG)

    assert outcome.ok                    # the files did land
    assert outcome.jellyfin_ok is False
    assert "did NOT pick it up" in pipeline.format_outcome(outcome)


# --- collections -------------------------------------------------------------


def _film_plan(tmp_path):
    plan = _confident_plan(tmp_path)
    plan.kind, plan.tmdb_id = "film", "1949"
    return plan


def test_a_delivered_film_is_put_into_collections(wired, monkeypatch, tmp_path):
    from torrent_agent.boxsets import Assignment

    monkeypatch.setattr(pipeline, "plan_for", lambda src: _film_plan(tmp_path))
    monkeypatch.setattr(
        pipeline.boxsets, "assign",
        lambda tmdb, config: wired["assigned"].append(tmdb)
        or Assignment(1949, film="Zodiac (2007)", joined=["David Fincher"]),
    )

    outcome = pipeline.run(wired["torrent"], CONFIG)

    assert wired["assigned"] == ["1949"]
    assert "📚 Collections: added to David Fincher" in pipeline.format_outcome(outcome)


def test_tv_is_not_put_into_collections(wired, monkeypatch, tmp_path):
    monkeypatch.setattr(pipeline, "plan_for", lambda src: _confident_plan(tmp_path))

    pipeline.run(wired["torrent"], CONFIG)

    assert wired["assigned"] == []


def test_no_collections_when_jellyfin_was_not_told(wired, monkeypatch, tmp_path):
    # The film cannot turn up in Jellyfin, so waiting for it would only
    # hold up the notifier for the whole timeout.
    import transfer

    monkeypatch.setattr(pipeline, "plan_for", lambda src: _film_plan(tmp_path))
    monkeypatch.setattr(transfer, "scan_jellyfin", lambda path: print("[WARN] down"))

    pipeline.run(wired["torrent"], CONFIG)

    assert wired["assigned"] == []


def test_a_collections_crash_does_not_fail_a_delivered_film(wired, monkeypatch, tmp_path):
    monkeypatch.setattr(pipeline, "plan_for", lambda src: _film_plan(tmp_path))

    def boom(tmdb, config):
        raise RuntimeError("collections.json is corrupt")

    monkeypatch.setattr(pipeline.boxsets, "assign", boom)

    outcome = pipeline.run(wired["torrent"], CONFIG)

    assert outcome.ok
    assert "Collections stopped: collections.json is corrupt" in pipeline.format_outcome(outcome)


def test_a_film_pack_is_delivered_film_by_film(wired, monkeypatch, tmp_path):
    films = []
    for n, tmdb in (("A", "1"), ("B", "2")):
        root = tmp_path / f"Film {n} (2000) [tmdbid-{tmdb}].mkv"
        films.append(TidyPlan(
            kind="film", name=f"Film {n}", year=2000, tmdb_id=tmdb, root=root,
            moves=[Move(source=tmp_path / f"{n}.mkv", target=root)],
        ))
    pack = TidyPlan(
        kind="films", name="Pack", children=films,
        moves=[m for f in films for m in f.moves],
        notes=["not filed — Folder C: no feature file in it"],
    )
    monkeypatch.setattr(pipeline, "plan_for", lambda src: pack)

    outcome = pipeline.run(wired["torrent"], CONFIG)

    assert outcome.ok, outcome.message
    assert wired["executed"] == [pack]                       # one tidy for the lot
    assert wired["delivered"] == [(str(f.root), "/mnt/data/film") for f in films]
    assert wired["scanned"] == [f"/mnt/data/film/{f.root.name}" for f in films]
    assert wired["assigned"] == ["1", "2"]
    assert "2 films" in outcome.message
    assert "Folder C" in pipeline.format_outcome(outcome)


def test_a_delivery_failure_part_way_names_what_already_landed(wired, monkeypatch, tmp_path):
    import transfer

    films = [
        TidyPlan(kind="film", name=n, year=2000, tmdb_id=str(i),
                 root=tmp_path / f"{n}.mkv",
                 moves=[Move(source=tmp_path / f"s{n}", target=tmp_path / f"{n}.mkv")])
        for i, n in enumerate("AB")
    ]
    pack = TidyPlan(kind="films", name="Pack", children=films,
                    moves=[m for f in films for m in f.moves])
    monkeypatch.setattr(pipeline, "plan_for", lambda src: pack)
    results = iter([0, 1])
    monkeypatch.setattr(transfer, "transfer_local", lambda s, d: next(results))

    outcome = pipeline.run(wired["torrent"], CONFIG)

    assert not outcome.ok and outcome.stage == "deliver"
    assert outcome.details == ["already delivered: /mnt/data/film/A.mkv"]
