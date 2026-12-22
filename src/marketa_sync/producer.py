"""Discover three independent film variants using only this project's catalog."""
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from copy import copy
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
from datetime import datetime, timedelta, timezone
import json
import os
import time

from .catalog import EnglishTitles, FILM_EDITIONS_PATH, film_editions
from . import source_provider
from .film_review import RULES_PATH, FilmReview
from .discovery import EnglishProvider, FastShareEnglishProvider, search_for_lanes, verify_for_lanes, display_name, POLICY
from .history import VARIANTS, owns_target, source_owners
from .media.language import WhisperLanguageDetector
from .media.models import Candidate
from .media.sdilej import DiscoveryThrottle
from .media.subtitle_backfill import atomic_write


def english_provider_type(provider=None):
    """The discovery class of the active source host."""
    if (provider or source_provider.active()) == source_provider.FASTSHARE:
        return FastShareEnglishProvider
    return EnglishProvider


def providers_for(root, films, session, *, repair=False):
    detector = WhisperLanguageDetector()
    detector.audio_stream = "0:a:0"
    titles = EnglishTitles(root)
    names = {film.cr_film_id: titles.name_title(film.to_dict()) for film in films}
    throttle = DiscoveryThrottle()
    provider_type = english_provider_type()
    editions = film_editions(root)
    providers = {
        "cz": provider_type(session, detector, english_titles=names, editions=editions,
                            czech_audio=True, discovery_throttle=throttle,
                            cache_path=root / "state/czech-candidate-scans.json"),
        "original": provider_type(session, detector, english_titles=names, editions=editions, discovery_throttle=throttle,
                                  cache_path=root / "variants/en/state/candidate-scans.json",
                                  visual_report_path=root / "variants/en/state/visual-subtitles.json")}
    if repair:
        for provider in providers.values():
            provider.cache = {}
            provider.cache_path = None
            provider.visual_report_path = None
    return providers


def upload_histories(root, persist):
    paths = {v: f"variants/{v}/state/sync.json" for v in VARIANTS}
    snapshot = persist.read_remote_files(list(paths.values())) if persist else {
        path: (root / path).read_bytes() for path in paths.values()}
    return {lane: json.loads(snapshot[path])["films"] for lane, path in paths.items()}


