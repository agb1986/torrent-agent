"""TMDB id resolution and the Jellyfin naming tag."""

import pytest

import tmdb_id


def _entity(tmdb_prop=None, tmdb_value=None, label=None, dates=None, deprecated=None):
    """A Wikidata entity. `dates` are normal-rank; `deprecated` ones are not."""
    claims = {}
    if tmdb_prop:
        claims[tmdb_prop] = [
            {"mainsnak": {"datavalue": {"value": tmdb_value}}, "rank": "normal"}
        ]
    for prop, times in (dates or {}).items():
        claims[prop] = [
            {"mainsnak": {"datavalue": {"value": {"time": t}}}, "rank": "normal"}
            for t in times
        ]
    for prop, times in (deprecated or {}).items():
        claims.setdefault(prop, []).extend(
            {"mainsnak": {"datavalue": {"value": {"time": t}}}, "rank": "deprecated"}
            for t in times
        )
    return {"claims": claims, "labels": {"en": {"value": label}} if label else {}}


# --------------------------------------------------------------------------- #
# Naming
# --------------------------------------------------------------------------- #

def test_format_tag_matches_jellyfin_convention():
    assert tmdb_id.format_tag("One Piece", 1999, 37854) == "One Piece (1999) [tmdbid-37854]"


def test_format_tag_drops_the_parts_it_does_not_have():
    # An empty "()" or "[tmdbid-]" would confuse Jellyfin's parser, so a
    # missing year or id has to vanish entirely rather than render blank.
    assert tmdb_id.format_tag("Withnail and I", None, 13446) == "Withnail and I [tmdbid-13446]"
    assert tmdb_id.format_tag("Withnail and I", 1987, None) == "Withnail and I (1987)"


def test_format_tag_is_idempotent():
    # Re-tidying an already-tagged directory must not stack the tags up.
    once = tmdb_id.format_tag("One Piece", 1999, 37854)
    assert tmdb_id.format_tag(once, 1999, 37854) == once


def test_sanitise_name_strips_characters_a_path_cannot_hold():
    assert tmdb_id.sanitise_name("Face/Off: The Sequel?") == "FaceOff The Sequel"


# --------------------------------------------------------------------------- #
# Wikidata parsing
# --------------------------------------------------------------------------- #

def test_candidates_keep_only_the_requested_media_type(monkeypatch):
    # Searching "One Piece" turns up video games and the franchise entity too;
    # only the series carries P4983, which is what filters them out.
    entities = {
        "Q1": _entity("P4983", "37854", "One Piece", {"P580": ["+1999-10-20T00:00:00Z"]}),
        "Q2": _entity(label="One Piece"),          # the video game
        "Q3": _entity("P4947", "12345", "One Piece"),  # the film series
    }
    monkeypatch.setattr(tmdb_id, "_get_json", lambda *a, **k: {"entities": entities})

    got = tmdb_id._wikidata_candidates("tv", ["Q1", "Q2", "Q3"])
    assert got == [
        {"tmdb_id": "37854", "name": "One Piece", "year": 1999, "source": "wikidata"}
    ]


def test_entity_year_takes_the_earliest_release():
    # Festival runs and staggered international dates leave several; releases
    # are named for the first one.
    entity = _entity(
        dates={"P577": ["+1988-02-12T00:00:00Z", "+1987-06-19T00:00:00Z"]}
    )
    assert tmdb_id._entity_year(entity, "movie") == 1987


def test_entity_year_is_none_when_wikidata_has_no_date():
    assert tmdb_id._entity_year(_entity(label="Nameless"), "movie") is None


def test_entity_year_ignores_a_release_date_wikidata_disowns():
    """A deprecated statement is a value an editor marked wrong, not an option.

    Dune: Part Two still carries its abandoned November 2023 dates that way,
    and `_entity_year` takes the earliest — so reading them filed a 2024 film
    as "Dune: Part Two (2023)".
    """
    entity = _entity(
        dates={"P577": ["+2024-03-01T00:00:00Z", "+2024-02-27T00:00:00Z"]},
        deprecated={"P577": ["+2023-10-18T00:00:00Z", "+2023-11-17T00:00:00Z"]},
    )
    assert tmdb_id._entity_year(entity, "movie") == 2024


