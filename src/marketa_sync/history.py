"""Validate durable target ownership before contacting either service."""
from collections import Counter, defaultdict
import json
from pathlib import Path

VARIANTS = ("cz", "en", "en_plain")


def owns_target(row):
    return (any(row.get(k) for k in ("upload", "prepared", "previous_target_id", "claim", "allocation_intent"))
            or any(a.get("target_video_id") for a in row.get("attempts", ())))


def source_owners(pipelines, histories):
    """Index source IDs already queued or bound to a target, including catalog aliases."""
    owners = defaultdict(set)
    for lane, pipeline in pipelines.items():
        for film_id, source_id in pipeline.selected_sources.source_ids().items():
            owners[source_id].add((lane, film_id))
        for film_id, row in histories[lane].items():
            upload_id = (row.get("upload") or {}).get("source_id")
            prepared_id = (row.get("prepared") or {}).get("relay_source_id")
            planned_id = (row.get("last_plan") or {}).get("source_id") if owns_target(row) else None
            for source_id in (upload_id, prepared_id, planned_id):
                if source_id:
                    owners[str(source_id)].add((lane, int(film_id)))
    return owners


def audit_history(root: Path):
    owners = {}
    urls = {}
    counts = {}
    for lane in VARIANTS:
        data = json.loads((root / f"variants/{lane}/state/sync.json").read_text())
        films = data["films"]
        stats = Counter()
        for film_id, row in films.items():
            for key in ("upload", "prepared", "previous_target_id"):
                value = row.get(key)
                if isinstance(value, dict):
                    value = value.get("target_video_id")
                    if row.get(key) and not value:
                        raise ValueError("Target record has no durable ID")
                if value:
                    identity = (lane, film_id)
                    target = str(value)
                    detail = (row.get("upload") or {}).get("detail_url") if isinstance(row.get("upload"), dict) else None
                    if target in owners and owners[target] != identity:
                        # Duplicate catalog entries of one film in the same variant may
                        # legitimately point at the same already-uploaded target video.
                        same_video = (
                            owners[target][0] == lane
                            and detail
                            and urls.get(target) == detail
                        )
                        if not same_video:
                            raise ValueError("Target ID belongs to more than one film variant")
                    else:
                        owners[target] = identity
                    if detail:
                        urls.setdefault(target, detail)
                    stats[key] += 1
            for attempt in row.get("attempts", []):
                target = attempt.get("target_video_id")
                if target and (str(target) not in owners):
                    # Historical attempts must remain protected by a live ID guard.
                    if not any(row.get(k) for k in ("upload", "prepared", "previous_target_id")):
                        raise ValueError("Historical target has lost its duplicate guard")
        counts[lane] = dict(stats)
    return {"unique_target_ids": len(owners), "variants": counts}
