"""Discover three independent film variants using only this project's catalog."""
from datetime import datetime, timedelta, timezone
import json
import time

from .catalog import EnglishTitles
from .discovery import EnglishProvider, discover_for_lanes, display_name
from .history import VARIANTS, owns_target, source_owners
from .media.language import WhisperLanguageDetector
from .media.sdilej import DiscoveryThrottle
from .media.subtitle_backfill import atomic_write


def providers_for(root, films, session, *, repair=False):
    detector = WhisperLanguageDetector()
    detector.audio_stream = "0:a:0"
    titles = EnglishTitles(root)
    names = {film.cr_film_id: titles.get(film.to_dict()) for film in films}
    throttle = DiscoveryThrottle()
    providers = {
        "cz": EnglishProvider(session, detector, english_titles=names, czech_audio=True, discovery_throttle=throttle,
                              cache_path=root / "state/czech-candidate-scans.json"),
        "original": EnglishProvider(session, detector, english_titles=names, discovery_throttle=throttle,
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

    def priority(film):
        key = str(film.cr_film_id)
        # Fill empty catalog entries before spending the search budget on
        # additional versions of films that already have a source or target.
        covered = any(owns_target(histories[v].get(key, {})) or pipelines[v].selected_sources.candidate(film.cr_film_id)
                      for v in VARIANTS)
        return covered, progress.get(key, {}).get("checked_at", ""), film.priority_rank or 10**9

    def publish_progress():
        atomic_write(progress_path, json.dumps(progress, sort_keys=True) + "\n")
        if persist:
            persist(progress_path, "flush")

    attempted = 0
    for film in sorted(films, key=priority):
        if (limit and attempted >= limit) or clock() >= deadline:
            break
        key = str(film.cr_film_id)
        if progress.get(key, {}).get("retry_after", "") > datetime.now(timezone.utc).isoformat():
            continue
        if persist and clock() >= next_refresh:
            histories = upload_histories(root, persist)
            known_ids = set(source_owners(pipelines, histories))
            next_refresh = clock() + 120
        wanted = []
        for lane, pipeline in pipelines.items():
            state = histories[lane].get(key, {})
            if (not pipeline.selected_sources.candidate(film.cr_film_id)
                    and not owns_target(state)):
                wanted.append(lane)
        if not wanted:
            continue
        attempted += 1
        single_lane = "en_plain" if len(wanted) == len(VARIANTS) else None
        selected, statuses = discover_for_lanes(film, wanted, providers, deadline,
                                                 single_lane=single_lane, clock=clock)
        for lane, candidate in selected.items():
            if candidate.source_id in known_ids:
                statuses[lane] = "not_found"
                continue
            pipeline = pipelines[lane]
            pipeline._record_verified_source(film, candidate, display_name(names[film.cr_film_id], lane, candidate))
            pipeline.selected_sources.compact()
            known_ids.add(candidate.source_id)
        now = datetime.now(timezone.utc)
        failed = any(s not in {"verified", "not_found"} for s in statuses.values())
        progress[key] = {"checked_at": now.isoformat(), "variants": statuses,
                         "retry_after": (now + timedelta(hours=1 if failed else 6)).isoformat()}
        pending += 1
        # One commit publishes the manifest(s) and progress together. Make
        # newly selected sources visible to the running uploader immediately.
        if ("verified" in statuses.values() or pending >= 20 or clock() - last_checkpoint >= 120):
            publish_progress()
            pending = 0
            last_checkpoint = clock()
        print(f"film_discovery film={key} variants={json.dumps(statuses, sort_keys=True)}", flush=True)
    if pending:
        publish_progress()
    return attempted