# --------------------------------------------------------------------------- #
# Choosing between candidates
# --------------------------------------------------------------------------- #

def _candidate(name, year, tmdb_id_="1"):
    return {"tmdb_id": tmdb_id_, "name": name, "year": year, "source": "wikidata"}


def test_choose_prefers_the_matching_year():
    # The remake trap: same title, different film.
    candidates = [_candidate("The Thing", 2011, "60935"), _candidate("The Thing", 1982, "1091")]
    best, _ = tmdb_id.choose(candidates, "The Thing", 1982)
    assert best["tmdb_id"] == "1091"


def test_choose_tolerates_a_year_off_by_one():
    # Release years wobble by a year across regions.
    candidates = [_candidate("Withnail and I", 1987, "13446"), _candidate("Withnail", 2020, "999")]
    best, _ = tmdb_id.choose(candidates, "Withnail and I", 1988)
    assert best["tmdb_id"] == "13446"


def test_choose_normalises_ampersands_and_punctuation():
    candidates = [_candidate("Withnail & I", 1987, "13446"), _candidate("Withnail and I Redux", 1987, "9")]
    best, _ = tmdb_id.choose(candidates, "Withnail and I", 1987)
    assert best["tmdb_id"] == "13446"


def test_choose_returns_no_winner_when_two_tie():
    # Two remakes and no year to separate them: the caller must ask rather
    # than tag the library with a coin flip.
    candidates = [_candidate("The Thing", 1982, "1091"), _candidate("The Thing", 2011, "60935")]
    best, ranked = tmdb_id.choose(candidates, "The Thing", None)
    assert best is None
    assert len(ranked) == 2


def test_choose_on_no_candidates():
    assert tmdb_id.choose([], "Nothing", 1999) == (None, [])


# --------------------------------------------------------------------------- #
# Source order
# --------------------------------------------------------------------------- #

def test_resolve_prefers_tmdb_when_a_key_is_set(monkeypatch):
    monkeypatch.setattr(
        tmdb_id, "tmdb_lookup", lambda *a, **k: [dict(_candidate("One Piece", 1999, "37854"), source="tmdb")]
    )
    monkeypatch.setattr(tmdb_id, "wikidata_by_title", lambda *a, **k: pytest.fail("should not fall back"))

    best, _ = tmdb_id.resolve("tv", "One Piece", 1999, api_key="secret")
    assert best["source"] == "tmdb"


def test_resolve_falls_back_to_wikidata_when_tmdb_errors(monkeypatch):
    def boom(*a, **k):
        raise OSError("tmdb down")

    monkeypatch.setattr(tmdb_id, "tmdb_lookup", boom)
    monkeypatch.setattr(
        tmdb_id, "wikidata_by_title", lambda *a, **k: [_candidate("One Piece", 1999, "37854")]
    )
    best, _ = tmdb_id.resolve("tv", "One Piece", 1999, api_key="secret")
    assert best["tmdb_id"] == "37854"


def test_resolve_falls_back_to_title_when_imdb_lookup_finds_nothing(monkeypatch):
    # Wikidata knows the IMDb id but has no TMDB link on that entity; the
    # title search can still turn one up.
    monkeypatch.setattr(tmdb_id, "wikidata_by_imdb", lambda *a, **k: [])
    monkeypatch.setattr(
        tmdb_id, "wikidata_by_title", lambda *a, **k: [_candidate("One Piece", 1999, "37854")]
    )
    best, _ = tmdb_id.resolve("tv", "One Piece", 1999, imdb="tt0388629")
    assert best["tmdb_id"] == "37854"


def test_resolve_raises_when_every_source_fails(monkeypatch):
    def boom(*a, **k):
        raise OSError("network down")

    monkeypatch.setattr(tmdb_id, "wikidata_by_title", boom)
    with pytest.raises(tmdb_id.LookupError_):
        tmdb_id.resolve("tv", "One Piece", 1999)


def test_resolve_returns_nothing_when_no_source_matches(monkeypatch):
    monkeypatch.setattr(tmdb_id, "wikidata_by_title", lambda *a, **k: [])
    assert tmdb_id.resolve("movie", "Zzqq Not A Real Film", None) == (None, [])


