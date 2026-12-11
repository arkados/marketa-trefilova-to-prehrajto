"""Keep backlog/films.jsonl.gz in step with the public ceskarepublika.wiki film list.

The original backlog was exported from the site database. Actions runners cannot
reach that database, so new films are discovered from the public listing and
their detail pages. The database id is not public: films found here get a
provisional, stable id in the 10 000 000+ range (derived from the slug).
"""
from __future__ import annotations

import gzip
import html as htmllib
import io
import json
import os
import re
import tempfile
import time
import zlib
from pathlib import Path

import requests

BASE_URL = "https://ceskarepublika.wiki"
LISTING_URL = BASE_URL + "/filmy-online"
PROVISIONAL_ID_BASE = 10_000_000
RATING_PRIORS = {"imdb": (6.8, 2_500), "csfd": (6.8, 1_000), "tmdb": (6.5, 500)}
CARD = re.compile(r'<a href="/filmy-online/([a-z0-9][a-z0-9-]*)/" class="film-card"')
USER_AGENT = "MarketaFilmCatalog/0.1 (https://github.com/arkados/marketa-trefilova-to-prehrajto)"


def listing_slugs(page_html: str) -> list[str]:
    return list(dict.fromkeys(CARD.findall(page_html)))


def last_page(page_html: str) -> int:
    pages = [int(n) for n in re.findall(r'href="\?strana=(\d+)"', page_html)]
    return max(pages, default=1)


def _text(value: str) -> str:
    return " ".join(htmllib.unescape(re.sub(r"<[^>]+>", "", value)).split())


def parse_film_page(page_html: str, slug: str) -> dict | None:
    title = re.search(r"<h1>(.*?)</h1>", page_html, re.S)
    meta = re.search(r'<div class="film-meta">(.*?)<div class="meta-row">', page_html, re.S)
    if not title or not _text(title[1]):
        return None
    row = {"cr_slug": slug, "title": _text(title[1]), "original_title": None, "year": None,
           "runtime_min": None, "original_language": None, "imdb_id": None, "tmdb_id": None,
           "csfd_id": None, "imdb_rating": None, "imdb_votes": None, "csfd_rating": None,
           "csfd_rating_count": None, "tmdb_rating": None, "tmdb_vote_count": None}
    if meta:
        original = re.search(r'<p class="original-title">(.*?)</p>', meta[1], re.S)
        year = re.search(r'<span class="year">\((\d{4})\)</span>', meta[1])
        row["original_title"] = _text(original[1]) if original and _text(original[1]) else None
        row["year"] = int(year[1]) if year else None
    if m := re.search(r'imdb\.com/title/(tt\d+)', page_html):
        row["imdb_id"] = m[1]
    if m := re.search(r'themoviedb\.org/movie/(\d+)', page_html):
        row["tmdb_id"] = int(m[1])
    if m := re.search(r'csfd\.cz/film/(\d+)', page_html):
        row["csfd_id"] = int(m[1])
    if m := re.search(r'meta-badge runtime">\s*(\d+) min', page_html):
        row["runtime_min"] = int(m[1])
    for key, site in (("imdb", "imdb"), ("tmdb", "tmdb")):
        m = re.search(rf'class="meta-badge {site}"[^>]*>\s*{key.upper() if key != "imdb" else "IMDb"}\s+([\d.]+)'
                      r'(?:\s*·\s*(\d+) hodnocení)?', page_html)
        if m:
            row[f"{key}_rating"] = float(m[1])
            row["imdb_votes" if key == "imdb" else "tmdb_vote_count"] = int(m[2]) if m[2] else None
    m = re.search(r'class="meta-badge csfd"[^>]*>\s*(?:ČSFD|CSFD|ČSFD)\s+(\d+)(?:\s*%)?(?:\s*·\s*(\d+) hodnocení)?', page_html)
    if m:
        row["csfd_rating"] = int(m[1])
        row["csfd_rating_count"] = int(m[2]) if m[2] else None
    return row


