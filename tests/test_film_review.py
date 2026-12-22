import json
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from marketa_sync.catalog import FILM_EDITIONS_PATH
from marketa_sync.discovery import EnglishProvider, POLICY, SearchResult
from marketa_sync.film_review import ERROR_STREAK, RULES_PATH, STATE_PATH, FilmReview, parse_decisions
from marketa_sync.media.models import Candidate, Film, LanguageTier, MatchTier
from marketa_sync.media.sdilej import SdilejError
from marketa_sync.producer import prepare_films
from test_discovery_schedule import Checkpoints
from test_source_repair import setup

FILM = Film(1, "deti-raje", "Děti ráje", "Les Enfants du paradis", 1945, 190, "fr")
ENGLISH = "Children of Paradise"
NOT_FOUND = {"cz": "not_found", "en": "not_found", "en_plain": "not_found"}


def decide(root, film_id, seq, answer, query="deti raje 1945"):
    path = root / RULES_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = json.loads(path.read_text())["decisions"] if path.exists() else {}
    rows[str(film_id)] = {"seq": seq, "answer": answer, "query": query}
    path.write_text(json.dumps({"decisions": rows}))
    return path.read_text()


def row(source, title="Deti raje 1945 CZ dabing", minutes=180):
    return Candidate(source, f"https://fastshare.cloud/{source.split(':')[1]}/x", title,
                     size_bytes=4_000_000_000, duration_sec=minutes * 60, width=1280, height=720)


def test_a_film_without_any_source_is_queued_instead_of_dropped(tmp_path):
    review = FilmReview(tmp_path)
    assert review.observe(FILM, "Children of Paradise", NOT_FOUND, covered=False) == "review"
    review.publish()
    case = json.loads((tmp_path / STATE_PATH).read_text())["cases"]["1"]
    assert case | {"opened_at": None} == case | {
        "film_id": 1, "seq": 1, "state": "review", "reason": "not_found", "year": 1945,
        "runtime_min": 190, "english_title": "Children of Paradise", "opened_at": None}
    # Seen again, the open case keeps its sequence number for the reviewer.
    assert FilmReview(tmp_path).observe(FILM, "Children of Paradise", NOT_FOUND, covered=False) == "review"
    assert json.loads((tmp_path / STATE_PATH).read_text())["seq"] == 1


def test_a_film_with_a_target_or_queued_version_is_not_queued(tmp_path):
    review = FilmReview(tmp_path)
    assert review.observe(FILM, "Children of Paradise", {"en": "not_found"}, covered=True) is None
    assert not review.cases and not review.dirty


def test_only_a_streak_of_failed_verifications_needs_a_reviewer(tmp_path):
    review = FilmReview(tmp_path)
    failed = {"cz": "SdilejError", "en": "SdilejError", "en_plain": "not_found"}
    for _ in range(ERROR_STREAK - 1):
        assert review.observe(FILM, "x", failed, covered=False) is None
    assert review.observe(FILM, "x", failed, covered=False) == "review"
    assert review.cases["1"]["reason"] == "SdilejError"
    other = replace(FILM, cr_film_id=2)
    for _ in range(ERROR_STREAK - 1):
        review.observe(other, "x", failed, covered=False)
    # A pass that finishes resets the streak; a timeout is not a pattern.
    review.observe(other, "x", {"cz": "verified", "en": "not_found"}, covered=False)
    assert review.observe(other, "x", failed, covered=False) is None


def test_missing_answer_suppresses_the_film_for_a_month_then_reopens(tmp_path):
    now = [datetime(2026, 12, 17, tzinfo=timezone.utc)]
    review = FilmReview(tmp_path, clock=lambda: now[0])
    review.observe(FILM, "x", NOT_FOUND, covered=False)
    assert review.load_decisions(decide(tmp_path, 1, 1, "missing")) == []
    assert review.cases["1"]["state"] == "missing"
    assert review.observe(FILM, "x", NOT_FOUND, covered=False) == "missing"
    now[0] += timedelta(days=31)
    assert review.observe(FILM, "x", NOT_FOUND, covered=False) == "review"
    assert review.cases["1"]["seq"] == 2


