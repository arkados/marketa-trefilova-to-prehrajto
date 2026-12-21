"""Import proven source identities without importing another account's uploads."""
from __future__ import annotations

from collections import Counter
from functools import lru_cache
from datetime import datetime, timedelta, timezone
import gzip
import json
import os
from pathlib import Path
import re
import unicodedata
from anyascii import anyascii
from urllib.parse import urlsplit

import requests

from marketa_sync.media.models import Candidate, Film
from marketa_sync.media.prehrajto import film_name_identity
from marketa_sync.media.sources import SelectedSourceStore
from marketa_sync.media.subtitle_backfill import atomic_write
from .discovery import POLICY, LEGACY_POLICY, allowed_audio, has_subtitles
from .media.models import SINGLE_SOURCE_POLICY
from .media.fastshare import is_source_id as is_fastshare_id, stable_detail_url

USER_AGENT = "MarketaFilmCatalog/0.1 (https://github.com/arkados/marketa-trefilova-to-prehrajto)"
FILM_EDITIONS_PATH = "config/film-editions.json"


def read_rows(path: Path) -> list[dict]:
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def film_editions(root: Path) -> dict:
    path = root / FILM_EDITIONS_PATH
    return json.loads(path.read_text()) if path.exists() else {}


def by_priority(rows: list[dict]) -> list[dict]:
    """Catalog rows best-ranked first. Films the site added later are appended to the
    file, and the planners scan in file order, so without this they wait behind the
    whole existing backlog. Stable: rows of equal rank keep their file order."""
    return sorted(rows, key=lambda row: row.get("priority_rank") or 10**9)


def stable_source(row: dict) -> bool:
    parsed = urlsplit(row.get("source_url", ""))
    source_id = str(row.get("source_id", ""))
    if is_fastshare_id(source_id):
        return stable_detail_url(row.get("source_url", ""), source_id)
    return bool(source_id.isdigit() and parsed.scheme == "https"
                and parsed.hostname == "sdilej.cz" and not parsed.query
                and not parsed.fragment and parsed.path.startswith(f"/{source_id}/"))


def source_candidate(row: dict) -> Candidate:
    names = {
        "source_id": "source_id", "url": "source_url", "title": "source_title",
        "filename": "source_filename", "size_bytes": "size_bytes",
        "duration_sec": "duration_sec", "width": "width", "height": "height",
        "audio_language": "audio_language", "language_tier": "language_tier",
        "language_probability": "language_probability", "language_evidence": "language_evidence",
        "match_tier": "match_tier", "match_evidence": "match_evidence",
        "mime_type": "mime_type", "video_codec": "video_codec", "query": "query",
    }
    data = {key: row[value] for key, value in names.items() if value in row}
    data["title"] = data.get("title") or row.get("source_filename") or row["source_url"]
    return Candidate.from_dict(data)


class VariantSourceStore(SelectedSourceStore):
    def __init__(self, path: Path, variant: str):
        super().__init__(path)
        self.variant = variant

    def candidate(self, film_id: int) -> Candidate | None:
        row = self.get(film_id)
        if not row or not stable_source(row) or row.get("match_tier") not in {"solid", "strong"}:
            return None
        candidate = source_candidate(row)
        if candidate.match_evidence.get("marketa", {}).get("policy") == SINGLE_SOURCE_POLICY:
            return candidate if candidate.filename and not candidate.audio_language else None
        if self.variant == "cz" and candidate.audio_language != "cs":
            return None
        if self.variant in {"en", "en_plain"} and (not allowed_audio(candidate) or
                row.get("match_evidence", {}).get("marketa", {}).get("policy") not in {POLICY, LEGACY_POLICY}):
            return None
        if self.variant == "en_plain" and has_subtitles(candidate):
            return None
        return candidate


