"""Work out how a finished download should be named, and rename it.

This existed only as the `tidy-files` skill — a procedure a human (or a model)
followed by hand, making judgement calls as it went. Automating delivery means
those judgements have to be code, and the important half of that is knowing
when *not* to act.

The rule throughout: produce a plan, and mark it confident only when every
piece is known. An unconfident plan changes nothing and is escalated to the
user instead. A wrong guess here writes a mis-titled show into a real media
library, where Jellyfin will happily fetch metadata for the wrong programme and
the mistake outlives the download by years — so silence is much cheaper than a
guess.

    from torrent_agent.tidy import plan_for, execute
    plan = plan_for("/mnt/data/downloads/Some.Release")
    if plan.confident:
        execute(plan)
"""

from __future__ import annotations

import json
import re
import shutil
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from guessit import guessit

MEDIA_SUFFIXES = {".mkv", ".mp4", ".avi", ".m4v", ".mov", ".ts", ".wmv"}
SUBTITLE_SUFFIXES = {".srt", ".sub", ".ass", ".ssa", ".idx"}
# Manga archives/ebooks. No season/episode structure, no TMDB-equivalent id
# space in this repo — a manga plan just routes the release, it doesn't rename
# it (see _plan_manga).
MANGA_SUFFIXES = {".cbz", ".cbr", ".zip", ".rar", ".pdf", ".epub"}

_TVMAZE = "https://api.tvmaze.com"
_TIMEOUT = 20

# Small enough to be junk, or a sample: never the feature. Release groups ship
# "sample.mkv" alongside the real file, and tidying the sample instead is a
# quiet way to deliver 40 seconds of a film.
_MIN_MEDIA_BYTES = 50 * 1024 * 1024

# Folders a release keeps its bonus material in. What is inside is named for
# what it is ("The Making of Veep", "Deleted Scenes/Andrew.mkv"), not by season
# and episode, so guessit calls each one a film — and one over the size floor
# turned a clean 7-season Veep pack into "mixes episodes and films". Extras are
# never the thing being filed, so they are set aside before anything is
# classified, and the pipeline deletes them once the rest is delivered.
# "Specials" is deliberately absent: that is season 0, real episodes TVmaze
# can name.
_EXTRAS_DIRS = {
    "extras", "featurettes", "bonus", "bonus features", "special features",
    "behind the scenes", "deleted scenes", "interviews", "trailers",
}


# An uploader's advert for their other releases ("Other Sci-Fi ANIME, HERE"),
# bundled into a series pack. Its contents are other programmes entirely, so
# they are set aside like extras — but never *deleted* with them: they are
# unrelated media somebody downloaded, and the human decides what to do.
_PROMO_DIR = re.compile(r"^other\b.*\bhere\W*$", re.IGNORECASE)


@dataclass
class Move:
    source: Path
    target: Path


@dataclass
class TidyPlan:
    kind: str                       # "tv" | "film" | "films" | "manga"
    name: str = ""
    year: int | None = None
    tmdb_id: str | None = None
    root: Path | None = None        # the directory (tv) or file (film) produced
    moves: list[Move] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    left_behind: list[Path] = field(default_factory=list)
    # A pack of several films: one plan per film. `moves` is their union, so
    # execute() needs no special case; delivery walks `children` instead.
    children: list["TidyPlan"] = field(default_factory=list)

    @property
    def confident(self) -> bool:
        # Manga is routed, not renamed (see _plan_manga) — there is nothing to
        # move at this stage, so an empty `moves` list is the expected shape,
        # not a sign the plan is unclear.
        if self.kind == "manga":
            return not self.problems and self.root is not None
        return not self.problems and bool(self.moves)

    def describe(self) -> str:
        head = f"{self.name} ({self.year})" if self.year else self.name
        if self.tmdb_id:
            head += f" [tmdbid-{self.tmdb_id}]"
        lines = [f"{self.kind}: {head}", f"{len(self.moves)} file(s)"]
        lines += [f"  {m.source.name}  ->  {m.target.name}" for m in self.moves[:10]]
        if len(self.moves) > 10:
            lines.append(f"  …and {len(self.moves) - 10} more")
        if self.problems:
            lines.append("problems:")
            lines += [f"  - {p}" for p in self.problems]
        if self.notes:
            lines.append("notes:")
            lines += [f"  - {n}" for n in self.notes]
        return "\n".join(lines)


# --- helpers --------------------------------------------------------------


