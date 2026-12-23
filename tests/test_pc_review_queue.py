import gzip
import json
import runpy
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


review = runpy.run_path(
    str(Path(__file__).resolve().parents[1] / "deploy/pc-review/review.py")
)


@pytest.fixture(autouse=True)
def isolated_state(monkeypatch, tmp_path):
    monkeypatch.setitem(review["main"].__globals__, "STATE", tmp_path)


@pytest.fixture
def db():
    with review["database"](":memory:") as connection:
        yield connection
    connection.close()


def add_case(db, film, reason, *, lease=0, seq=1, state="review", decision=None):
    with db:
        db.execute(
            """INSERT INTO events VALUES (
                ?, ?, ?, ?, json_object('film_id', ?, 'seq', ?, 'priority_rank', ?),
                0, ?, ?
            )""",
            (film, seq, state, reason, film, seq, film, lease, decision),
        )


def film_ids(cases):
    return [case["film_id"] for case in cases]


def test_new_cases_rotate_ahead_of_expired_rejections(db):
    for film in range(1, 21):
        add_case(db, film, "suggestion_rejected" if film <= 10 else "not_found")

    start = 10_000
    lease = review["LEASE"]
    claim = review["claim"]
    assert film_ids(claim(db, start)) == list(range(1, 11))
    assert film_ids(claim(db, start + lease)) == list(range(11, 21))
    assert film_ids(claim(db, start + 2 * lease)) == list(range(1, 11))


def test_queue_respects_active_leases_closed_cases_and_existing_decisions(db):
    add_case(db, 1, "suggestion_rejected", lease=12_000)
    add_case(db, 2, "suggestion_rejected", state="found")
    add_case(db, 3, "not_found", decision='{"answer":"missing"}')
    add_case(db, 4, "suggestion_rejected", lease=9000)
    add_case(db, 5, "not_found", lease=8000)
    add_case(db, 6, "not_found")

    assert film_ids(review["claim"](db, 10_000)) == [6, 5, 4]
    assert film_ids(review["batch"](db, 10_000, 10_001)) == [4, 5, 6]


def test_reopened_films_retain_their_place_in_the_rotation(db):
    add_case(db, 1, "not_found", lease=9000, state="suggested", decision='{"answer":42}')
    add_case(db, 1, "suggestion_rejected", seq=2)
    for film in range(2, 12):
        add_case(db, film, "not_found")

    start = 10_000
    claim = review["claim"]
    assert film_ids(claim(db, start)) == list(range(2, 12))

    rotated = claim(db, start + review["LEASE"])
    assert (rotated[0]["film_id"], rotated[0]["seq"]) == (1, 2)


def test_keep_records_evidence_without_closing_the_case(db):
    add_case(db, 1, "not_found")
    case = review["claim"](db, 10_000)[0]
    review["keep"](db, [case], [{**case, "finding": "Only a trailer"}])

    assert db.execute("SELECT finding FROM findings").fetchall() == [("Only a trailer",)]
    assert db.execute("SELECT state, decision FROM events").fetchone() == ("review", None)
    assert film_ids(review["claim"](db, 10_000 + review["LEASE"])) == [1]


def test_keep_rejects_stale_cases_without_recording_partial_findings(db):
    add_case(db, 1, "not_found")
    case = review["claim"](db, 10_000)[0]
    with pytest.raises(ValueError, match="Stale case"):
        review["keep"](
            db, [case], [{**case, "finding": "Short copy"}, {**case, "seq": 2, "finding": "Stale"}]
        )

    assert db.execute("SELECT finding FROM findings").fetchall() == []


@pytest.mark.parametrize("query", [
    "9/11 State of Emergency", "AC/DC 2010", "Face/Off 1997", "Jak se #1 vaří? [HD]",
    "state of emergency 2010",
])
def test_decision_accepts_path_like_title_queries(query):
    row = review["validate"]({"seq": 7, "answer": 12345678, "query": query})

    assert row == {"seq": 7, "answer": "12345678", "query": query}


@pytest.mark.parametrize("query", ["", "   ", "x" * 201, "http://x.cz/a", "a\nb"])
def test_decision_rejects_unusable_queries(query):
    assert review["validate"]({"seq": 7, "answer": 12345678, "query": query}) is None


