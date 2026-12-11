"""Read-only audit of videos the target still reports as processing."""
from __future__ import annotations

from collections import Counter
import json
from pathlib import Path
import re
import time

import requests
from bs4 import BeautifulSoup

from marketa_sync.media.prehrajto import BASE_URL, PROCESSING_SUFFIX_RE, film_name_identity

PAGE_KEY = "uploadedVideoListing-visualPaginator-page"
STUCK = ("target_processing",)


def parse_listing(html: str) -> dict[str, dict]:
    """Map video id to its visible name, processing flag and a text excerpt."""
    videos: dict[str, dict] = {}
    soup = BeautifulSoup(html, "html.parser")
    for heading in soup.find_all(id=re.compile(r"^snippet-uploadedVideoListing-videoName-\d+$")):
        video_id = heading["id"].rsplit("-", 1)[-1]
        visible = heading.get_text(" ", strip=True)
        block = heading.find_parent(id=re.compile(r"^snippet-uploadedVideoListing-video-\d+$"))
        text = block.get_text(" ", strip=True) if block is not None else visible
        videos[video_id] = {
            "name": PROCESSING_SUFFIX_RE.sub("", visible).strip(),
            "processing": bool(PROCESSING_SUFFIX_RE.search(visible)),
            "excerpt": re.sub(r"\s+", " ", text)[:160],
        }
    return videos


def last_page(html: str) -> int:
    pages = [int(n) for n in re.findall(PAGE_KEY + r"=(\d+)", html)]
    return max(pages, default=1)


def crawl_listing(session, *, max_pages: int = 3000, sleep=time.sleep,
                  skipped: list | None = None) -> dict[str, dict]:
    videos: dict[str, dict] = {}
    skipped = [] if skipped is None else skipped
    page = 1
    while page <= max_pages:
        params = {PAGE_KEY: str(page)} if page > 1 else {}
        html = None
        for attempt in range(4):
            try:
                response = session.get(BASE_URL + "/profil/nahrana-videa", params=params, timeout=60)
                response.raise_for_status()
                html = response.text
                break
            except requests.RequestException:
                sleep(5 * (attempt + 1))
        if html is None:
            # A page the target cannot serve must not abort the whole audit.
            skipped.append(page)
            page += 1
            if len(skipped) > 20:
                break
            continue
        found = parse_listing(html)
        if not found:
            break
        fresh = {key: value for key, value in found.items() if key not in videos}
        videos.update(fresh)
        if not fresh:
            break
        page += 1
    return videos


def classify(root: Path, videos: dict[str, dict]) -> dict:
    """Compare listing with the state of every film waiting in target_processing."""
    by_name: dict[str, list[str]] = {}
    for video_id, item in videos.items():
        by_name.setdefault(film_name_identity(item["name"]), []).append(video_id)
    result: dict = {"listing_videos": len(videos),
                    "listing_processing": sum(item["processing"] for item in videos.values()),
                    "variants": {}}
    samples: dict[str, list] = {}
    for variant in ("cz", "en", "en_plain"):
        path = root / "variants" / variant / "state/sync.json"
        if not path.exists():
            continue
        films = json.loads(path.read_text(encoding="utf-8")).get("films", {})
        counts: Counter = Counter()
        for film_id, row in films.items():
            attempts = row.get("attempts") or []
            if row.get("upload") or not attempts or attempts[-1].get("status") not in STUCK:
                continue
            video_id = str(attempts[-1].get("target_video_id") or "")
            wanted = ((row.get("last_plan") or {}).get("display_name")
                      or (row.get("upload") or {}).get("display_name") or "")
            item = videos.get(video_id)
            if item is None:
                kind = "id_missing_from_listing"
                twins = by_name.get(film_name_identity(wanted), []) if wanted else []
                if twins:
                    kind = "id_missing_but_same_name_exists"
            elif item["processing"]:
                kind = "listing_says_processing"
            elif film_name_identity(item["name"]) == film_name_identity(wanted):
                kind = "listing_complete_same_name"
            else:
                kind = "listing_complete_other_name"
            counts[kind] += 1
            if len(samples.setdefault(f"{variant}:{kind}", [])) < 4:
                samples[f"{variant}:{kind}"].append({
                    "film": film_id, "video": video_id, "wanted": wanted,
                    "listing": item and {"name": item["name"], "excerpt": item["excerpt"]},
                })
        result["variants"][variant] = dict(counts)
    result["samples"] = samples
    return result


def block_actions(html: str, limit: int = 2) -> list[dict]:
    """Describe the controls of the first listing rows without leaking tokens."""
    soup = BeautifulSoup(html, "html.parser")
    rows = []
    for block in soup.find_all(id=re.compile(r"^snippet-uploadedVideoListing-video-\d+$"))[:limit]:
        found = []
        for tag in block.find_all(True):
            for attr in ("href", "action", "data-href", "data-url", "data-confirm", "data-naja"):
                value = tag.get(attr)
                if value:
                    found.append({"tag": tag.name, attr: re.sub(r"(token|signal|key)[^&\"']*", r"\1=*", str(value))[:220],
                                  "text": tag.get_text(" ", strip=True)[:40]})
        rows.append(found)
    return rows