def _get_json(url: str) -> Any:
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
        return json.loads(resp.read().decode())


def media_files(source: Path) -> list[Path]:
    """Every real media file under `source`, largest first.

    Ordering matters for films: a release directory may hold a sample and an
    extra, and the feature is the big one.
    """
    if source.is_file():
        return [source] if source.suffix.lower() in MEDIA_SUFFIXES else []
    found = [
        p
        for p in sorted(source.rglob("*"))
        if p.is_file()
        and p.suffix.lower() in MEDIA_SUFFIXES
        and p.stat().st_size >= _MIN_MEDIA_BYTES
        and not _is_extra(source, p)
    ]
    return sorted(found, key=lambda p: p.stat().st_size, reverse=True)


def _is_extra(source: Path, path: Path) -> bool:
    """Whether `path` sits in an extras folder below `source`.

    Only folders inside the release count — the release directory's own name
    is whatever the uploader called it, not a statement about its contents.
    """
    folders = path.relative_to(source).parts[:-1]
    return any(
        part.strip().lower() in _EXTRAS_DIRS or _PROMO_DIR.match(part.strip())
        for part in folders
    )


def extras_dirs(source: Path) -> list[Path]:
    """The outermost extras folders below `source`.

    Nothing here files them; the pipeline deletes them once the download has
    been delivered (see server/pipeline.py).
    """
    if not source.is_dir():
        return []
    found: list[Path] = []
    for p in sorted(source.rglob("*")):
        if p.is_dir() and not p.is_symlink() and p.name.strip().lower() in _EXTRAS_DIRS:
            if not any(parent in found for parent in p.parents):
                found.append(p)
    return found


def safe_name(text: str) -> str:
    """Strip what a path cannot hold, without mangling the title."""
    cleaned = re.sub(r'[<>:"/\\|?*]', "", text).strip().rstrip(".")
    return re.sub(r"\s+", " ", cleaned)


def tvmaze_show(title: str, year: int | None = None) -> dict | None:
    """Look up a show by title, disambiguated by release year.

    `singlesearch` picks TVmaze's single best-scored match by title alone,
    which silently prefers an older, more popular show over a same-titled
    reboot/remake (e.g. "Frasier" 1993 over the 2023 revival) — wrong tmdb id,
    wrong library folder, invisible until someone watches it. `search/shows`
    returns every candidate with its premiere date, so pick the one whose
    year matches the release when we have one.
    """
    results = tvmaze_candidates(title)
    if not results:
        return None
    if year is not None:
        for show in results:
            premiered = str(show.get("premiered") or "")
            if premiered[:4].isdigit() and int(premiered[:4]) == year:
                return show
    return results[0]


class TVmazeUnavailable(RuntimeError):
    """TVmaze could not be asked — a network or decode failure, not an answer.

    Distinct from an empty result on purpose: "no such show" is a verdict the
    planner escalates as the release's problem, while "could not look it up"
    is a transient fault of ours. Reported as the former, a Shameless box set
    that only hit a TVmaze hiccup was logged as a show TVmaze does not know.
    """


def tvmaze_candidates(title: str) -> list[dict]:
    """Every show TVmaze offers for `title`, best-scored first.

    Raises TVmazeUnavailable when the lookup itself failed.
    """
    q = urllib.parse.urlencode({"q": title})
    try:
        results = _get_json(f"{_TVMAZE}/search/shows?{q}")
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise TVmazeUnavailable(f"TVmaze lookup failed for {title!r}: {exc}") from exc
    return [row["show"] for row in results if row.get("show")]


def tvmaze_episode_details(show_id: int) -> dict[tuple[int, int], dict]:
    """Every episode keyed by (season, number), with name and air time.

    The primitive: tidying only wants names, but subscriptions need to know
    when something aired, and one fetch serves both.
    """
    try:
        rows = _get_json(f"{_TVMAZE}/shows/{show_id}/episodes")
    except (urllib.error.URLError, OSError, ValueError):
        return {}
    return {
        (int(e["season"]), int(e["number"])): {
            "name": e.get("name") or "",
            "airstamp": e.get("airstamp"),
        }
        for e in rows
        if e.get("season") is not None and e.get("number") is not None
    }


def tvmaze_episodes(show_id: int) -> dict[tuple[int, int], str]:
    """Episode names only — what the rename plan needs."""
    return {k: v["name"] for k, v in tvmaze_episode_details(show_id).items()}


