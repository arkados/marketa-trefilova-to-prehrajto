"""Which file host supplies new sources: Sdílej.cz or FastShare.cz.

``SOURCE_PROVIDER`` selects the host for logins, searches and new manifest
rows. Rows the other host found earlier stay in the manifests and in every
duplicate guard, but they are not offered again for upload, so a blocked host
never holds the queue of the active one.
"""
from __future__ import annotations

import os

from marketa_sync.media.fastshare import is_source_id as is_fastshare_id

SDILEJ = "sdilej"
FASTSHARE = "fastshare"
PROVIDERS = (SDILEJ, FASTSHARE)


def active() -> str:
    value = (os.environ.get("SOURCE_PROVIDER") or SDILEJ).strip().lower()
    if value not in PROVIDERS:
        raise SystemExit(f"Unsupported SOURCE_PROVIDER: {value}")
    return value


def provider_of(source_id: object) -> str | None:
    text = str(source_id or "")
    if is_fastshare_id(text):
        return FASTSHARE
    return SDILEJ if text.isdigit() else None


def owns(source_id: object, provider: str | None = None) -> bool:
    return provider_of(source_id) == (provider or active())