# --------------------------------------------------------------------------- #
# Director filmography
# --------------------------------------------------------------------------- #

def test_person_qid_prefers_a_hit_described_as_a_director(monkeypatch):
    # A common name can collide with someone else on Wikidata; the
    # description is the only signal available to break the tie.
    hits = {
        "search": [
            {"id": "Q1", "description": "American baseball player"},
            {"id": "Q2", "description": "American film director"},
        ]
    }
    monkeypatch.setattr(tmdb_id, "_get_json", lambda *a, **k: hits)
    assert tmdb_id._wikidata_person_qid("David Fincher") == "Q2"


def test_person_qid_falls_back_to_the_first_hit(monkeypatch):
    hits = {"search": [{"id": "Q1", "description": "something else entirely"}]}
    monkeypatch.setattr(tmdb_id, "_get_json", lambda *a, **k: hits)
    assert tmdb_id._wikidata_person_qid("Obscure Person") == "Q1"


def test_person_qid_is_none_with_no_hits(monkeypatch):
    monkeypatch.setattr(tmdb_id, "_get_json", lambda *a, **k: {"search": []})
    assert tmdb_id._wikidata_person_qid("Nobody") is None


def test_films_by_director_filters_out_entities_with_no_label(monkeypatch):
    entities = {
        "Q10": _entity(label="Se7en", dates={"P577": ["+1995-09-22T00:00:00Z"]}),
        "Q11": {"claims": {}, "labels": {}},  # no English label — dropped
    }
    monkeypatch.setattr(tmdb_id, "_wikidata_person_qid", lambda name: "Qdirector")

    # _get_json takes (url, params); both calls share the same url, so
    # dispatch on the "action" param instead.
    def fake_get_json(url, params):
        if params.get("action") == "query":
            return {"query": {"search": [{"title": "Q10"}, {"title": "Q11"}]}}
        return {"entities": entities}

    monkeypatch.setattr(tmdb_id, "_get_json", fake_get_json)

    films = tmdb_id.films_by_director("David Fincher")
    assert films == [{"name": "Se7en", "year": 1995}]


def test_films_by_director_returns_empty_when_no_person_found(monkeypatch):
    monkeypatch.setattr(tmdb_id, "_wikidata_person_qid", lambda name: None)
    assert tmdb_id.films_by_director("Nobody At All") == []


# --- transient network failures are retried ---------------------------------

class _Resp:
    def __init__(self, body):
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self, *a):
        return self._body


def _patch_urlopen(monkeypatch, outcomes):
    calls = []

    def fake(req, timeout=None):
        calls.append(1)
        out = outcomes[len(calls) - 1]
        if isinstance(out, Exception):
            raise out
        return _Resp(out)

    monkeypatch.setattr(tmdb_id.urllib.request, "urlopen", fake)
    monkeypatch.setattr(tmdb_id.time, "sleep", lambda s: None)
    return calls


def test_get_json_retries_a_dropped_tls_connection(monkeypatch):
    import ssl

    calls = _patch_urlopen(
        monkeypatch, [ssl.SSLEOFError("EOF occurred in violation of protocol"), b'{"ok": 1}']
    )
    assert tmdb_id._get_json("https://x", {}) == {"ok": 1}
    assert len(calls) == 2


def test_get_json_gives_up_after_the_attempt_limit(monkeypatch):
    import urllib.error

    err = urllib.error.URLError("down")
    calls = _patch_urlopen(monkeypatch, [err] * tmdb_id._ATTEMPTS)
    try:
        tmdb_id._get_json("https://x", {})
        raise AssertionError("should have raised")
    except urllib.error.URLError:
        pass
    assert len(calls) == tmdb_id._ATTEMPTS


def test_get_json_does_not_retry_a_client_error(monkeypatch):
    import urllib.error

    err = urllib.error.HTTPError("https://x", 404, "nf", {}, None)
    calls = _patch_urlopen(monkeypatch, [err, b"{}"])
    try:
        tmdb_id._get_json("https://x", {})
        raise AssertionError("should have raised")
    except urllib.error.HTTPError:
        pass
    assert len(calls) == 1