# --- absolute (anime) episode numbering -----------------------------------

# "1088.5" is anime's convention for a recap or special sitting between two
# numbered episodes. Its digits round onto the episode before it, so it has to
# be recognised rather than parsed.
_ANIME_SPECIAL_RE = re.compile(r"(?<![\d.])\d{2,4}\.5(?!\d)")


def _broadcast_order(names: dict[tuple[int, int], str]) -> list[tuple[int, int]]:
    """Every episode in broadcast order — what an absolute number indexes.

    Sorted rather than trusted in API order so the mapping is deterministic.
    TVmaze seasons are integers under both schemes it uses — 1, 2, 3… for most
    shows, and 1999, 2000, 2001… for long-running anime it numbers by year —
    so (season, number) sorts into the order episodes aired either way.
    """
    return sorted(names)


def _absolute_number(stem: str, guess: dict) -> int | None:
    """The absolute episode number an anime-style name carries, if any.

    guessit has no concept of absolute numbering. It reads
    "One Piece - 1086 - ..." as season 10 episode 86, which resolves against no
    show, and leaves the whole token as the episode only when something else
    already looked like a group tag ("[SubsPlease] One Piece - 1086"). Either
    way the original digits are recoverable — but only claim them when they
    really do appear as one number in the name, because a plain "S02E05" would
    otherwise reconstruct to a bogus absolute 205 and map onto whatever the
    205th episode happens to be.
    """
    number = guess.get("episode")
    if not isinstance(number, int):
        return None
    season = guess.get("season")
    if season is None:
        candidate = number
    elif isinstance(season, int) and 0 <= number < 100:
        # A round absolute number splits with a zero episode: "1100" reaches
        # here as season 11, episode 0.
        candidate = season * 100 + number
    else:
        return None
    if candidate < 100:
        # Below three digits an absolute number is indistinguishable from an
        # ordinary episode number, and the season-one default already covers it.
        return None
    return candidate if re.search(rf"(?<!\d){candidate}(?!\d)", stem) else None


def _is_anime_special(stem: str, guess: dict) -> bool:
    return _absolute_number(stem, guess) is not None and bool(_ANIME_SPECIAL_RE.search(stem))


def _episode_key(
    stem: str,
    guess: dict,
    names: dict[tuple[int, int], str],
    order: list[tuple[int, int]],
) -> tuple[int, int] | None:
    """The episode a file names, or None if this show has no such episode."""
    number = guess.get("episode")
    if not isinstance(number, int):
        return None
    season = guess.get("season")
    # A miniseries often ships bare E01..E07 with no season token at all.
    direct = (1 if season is None else season, number)
    if isinstance(direct[0], int) and direct in names:
        return direct
    absolute = _absolute_number(stem, guess)
    if absolute is not None and absolute <= len(order):
        return order[absolute - 1]
    return None


def _fit(episodes: list[tuple[Path, dict]], names: dict[tuple[int, int], str]) -> int:
    """How many of these files land on a real episode of this show."""
    order = _broadcast_order(names)
    return sum(_episode_key(f.stem, g, names, order) is not None for f, g in episodes)


def _resolve_tv_show(
    parsed_title: str, release_year: int | None, episodes: list[tuple[Path, dict]]
) -> tuple[dict | None, dict[tuple[int, int], str]]:
    """Pick the show these files belong to, and its episode list.

    `tvmaze_show` answers from the title and release year alone. Anime almost
    never carries a year, and a title two shows share then resolves to whichever
    TVmaze happened to score first: for "One Piece" that is the 2023 live-action
    series, not the 1999 anime — same name, identical score, different programme
    and a different tmdb id. The files themselves settle it, so when not one of
    them lands on an episode of the first answer, try the other shows of that
    exact name and take the one they actually fit.
    """
    show = tvmaze_show(parsed_title, release_year)
    if not show:
        return _resolve_by_alternate_title(parsed_title, release_year, episodes)
    names = tvmaze_episodes(int(show["id"]))
    if release_year is not None or _fit(episodes, names):
        return show, names

    best, best_names, best_fit = show, names, 0
    for other in tvmaze_candidates(parsed_title):
        if int(other.get("id") or 0) == int(show["id"]):
            continue
        if (other.get("name") or "").casefold() != parsed_title.casefold():
            continue
        other_names = tvmaze_episodes(int(other["id"]))
        scored = _fit(episodes, other_names)
        if scored > best_fit:
            best, best_names, best_fit = other, other_names, scored
    return best, best_names


