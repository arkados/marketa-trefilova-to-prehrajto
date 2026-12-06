from dataclasses import replace
import threading

import pytest

from marketa_sync.cli import drain_queue, ordered_plans
from test_marketa import candidate, seed_source


@pytest.mark.parametrize("history", [
    {"upload": {"target_video_id": "777", "source_id": "123"}},
    {"prepared": {"target_video_id": "777", "relay_source_id": "123"}},
    {"previous_target_id": "777", "last_plan": {"selected": {"source_id": "123"}}},
    {"allocation_intent": "2026-12-05", "last_plan": {"source_id": "123"}},
    {"attempts": [{"target_video_id": "777", "source_id": "123"}]},
    {"upload": {"target_video_id": "777"}},  # The legacy manifest is the only source binding.
    None,  # Completed source recorded by a legacy manifest only.
])
def test_another_catalog_id_cannot_upload_a_source_with_an_existing_target(tmp_path, history):
    old, _ = seed_source(tmp_path, "cz", 1, candidate("123", language="cs"))
    new, film = seed_source(tmp_path, "en", 2, candidate("123", subtitles=True))
    if history is None:
        old.selected_sources.record({"cr_film_id": 1, "upload_status": "success", "target_video_id": "777"})
    else:
        old.state.film(1).update(history)
    assert ordered_plans({"cz": old, "en": new}, [film], 1) == []


def test_existing_target_can_still_reconcile_despite_duplicate_pending_manifest(tmp_path):
    old, film = seed_source(tmp_path, "cz", 1, candidate("123", language="cs"))
    new, alias = seed_source(tmp_path, "en", 2, candidate("123", subtitles=True))
    old.state.record_plan(1, {"display_name": "Film", "selected": {"source_id": "123"}})
    old.state.record_prepared(1, "777", 10)
    planned = ordered_plans({"cz": old, "en": new}, [alias, film], 3, prefer_fresh=True)
    assert [(lane, row["film"]["cr_film_id"]) for lane, row in planned] == [("cz", 1)]


def test_aliases_in_one_variant_leave_room_for_the_next_distinct_source(tmp_path):
    pipeline, film = seed_source(tmp_path, "cz", 1, candidate("123", language="cs"))
    alias, other = (replace(film, cr_film_id=n, priority_rank=n) for n in (2, 3))
    pipeline.name_builder = lambda film, _: f"Film {film.cr_film_id}"
    pipeline._record_verified_source(alias, candidate("123", language="cs"), "Alias")
    pipeline._record_verified_source(other, candidate("456", language="cs"), "Other")
    planned = ordered_plans({"cz": pipeline}, [film, alias, other], 2)
    assert [row["selected"]["source_id"] for _, row in planned] == ["123", "456"]


def test_parallel_refill_keeps_a_source_reserved_while_an_alias_arrives(tmp_path, monkeypatch):
    cz, first = seed_source(tmp_path, "cz", 1, candidate("123", language="cs"))
    en, alias = seed_source(tmp_path, "en", 2, candidate("123", subtitles=True))
    third, fourth = (replace(first, cr_film_id=n, priority_rank=n) for n in (3, 4))
    cz.name_builder = lambda film, _: f"Film {film.cr_film_id}"
    cz._record_verified_source(third, candidate("456", language="cs"), "Third")
    cz._record_verified_source(fourth, candidate("789", language="cs"), "Fourth")
    release = threading.Event()
    calls = []

    def upload(pipeline, rows):
        film_id = rows[0]["film"]["cr_film_id"]
        calls.append(film_id)
        if film_id == 1:
            assert release.wait(timeout=3)
        if film_id in (2, 4):
            release.set()
        pipeline.state.record_success(film_id, {"target_video_id": str(700 + film_id),
                                              "source_id": rows[0]["selected"]["source_id"]})

    for pipeline in (cz, en):
        monkeypatch.setattr(pipeline, "execute",
                            lambda rows, session_pairs, pipeline=pipeline: upload(pipeline, rows))
    counts = drain_queue(tmp_path, {"cz": cz, "en": en}, [first, alias, third, fourth],
                         limit=3, runtime_minutes=1, session_pairs=[(None, None), (None, None)])
    assert sorted(calls) == [1, 3, 4]
    assert counts["uploaded"] == 3
