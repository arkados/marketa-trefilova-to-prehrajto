from dataclasses import replace
import json
from threading import Event, get_ident
from types import SimpleNamespace

from marketa_sync.cli import make_pipeline
from marketa_sync.producer import prepare_films
from test_marketa import candidate
from test_source_repair import setup


class Published:
    def __init__(self, root, on_checkpoint):
        self.root = root
        self.on_checkpoint = on_checkpoint

    def read_remote_files(self, paths):
        return {p: (self.root / p).read_text() for p in paths}

    def __call__(self, path, event):
        assert event == "flush"
        self.on_checkpoint(json.loads(path.read_text()))


def test_single_upload_published_while_verifier_is_blocked_then_resume_oldest_first(tmp_path, monkeypatch):
    monkeypatch.setenv("VERIFY_WORKERS", "1")
    film, _ = setup(tmp_path)
    films = [replace(film, cr_film_id=i, priority_rank=i) for i in range(1, 6)]
    names = {f.cr_film_id: f.title for f in films}
    worker_started = Event()
    single_published = Event()
    search_order = []
    worker_order = []
    coordinator = get_ident()

    def search(f, _deadline):
        assert get_ident() == coordinator
        film_id = f.cr_film_id
        search_order.append(film_id)
        if film_id == 4:
            assert worker_started.wait(timeout=5)
            return [candidate("400")]
        return [candidate(str(film_id * 100)), candidate(str(film_id * 100 + 1))]

    def verify(f, candidates):
        assert get_ident() != coordinator
        worker_order.append(f.cr_film_id)
        if f.cr_film_id == 1:
            worker_started.set()
            assert single_published.wait(timeout=5), "The slow verifier blocked publishing film 4"
        return [replace(candidates[0], audio_language="cs")]

    providers = {
        "cz": SimpleNamespace(search_candidates=search, refresh_approved=lambda c: replace(c, filename="film.mkv"),
                              discover=verify),
        "original": SimpleNamespace(discover_variants=lambda *_: {}),
    }
    def checkpoint(records):
        assert get_ident() == coordinator
        if records.get("4", {}).get("variants", {}).get("en_plain") == "verified":
            manifest = make_pipeline(tmp_path, "en_plain", names).selected_sources
            assert manifest.candidate(4).filename == "film.mkv"
            single_published.set()

    persist = Published(tmp_path, checkpoint)
    assert prepare_films(tmp_path, films, names, None, 4, 1, persist, providers) == 4
    assert single_published.is_set()
    progress = json.loads((tmp_path / "state/film-discovery.json").read_text())
    assert progress["2"]["verification_pending_at"] <= progress["3"]["verification_pending_at"]
    assert worker_order == [1]

    # Only one film fits into the new run. Its persisted queue position precedes
    # both the next queued film and an unvisited film with higher catalog priority.
    films[-1] = replace(films[-1], priority_rank=0)
    assert prepare_films(tmp_path, films, names, None, 1, 1, persist, providers) == 1
    assert search_order == [1, 2, 3, 4, 2]
    assert worker_order == [1, 2]
    progress = json.loads((tmp_path / "state/film-discovery.json").read_text())
    assert "verification_pending_at" not in progress["2"]
    assert "verification_pending_at" in progress["3"]


def test_same_run_consumes_queued_search_snapshot_without_requery(tmp_path, monkeypatch):
    monkeypatch.setenv("VERIFY_WORKERS", "1")
    film, _ = setup(tmp_path)
    films = [replace(film, cr_film_id=i, priority_rank=i) for i in (1, 2, 3)]
    names = {f.cr_film_id: f.title for f in films}
    staged_second = Event()
    searched = []
    checked = []

    def search(f, _deadline):
        searched.append(f.cr_film_id)
        if f.cr_film_id == 3:
            staged_second.set()
            return []
        return [candidate(str(f.cr_film_id * 100)), candidate(str(f.cr_film_id * 100 + 1))]

    def verify(f, candidates):
        if f.cr_film_id == 1:
            assert staged_second.wait(timeout=5)
        checked.append((f.cr_film_id, [c.source_id for c in candidates]))
        return []

    providers = {"cz": SimpleNamespace(search_candidates=search, discover=verify),
                 "original": SimpleNamespace(discover_variants=lambda *_: {})}
    assert prepare_films(tmp_path, films, names, None, 0, 1, providers=providers) == 3
    assert searched == [1, 2, 3]
    assert checked == [(1, ["100", "101"]), (2, ["200", "201"])]


def test_budget_ends_after_search_and_restart_recounts_before_verifying(tmp_path, monkeypatch):
    monkeypatch.setenv("VERIFY_WORKERS", "1")
    film, _ = setup(tmp_path)
    names = {1: film.title}
    now = [0]
    searches = []
    def search(f, _deadline):
        searches.append(f.cr_film_id)
        if len(searches) == 1:
            now[0] = 60
            return [candidate("123"), candidate("456")]
        return [candidate("456")]

    def unexpected_verification(*_):
        raise AssertionError("A verifier started after its deadline or after only one source remained")

    providers = {
        "cz": SimpleNamespace(search_candidates=search, refresh_approved=lambda c: replace(c, filename="Original.MKV"),
                              discover=unexpected_verification),
        "original": SimpleNamespace(discover_variants=unexpected_verification),
    }
    assert prepare_films(tmp_path, [film], names, None, 0, 1, providers=providers, clock=lambda: now[0]) == 1
    progress_path = tmp_path / "state/film-discovery.json"
    assert json.loads(progress_path.read_text())["1"]["verification_pending_at"]
    assert prepare_films(tmp_path, [film], names, None, 0, 1, providers=providers, clock=lambda: now[0]) == 1
    assert searches == [1, 1]
    result = json.loads(progress_path.read_text())["1"]
    assert "verification_pending_at" not in result and result["variants"]["en_plain"] == "verified"
    assert make_pipeline(tmp_path, "en_plain", names).selected_sources.candidate(1).filename == "Original.MKV"
