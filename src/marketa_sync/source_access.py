"""Preserve Sdílej's login cooldown across hosted workflows."""
from pathlib import Path
from datetime import datetime, timezone
from math import ceil
import os
import time

from .media.git_state import SOURCE_LOGIN_COOLDOWN, GitStatePersister
from .media.sdilej import SourceLoginRateLimited
from .media.subtitle_backfill import atomic_write
from .source_session import SourceSessionCache

MINIMUM_DELAY = 30 * 60


def login_with_session_cache(login, email, password):
    directory = os.environ.get("SDILEJ_SESSION_CACHE_DIR")
    key = os.environ.get("SDILEJ_SESSION_CACHE_KEY")
    if not directory or not key:
        return login(email, password)

    cache = SourceSessionCache(directory, key, email, password)
    session = cache.restore()
    restored = session is not None
    if not restored:
        session = login(email, password)
    try:
        cache.save(session)
    except Exception:
        session.close()
        raise
    print(f"source_session={'restored' if restored else 'fresh_login'}", flush=True)
    return session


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


def bootstrap():
    from .cli import source_session

    if not os.environ.get("SDILEJ_SESSION_CACHE_DIR") or not os.environ.get("SDILEJ_SESSION_CACHE_KEY"):
        raise ValueError("Sdilej session cache configuration is required")
    session = session_or_defer(Path.cwd(), source_session, durable=True)
    if session is not None:
        session.close()
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as handle:
            print("available=true", file=handle)


if __name__ == "__main__":
    bootstrap()