def rating_score(row: dict) -> tuple[str | None, float | None, int, float]:
    if row.get("imdb_rating") is not None:
        source, rating, votes = "imdb", float(row["imdb_rating"]), int(row.get("imdb_votes") or 0)
    elif row.get("csfd_rating") is not None:
        source, rating, votes = "csfd", float(row["csfd_rating"]) / 10.0, int(row.get("csfd_rating_count") or 0)
    elif row.get("tmdb_rating") is not None:
        source, rating, votes = "tmdb", float(row["tmdb_rating"]), int(row.get("tmdb_vote_count") or 0)
    else:
        return None, None, 0, 0.0
    prior_rating, prior_votes = RATING_PRIORS[source]
    return source, rating, votes, round((votes * rating + prior_votes * prior_rating) / (votes + prior_votes), 6)


def provisional_id(slug: str, taken: set[int]) -> int:
    candidate = PROVISIONAL_ID_BASE + zlib.crc32(slug.encode()) % 90_000_000
    while candidate in taken:
        candidate += 1
    return candidate


def complete_row(row: dict, taken: set[int], ranked_scores: list[float]) -> dict:
    source, rating, votes, score = rating_score(row)
    titles = []
    for value in (row.get("title"), row.get("original_title")):
        if value and value.casefold() not in {t.casefold() for t in titles}:
            titles.append(value)
    rank = 1 + sum(1 for s in ranked_scores if s > score)
    return {"cr_film_id": provisional_id(row["cr_slug"], taken), **row, "search_titles": titles,
            "rating_source": source, "rating_value": rating, "rating_votes": votes,
            "priority_score": score, "priority_rank": rank}


def write_rows(path: Path, rows: list[dict]) -> None:
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    os.close(fd)
    try:
        with open(name, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as packed, \
                io.TextIOWrapper(packed, encoding="utf-8") as out:
            for row in rows:
                out.write(json.dumps(row, ensure_ascii=False) + "\n")
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def sync_catalog(root: Path, session=None, *, limit: int = 400, gap: float = 0.15, clock_sleep=time.sleep) -> dict:
    """Append films that the public site lists but the backlog lacks."""
    path = root / "backlog/films.jsonl.gz"
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        rows = [json.loads(line) for line in handle if line.strip()]
    session = session or requests.Session()
    session.headers.setdefault("User-Agent", USER_AGENT)
    known = {row["cr_slug"] for row in rows}
    first = session.get(LISTING_URL, params={"strana": 1}, timeout=30)
    first.raise_for_status()
    pages = last_page(first.text)
    on_site = listing_slugs(first.text)
    for number in range(2, pages + 1):
        clock_sleep(gap)
        response = session.get(LISTING_URL, params={"strana": number}, timeout=30)
        response.raise_for_status()
        on_site.extend(listing_slugs(response.text))
    on_site = list(dict.fromkeys(on_site))
    # A truncated crawl must never be mistaken for a complete catalog.
    if pages >= 5 and len(on_site) < pages * 10:
        raise RuntimeError(f"Listing crawl looks incomplete: {len(on_site)} films on {pages} pages")
    missing = [slug for slug in on_site if slug not in known]
    taken = {row["cr_film_id"] for row in rows}
    scores = [row.get("priority_score") or 0.0 for row in rows]
    added = 0
    for slug in missing[:limit]:
        clock_sleep(gap)
        response = session.get(f"{LISTING_URL}/{slug}/", timeout=30)
        if response.status_code != 200:
            continue
        parsed = parse_film_page(response.text, slug)
        if not parsed:
            continue
        row = complete_row(parsed, taken, scores)
        taken.add(row["cr_film_id"])
        scores.append(row["priority_score"])
        rows.append(row)
        added += 1
    if added:
        write_rows(path, rows)
    return {"site_films": len(on_site), "catalog_before": len(known), "missing": len(missing),
            "added": added, "catalog_after": len(rows)}