def import_sources(root: Path, upstream: Path) -> dict:
    manifest = {int(row["cr_film_id"]): row for row in read_rows(upstream / "manifests/selected-sources.jsonl")}
    state = json.loads((upstream / "state/sync.json").read_text())["films"]
    imported_uploads = 0
    for film_id, transfer in state.items():
        upload = transfer.get("upload") or {}
        selected = transfer.get("last_plan", {}).get("selected") or {}
        # Only use a plan that is bound to the actual transferred source ID.
        if not upload.get("source_url") or selected.get("source_id") != upload.get("source_id"):
            continue
        candidate = Candidate.from_dict(selected)
        row = candidate.to_dict()
        manifest[int(film_id)] = {
            **row, "cr_film_id": int(film_id), "source_url": row.pop("url"),
            "source_title": candidate.title, "source_filename": candidate.filename,
            "size_bytes": upload.get("size_bytes") or candidate.size_bytes,
            "provenance": "upstream_completed_upload", "source_status": "verified",
        }
        imported_uploads += 1
    store = VariantSourceStore(root / "variants/cz/manifests/selected-sources.jsonl", "cz")
    target_state = json.loads((root / "variants/cz/state/sync.json").read_text()).get("films", {})
    count = 0
    # Whitelist fields: do not copy target IDs, claims, failures, or signed URLs.
    for film_id, row in sorted(manifest.items()):
        if row.get("audio_language") != "cs" or not stable_source(row):
            continue
        if row.get("match_tier") not in {"solid", "strong"}:
            continue
        existing = store.get(film_id)
        transfer = target_state.get(str(film_id), {})
        if existing or any(transfer.get(key) for key in ("upload", "prepared", "previous_target_id", "claim")):
            continue
        candidate = source_candidate(row)
        clean = candidate.to_dict()
        clean.update(cr_film_id=film_id, source_url=clean.pop("url"),
                     source_title=clean.pop("title"), source_filename=clean.pop("filename"),
                     source_status="verified", upload_status="pending",
                     provenance=row.get("provenance", "upstream_verified_manifest"))
        store.record(clean)
        count += 1
    store.compact()
    return {"new_czech_sources": count, "total_czech_sources": len(store),
            "upstream_upload_sources": imported_uploads}