def _alternate_titles(title: str) -> list[str]:
    """Shorter names a bilingual release title may hide, longest first.

    `三体 San Ti Three-Body` is a native name, a romanisation and the English
    title run together, and TVmaze knows only the last. Offer the Latin-only
    part, then each trailing run of its words.
    """
    latin = " ".join(t for t in title.split() if t.isascii())
    words = latin.split()
    out: list[str] = []
    for i in range(len(words)):
        candidate = " ".join(words[i:])
        if candidate and candidate != title and candidate not in out:
            out.append(candidate)
    return out


def _resolve_by_alternate_title(
    parsed_title: str, release_year: int | None, episodes: list[tuple[Path, dict]]
) -> tuple[dict | None, dict[tuple[int, int], str]]:
    """Last resort when the full title matched nothing.

    A guess about where the real title starts, so it is held to a stricter
    standard than a title match: the show must premiere in the release's year
    (when the release states one) and *every* file must land on one of its
    episodes. Anything less and the release still escalates.
    """
    for alt in _alternate_titles(parsed_title):
        show = tvmaze_show(alt, release_year)
        if not show:
            continue
        premiered = str(show.get("premiered") or "")
        if release_year is not None and premiered[:4] != str(release_year):
            continue
        names = tvmaze_episodes(int(show["id"]))
        if names and _fit(episodes, names) == len(episodes):
            return show, names
    return None, {}


def _resolve_tmdb(media_type: str, title: str, year: int | None, imdb: str | None):
    """Ask scripts/tmdb_id.py. Returns (tmdb_id, canonical_name, year, problem)."""
    import sys

    root = Path(__file__).resolve().parent.parent
    if str(root / "scripts") not in sys.path:
        sys.path.insert(0, str(root / "scripts"))
    try:
        import tmdb_id
    except ImportError as exc:  # pragma: no cover - packaging accident
        return None, title, year, f"could not load tmdb_id ({exc})"

    try:
        best, candidates = tmdb_id.resolve(media_type, title, year, imdb)
    except Exception as exc:
        return None, title, year, f"TMDB/Wikidata lookup failed: {exc}"

    if best is None:
        if candidates:
            names = ", ".join(
                f"{c.get('name')} ({c.get('year')})" for c in candidates[:4]
            )
            # Ambiguity is the dangerous case, not the absent one: picking
            # between a film and its remake wrongly is invisible until someone
            # watches it.
            return None, title, year, f"ambiguous TMDB match — candidates: {names}"
        # No match at all is survivable: tag-less naming still works, Jellyfin
        # just falls back to guessing as it did before any of this existed.
        return None, title, year, ""
    return (
        str(best.get("tmdb_id")),
        best.get("name") or title,
        best.get("year") or year,
        "",
    )


# --- planning -------------------------------------------------------------


def manga_files(source: Path) -> list[Path]:
    """Every manga archive/ebook under `source`."""
    if source.is_file():
        return [source] if source.suffix.lower() in MANGA_SUFFIXES else []
    return [
        p for p in sorted(source.rglob("*"))
        if p.is_file() and p.suffix.lower() in MANGA_SUFFIXES
    ]


def _plan_manga(source: Path) -> TidyPlan:
    """Route a manga release without renaming it.

    There's no TMDB/Wikidata-equivalent id space for manga in this repo (TMDB
    doesn't catalog it), so unlike TV/film there is no external match to be
    confident or unsure about — the release is moved as one unit, under
    whatever name it already has.
    """
    return TidyPlan(kind="manga", name=source.name, root=source)


