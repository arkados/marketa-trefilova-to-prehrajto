"""HTTP headers that ffmpeg and ffprobe need to open authenticated media URLs.

Sdílej signs its media URLs, so ffmpeg can open them as they are. FastShare
authorizes downloads with a session cookie instead. The cookie is registered
once per process for the download host and added in front of the matching
``-i``/input argument. Callers never log the command line of these tools.
"""
from __future__ import annotations

import threading
from urllib.parse import urlsplit

_lock = threading.Lock()
_headers: dict[str, str] = {}


def register(host_suffix: str, headers: str) -> None:
    """Send ``headers`` (CRLF-terminated lines) to every host under the suffix."""
    suffix = host_suffix.strip(".").lower()
    if not suffix or not headers.endswith("\r\n"):
        raise ValueError("Media headers need a host suffix and CRLF-terminated lines")
    with _lock:
        _headers[suffix] = headers


def clear() -> None:
    with _lock:
        _headers.clear()


def headers_for(url: str | None) -> str | None:
    host = (urlsplit(url or "").hostname or "").lower()
    if not host or urlsplit(url or "").scheme != "https":
        return None
    with _lock:
        for suffix, headers in _headers.items():
            if host == suffix or host.endswith("." + suffix):
                return headers
    return None


def input_options(url: str | None) -> list[str]:
    """Options to place directly before the media URL (or its ``-i``)."""
    headers = headers_for(url)
    return ["-headers", headers] if headers else []