def test_collector_adds_current_lookup_metadata_without_replacing_a_case(db, monkeypatch):
    case = {"film_id": 1, "seq": 7, "state": "review", "title": "Local name",
            "english_title": "Romanized title", "year": 2014, "reason": "not_found",
            "original_title": None, "original_language": None}
    film = {"cr_film_id": 1, "title": case["title"], "year": 2014, "tmdb_id": 123}
    metadata = {"title": "English name", "language": "en", "original_title": "Original",
                "original_language": "ko", "original_source": "https://www.themoviedb.org/movie/123"}
    add_case(db, 1, "not_found", seq=7, lease=11800)
    revision = "a" * 40
    files = {"state/film-review.json": json.dumps({"cases": {"1": case}}).encode(),
             "state/english-titles.json": json.dumps({"1": metadata}).encode(),
             "backlog/films.jsonl.gz": gzip.compress(json.dumps(film).encode())}
    collect = review["collect"]
    monkeypatch.setitem(collect.__globals__, "fetch", lambda: None)
    monkeypatch.setitem(collect.__globals__, "git", lambda *args: revision)
    monkeypatch.setitem(collect.__globals__, "remote_file", lambda path, rev=revision: files[path] if rev == revision else None)
    collect(db, 10001)
    assert review["batch"](db, 10000, 10002) == [
        dict(case, original_language="ko", original_title="Original", search_titles=["English name"])]
    assert db.execute("SELECT seq, lease, decision FROM events").fetchall() == [(7, 11800, None)]


@pytest.mark.parametrize("case_change,film_change,cache_change", [
    ({"state": "selected"}, {}, {}),
    ({"state": "suggested"}, {}, {}),
    ({"state": "missing"}, {}, {}),
    ({"year": 2015}, {}, {}),
    ({"title": "Another film"}, {}, {}),
    ({}, {"cr_film_id": 2}, {}),
    ({}, {"tmdb_id": 124}, {}),
    ({}, {}, {"original_language": "invalid"}),
    ({"original_title": "Other original"}, {}, {}),
    ({"original_language": "fr"}, {}, {}),
])
def test_lookup_metadata_skips_other_films_conflicts_and_closed_cases(case_change, film_change, cache_change):
    case = {"film_id": 1, "state": "review", "title": "Film", "year": 2014, **case_change}
    film = {"cr_film_id": 1, "title": "Film", "year": 2014, "tmdb_id": 123, **film_change}
    metadata = {"title": "English name", "language": "en", "original_title": "Original",
                "original_language": "ko", "original_source": "https://www.themoviedb.org/movie/123",
                **cache_change}
    assert review["lookup_case"](case, film, metadata) == case


def test_unavailable_catalog_keeps_the_server_snapshot(monkeypatch):
    catalog = review["lookup_catalog"]
    files = {"state/english-titles.json": b'{"1": {}}', "backlog/films.jsonl.gz": b"partial"}
    monkeypatch.setitem(catalog.__globals__, "remote_file", lambda path, rev: files[path])
    assert catalog("revision") == ({}, {})


def read_batch(db, monkeypatch, capsys, tmp_path, stamp):
    main = review["main"]
    with monkeypatch.context() as patch:
        patch.setitem(main.__globals__, "STATE", tmp_path)
        patch.setitem(main.__globals__, "database", lambda _: db)
        patch.setitem(main.__globals__, "time", SimpleNamespace(time=lambda: stamp + 1))
        patch.setitem(main.__globals__, "os", SimpleNamespace(umask=lambda _: None))
        patch.setattr(sys, "argv", ["review.py", "batch", str(stamp)])
        main("batch")
    return json.loads(capsys.readouterr().out)


def test_read_batch_skips_unchanged_cases_after_lease_expires(db, monkeypatch, capsys, tmp_path):
    for film in range(1, 21):
        add_case(db, film, "not_found")
    start = 10_000
    lease = review["LEASE"]
    assert film_ids(review["claim"](db, start)) == list(range(1, 11))
    assert film_ids(read_batch(db, monkeypatch, capsys, tmp_path, start)) == list(range(1, 11))
    assert film_ids(review["claim"](db, start + lease)) == list(range(11, 21))
    assert film_ids(read_batch(db, monkeypatch, capsys, tmp_path, start + lease)) == list(range(11, 21))
    assert review["claim"](db, start + 2 * lease) == []


def test_unread_batch_returns_after_lease_expires(db):
    add_case(db, 1, "not_found")
    assert film_ids(review["claim"](db, 10_000)) == [1]
    assert film_ids(review["claim"](db, 10_000 + review["LEASE"])) == [1]


