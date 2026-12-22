"""Independent film length for catalogue runtimes that cannot be trusted.

The site catalogue sometimes holds a wrong length (a 23 min short listed for a
feature, a 179 min opera listed for a 127 min film).  A file that is clearly the
right film then looks 30 % too short and is rejected.  This module asks TMDB
(API when a key exists, public page otherwise) and Wikidata for the length, so
the matcher can compare against a second opinion.  The catalogue takes most
lengths from TMDB, so TMDB often just repeats the wrong value: every source is
asked and every distinct length is returned.  Failures give no length.
"""
from __future__ import annotations

import os
import re

import requests

TIMEOUT = 20
PLAUSIBLE_MIN, PLAUSIBLE_MAX = 20, 400
RUNTIME_RE = re.compile(r'class="runtime">\s*(?:(\d+)h)?\s*(?:(\d+)m)?\s*<')


def _plausible(minutes) -> int | None:
    try:
        minutes = round(float(minutes))
    except (TypeError, ValueError):
        return None
    return minutes if PLAUSIBLE_MIN <= minutes <= PLAUSIBLE_MAX else None


def tmdb_runtime(tmdb_id, session) -> int | None:
    key = os.environ.get("TMDB_API_KEY")
    if key:
        response = session.get(f"https://api.themoviedb.org/3/movie/{int(tmdb_id)}",
                               params={"api_key": key}, timeout=TIMEOUT)
        response.raise_for_status()
        return _plausible(response.json().get("runtime"))
    response = session.get(f"https://www.themoviedb.org/movie/{int(tmdb_id)}",
                           headers={"User-Agent": "Mozilla/5.0"}, timeout=TIMEOUT)
    response.raise_for_status()
    found = RUNTIME_RE.search(response.text)
    if not found or not (found[1] or found[2]):
        return None
    return _plausible(int(found[1] or 0) * 60 + int(found[2] or 0))


def wikidata_runtime(imdb_id, session) -> int | None:
    if not re.fullmatch(r"tt\d+", str(imdb_id or "")):
        return None
    response = session.get(
        "https://query.wikidata.org/sparql",
        params={"query": f'SELECT ?d WHERE {{ ?f wdt:P345 "{imdb_id}"; wdt:P2047 ?d }}'},
        headers={"Accept": "application/sparql-results+json", "User-Agent": "marketa-sync/1.0"},
        timeout=TIMEOUT)
    response.raise_for_status()
    values = [_plausible(b["d"]["value"]) for b in response.json()["results"]["bindings"]]
    return next((v for v in values if v), None)


class RuntimeReference:
    """Memoised lookup of the independent runtimes of a film (distinct minutes)."""

    def __init__(self, session=None, sources=None):
        self.session = session or requests.Session()
        self.sources = sources or (
            lambda film, s: tmdb_runtime(film.tmdb_id, s) if film.tmdb_id else None,
            lambda film, s: wikidata_runtime(film.imdb_id, s),
        )
        self.cache: dict[int, tuple[int, ...]] = {}

    def __call__(self, film) -> tuple[int, ...]:
        if film.cr_film_id in self.cache:
            return self.cache[film.cr_film_id]
        found, complete = [], True
        for source in self.sources:
            try:
                found.append(source(film, self.session))
            except (requests.RequestException, ValueError, KeyError):
                complete = False
        result = tuple(dict.fromkeys(filter(None, found)))
        # An outage of one source is asked again, even when the other answered.
        if complete:
            self.cache[film.cr_film_id] = result
        return result