def test_a_stale_or_malformed_decision_is_ignored():
    text = json.dumps({"decisions": {
        "1": {"seq": 1, "answer": "123", "query": "deti raje"},
        "2": {"seq": 1, "answer": "https://fastshare.cloud/123/x", "query": "deti"},
        "3": {"seq": 1, "answer": "123", "query": "https://example.com/?a"},
        "4": {"seq": "1", "answer": "123", "query": "deti"},
        "x": {"seq": 1, "answer": "missing"},
    }})
    assert parse_decisions(text) == {"1": {"seq": 1, "answer": "123", "query": "deti raje"}}
    assert parse_decisions("not json") == {}


def provider(tmp_path, rows, *, czech=True):
    review = FilmReview(tmp_path)
    found = EnglishProvider(None, None, english_titles={1: ENGLISH}, czech_audio=czech)
    found.review = review
    found.search_by_quality = lambda query: rows.get(query, [])
    return found, review


def test_the_reviewed_file_is_taken_by_its_exact_id_without_the_title_check(tmp_path):
    rows = {"deti raje 1945": [row("fastshare:5", "Les enfants 1945 CZ"),
                               row("fastshare:6", "Deti raje Kancl S01E01", minutes=20)]}
    found, review = provider(tmp_path, rows)
    review.observe(FILM, ENGLISH, NOT_FOUND, covered=False)
    review.load_decisions(decide(tmp_path, 1, 1, "6"))
    candidates = found.search_candidates(FILM, time.monotonic() + 60)
    assert [(c.source_id, c.match_tier, c.match_evidence["manual_review"]) for c in candidates] == [
        ("fastshare:6", MatchTier.SOLID, True)]


def test_a_reviewed_file_missing_from_the_search_api_is_opened_by_its_detail_page(tmp_path):
    found, review = provider(tmp_path, {})
    review.observe(FILM, ENGLISH, NOT_FOUND, covered=False)
    review.load_decisions(decide(tmp_path, 1, 1, "77", query="Děti ráje"))
    [candidate] = found.search_candidates(FILM, time.monotonic() + 60)
    assert candidate.source_id == "fastshare:77"
    assert candidate.url == "https://fastshare.cloud/77/deti-raje"


def test_the_near_misses_of_the_search_are_shown_to_the_reviewer(tmp_path):
    rows = {"Children of Paradise 1945": [row("fastshare:8", "Children of Paradise 1945", minutes=110)]}
    found, review = provider(tmp_path, rows)
    assert found.search_candidates(FILM, time.monotonic() + 60) == []
    review.observe(FILM, ENGLISH, NOT_FOUND, covered=False)
    assert review.cases["1"]["near_misses"] == [{
        "source_id": "fastshare:8", "name": "Children of Paradise 1945", "minutes": 110,
        "reason": "wrong_runtime", "runtime_delta": 0.421}]


def test_review_hints_keep_the_matching_title_after_many_fuzzy_search_results(tmp_path):
    film = Film(1, "", "Rangoon", "रंगून", 2017, 167, "hi")
    unrelated = [row(f"fastshare:{i}", "Rango 2011 CZ", minutes=112) for i in range(1, 21)]
    same_title_other_year = row("fastshare:21", "Rangoon (1941)", minutes=100)
    same_title_other_runtime = row("fastshare:22", "Rangoon (2017) CZ titulky", minutes=146)
    found, review = provider(
        tmp_path, {"Rangoon 2017": [*unrelated, same_title_other_year, same_title_other_runtime]},
    )
    found.english_titles[1] = film.title
    found.runtime_reference = lambda _: None

    assert found.search_candidates(film, float("inf")) == []
    review.observe(film, film.title, NOT_FOUND, covered=False)

    assert [(hint["source_id"], hint["reason"]) for hint in review.cases["1"]["near_misses"]] == [
        ("fastshare:21", "wrong_year"),
        ("fastshare:22", "wrong_runtime"),
    ]