def prepare_films(root, films, names, session, limit, runtime_minutes, persist=None,
                  providers=None, clock=time.monotonic):
    from .cli import make_pipeline
    providers = providers or providers_for(root, films, session)
    pipelines = {v: make_pipeline(root, v, names) for v in VARIANTS}
    progress_path = root / "state/film-discovery.json"
    progress = json.loads(progress_path.read_text()) if progress_path.exists() else {}
    deadline = clock() + runtime_minutes * 60
    histories = upload_histories(root, persist)
    known_ids = set(source_owners(pipelines, histories))
    next_refresh = clock() + 120
    last_checkpoint = clock()
    pending = 0

    active_provider = source_provider.active()

    def queued(lane, film):
        # A source of the inactive host cannot be uploaded now. It does not
        # keep a lane from being searched on the active host. Targets and
        # every known source ID still block duplicates below.
        candidate = pipelines[lane].selected_sources.candidate(film.cr_film_id)
        return candidate is not None and source_provider.owns(candidate.source_id, active_provider)

    def priority(film):
        key = str(film.cr_film_id)
        # Fill empty catalog entries before spending the search budget on
        # additional versions of films that already have a source or target.
        covered = any(owns_target(histories[v].get(key, {})) or queued(v, film)
                      for v in VARIANTS)
        return covered, progress.get(key, {}).get("checked_at", ""), film.priority_rank or 10**9

    review = FilmReview(root, policy=POLICY)
    by_id = {film.cr_film_id: film for film in films}
    for provider in providers.values():
        provider.review = review

    checkpoint_lock = threading.RLock()
    # Search and verification own their deadlines. Both use the same throttled
    # _get, whose lock also serializes all access to the authenticated session.
    searchers = {kind: copy(provider) for kind, provider in providers.items()}
    for provider in providers.values():
        provider.checkpoint_lock = checkpoint_lock

    def publish_progress():
        nonlocal pending, last_checkpoint
        with checkpoint_lock:
            # The review queue is a checkpoint path, so it rides on this commit.
            review.publish()
            atomic_write(progress_path, json.dumps(progress, sort_keys=True) + "\n")
            if persist:
                persist(progress_path, "flush")
        pending = 0
        last_checkpoint = clock()

    def refresh_histories():
        nonlocal histories, known_ids, next_refresh
        if persist and clock() >= next_refresh:
            histories = upload_histories(root, persist)
            known_ids = set(source_owners(pipelines, histories))
            next_refresh = clock() + 120
            refresh_review()

    def refresh_review():
        # A long pass can receive a suggestion and its documented release
        # together. Keep the two inputs on the same revision.
        try:
            snapshot = persist.read_remote_files([RULES_PATH, FILM_EDITIONS_PATH])
            editions = json.loads(snapshot[FILM_EDITIONS_PATH])
        except Exception:
            return
        with checkpoint_lock:
            fresh_suggestions = review.load_decisions(snapshot[RULES_PATH])
            for provider in (*providers.values(), *searchers.values()):
                provider.editions = editions
        busy = {film.cr_film_id for film, _ in active}
        busy.update(film.cr_film_id for film in review_waiting)
        for film_id in fresh_suggestions:
            if film_id in by_id and film_id not in busy:
                film = by_id[film_id]
                for queue in (fresh, waiting):
                    if film in queue:
                        queue.remove(film)
                # The previous search did not have the reviewer's exact ID.
                (Path(directory) / str(film_id)).unlink(missing_ok=True)
                review_waiting.append(film)

    def wanted_lanes(film):
        return [v for v in pipelines
                if not owns_target(histories[v].get(str(film.cr_film_id), {}))
                and not queued(v, film)]

    def record_result(film, selected, statuses, *, search_failed=False):
        nonlocal pending
        refresh_histories()
        wanted = wanted_lanes(film)
        for lane, candidate in selected.items():
            if lane not in wanted or candidate.source_id in known_ids:
                statuses[lane] = "not_found"
                continue
            pipeline = pipelines[lane]
            pipeline._record_verified_source(film, candidate, display_name(names[film.cr_film_id], lane, candidate))
            pipeline.selected_sources.compact()
            known_ids.add(candidate.source_id)
        now = datetime.now(timezone.utc)
        key = str(film.cr_film_id)
        failed = any(status not in {"verified", "not_found"} for status in statuses.values())
        queued_at = progress.get(key, {}).get("verification_pending_at")
        progress[key] = {"checked_at": now.isoformat(), "variants": statuses,
                         "retry_after": (now + timedelta(hours=1 if failed else 6)).isoformat()}
        if failed and queued_at:
            progress[key]["verification_pending_at"] = queued_at
            if clock() >= deadline and "TimeoutError" in statuses.values():
                progress[key]["retry_after"] = now.isoformat()
        pending += 1
        if "verified" in statuses.values() or pending >= 20 or clock() - last_checkpoint >= 120:
            publish_progress()
        print(f"film_discovery film={key} variants={json.dumps(statuses, sort_keys=True)}", flush=True)
        with checkpoint_lock:
            state = review.observe(film, names.get(film.cr_film_id), statuses,
                                   covered=len(wanted) < len(pipelines), search_failed=search_failed)
        if state:
            print(f"film_review film={key} state={state}", flush=True)

    def pending_since(film):
        return progress.get(str(film.cr_film_id), {}).get("verification_pending_at", "")

    now = datetime.now(timezone.utc).isoformat()
    suggested = {f.cr_film_id for f in films if review.suggestion(f.cr_film_id)}
    # A new reviewer decision skips stale discovery backoff. Once tried, a
    # suggestion deferred by a search failure waits for the normal retry.
    eligible = [f for f in films if progress.get(str(f.cr_film_id), {}).get("retry_after", "") <= now
                or review.suggestion(f.cr_film_id, untried_only=True)]
    review_waiting = deque(f for f in eligible if f.cr_film_id in suggested)
    automatic = [f for f in eligible if f.cr_film_id not in suggested]
    waiting = deque(sorted((f for f in automatic if pending_since(f)), key=pending_since))
    fresh = deque(sorted((f for f in automatic if not pending_since(f)), key=priority))
    active = []
    attempted = 0
    # Language verification (ffprobe + Whisper) dominated the cycle while a single
    # verifier ran; a few run side by side, bounded by the runner's CPU.
    workers = max(1, int(os.environ.get("VERIFY_WORKERS", "2")))
    with TemporaryDirectory(prefix="marketa-candidates-") as directory, ThreadPoolExecutor(max_workers=workers) as verifier:
        while active or review_waiting or waiting or fresh:
            for item in [item for item in active if item[1].done()]:
                record_result(item[0], *item[1].result())
                active.remove(item)
            if clock() >= deadline or (limit and attempted >= limit):
                break
            refresh_histories()
            if review_waiting and len(active) < workers:
                film = review_waiting.popleft()
            elif waiting and len(active) < workers:
                film = waiting.popleft()
            elif fresh:
                film = fresh.popleft()
            elif active:
                wait([future for _, future in active], return_when=FIRST_COMPLETED)
                continue
            else:
                break
            wanted = wanted_lanes(film)
            if not wanted:
                if pending_since(film):
                    record_result(film, {}, {})
                continue
            key = str(film.cr_film_id)
            spool = Path(directory) / key
            if spool.exists():
                candidates = [Candidate.from_dict(row) for row in json.loads(spool.read_text())]
                spool.unlink()
            else:
                attempted += 1
                with checkpoint_lock:
                    review.start(film.cr_film_id)
                single_lane = "en_plain" if len(wanted) == len(VARIANTS) else None
                result = search_for_lanes(film, wanted, searchers["cz" if "cz" in wanted else "original"],
                                          deadline, single_lane=single_lane, clock=clock)
                if not result.to_verify:
                    record_result(film, result.selected, result.statuses, search_failed=result.search_failed)
                    continue
                candidates = result.to_verify
                if not pending_since(film):
                    now = datetime.now(timezone.utc).isoformat()
                    progress[key] = {"checked_at": now, "verification_pending_at": now}
                    with checkpoint_lock:
                        review.verification_queued(film.cr_film_id)
                    publish_progress()
                    print(f"verification_queued film={key}", flush=True)
            if clock() >= deadline:
                break
            if len(active) < workers:
                future = verifier.submit(verify_for_lanes, film, wanted, {kind: copy(item) for kind, item in providers.items()}, candidates, deadline, clock=clock)
                active.append((film, future))
            else:
                # The durable queue contains IDs only. Reuse this complete
                # search within the run without keeping all matches in RAM.
                spool.write_text(json.dumps([c.to_dict() for c in candidates]))
                waiting.append(film)
        for film, future in active:
            record_result(film, *future.result())
    if pending or review.dirty:
        publish_progress()
    return attempted