def plan_for(source: str | Path, destinations: dict[str, str] | None = None) -> TidyPlan:
    """Decide what `source` should become. Never touches the filesystem."""
    source = Path(source)
    if not source.exists():
        return TidyPlan(kind="unknown", problems=[f"{source} does not exist"])

    files = media_files(source)
    if not files:
        if manga_files(source):
            return _plan_manga(source)
        return TidyPlan(
            kind="unknown",
            problems=[f"no media files over {_MIN_MEDIA_BYTES // (1024*1024)}MB in {source}"],
        )

    guesses = [(f, guessit(f.name)) for f in files]
    episodes = [(f, g) for f, g in guesses if g.get("type") == "episode"]

    # A directory holding both is not something to resolve automatically.
    if episodes and len(episodes) != len(guesses):
        return TidyPlan(
            kind="unknown",
            problems=["directory mixes episodes and films — needs a human"],
        )
    if episodes:
        return _plan_tv(source, episodes)

    # Several files are not several films: a feature plus a sample, or CD1 and
    # CD2, is one film. Only files that parse to *different* title/year pairs
    # are a pack. (Not `part`: half of a split rip is also "Part 1", and the
    # year is what tells two real instalments like Deathly Hallows apart.)
    films: dict[tuple[str, Any], tuple[Path, dict]] = {}
    for f, g in guesses:  # largest first, so the feature represents its film
        key = (str(g.get("title") or "").strip().casefold(), g.get("year"))
        films.setdefault(key, (f, g))
    if len(films) > 1 and source.is_dir():
        return _plan_film_pack(source, list(films.values()))
    return _plan_film(
        source, guesses[0][0], guesses[0][1], only_film=len(guesses) == 1
    )


def _release_year(source: Path, episodes: list[tuple[Path, dict]]) -> int | None:
    """The year that disambiguates the show, release folder first.

    The folder is named for the release as a whole (`Shameless UK 2004
    S01-S11 ...`) and is the one place a box set states its year; the episode
    files inside usually carry none. When they do carry one it can be a
    stray: a `Mini Episodes/Shameless_S2011E01` webisode parses as year 2011,
    and that single number pointed a UK series at its US remake. Only a plain
    single year counts — a span like `(1982-1993)` is no help either way.
    """
    if source.is_dir():
        year = guessit(source.name).get("year")
        if isinstance(year, int):
            return year
    years = {g.get("year") for _f, g in episodes if isinstance(g.get("year"), int)}
    return years.pop() if len(years) == 1 else None


def _plan_tv(source: Path, episodes: list[tuple[Path, dict]]) -> TidyPlan:
    # Case alone is not disagreement: `MILLENNIUM` and `Millennium` in one pack
    # are the same name typed two ways. Keep the commonest spelling.
    spellings = Counter(str(g.get("title") or "").strip() for _f, g in episodes)
    spellings.pop("", None)
    titles = {t.casefold() for t in spellings}
    if len(titles) != 1:
        return TidyPlan(
            kind="tv",
            problems=[f"files disagree on the show name: {sorted(spellings)}"],
        )
    parsed_title = spellings.most_common(1)[0][0]

    release_year = _release_year(source, episodes)
    try:
        show, names = _resolve_tv_show(parsed_title, release_year, episodes)
    except TVmazeUnavailable as exc:
        return TidyPlan(kind="tv", problems=[str(exc)])
    if not show:
        return TidyPlan(kind="tv", problems=[f"TVmaze has no match for {parsed_title!r}"])
    if not names:
        return TidyPlan(kind="tv", problems=["TVmaze returned no episode list"])
    order = _broadcast_order(names)

    premiered = str(show.get("premiered") or "")
    year = int(premiered[:4]) if premiered[:4].isdigit() else None
    imdb = (show.get("externals") or {}).get("imdb")

    tmdb, canonical, year, problem = _resolve_tmdb("tv", show.get("name") or parsed_title, year, imdb)
    plan = TidyPlan(kind="tv", name=canonical, year=year, tmdb_id=tmdb)
    if problem:
        plan.problems.append(problem)

    tag = safe_name(f"{canonical} ({year})" if year else canonical)
    if tmdb:
        tag += f" [tmdbid-{tmdb}]"
    plan.root = source.parent / tag

    seen: set[Path] = set()
    for f, g in sorted(episodes, key=lambda x: x[0].name):
        # A miniseries often ships bare E01..E07 with no season token at all.
        season = g.get("season")
        season = 1 if season is None else season
        number = g.get("episode")
        if isinstance(number, list):
            plan.problems.append(f"{f.name}: multi-episode file, needs a human")
            continue
        if not isinstance(season, int) or not isinstance(number, int):
            plan.problems.append(f"{f.name}: could not read season/episode")
            continue
        if _is_anime_special(f.stem, g):
            # A ".5" recap has no episode number TVmaze can name, and its digits
            # round onto the episode before it — claiming it would file two
            # files as one. Leave it for a human rather than collide.
            plan.notes.append(f"{f.name}: recap special, left in place")
            continue
        key = _episode_key(f.stem, g, names, order)
        if key is None and season == 0:
            # TVmaze files specials without an episode number, so an explicit
            # S00Exx has nothing to match. Naming one from its title would be a
            # guess; setting it aside costs the pack nothing.
            plan.notes.append(f"{f.name}: special TVmaze does not number, left in place")
            continue
        if key is None:
            absolute = _absolute_number(f.stem, g)
            plan.problems.append(
                f"{f.name}: TVmaze has no episode {absolute}"
                if absolute is not None
                else f"{f.name}: TVmaze has no S{season:02d}E{number:02d}"
            )
            continue
        season, number = key
        target = (
            plan.root
            / f"Season {season:02d}"
            / f"S{season:02d}E{number:02d} - {safe_name(names[key])}{f.suffix}"
        )
        if target in seen:
            plan.problems.append(f"two files map to {target.name}")
            continue
        seen.add(target)
        plan.moves.append(Move(source=f, target=target))

    plan.left_behind = _unclaimed(source, plan)
    return plan