def media(minutes, language="fre"):
    return {"format": {"duration": str(minutes * 60)}, "streams": [
        {"codec_type": "video", "width": 1280, "height": 720, "codec_name": "h264"},
        {"codec_type": "audio", "tags": {"language": language}, "disposition": {"default": 1}}]}


def verifier(minutes, monkeypatch, language="fr"):
    detector = SimpleNamespace(detect_consensus=lambda *_a, **_k: (language, 0.99))
    found = EnglishProvider(None, detector, english_titles={1: ENGLISH}, probe=lambda _: media(minutes),
                            visual_inspector=lambda *_a, **_k: {"visual_policy": "burned-in-czech-v1",
                                                                "visual_status": "no_text_detected"})
    reviewed = replace(row("fastshare:6", "Paradis 45 [x264] CZ", minutes=0),
                       match_evidence={"manual_review": True})
    monkeypatch.setattr(found, "detail_page", lambda c: ("", replace(c, download_url="https://data1.fastshare.cloud/d")))
    return found, reviewed


def test_the_media_of_a_reviewed_file_is_still_verified(monkeypatch):
    found, reviewed = verifier(185, monkeypatch)
    verified = found.verify_english(FILM, reviewed)
    assert verified.match_tier is MatchTier.SOLID and verified.match_evidence["manual_review"]
    assert verified.match_evidence["marketa"]["policy"] == POLICY
    # Without the review the same name does not identify the film.
    assert found.verify_english(FILM, replace(reviewed, match_evidence={})) is None
    # A trailer or a fragment never passes, whoever picked it.
    short, reviewed = verifier(40, monkeypatch)
    assert short.verify_english(FILM, reviewed) is None
    # The audio language is checked exactly as for any other file.
    wrong, reviewed = verifier(185, monkeypatch, language="de")
    assert wrong.verify_english(FILM, reviewed) is None


def test_a_reviewed_file_survives_a_wrong_catalogue_runtime(monkeypatch):
    # 100 of 190 catalogue minutes is under the reviewed-file bound of 60 %.
    found, reviewed = verifier(100, monkeypatch)
    monkeypatch.setattr(found, "detail_page", lambda c: ("", replace(
        c, title=f"{ENGLISH} ({FILM.year}) CZ.mp4", download_url="https://data1.fastshare.cloud/d")))
    found.runtime_reference = lambda _: (FILM.runtime_min,)
    assert found.verify_english(FILM, reviewed) is None  # nothing supports the length
    found.runtime_reference = lambda _: (FILM.runtime_min, 100)
    assert found.verify_english(FILM, reviewed).match_evidence["manual_review"]


@pytest.mark.parametrize("reviewed_file_already_pending", [False, True])
def test_preparation_verifies_a_reviewed_file_before_the_backlog(
        tmp_path, monkeypatch, reviewed_file_already_pending):
    film, _pipelines = setup(tmp_path)
    films = [replace(film, cr_film_id=i, priority_rank=i) for i in (1, 2)]
    names = {f.cr_film_id: f.title for f in films}
    persist = Checkpoints(tmp_path)
    providers = {kind: EnglishProvider(None, None, english_titles=names, czech_audio=kind == "cz")
                 for kind in ("cz", "original")}
    listing = {"the film 2000": [row("fastshare:9", "Totally other name", minutes=120)]}
    for item in providers.values():
        monkeypatch.setattr(item, "search_by_quality", lambda query: listing.get(query, []))
    now = time.monotonic()
    prepare_films(tmp_path, films, names, None, 0, 1, persist, providers, clock=lambda: now)
    state = json.loads((tmp_path / STATE_PATH).read_text())
    assert {k: c["state"] for k, c in state["cases"].items()} == {"1": "review", "2": "review"}
    decide(tmp_path, 2, state["cases"]["2"]["seq"], "9", query="the film 2000")
    progress_path = tmp_path / "state/film-discovery.json"
    older_pending = {"verification_pending_at": "2020-01-01T00:00:00+00:00"}
    backlog = {"1": older_pending}
    if reviewed_file_already_pending:
        backlog["2"] = {"verification_pending_at": "2020-01-02T00:00:00+00:00"}
    progress_path.write_text(json.dumps(backlog))

    def verify(self, movie, source):
        assert source.match_evidence["manual_review"]
        return replace(source, language_tier=LanguageTier.CZECH_AUDIO, audio_language="cs",
                       language_probability=0.99, match_evidence={**source.match_evidence, "marketa": {
                           "policy": POLICY, "original_language": movie.original_language}})
    monkeypatch.setattr(EnglishProvider, "verify_english", verify)
    assert prepare_films(tmp_path, films, names, None, 1, 1, persist, providers, clock=lambda: now) == 1
    state = json.loads((tmp_path / STATE_PATH).read_text())
    assert state["cases"]["2"]["state"] == "selected"
    assert state["cases"]["1"]["state"] == "review"
    progress = json.loads(progress_path.read_text())
    assert progress["1"] == older_pending
    assert "verified" in progress["2"]["variants"].values()