class EnglishTitles:
    def __init__(self, root: Path, session=None):
        self.path = root / "state/english-titles.json"
        self.rows = json.loads(self.path.read_text()) if self.path.exists() else {}
        self.overrides = json.loads((root / "config/english-titles.json").read_text())
        self.session = session or requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT})

    def get(self, film: dict) -> str | None:
        key = str(film["cr_film_id"])
        return self.overrides.get(key, {}).get("title") or self.rows.get(key, {}).get("title")

    def fallback_title(self, film: dict) -> str | None:
        """Name for films without a resolved English title: the original title
        (romanized when not Latin), otherwise the Czech database title."""
        original = self.original(film)
        for value in (original, film.get("title")):
            if not isinstance(value, str):
                continue
            value = value.strip()
            if any(c.isalpha() and "LATIN" not in unicodedata.name(c, "") for c in value):
                value = (romanize_japanese(value) if value == original and self.original_language(film) == "ja"
                         else anyascii(value))
                value = " ".join(value.split())
            if any(c.isalnum() for c in value):
                return value
        return None

    def name_title(self, film: dict) -> str | None:
        """English title when known, otherwise the original/Czech fallback."""
        return self.get(film) or self.fallback_title(film)

    def original(self, film: dict) -> str | None:
        # Prefer the existing database export; only fill gaps from another
        # database record with the same movie identity.
        for title in (film.get("original_title"), self.rows.get(str(film["cr_film_id"]), {}).get("original_title")):
            if isinstance(title, str) and title.strip():
                return title.strip()
        return None

    def original_language(self, film: dict) -> str | None:
        key = str(film["cr_film_id"])
        for language in (film.get("original_language"),
                         self.overrides.get(key, {}).get("original_language"),
                         self.rows.get(key, {}).get("original_language")):
            if isinstance(language, str) and re.fullmatch(r"[a-z]{2}", language):
                return language
        return None

    def fill_originals(self, films: list[dict], limit: int) -> int:
        api_key = os.environ.get("TMDB_API_KEY")
        if not api_key:
            return 0
        now = datetime.now(timezone.utc)
        pending = [film for film in films if self.get(film)
                   and (not self.original(film) or not self.original_language(film))
                   and str(film.get("tmdb_id") or "").isdigit()
                   and self.rows.get(str(film["cr_film_id"]), {}).get("original_retry_after", "") <= now.isoformat()][:limit]
        resolved = 0
        for film in pending:
            tmdb_id = int(film["tmdb_id"])
            cached = self.rows.setdefault(str(film["cr_film_id"]), {})
            try:
                response = self.session.get(f"https://api.themoviedb.org/3/movie/{tmdb_id}",
                                            params={"api_key": api_key, "language": "en-US"}, timeout=30)
                response.raise_for_status()
                data = response.json()
                if data.get("id") != tmdb_id or (film.get("imdb_id") and data.get("imdb_id")
                                                and film["imdb_id"] != data["imdb_id"]):
                    raise ValueError("Movie identity mismatch")
                title = data.get("original_title")
                if not isinstance(title, str) or not title.strip():
                    raise ValueError("Original title missing")
                cached.update(original_title=title.strip(),
                              original_source=f"https://www.themoviedb.org/movie/{tmdb_id}")
                language = data.get("original_language")
                if isinstance(language, str) and re.fullmatch(r"[a-z]{2}", language):
                    cached["original_language"] = language
                cached.pop("original_retry_after", None)
                resolved += 1
            except (requests.RequestException, ValueError):
                # Request exception strings may include the API key.
                cached["original_retry_after"] = (now + timedelta(hours=6)).isoformat()
        if pending:
            self.save()
        return resolved

    def resolve(self, films: list[dict], limit=100) -> int:
        now = datetime.now(timezone.utc)
        pending = [film for film in films if not self.get(film)
                   and self.rows.get(str(film["cr_film_id"]), {}).get("retry_after", "") <= now.isoformat()][:limit]
        for start in range(0, len(pending), 25):
            batch = pending[start:start + 25]
            values = []
            for film in batch:
                imdb = film.get("imdb_id") or ""
                tmdb = str(film.get("tmdb_id") or "")
                if re.fullmatch(r"tt\d+", imdb):
                    values.append(f'({film["cr_film_id"]} wdt:P345 "{imdb}")')
                elif tmdb.isdigit():
                    values.append(f'({film["cr_film_id"]} wdt:P4947 "{tmdb}")')
            if not values:
                for film in batch:
                    self.rows[str(film["cr_film_id"])] = {"status": "missing_external_id",
                        "retry_after": (now + timedelta(days=7)).isoformat()}
                self.save()
                continue
            query = ('SELECT ?id ?item ?title WHERE { VALUES (?id ?property ?external) { '
                     + " ".join(values) + ' } ?item ?property ?external; rdfs:label ?title . '
                     + 'FILTER(LANG(?title) = "en") }')
            response = self.session.get("https://query.wikidata.org/sparql",
                                        params={"query": query, "format": "json"}, timeout=60)
            response.raise_for_status()
            grouped = {}
            for result in response.json()["results"]["bindings"]:
                grouped.setdefault(result["id"]["value"], []).append(result)
            for film in batch:
                key = str(film["cr_film_id"])
                results = grouped.get(key, [])
                if len(results) == 1:
                    self.rows[key] = {"title": results[0]["title"]["value"],
                                      "source": results[0]["item"]["value"], "language": "en"}
                else:
                    self.rows[key] = {"status": "missing_or_ambiguous",
                                      "retry_after": (now + timedelta(days=7)).isoformat()}
            self.save()
        self.fill_originals(films, limit)
        return sum(bool(self.get(film)) for film in pending)

    def save(self):
        atomic_write(self.path, json.dumps(self.rows, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


@lru_cache(maxsize=4096)
def romanize_japanese(value):
    from pykakasi import kakasi
    return " ".join(" ".join(item["hepburn"] for item in kakasi().convert(value)).split())


def combined_title(english_title: str, original_title: str | None, language=None) -> str:
    """Combine database names verbatim; never translate or synthesize a title."""
    english_title = english_title.strip()
    original_title = (original_title or "").strip()
    if any(c.isalpha() and "LATIN" not in unicodedata.name(c, "") for c in original_title):
        original_title = romanize_japanese(original_title) if language == "ja" else anyascii(original_title)
    def identity(value: str) -> str:
        return " ".join(unicodedata.normalize("NFKC", value).casefold().split())
    if not original_title or identity(english_title) == identity(original_title):
        return english_title
    return f"{english_title} ({original_title})"


def named_films(rows: list[dict], titles: EnglishTitles) -> tuple[list[Film], dict[int, str]]:
    known = []
    for row in rows:
        if title := titles.get(row):
            known.append((row, title, film_name_identity(title), False))
        elif title := titles.name_title(row):
            known.append((row, title, film_name_identity(title), True))
    # Names of films with an English title must never change because a
    # fallback-named film appeared, so only fallback names see every collision.
    counts = Counter(identity for _, _, identity, fallback in known if not fallback)
    all_counts = Counter(identity for _, _, identity, _ in known)
    year_counts = Counter((identity, row.get("year")) for row, _, identity, fallback in known if not fallback)
    all_year_counts = Counter((identity, row.get("year")) for row, _, identity, _ in known)
    films, names = [], {}
    for row, title, identity, fallback in known:
        film = Film.from_dict({**row, "original_title": titles.original(row),
                              "original_language": titles.original_language(row)})
        # The target can strip punctuation, so disambiguate titles using the
        # same identity as the uploaded listing, including when names differ.
        name = combined_title(title, film.original_title, film.original_language)
        n_same = (all_counts if fallback else counts)[identity]
        n_year = (all_year_counts if fallback else year_counts)[identity, row.get("year")]
        if n_same > 1:
            if film.year:
                name = f"{name} ({film.year})"
            if not film.year or n_year > 1:
                name = f"{name} [ID {film.cr_film_id}]"
        names[film.cr_film_id] = name
        films.append(film)
    return films, names