# Separators a release name puts between words. A part token is only part of
# the title when nothing but these sit between them.
_TITLE_SEPARATORS = " ._-"


def _part_title(name: str, guess: dict) -> str | None:
    """The title with its "Part Two" put back, or None if it never lost one.

    `Dune Part Two 2024 ...` parses as title "Dune" plus part 2, and TMDB has
    no film called Dune from 2024 — half the name went into the part. Only a
    part token sitting immediately after the title belongs to it: a disc split
    (`Film.2001.Part.1`) has the year in between, and gluing that on would
    invent a title nothing matches.
    """
    if not isinstance(guess.get("part"), int):
        return None
    try:
        advanced = guessit(name, {"advanced": True})
    except Exception:  # pragma: no cover - guessit option unavailable
        return None
    title, part = advanced.get("title"), advanced.get("part")
    if not hasattr(title, "span") or not hasattr(part, "span"):
        return None
    # The match is the number alone ("Two"); its initiator covers the whole
    # "Part Two" token, which is what has to be rejoined.
    token = getattr(part, "initiator", None) or part
    if not hasattr(token, "span") or token.span[0] < title.span[1]:
        return None
    if name[title.span[1]:token.span[0]].strip(_TITLE_SEPARATORS):
        return None
    joined = re.sub(r"\s+", " ", re.sub(r"[._]+", " ", name[title.span[0]:token.span[1]]))
    joined = joined.strip()
    bare = str(guess.get("title") or "").strip()
    return joined if joined and joined != bare else None


def _release_folder_guess(source: Path, media: Path, guess: dict) -> dict | None:
    """The release folder's own guess, for a film whose file names no year.

    Some releases name the file for the group (`japhson-st1080p.mkv`) and put
    the real title and year only on the folder around it
    (`Super Troopers 2001 PROPER 1080p ...`). It is the same source of truth
    `_release_year` uses for TV. Only when the file gave no year, so a properly
    named file is never second-guessed, and only for a folder of one film.
    """
    if isinstance(guess.get("year"), int) or not source.is_dir():
        return None
    if media.parent != source:
        return None
    folder = guessit(source.name)
    if folder.get("type") != "movie" or not isinstance(folder.get("year"), int):
        return None
    return folder if str(folder.get("title") or "").strip() else None


# Words a collection folder adds to the franchise name.
_PACK_WORDS = re.compile(
    r"\b(complete|collection|saga|trilogy|quadrilogy|pentalogy|anthology|"
    r"box ?set|films?|movies?|series|pack|\d{4})\b",
    re.IGNORECASE,
)


def _pack_franchise(source: Path) -> str:
    """`Harry Potter` from `Harry.Potter.Complete.Collection.2001-2011.1080p…`.

    Collection releases name each film for its instalment (`Goblet.Of.Fire`),
    which no database knows. The franchise lives only on the folder around
    them. Empty when the folder says nothing usable.
    """
    title = str(guessit(source.name).get("title") or "")
    return re.sub(r"\s+", " ", _PACK_WORDS.sub(" ", title)).strip()


def _franchise_titles(franchise: str, title: str) -> list[str]:
    """Lookup candidates for an instalment named without its franchise."""
    if not franchise or title.casefold().startswith(franchise.casefold()):
        return []
    return [f"{franchise} and the {title}", f"{franchise} {title}"]