@pytest.mark.parametrize("valid_media", [True, False])
def test_preparation_retries_the_same_reviewed_file_after_a_search_error(
        tmp_path, monkeypatch, valid_media):
    film, _ = setup(tmp_path)
    names = {film.cr_film_id: film.title}
    providers = {kind: EnglishProvider(None, None, english_titles=names, czech_audio=kind == "cz")
                 for kind in ("cz", "original")}
    review = FilmReview(tmp_path)
    review.observe(film, film.title, NOT_FOUND, covered=False)
    review.publish()
    decide(tmp_path, film.cr_film_id, 1, "9", query="the film 2000")
    media_checks = []
    search_fails = True

    def search(query):
        if search_fails:
            raise SdilejError("Search temporarily unavailable")
        return []

    def verify(self, movie, source):
        media_checks.append(source.source_id)
        assert source.match_evidence["manual_review"]
        if not valid_media:
            return None
        return replace(source, language_tier=LanguageTier.CZECH_AUDIO, audio_language="cs",
                       language_probability=0.99, match_evidence={**source.match_evidence, "marketa": {
                           "policy": POLICY, "original_language": movie.original_language}})

    for provider in providers.values():
        monkeypatch.setattr(provider, "search_by_quality", search)
    monkeypatch.setattr(EnglishProvider, "verify_english", verify)
    persist = Checkpoints(tmp_path)
    key = str(film.cr_film_id)
    progress_path = tmp_path / "state/film-discovery.json"
    progress_path.write_text(json.dumps({key: {"retry_after": "2099-01-01T00:00:00+00:00"}}))
    assert prepare_films(tmp_path, [film], names, None, 1, 1, persist, providers) == 1
    pending = FilmReview(tmp_path)
    assert (pending.cases[key]["seq"], pending.cases[key]["state"]) == (1, "suggested")
    assert pending.suggestion(film.cr_film_id) == ("fastshare:9", "the film 2000")
    assert media_checks == []

    search_fails = False
    assert prepare_films(tmp_path, [film], names, None, 1, 1, persist, providers) == 0
    assert media_checks == []
    progress = json.loads(progress_path.read_text())
    progress[key]["retry_after"] = "2020-01-01T00:00:00+00:00"
    progress_path.write_text(json.dumps(progress))
    assert prepare_films(tmp_path, [film], names, None, 1, 1, persist, providers) == 1
    assert media_checks and set(media_checks) == {"fastshare:9"}
    case = FilmReview(tmp_path).cases[key]
    if valid_media:
        assert (case["seq"], case["state"]) == (1, "selected")
    else:
        assert (case["seq"], case["state"], case["reason"]) == (2, "review", "suggestion_rejected")


def test_a_reviewed_file_that_fails_verification_returns_to_the_reviewer_with_a_reason(tmp_path):
    review = FilmReview(tmp_path)
    review.observe(FILM, "x", NOT_FOUND, covered=False)
    review.load_decisions(decide(tmp_path, 1, 1, "6"))
    assert review.start(1)
    assert review.observe(FILM, "x", {"cz": "not_found", "en": "SdilejError"}, covered=False) == "review"
    case = review.cases["1"]
    assert case["seq"] == 2 and case["reason"] == "suggestion_rejected"
    assert case["rejected_suggestion"]["answer"] == "6"
    # The old answer belongs to the closed sequence and is not tried again.
    assert review.suggestion(1) is None


