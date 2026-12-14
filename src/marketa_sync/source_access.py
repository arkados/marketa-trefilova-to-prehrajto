"""Preserve source logins and their cooldowns across hosted workflows."""
from pathlib import Path
from datetime import datetime, timezone
from math import ceil
import os
import time

from . import source_provider
from .media.git_state import FASTSHARE_LOGIN_COOLDOWN, SOURCE_LOGIN_COOLDOWN, GitStatePersister
from .media.sdilej import SourceLoginRateLimited
from .media.subtitle_backfill import atomic_write
from .source_session import FastShareSessionCache, SourceSessionCache

MINIMUM_DELAY = 30 * 60
COOLDOWNS = {
    source_provider.SDILEJ: SOURCE_LOGIN_COOLDOWN,
    source_provider.FASTSHARE: FASTSHARE_LOGIN_COOLDOWN,
}
CACHES = {
    source_provider.SDILEJ: ("SDILEJ", SourceSessionCache),
    source_provider.FASTSHARE: ("FASTSHARE", FastShareSessionCache),
}


def cache_settings(provider=None):
    prefix, cache_type = CACHES[provider or source_provider.active()]
    return (os.environ.get(f"{prefix}_SESSION_CACHE_DIR"),
            os.environ.get(f"{prefix}_SESSION_CACHE_KEY"), cache_type)


def login_with_session_cache(login, email, password, *, provider=None):
    directory, key, cache_type = cache_settings(provider)
    if not directory or not key:
        return login(email, password)

    cache = cache_type(directory, key, email, password)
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


def session_or_defer(root, login, *, durable, provider=None):
    cooldown = COOLDOWNS[provider or source_provider.active()]
    path = root / cooldown
    checkpoint = GitStatePersister(root) if durable else None
    if checkpoint:
        resume_at = int(checkpoint.read_remote_file(cooldown))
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
    print(f"source_login_deferred status=429 file={cooldown} resume_at={deadline}", flush=True)
    if output := os.environ.get("GITHUB_OUTPUT"):
        with open(output, "a", encoding="utf-8") as handle:
            print("source_login_deferred=true", file=handle)
    return None


def bootstrap():
    from .cli import source_session

    directory, key, _cache_type = cache_settings()
    if not directory or not key:
        raise ValueError("Source session cache configuration is required")
    session = session_or_defer(Path.cwd(), source_session, durable=True)
    if session is not None:
        session.close()
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as handle:
            print("available=true", file=handle)


if __name__ == "__main__":
    bootstrap()
