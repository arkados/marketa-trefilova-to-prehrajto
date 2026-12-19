import runpy
from pathlib import Path

import pytest


review = runpy.run_path(
    str(Path(__file__).resolve().parents[1] / "deploy/pc-review/review.py")
)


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
