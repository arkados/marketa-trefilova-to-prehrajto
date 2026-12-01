"""Validate durable target ownership before contacting either service."""
from collections import Counter
import json
from pathlib import Path

VARIANTS = ("cz", "en", "en_plain")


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