@pytest.mark.parametrize("change", [
    {"near_misses": [{"id": "42", "name": "New candidate"}]},
    {"policy": "new-policy"},
    {"reason": "suggestion_rejected"},
    {"seq": 2},
    {"state": "found"},
])
def test_changed_case_can_return_after_a_read(db, monkeypatch, capsys, tmp_path, change):
    add_case(db, 1, "not_found")
    add_case(db, 2, "not_found")
    start = 10_000
    first = {"film_id": 1, "seq": 1, "state": "review", "reason": "not_found", "priority_rank": 1}
    unchanged = dict(first, film_id=2, priority_rank=2)
    changed = dict(first, **change)
    with db:
        for case in [first, unchanged]:
            db.execute("UPDATE events SET payload=? WHERE film=?", (json.dumps(case), case["film_id"]))
    review["claim"](db, start)
    assert read_batch(db, monkeypatch, capsys, tmp_path, start) == [first, unchanged]

    collect = review["collect"]
    monkeypatch.setitem(collect.__globals__, "fetch", lambda: None)
    monkeypatch.setitem(collect.__globals__, "git", lambda *_: "snapshot")
    snapshot = {"1": changed, "2": unchanged}
    monkeypatch.setitem(collect.__globals__, "remote_file", lambda path, _: (
        json.dumps({"cases": snapshot}) if path == review["CASES"] else None
    ))

    expired = start + review["LEASE"]
    collect(db, expired)
    if changed["state"] != "review":
        assert review["claim"](db, expired) == []
        # A state transition back to review can reuse the same sequence.
        snapshot["1"] = first
        collect(db, expired + 1)
        assert review["claim"](db, expired + 1) == [first]
    else:
        assert review["claim"](db, expired) == [changed]
        assert db.execute("SELECT reason FROM current_cases WHERE film=1").fetchone() == (changed["reason"],)


def test_review_service_dispatches_no_batch_when_nothing_changed(db, monkeypatch, capsys, tmp_path):
    add_case(db, 1, "not_found")
    dispatch = review["dispatch"]
    prompts = []
    monkeypatch.setitem(dispatch.__globals__, "inbox_waiting", lambda: False)
    monkeypatch.setitem(dispatch.__globals__, "subprocess", SimpleNamespace(
        run=lambda args, **kwargs: prompts.append(kwargs["input"])
    ))

    start = 10_000
    dispatch(db, start)
    assert film_ids(read_batch(db, monkeypatch, capsys, tmp_path, start)) == [1]
    dispatch(db, start + review["LEASE"])
    dispatch(db, start + 2 * review["LEASE"])
    assert len(prompts) == 1
    assert db.execute("SELECT last_run FROM schedule").fetchone() == (start,)


def test_paused_queue_never_leases_or_sends_even_after_restart(db, tmp_path, monkeypatch):
    for film in range(1, 12):
        add_case(db, film, "not_found")
    marker = tmp_path / "paused"
    marker.touch()
    prompts = []
    dispatch = review["dispatch"]
    monkeypatch.setitem(dispatch.__globals__, "inbox_waiting", lambda: False)
    monkeypatch.setitem(dispatch.__globals__, "subprocess", SimpleNamespace(
        run=lambda args, **kwargs: prompts.append(kwargs["input"])
    ))

    dispatch(db, 10_000)
    dispatch(db, 10_000 + review["LEASE"])
    assert not prompts
    assert db.execute("SELECT last_run FROM schedule").fetchone() == (None,)
    assert db.execute("SELECT count(*) FROM events WHERE lease=0").fetchone() == (11,)

    marker.unlink()
    dispatch(db, 20_000)
    assert len(prompts) == 1
    assert db.execute("SELECT count(*) FROM events WHERE lease>0").fetchone() == (10,)


def test_paused_cli_skips_collection_and_hides_old_batch(tmp_path, monkeypatch, capsys):
    (tmp_path / "paused").touch()
    main = review["main"]
    monkeypatch.setitem(main.__globals__, "os", SimpleNamespace(umask=lambda _: None))
    monkeypatch.setitem(main.__globals__, "database", lambda _: pytest.fail("opened queue while paused"))
    for mode in ("collect", "review", "batch"):
        main(mode)
    assert capsys.readouterr().out == "[]\n"
    for mode in ("decide", "keep"):
        with pytest.raises(SystemExit, match="paused"):
            main(mode)