def test_running_preparation_refreshes_release_data_for_search_and_verification(tmp_path, monkeypatch):
    film, _ = setup(tmp_path)
    names = {film.cr_film_id: film.title}
    providers = {kind: EnglishProvider(None, None, english_titles=names, czech_audio=kind == "cz")
                 for kind in ("cz", "original")}
    source = row("fastshare:9", "The Film (2000) CZ Dabing.mp4", minutes=105)
    assert providers["cz"]._match(film, source.title, source.duration_sec).tier is MatchTier.REJECT
    config = tmp_path / FILM_EDITIONS_PATH
    config.parent.mkdir()
    config.write_text(json.dumps({"1": [{
        "catalog_year": 2000, "release_year": 2000, "runtime_min": 105,
        "reference": "https://example.com/film",
    }]}))
    decide(tmp_path, 1, 1, "9", query="the film 2000")
    searched, verified = [], []

    def search(movie, wanted, searcher, *_args, **_kwargs):
        searched.append(searcher._match(movie, source.title, source.duration_sec).tier)
        return SearchResult(dict.fromkeys(wanted, "not_found"), to_verify=[source])

    def verify(movie, wanted, workers, *_args, **_kwargs):
        verified.extend(worker._match(movie, source.title, source.duration_sec).tier
                        for worker in workers.values())
        return {}, dict.fromkeys(wanted, "not_found")

    monkeypatch.setattr("marketa_sync.producer.search_for_lanes", search)
    monkeypatch.setattr("marketa_sync.producer.verify_for_lanes", verify)
    times = iter((0, 0))
    prepare_films(tmp_path, [film], names, None, 0, 3, Checkpoints(tmp_path),
                  providers, clock=lambda: next(times, 121))
    assert searched == [MatchTier.STRONG]
    assert verified == [MatchTier.STRONG, MatchTier.STRONG]


def test_a_file_queued_for_verification_closes_a_stale_review_case(tmp_path):
    review = FilmReview(tmp_path)
    review.observe(FILM, "x", NOT_FOUND, covered=False)
    assert review.verification_queued(1) is True
    assert review.cases["1"]["state"] == "found"
    assert review.verification_queued(1) is False and review.verification_queued(99) is False
    # When the verification then fails, the reviewer gets a fresh case.
    assert review.observe(FILM, "x", NOT_FOUND, covered=False) == "review"
    assert review.cases["1"]["seq"] == 2


def test_open_case_publishes_new_evidence_and_policy_without_a_new_sequence(tmp_path):
    found, review = provider(tmp_path, {})
    review.observe(FILM, ENGLISH, NOT_FOUND, covered=False)
    review.publish()
    path = tmp_path / STATE_PATH
    before = json.loads(path.read_text())["cases"]["1"]

    review = FilmReview(tmp_path, policy="new-policy")
    found.review = review
    found.search_by_quality = lambda _: [row("fastshare:8", "Children of Paradise 1945", minutes=110)]
    assert found.search_candidates(FILM, time.monotonic() + 60) == []
    review.observe(FILM, ENGLISH, NOT_FOUND, covered=False)
    review.publish()
    after = json.loads(path.read_text())["cases"]["1"]
    assert after["seq"] == before["seq"]
    assert after["opened_at"] == before["opened_at"]
    assert after["policy"] == "new-policy"
    assert [candidate["source_id"] for candidate in after["near_misses"]] == ["fastshare:8"]

    review.observe(FILM, ENGLISH, NOT_FOUND, covered=False)
    assert not review.dirty
    failed = dict(NOT_FOUND, cz="SdilejError")
    for _ in range(ERROR_STREAK):
        review.observe(FILM, ENGLISH, failed, covered=False, search_failed=True)
    assert review.cases["1"] == after

    for _ in range(ERROR_STREAK):
        review.observe(FILM, ENGLISH, failed, covered=False)
    assert review.cases["1"]["reason"] == "SdilejError"
    assert review.cases["1"]["seq"] == before["seq"]
