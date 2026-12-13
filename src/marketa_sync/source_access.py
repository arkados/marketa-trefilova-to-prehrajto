"""Preserve Sdílej's login cooldown across hosted workflows."""
from datetime import datetime, timezone
from math import ceil
import os
import time

from .media.git_state import SOURCE_LOGIN_COOLDOWN, GitStatePersister
from .media.sdilej import SourceLoginRateLimited
from .media.subtitle_backfill import atomic_write

MINIMUM_DELAY = 30 * 60


def session_or_defer(root, login, *, durable):
    path = root / SOURCE_LOGIN_COOLDOWN
    checkpoint = GitStatePersister(root) if durable else None
    if checkpoint:
        resume_at = int(checkpoint.read_remote_file(SOURCE_LOGIN_COOLDOWN))
    else:
        resume_at = int(path.read_text()) if path.exists() else 0
    if resume_at <= time.time():
        try:
            session = login()
        except SourceLoginRateLimited as error:
            resume_at = ceil(time.time() + max(MINIMUM_DELAY, error.retry_after))
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(path, f"{resume_at}\n")
            if checkpoint:
                checkpoint(path, "flush")
        else:
            print("source_login_verified=true", flush=True)
            return session
    deadline = datetime.fromtimestamp(resume_at, timezone.utc).isoformat()
    print(f"source_login_deferred status=429 resume_at={deadline}", flush=True)
    if output := os.environ.get("GITHUB_OUTPUT"):
        with open(output, "a", encoding="utf-8") as handle:
            print("source_login_deferred=true", file=handle)
    return None