def _plan_film(
    source: Path,
    media: Path,
    guess: dict,
    only_film: bool = True,
    dest_dir: Path | None = None,
    franchise: str = "",
) -> TidyPlan:
    name_for_title = media.name
    folder = _release_folder_guess(source, media, guess) if only_film else None
    if folder:
        guess, name_for_title = folder, source.name
    title = str(guess.get("title") or "").strip()
    release_year = guess.get("year")
    if not title:
        return TidyPlan(kind="film", problems=[f"could not read a title from {media.name}"])
    if not isinstance(release_year, int):
        # The year separates a film from its remake; without it the TMDB match
        # is a coin toss, so escalate rather than guess.
        return TidyPlan(kind="film", name=title, problems=[f"no year in {media.name}"])

    lookup = _part_title(name_for_title, guess) or title
    tmdb, canonical, year, problem = _resolve_tmdb("movie", lookup, release_year, None)
    if tmdb is None and lookup != title:
        # The rejoined title is a claim about where the name ends. TMDB not
        # knowing it means the claim was wrong, not that the film is unknown —
        # so ask again with the title guessit gave, and report that answer.
        tmdb, canonical, year, problem = _resolve_tmdb("movie", title, release_year, None)
    if tmdb is None and not problem:
        # Still unknown, and not ambiguous: in a collection the file may name
        # only the instalment. Each candidate is a claim about the full title,
        # so only a *match on the year* counts (resolve enforces it); no match
        # leaves the answer above untouched.
        for candidate in _franchise_titles(franchise, title):
            t2, c2, y2, p2 = _resolve_tmdb("movie", candidate, release_year, None)
            if t2 is not None and not p2:
                tmdb, canonical, year, problem = t2, c2, y2, ""
                break
    plan = TidyPlan(kind="film", name=canonical, year=year, tmdb_id=tmdb)
    if problem:
        plan.problems.append(problem)

    base = safe_name(f"{canonical} ({year})")
    if tmdb:
        base += f" [tmdbid-{tmdb}]"
    parent = dest_dir or source.parent
    plan.root = parent / f"{base}{media.suffix}"
    plan.moves.append(Move(source=media, target=plan.root))
    plan.left_behind = _unclaimed(source, plan)
    return plan


def _plan_film_pack(source: Path, films: list[tuple[Path, dict]]) -> TidyPlan:
    """A collection: plan each film by itself, deliver the ones that are sure.

    Each film has to be confident on its own terms. One that is not — no year,
    no TMDB match, a folder with no feature in it — is left where it is and
    named in `notes`, rather than holding the other seven hostage or being
    guessed at. Only when *nothing* is confident does the pack escalate.
    """
    franchise = _pack_franchise(source)
    plan = TidyPlan(kind="films", name=source.name)
    problems: list[str] = []
    for media, guess in sorted(films, key=lambda x: x[0].name):
        child = _plan_film(
            media, media, guess, only_film=False,
            dest_dir=source.parent, franchise=franchise,
        )
        if child.confident:
            plan.children.append(child)
            plan.moves.extend(child.moves)
        else:
            problems += [f"{media.parent.name}: {p}" for p in child.problems]
            plan.notes.append(f"not filed — {media.parent.name}: "
                              + "; ".join(child.problems or ["no plan"]))

    # A film folder with no feature in it (a sample, screenshots, an NFO) is
    # invisible to the grouping above, and silently dropping it is how a pack
    # that is missing a film looks complete.
    seen = {m.source.parent for c in plan.children for m in c.moves}
    seen |= {m.parent for m, _g in films}
    for sub in sorted(p for p in source.iterdir() if p.is_dir()):
        if not any(sub == d or sub in d.parents for d in seen):
            plan.notes.append(f"not filed — {sub.name}: no feature file in it "
                              "(incomplete download?)")

    if not plan.children:
        plan.problems = problems or ["no film in the pack could be identified"]
    plan.left_behind = _unclaimed(source, plan)
    return plan


def _unclaimed(source: Path, plan: TidyPlan) -> list[Path]:
    if source.is_file():
        return []
    claimed = {m.source for m in plan.moves}
    return [p for p in sorted(source.rglob("*")) if p.is_file() and p not in claimed]


# --- execution ------------------------------------------------------------


def execute(plan: TidyPlan) -> list[Move]:
    """Carry out a confident plan. Refuses anything else."""
    if not plan.confident:
        raise ValueError(f"refusing to execute an unconfident plan: {plan.problems}")
    done = []
    for move in plan.moves:
        move.target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(move.source), str(move.target))
        done.append(move)
    return done
