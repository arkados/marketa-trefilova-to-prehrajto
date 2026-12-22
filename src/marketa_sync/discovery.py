"""Select English or original audio, preferring verified Czech subtitles."""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import time
import threading

from bs4 import BeautifulSoup
import requests

from marketa_sync.media.language import AudioSampleTimeout, LanguageDetectionError
from marketa_sync.media.fastshare import FastShareSource, detail_url, file_id
from marketa_sync.media.media_auth import input_options
from marketa_sync.media.matching import (RUNTIME_TOLERANCE, YEAR_RE, MatchResult, classify_candidate, compact_title,
                                         normalize_title, unexplained_tokens)
from marketa_sync.runtime_reference import RuntimeReference
from marketa_sync.film_review import near_miss_row, runtime_plausible
from marketa_sync.media.models import Candidate, Film, LanguageTier, MatchTier
from marketa_sync.media.ranking import quality_acceptable, resolution_rank
from marketa_sync.media.sdilej import SdilejProvider, SdilejError, PremiumRequiredError, SourceUnavailable, parse_detail_html, slugify
from marketa_sync.media.subtitle_media import choose_stream, run_media, SubtitleUnavailable, is_czech, TEXT_CODECS
from marketa_sync.media.subtitle_backfill import atomic_write
from .subtitle_visual import inspect_burned_in, VISUAL_POLICY
from .naming import with_resolution
from .media.models import SINGLE_SOURCE_POLICY

LEGACY_POLICY = "english-subtitles-first-v1"
POLICY = "original-subtitles-first-v2"

# TV releases sometimes insert a dotted genre and country list or a country name before the year.
EDITION_LABEL = re.compile(
    r"(?:(?:\s*[-–—]\s*|\s+)(?:(?:drama|thriller|krimi|komedie|horor|romant)\.){1,3}"
    r"(?:(?:us|usa|gb|uk|fr|it|de|srn|ca|kan)\.){1,3}|\s+(?:velk[áa]\s+)?brit[áa]nie)\s*$", re.I,
)
EDITION_TRACK_SUFFIX = re.compile(
    r"[ ._-]+(?:web[ ._-]?dl|webrip|bluray|bdrip|dvdrip|hdtv)"
    r"(?:[ ._-]+(?:cs|cz|sk|en|eng|fr|fra|fre|de|ger|it|ita|ru|rus|pl|pol)){1,3}[ ._-]*$", re.I,
)
EDITION_SUBTITLE_SUFFIX = re.compile(
    r"[ ._-]+(?:en|eng|ru|rus)\s*\(\s*vlo[zž]en[ée]\s+(?:(?:cs|cz|sk)\s+)?titulky\s*\)\s*$",
    re.I,
)
EDITION_GENRES = r"komedie|drama|thriller|krimi|horor"
# Some uploads replace the last title word with an ellipsis before a dubbing and genre tag.
EDITION_TRUNCATED_DUB_SUFFIX = re.compile(
    rf"(?:\.{{3}}|…)[ .,_-]+(?:cs|cz|sk)[ ._-]*dab(?:ing)?[ .,_-]+"
    rf"(?:{EDITION_GENRES})[ .,_-]*$", re.I,
)
EDITION_RELEASE_GENRES = rf"(?:{EDITION_GENRES}|fantasy|mysteriózní|western)"
# An export can place dubbing, genre and country labels before the release year.
EDITION_DUB_GENRE_COUNTRY_SUFFIX = re.compile(
    rf"[ .,_-]+(?:cs|cz|sk)[ ._-]*dab(?:ing)?[ .,_-]+"
    rf"{EDITION_RELEASE_GENRES}[ .,_-]+"
    r"(?:[čc]esko|[čc]esk[áa][ ._-]+republika|slovensko|n[ěe]mecko|usa|francie|it[áa]lie|"
    r"(?:velk[áa][ ._-]+)?brit[áa]nie)[ .,_-]*$", re.I,
)
# Compact filenames need at least two genre labels to distinguish metadata from title words.
EDITION_GENRE_SUFFIX = re.compile(
    rf"(?:\s+[-–—]\s+{EDITION_RELEASE_GENRES}(?:\s+{EDITION_RELEASE_GENRES}){{0,2}}"
    rf"|[._-]{EDITION_RELEASE_GENRES}(?:[._-]{EDITION_RELEASE_GENRES}){{1,2}})[ ._-]*$", re.I,
)
# Before a documented year, subtitle labels can follow an encode tag or precede a genre label.
EDITION_SUBTITLE_METADATA_SUFFIX = re.compile(
    r"[ ._-]+(?:(?:web[ ._-]?(?:dl|rip)|bluray|bdrip|dvdrip|hdtv)[ ._-]+"
    r"(?:(?:full[ ._-]?)?hd|(?:480|576|720|1080|2160)p)[ ._-]+)?"
    r"(?:cs|cz|sk)[ ._-]+(?:titulky|tit\.?[ ._-]*v[ ._-]+obraze)"
    r"(?:[ ._-]+hororov[ýy][ ._-]+thriller)?[ ._-]*$", re.I,
)
EDITION_GENRE_PREFIX = re.compile(rf"^\s*[-–—]\s*(?:{EDITION_GENRES})\s+", re.I)
# Some filenames put a comma-separated cast list and the release year in the same parentheses.
EDITION_CAST_NAME = r"(?:[^\W\d_]+|(?:[^\W\d_]\.){1,4})(?:[ _'’-]+[^\W\d_]+)+"
EDITION_CAST_GROUP = re.compile(
    rf"\s*\(\s*(?:{EDITION_CAST_NAME}\s*,\s*){{1,5}}"
    rf"{EDITION_CAST_NAME}\s*[-–—]\s*(?P<year>\d{{4}})"
    rf"(?:[ ._-]+(?:{EDITION_GENRES}|ak[cč]n[íi]|romantick[ýy]|rodinn[ýy]|sci[ ._-]*fi)){{1,4}}"
    r"(?:[ ._-]+(?:hdrip|hdtv|bdrip|webrip|dvdrip))?"
    r"(?:[ ._-]+(?:480|576|720|1080|2160)p)?[ ._-]*\)", re.I,
)
PARENTHETICAL_EDITION_ALIASES = re.compile(r"^(.+?)\s*\(\s*([^()]+?)\s*$")
YEAR_FIRST_EDITION_TITLE = re.compile(rf"^\s*[-–—]\s*(.+?)\s+[-–—]\s+(?:{EDITION_GENRES})\b", re.I)
ATTRIBUTED_EDITION_PREFIX = re.compile(r"^(.+?)\s+[-–—]\s+\(\s*$")
ATTRIBUTED_EDITION_TAIL = re.compile(r"^\s*\)\s+(.+)$")
UNDATED_DISC_SUFFIX = re.compile(
    r"[ ._-]+\d{5,8}[ ._-]+vost[a-z]{2}[ ._-]+dvdrip"
    r"(?:[ ._-]+[a-z][a-z-]+\.(?:com|net|org|ws))?"
    r"[ ._-]+(?:xvid|x264|x265)\.(?:avi|mkv|mp4)$", re.I,
)
EDITION_PART = re.compile(
    r"\b(?:(?:part|cast|dil)\s*(?:\d+|i{1,3}|iv|v)|\d+\s*(?:cast|dil))\b"
)

LANGUAGE_CODES = {
    "eng": "en", "english": "en", "ces": "cs", "cze": "cs", "cz": "cs",
    "jpn": "ja", "kor": "ko", "zho": "zh", "chi": "zh", "cmn": "zh",
    "deu": "de", "ger": "de", "fra": "fr", "fre": "fr", "ita": "it",
    "spa": "es", "rus": "ru", "por": "pt", "hin": "hi", "ara": "ar", "tha": "th",
    "nld": "nl", "dut": "nl", "pol": "pl", "swe": "sv", "dan": "da",
    "nor": "no", "fin": "fi", "tur": "tr", "slk": "sk", "slo": "sk",
    "ind": "id", "indonesian": "id",
}



# A source that cannot be verified is not retried every hour: a single prepare
# worker spent most of its day re-sampling the same ~200 files (up to 12 times
# a day each) while verified sources, one or two an hour, starved the uploader.
# The delay doubles with every consecutive failure of the same source; a
# transient fault (timeout, network, source error) stays shorter than a verdict
# about the file itself (no speech, undecidable audio).
TRANSIENT_RETRY = (timedelta(hours=1), timedelta(hours=12))
VERDICT_RETRY = (timedelta(hours=6), timedelta(hours=48))


def failed_verification_record(previous: dict | None, original_language, error: Exception) -> dict:
    failures = int((previous or {}).get("failures") or bool((previous or {}).get("error"))) + 1
    transient = not isinstance(error, LanguageDetectionError) or isinstance(error, AudioSampleTimeout)
    base, cap = TRANSIENT_RETRY if transient else VERDICT_RETRY
    delay = min(base * 2 ** min(failures - 1, 6), cap)
    return {"policy": POLICY, "original_language": original_language, "error": type(error).__name__,
            "failures": failures, "retry_after": (datetime.now(timezone.utc) + delay).isoformat()}

def edition_title_key(title: str) -> tuple[str, tuple[str, ...]]:
    # The release year is outside this prefix. Any years here belong to the title.
    return compact_title(title), tuple(YEAR_RE.findall(title))


def conflicting_edition_title_year(title: str, aliases, edition: dict) -> bool:
    release_year = re.search(rf"(?<!\d){edition['release_year']}(?!\d)", title)
    if not release_year:
        return False
    name, title_years = edition_title_key(title[:release_year.start()])
    if not title_years:
        return False
    keys = map(edition_title_key, (*aliases, *edition.get("search_titles", ())))
    expected = {years for alias, years in keys if alias == name and years}
    return bool(expected and title_years not in expected)


def numbered_edition_title(title: str, aliases, edition: dict) -> bool:
    release_aliases = edition.get("search_titles", ())
    if not release_aliases:
        return False
    release_year = re.search(rf"(?<!\d){edition['release_year']}(?!\d)", title)
    if not release_year:
        return False
    prefix = normalize_title(title[:release_year.start()])
    if any(compact_title(prefix) == compact_title(alias) for alias in (*aliases, *release_aliases)):
        return False
    # Fuzzy matching can accept the preceding installment when a release
    # alias differs only by a final number. Require the documented number.
    suffix = re.compile(r" [1-9][0-9]?$")
    stem = suffix.sub("", prefix)
    for alias in release_aliases:
        name = normalize_title(alias)
        alias_stem = suffix.sub("", name)
        if (stem != prefix or alias_stem != name) and compact_title(stem) == compact_title(alias_stem):
            return True
    return False


def audio_language(value: str | None) -> str:
    value = (value or "").lower().split("-")[0]
    return LANGUAGE_CODES.get(value, value)


def allowed_audio(candidate: Candidate) -> bool:
    original = candidate.match_evidence.get("marketa", {}).get("original_language")
    return bool(candidate.audio_language and candidate.audio_language == (original or "en")
                and candidate.audio_language != "cs")


def has_subtitles(candidate: Candidate) -> bool:
    return candidate.match_evidence.get("marketa", {}).get("czech_subtitles") is True


def bitmap_subtitles(candidate: Candidate) -> bool:
    evidence = candidate.match_evidence.get("marketa", {})
    if evidence.get("subtitle_method") == "burned_in_ocr_verified":
        return False
    codec = evidence.get("subtitle_codec")
    return (evidence.get("subtitle_method") == "original_embedded_bitmap"
            or bool(codec and codec not in TEXT_CODECS and evidence.get("subtitle_attachable") is False))


def choose_english(candidates: list[Candidate], variant=None) -> Candidate | None:
    acceptable = [c for c in candidates if allowed_audio(c)
                  and c.match_tier in {MatchTier.STRONG, MatchTier.SOLID}
                  and quality_acceptable(c)
                  and (variant is None or has_subtitles(c) == (variant == "en"))]
    if len(acceptable) < 2:
        return next(iter(acceptable), None)
    return min(acceptable, key=lambda c: (
        not has_subtitles(c) if variant is None else False,
        -resolution_rank(c.width, c.height),
        c.size_bytes or 0, c.source_id,
    ), default=None)


def probe_original(url: str) -> dict:
    payload = json.loads(run_media([
        "ffprobe", "-v", "error", "-rw_timeout", "20000000",
        "-show_streams", "-show_format", "-of", "json", *input_options(url), url,
    ], 90))
    if not any(s.get("codec_type") == "video" for s in payload.get("streams", [])):
        raise SdilejError("Original video stream could not be verified")
    return payload


class EnglishProvider(SdilejProvider):
    # FilmReview of the manual lookup queue; None keeps the plain matcher.
    review = None
    # True when every word of a query must occur in a listed file name, so the
    # files of "Title 2010" or "Title eng" are a subset of those of "Title".
    conjunctive_search = False

    def __init__(self, *args, english_titles: dict[int, str], probe=probe_original, cache_path=None,
                 visual_inspector=None, visual_report_path=None, czech_audio=False, editions=None, runtime_reference=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.runtime_reference = runtime_reference or RuntimeReference()
        self.english_titles = english_titles
        self.editions = editions or {}
        self.probe_original = probe
        self.visual_inspector = visual_inspector or inspect_burned_in
        self.visual_report_path = visual_report_path
        self.visual_results = json.loads(visual_report_path.read_text()) if visual_report_path and visual_report_path.exists() else {}
        self.checkpoint_lock = threading.RLock()
        self.cache_path = cache_path
        self.cache = json.loads(cache_path.read_text()) if cache_path and cache_path.exists() else {}
        self.czech_audio = czech_audio
        self.excluded_sources = set()

    def record_visual(self, film, candidate, evidence):
        if self.visual_report_path:
            # Keep the latest inspection per film; a full candidate history
            # would make this checkpoint grow beyond repository file limits.
            self.visual_results[str(film.cr_film_id)] = {
                "cr_film_id": film.cr_film_id, "source_id": candidate.source_id,
                "checked_at": datetime.now(timezone.utc).isoformat(), **evidence}
            with self.checkpoint_lock:
                atomic_write(self.visual_report_path, json.dumps(self.visual_results, sort_keys=True, indent=2) + "\n")

    def _documented_editions(self, film: Film) -> list[dict]:
        return [edition for edition in self.editions.get(str(film.cr_film_id), [])
                if edition["catalog_year"] == film.year]

    def _match(self, film: Film, title: str, duration_sec: int | None):
        aliases = dict.fromkeys(alias for alias in (
            self.english_titles[film.cr_film_id], film.original_title, film.title,
        ) if alias and normalize_title(alias))
        if not aliases:
            raise SdilejError("No searchable database title")
        matches = [classify_candidate(replace(film, title=alias, original_title=None),
                                      title, duration_sec=duration_sec,
                                      known_aliases=tuple(aliases)) for alias in aliases]
        tiers = {MatchTier.REJECT: 0, MatchTier.AMBIGUOUS: 1, MatchTier.SOLID: 2, MatchTier.STRONG: 3}
        best = max(matches, key=lambda match: (tiers[match.tier], match.score))
        if best.reason == "tv_episode":
            return best
        editions = self._documented_editions(film)
        if editions:
            years = {edition["release_year"] for edition in editions}
            if any(int(year[0]) in years and EDITION_PART.search(normalize_title(title[year.end():]))
                   for year in YEAR_RE.finditer(title)):
                reason = best.reason if best.tier is MatchTier.REJECT else "partial_release"
                return replace(best, tier=MatchTier.REJECT, reason=reason)
        # A visible truncation can also hide a different film or sequel. Require its
        # exact prefix to be a known name for the documented release.
        for year in YEAR_RE.finditer(title) if editions else ():
            truncated = EDITION_TRUNCATED_DUB_SUFFIX.search(title[:year.start()])
            if truncated:
                accepted_titles = (*aliases, *(alias for edition in editions
                                                if edition["release_year"] == int(year[0])
                                                for alias in edition.get("search_titles", ())))
                if edition_title_key(title[:truncated.start()]) not in map(edition_title_key, accepted_titles):
                    return replace(best, tier=MatchTier.REJECT, reason="unexpected_title_extension")
        if any(numbered_edition_title(title, aliases, edition) for edition in editions):
            return replace(best, tier=MatchTier.REJECT, reason="unexpected_title_extension")
        catalog_seconds = (film.runtime_min or 0) * 60
        different_runtime = (duration_sec and catalog_seconds
                             and abs(duration_sec - catalog_seconds) > catalog_seconds * RUNTIME_TOLERANCE)
        needs_edition = (best.reason in {"wrong_runtime", "wrong_year"}
                         or best.evidence.get("short_cut")
                         or (best.tier is MatchTier.SOLID and different_runtime))
        if (best.tier in {MatchTier.STRONG, MatchTier.SOLID} and not best.evidence.get("short_cut")
                and any(conflicting_edition_title_year(title, aliases, edition) for edition in editions)):
            return replace(best, tier=MatchTier.REJECT, reason="wrong_title_year")
        if not duration_sec or (best.tier in {MatchTier.STRONG, MatchTier.SOLID} and not needs_edition):
            return best
        # A wrong catalogue length must not hide the right film: compare with an
        # independent length (TMDB / Wikidata) when the catalogue one fails.
        if best.reason == "wrong_runtime" and film.runtime_min:
            references = self.runtime_reference(film)
            for reference in references if isinstance(references, tuple) else (references,):
                if not reference or reference == film.runtime_min:
                    continue
                checked = max((classify_candidate(replace(film, title=alias, original_title=None, runtime_min=reference),
                                                  title, duration_sec=duration_sec, known_aliases=tuple(aliases))
                               for alias in aliases), key=lambda m: (tiers[m.tier], m.score))
                # Only a file that is just the film's name (no sequel number, no subtitle).
                if (checked.tier in {MatchTier.STRONG, MatchTier.SOLID}
                        and not unexplained_tokens(title, list(aliases))):
                    return replace(checked, evidence={**checked.evidence, "runtime_reference_min": reference,
                                                      "catalogue_runtime_min": film.runtime_min})
        for edition in editions:
            release_aliases = edition.get("search_titles", ())
            match_aliases = (*aliases, *release_aliases) if needs_edition else release_aliases
            minutes = edition["runtime_min"]
            year = edition["release_year"]
            if not match_aliases or abs(duration_sec / 60 - minutes) > minutes * RUNTIME_TOLERANCE:
                continue
            release_year = re.search(rf"(?<!\d){year}(?!\d)", title)
            if not release_year:
                # Only a documented edition with a recognizable disc-release
                # suffix can supply the duration for a filename without a year.
                if edition.get("allow_undated_disc") and not YEAR_RE.search(title):
                    disc_title = UNDATED_DISC_SUFFIX.sub("", title)
                    for alias in match_aliases:
                        if disc_title != title and edition_title_key(alias) == edition_title_key(disc_title):
                            documented = replace(film, title=alias, original_title=None, year=year, runtime_min=minutes)
                            match = classify_candidate(documented, disc_title, duration_sec=duration_sec)
                            if match.tier is MatchTier.SOLID:
                                return replace(match, evidence={**match.evidence,
                                                                "edition_reference": edition["reference"]})
                continue
            title_prefix = title[:release_year.start()]
            # Trim the same suffix before looking for a single title or a pair of aliases.
            # Keep the original tail after the year for the regular identity checks.
            attribution = ATTRIBUTED_EDITION_PREFIX.fullmatch(title_prefix)
            attributed_title = None
            if (attribution and edition.get("director") and len(YEAR_RE.findall(title)) == 1
                    and normalize_title(attribution[1]) == normalize_title(edition["director"])):
                tail = ATTRIBUTED_EDITION_TAIL.fullmatch(title[release_year.end():])
                if tail:
                    attributed_title = edition_title_key(tail[1])
            title_prefix = EDITION_SUBTITLE_METADATA_SUFFIX.sub(" ", title_prefix)
            year_first = YEAR_FIRST_EDITION_TITLE.match(title[release_year.end():]) if not title_prefix.strip() else None
            if year_first and EDITION_PART.search(normalize_title(title[release_year.end():])):
                return replace(best, tier=MatchTier.REJECT, reason="partial_release")
            without_genre = EDITION_GENRE_PREFIX.sub("", title_prefix)
            unbracketed = re.sub(r"\([^)]*\)", lambda group: group[0] if YEAR_RE.search(group[0]) else "",
                                 without_genre)
            without_tracks = EDITION_TRACK_SUFFIX.sub("", unbracketed.rstrip(" (["))
            without_subtitle_label = EDITION_SUBTITLE_SUFFIX.sub("", without_genre)
            public_titles = {edition_title_key(prefix) for prefix in
                             (title_prefix, without_genre, unbracketed, without_tracks,
                              without_subtitle_label)}
            cast_group = EDITION_CAST_GROUP.search(title)
            cast_title = None
            if (cast_group and cast_group.start("year") == release_year.start()
                    and len(YEAR_RE.findall(title)) == 1):
                if EDITION_PART.search(normalize_title(title[cast_group.end():])):
                    return replace(best, tier=MatchTier.REJECT, reason="partial_release")
                cast_title = edition_title_key(title[:cast_group.start()])
                public_titles.add(cast_title)
            if year_first:
                public_titles.add(edition_title_key(year_first[1]))
            if attributed_title:
                public_titles.add(attributed_title)
            label = EDITION_LABEL.search(title_prefix)
            if label and len(YEAR_RE.findall(title)) == 1:
                public_titles.add(edition_title_key(title_prefix[:label.start()]))
            genre_suffix = (EDITION_DUB_GENRE_COUNTRY_SUFFIX.search(title_prefix)
                            or EDITION_GENRE_SUFFIX.search(title_prefix))
            genre_title = None
            if genre_suffix and len(YEAR_RE.findall(title)) == 1:
                genre_title = edition_title_key(title_prefix[:genre_suffix.start()])
                public_titles.add(genre_title)
            # FastShare can show multiple complete aliases separated by an escaped slash.
            known_titles = {edition_title_key(alias) for alias in (*aliases, *release_aliases)}
            alias_pieces = {edition_title_key(part) for part in re.split(r"\s+(?:/|%2f)\s+", title_prefix, flags=re.I)}
            paired_aliases = len(alias_pieces) > 1 and alias_pieces <= known_titles
            parenthetical = PARENTHETICAL_EDITION_ALIASES.fullmatch(title_prefix)
            if parenthetical and re.match(r"\s*\)", title[release_year.end():]):
                outer, inner = parenthetical.groups()
                # A catalogue alias can be filed under its noun, with the article after a comma.
                name, comma, article = inner.rpartition(",")
                inner_variants = [inner]
                if comma and article.strip().casefold() in {"a", "an", "the"}:
                    inner_variants.append(f"{article.strip()} {name.strip()}")
                outer_key = edition_title_key(outer)
                for inner_title in inner_variants:
                    pair = {outer_key, edition_title_key(inner_title)}
                    if len(pair) == 2 and pair <= known_titles:
                        alias_pieces, paired_aliases = pair, True
                        break
            if not paired_aliases:
                # Release filenames can join two complete aliases with dots or whitespace.
                for separator in re.finditer(r"[-_.–—]|\s+", title_prefix):
                    pair = {edition_title_key(title_prefix[:separator.start()]),
                            edition_title_key(title_prefix[separator.end():])}
                    if len(pair) == 2 and pair <= known_titles:
                        alias_pieces, paired_aliases = pair, True
                        break
            for alias in match_aliases:
                alias_key = edition_title_key(alias)
                if alias_key not in public_titles and not (paired_aliases and alias_key in alias_pieces):
                    continue
                documented = replace(film, title=alias, original_title=None,
                                     year=year, runtime_min=minutes)
                if year_first or alias_key == attributed_title:
                    edition_title = f"{alias} ({year})"
                elif alias_key == cast_title:
                    edition_title = f"{alias} ({year})" + title[cast_group.end():]
                else:
                    edition_prefix = f"{alias} " if paired_aliases or alias_key == genre_title else without_genre
                    edition_title = edition_prefix + title[release_year.start():]
                match = classify_candidate(documented, edition_title, duration_sec=duration_sec)
                if match.tier is MatchTier.STRONG and match.evidence["title_contains_alias"]:
                    evidence = {**match.evidence, "edition_reference": edition["reference"]}
                    if label:
                        evidence["edition_label"] = True
                    return replace(match, evidence=evidence)
        return best

    def detail_page(self, candidate: Candidate, *, session=None):
        """Sdílej detail HTML (for page tracks) and its download details."""
        html = (self._get(candidate.url, session=session) if session is not None
                else self._get(candidate.url)).text
        return html, parse_detail_html(html, candidate)

    def verify_english(self, film: Film, candidate: Candidate) -> Candidate | None:
        html, detail = self.detail_page(candidate)
        payload = self.probe_original(detail.download_url)
        audio = [s for s in payload["streams"] if s.get("codec_type") == "audio"]
        if not audio:
            return None
        # Verify the first/default audio that the relayed file actually plays;
        # a secondary original track cannot prove the default audio language.
        defaults = [s for s in audio if s.get("disposition", {}).get("default")]
        languages = {"cs"} if self.czech_audio else {film.original_language or "en"}
        if not self.czech_audio and languages == {"cs"}:
            return None
        for stream in [audio[0], *defaults]:
            language = audio_language(stream.get("tags", {}).get("language"))
            if language and language not in languages | {"und"}:
                return None
        video = next(s for s in payload["streams"] if s.get("codec_type") == "video")
        detail.width, detail.height = int(video["width"]), int(video["height"])
        detail.video_codec = {"hevc": "h265", "avc": "h264"}.get(video.get("codec_name"), video.get("codec_name"))
        detail.duration_sec = int(float(payload.get("format", {}).get("duration") or detail.duration_sec or 0))
        detail.size_bytes = int(payload.get("format", {}).get("size") or detail.size_bytes or 0)
        if candidate.match_evidence.get("verify_search_runtime"):
            print(f"source_search_duration_checked film={film.cr_film_id} source={candidate.source_id} "
                  f"indexed_seconds={candidate.duration_sec} original_seconds={detail.duration_sec}", flush=True)
        match = self._match(film, detail.title, detail.duration_sec)
        if candidate.match_evidence.get("manual_review"):
            # Reviewed IDs usually need only a broad runtime check. A source
            # admitted because of a suspect index length must still match the
            # actual runtime under the same limits as an automatic result.
            if not candidate.match_evidence.get("verify_search_runtime"):
                # A wrong catalogue length must not reject a file which
                # the matcher accepts on an independent length.
                if (not runtime_plausible(film.runtime_min, detail.duration_sec)
                        and not (detail.duration_sec and match.tier in {MatchTier.STRONG, MatchTier.SOLID})):
                    return None
                match = replace(match, tier=MatchTier.SOLID, score=max(match.score, 0.9))
            match = replace(match, evidence={**match.evidence, "manual_review": True})
        detail.match_tier, detail.match_evidence = match.tier, match.evidence
        if match.tier not in {MatchTier.STRONG, MatchTier.SOLID} or not quality_acceptable(detail):
            return None
        # Sample the original that will be relayed, not a possibly different preview.
        language, probability = self.language_detector.detect_consensus(
            detail.download_url, detail.duration_sec, preferred_language=next(iter(languages)))
        if probability < self.minimum_language_probability:
            raise LanguageDetectionError("Original audio language is uncertain")
        if language not in languages:
            return None
        detail.audio_language, detail.language_probability = language, probability
        detail.language_tier = LanguageTier.CZECH_AUDIO if self.czech_audio else LanguageTier.FOREIGN_AUDIO
        detail.language_evidence = "whisper_original_multisample"
        if self.czech_audio:
            detail.match_evidence["marketa"] = {"policy": POLICY, "original_language": film.original_language}
            return detail
        subtitles = [s for s in payload["streams"] if s.get("codec_type") == "subtitle"]
        full_czech = [s for s in subtitles if is_czech(s.get("tags", {}).get("language", ""))
                      and not s.get("disposition", {}).get("forced")
                      and not re.search(r"forced|vynucen|commentary|komentář", s.get("tags", {}).get("title", ""), re.I)]
        try:
            stream = choose_stream(subtitles)
            evidence = {"czech_subtitles": True, "subtitle_stream_index": stream["index"],
                        "subtitle_codec": stream["codec_name"], "subtitle_attachable": True,
                        "subtitle_method": "original_embedded_text"}
        except SubtitleUnavailable:
            evidence = {"czech_subtitles": False, "subtitle_attachable": False}
            if full_czech:
                evidence.update(subtitle_stream_index=full_czech[0]["index"],
                                subtitle_codec=full_czech[0].get("codec_name"),
                                source_czech_bitmap=True,
                                subtitle_method="original_embedded_bitmap")
        page_tracks = BeautifulSoup(html, "html.parser").select("video track[src]")
        if any(is_czech(t.get("srclang", "")) and t.get("kind", "subtitles") in {"subtitles", "captions"}
               and not re.search(r"forced|vynucen|commentary", t.get("label", ""), re.I)
               for t in page_tracks):
            evidence = {"czech_subtitles": True, "subtitle_method": "original_page_track", "subtitle_attachable": True}
        if not evidence["czech_subtitles"]:
            try:
                visual = self.visual_inspector(detail.download_url, detail.duration_sec,
                                               deadline=getattr(self, "discovery_deadline", None))
            except SubtitleUnavailable:
                self.record_visual(film, candidate, {"visual_policy": VISUAL_POLICY, "visual_status": "inspection_failed"})
                raise
            self.record_visual(film, candidate, visual)
            evidence.update(visual)
            if visual["visual_status"] == "czech_burned_in_verified":
                evidence.update(czech_subtitles=True, subtitle_method="burned_in_ocr_verified",
                                subtitle_attachable=False)
            elif (visual["visual_status"] == "uncertain" or (not evidence.get("source_czech_bitmap") and re.search(
                    r"\b(?:cz|ceske|české)[ ._-]*(?:tit|titulky|subs?)\b", detail.title, re.I))):
                # A filename hint or a failed visual check is not language proof.
                raise SubtitleUnavailable("burned_in_or_external_subtitles_require_review")
        # The active uploader refreshes manifests without reloading its code.
        # Keep new English sources readable by that runner; only non-English
        # originals require the expanded policy used by its successor.
        detail.match_evidence["marketa"] = {
            "policy": LEGACY_POLICY if language == "en" else POLICY,
            "original_language": film.original_language, **evidence,
        }
        return detail

    def _match_search_candidate(self, film: Film, candidate: Candidate) -> MatchResult:
        return self._match(film, candidate.title, candidate.duration_sec)

    def search_candidates(self, film: Film, deadline: float) -> list[Candidate]:
        self.discovery_deadline = deadline
        english_title = self.english_titles[film.cr_film_id]
        candidates = {}
        titles = dict.fromkeys(title for title in (english_title, film.original_title, film.title)
                               if title and slugify(title))
        # Each query carries the title it extends, so that a title the source
        # does not list at all is not searched again with extra words.
        queries = []
        editions = self._documented_editions(film)
        alternate_years = dict.fromkeys(edition["release_year"] for edition in editions
                                        if edition["release_year"] != film.year)
        for title in titles:
            if film.year:
                queries.append((f"{title} {film.year}", title))
            # The unqualified search can omit an edition that a year finds.
            queries.extend((f"{title} {year}", title) for year in alternate_years)
            queries.append((title, title))
        for edition in editions:
            release_year = edition["release_year"]
            for title in edition.get("search_titles", ()):
                queries.extend(((f"{title} {release_year}", title), (title, title)))
        if slugify(english_title):
            queries.extend((f"{english_title} {suffix}", english_title)
                           for suffix in ("en", "eng", "cz titulky", "cz tit"))
        seen_queries = set()
        unlisted_titles = set()
        listed_titles = set()
        near_misses = []
        review_aliases = [*titles, *(alias for edition in editions for alias in edition.get("search_titles", ()))]
        for query, base in queries:
            slug = slugify(query)
            if slug in seen_queries:
                continue
            seen_queries.add(slug)
            if self.conjunctive_search and slugify(base) in unlisted_titles and slug != slugify(base):
                continue
            if time.monotonic() >= deadline:
                raise SdilejError("English search incomplete; fallback deferred")
            found = self.search_by_quality(query)
            if found:
                listed_titles.add(slugify(base))
            elif slug == slugify(base) and slug not in listed_titles:
                unlisted_titles.add(slug)
            for candidate in found:
                if candidate.source_id in self.excluded_sources:
                    continue
                match = self._match_search_candidate(film, candidate)
                if match.tier in {MatchTier.STRONG, MatchTier.SOLID}:
                    candidates[candidate.source_id] = (candidate, match)
                # The matcher checks year and duration before ruling out similar
                # titles. Keep the review hints for files whose name supports the match.
                elif (self.review is not None and match.tier is MatchTier.REJECT
                      and match.score >= 0.85 and not unexplained_tokens(candidate.title, review_aliases)):
                    near_misses.append(near_miss_row(candidate, match))
        suggestion = self.review.suggestion(film.cr_film_id) if self.review is not None else None
        if suggestion:
            source, query = suggestion
            if source not in self.excluded_sources:
                # The reviewed file is taken by its exact ID: from the query that
                # lists it, else from its own detail page. The public index finds
                # some files the search API does not list.
                previous = candidates.get(source)
                found = next((c for c in self.search_by_quality(query) if c.source_id == source), None)
                if found is None:
                    found = previous[0] if previous else Candidate(
                        source_id=source, url=detail_url(file_id(source), slugify(query)),
                        title=query, filename=query, query=query,
                    )
                evidence = previous[1].evidence if previous else self._match_search_candidate(film, found).evidence
                candidates[source] = (found, MatchResult(
                    MatchTier.SOLID, 0.9, {**evidence, "manual_review": True, "review_query": query}))
        if self.review is not None:
            self.review.note_near_misses(film.cr_film_id, near_misses)
        return [replace(candidate, match_tier=match.tier, match_evidence={
            **candidate.match_evidence, **match.evidence,
        }) for candidate, match in candidates.values()]

    def discover_all(self, film: Film, candidates=None) -> list[Candidate]:
        deadline = time.monotonic() + self.discovery_timeout_seconds
        self.discovery_deadline = deadline
        if candidates is None:
            candidates = self.search_candidates(film, deadline)
        resolved = []
        incomplete = False
        # Candidates that stayed unverified (failed, backed off or out of time).
        unresolved = []
        cached = self.cache.setdefault(str(film.cr_film_id), {})
        # Visit unchecked candidates before retrying failures from a previous
        # run. A broken high-resolution file must not hide all later sources.
        ordered = list(candidates)
        if len(ordered) > 1:
            ordered.sort(key=lambda c: (
                not bool(cached.get(c.source_id, {}).get("candidate")),
                bool(cached.get(c.source_id, {}).get("error")),
                -resolution_rank(c.width, c.height), c.size_bytes or 0, c.source_id))
        for position, candidate in enumerate(ordered):
            if self.beaten(candidate, resolved):
                continue
            if time.monotonic() >= deadline:
                incomplete = True
                unresolved.extend(ordered[position:])
                break
            # Any unresolved candidate can contain Czech subtitles. Never treat a
            # timeout as evidence that the subtitle-free fallback is the best option.
            record = cached.get(candidate.source_id)
            current = record is not None and (
                record.get("policy") == POLICY and record.get("original_language") == film.original_language
                or record.get("policy") == LEGACY_POLICY and film.original_language in {None, "en"})
            if current and record.get("candidate"):
                evidence = record["candidate"].get("match_evidence", {}).get("marketa", {})
                needs_visual = (not evidence.get("czech_subtitles")
                                or bitmap_subtitles(Candidate.from_dict(record["candidate"])))
                if not self.czech_audio and needs_visual and evidence.get("visual_policy") != VISUAL_POLICY:
                    current = False
            if current and record.get("error") and record.get("retry_after", "") > datetime.now(timezone.utc).isoformat():
                incomplete = True
                unresolved.append(candidate)
                continue
            if current and candidate.match_evidence.get("manual_review") and not record.get("candidate"):
                current = False
            if current and "candidate" in record:
                verified = Candidate.from_dict(record["candidate"]) if record.get("candidate") else None
            else:
                try:
                    verified = self.verify_english(film, candidate)
                except PremiumRequiredError:
                    raise
                except SourceUnavailable:
                    # A removed file cannot outrank an available original.
                    cached.pop(candidate.source_id, None)
                    continue
                except SubtitleUnavailable as error:
                    if str(error) == "burned_in_or_external_subtitles_require_review":
                        # Deterministic: the file only claims Czech subtitles. It can
                        # never be selected, so it must not keep deferring the film.
                        cached[candidate.source_id] = {"policy": POLICY, "original_language": film.original_language,
                                                       "candidate": None}
                        self.save_cache()
                        continue
                    incomplete = True
                    unresolved.append(candidate)
                    print(f"source_verification_failed source={candidate.source_id} error=SubtitleUnavailable: {str(error)[:200]}", flush=True)
                    cached[candidate.source_id] = failed_verification_record(
                        cached.get(candidate.source_id), film.original_language, error)
                    self.save_cache()
                    continue
                except (SdilejError, LanguageDetectionError, requests.RequestException, TimeoutError) as error:
                    incomplete = True
                    unresolved.append(candidate)
                    print(f"source_verification_failed source={candidate.source_id} "
                          f"error={type(error).__name__}: "
                          f"{'' if isinstance(error, requests.RequestException) else str(error)[:200]}", flush=True)
                    cached[candidate.source_id] = failed_verification_record(
                        cached.get(candidate.source_id), film.original_language, error)
                    self.save_cache()
                    continue
                cached[candidate.source_id] = {"policy": POLICY, "original_language": film.original_language,
                                               "candidate": verified.to_dict() if verified else None}
                self.save_cache()
            if verified:
                resolved.append(verified)
        # Each lane ranks quality independently. An unresolved candidate may
        # still beat its selected file; a removed source is excluded above.
        if incomplete and any(not self.beaten(item, resolved) and not self.failed_without_upside(item, resolved, cached)
                              for item in unresolved):
            raise SdilejError("Original source verification incomplete; selection deferred")
        return resolved

    def failed_without_upside(self, candidate: Candidate, resolved: list[Candidate], cached: dict) -> bool:
        """True when a Czech-audio file that failed its own check may be passed over.

        Within one resolution class the Czech lane only prefers the smaller file,
        so a file whose download or audio sample already failed cannot improve on
        a verified Czech source of the same or a higher class. Waiting for it kept
        verified films out of the upload queue for days, because the same broken
        file fails again after every backoff. A file advertising a higher class
        still defers the film, and one advertising no resolution does so until
        it has failed twice. Candidates that were never checked always defer.
        """
        record = cached.get(candidate.source_id) or {}
        if not (self.czech_audio and record.get("error")):
            return False
        verified = [item for item in resolved if item.audio_language == "cs"]
        if not verified:
            return False
        best = max(resolution_rank(item.width, item.height) for item in verified)
        rank = resolution_rank(candidate.width, candidate.height)
        if rank == 0:
            return int(record.get("failures") or 1) >= 2
        return rank <= best

    def beaten(self, candidate: Candidate, resolved: list[Candidate]) -> bool:
        """True when a Czech-audio file cannot be chosen over a verified one.

        The Czech lane takes the highest resolution class and, within it, the
        smallest file. A candidate advertised in a strictly lower class than a
        verified file never wins, so it neither needs verification nor may
        defer the film when its own check fails. A file that does not advertise a
        resolution is unknown, not low, and is always verified.
        """
        if not (candidate.width or candidate.height):
            return False
        rank = resolution_rank(candidate.width, candidate.height)
        return self.czech_audio and any(resolution_rank(item.width, item.height) > rank for item in resolved)

    def save_cache(self):
        if self.cache_path:
            with self.checkpoint_lock:
                atomic_write(self.cache_path, json.dumps(self.cache, ensure_ascii=False, sort_keys=True) + "\n")

    def discover(self, film: Film, candidates=None) -> list[Candidate]:
        resolved = self.discover_all(film, candidates)
        if self.czech_audio:
            if len(resolved) < 2:
                return resolved
            selected = min(resolved, key=lambda c: (-resolution_rank(c.width, c.height),
                                                    c.size_bytes or 0, c.source_id))
        else:
            selected = choose_english(resolved)
        return [selected] if selected else []

    def discover_variants(self, film: Film, candidates=None) -> dict[str, Candidate]:
        resolved = self.discover_all(film, candidates)
        return {lane: selected for lane in ("en", "en_plain")
                if (selected := choose_english(resolved, lane)) is not None}



class FastShareEnglishProvider(FastShareSource, EnglishProvider):
    """The same identity, audio and subtitle checks over FastShare files."""

    # The FastShare API ANDs the words of a query (inception: 211 files,
    # inception 2010: 66, inception eng: 3, inception xyzzyq: 0).
    conjunctive_search = True

    def _match_search_candidate(self, film: Film, candidate: Candidate) -> MatchResult:
        match = super()._match_search_candidate(film, candidate)
        # FastShare can report exactly one hour in search for longer videos.
        # Admit a title and year match to the original-file check, which
        # independently establishes the duration before any selection.
        if candidate.duration_sec != 3600 or (film.runtime_min or 0) <= 60:
            return match
        if match.reason in {"wrong_runtime", "wrong_year"}:
            for edition in self._documented_editions(film):
                if edition["runtime_min"] <= 60:
                    continue
                identity = self._match(film, candidate.title, edition["runtime_min"] * 60)
                if identity.tier is MatchTier.STRONG and identity.evidence.get("edition_reference"):
                    return replace(identity, tier=MatchTier.SOLID,
                                   evidence={**identity.evidence, "verify_search_runtime": True})
        if match.reason == "wrong_runtime":
            identity = self._match(film, candidate.title, None)
            aliases = [a for a in (film.title, film.original_title, self.english_titles[film.cr_film_id]) if a]
            # A file name without any year is admitted only when it is just the title.
            clean = (identity.evidence.get("candidate_year") is None
                     and not unexplained_tokens(candidate.title, aliases))
            if (identity.evidence.get("title_contains_alias")
                    and (identity.evidence.get("year_match") or clean)):
                # Admitted to the original-file check only; the measured length decides there.
                return replace(identity, tier=MatchTier.SOLID,
                               evidence={**identity.evidence, "verify_search_runtime": True})
        return match


@dataclass
class SearchResult:
    statuses: dict[str, str]
    selected: dict[str, Candidate] = field(default_factory=dict)
    to_verify: list[Candidate] = field(default_factory=list)
    search_failed: bool = False


def search_for_lanes(film, wanted, searcher, deadline, *, single_lane=None, clock=time.monotonic):
    """Count distinct identity matches across the entire search before inspecting any media."""
    result = SearchResult(dict.fromkeys(wanted, "not_found"))
    phase = "search"
    try:
        search_deadline = time.monotonic() + min(600, max(0, deadline - clock()))
        candidates = searcher.search_candidates(film, search_deadline)
        print(f"source_search film={film.cr_film_id} unique_matches={len(candidates)}", flush=True)
        if not candidates:
            return result
        if len(candidates) == 1 and not any(
            candidates[0].match_evidence.get(key)
            for key in ("manual_review", "verify_search_runtime", "edition_reference", "runtime_reference_min")
        ):
            if single_lane in wanted:
                # The results list strips punctuation. The original filename is in the detail heading.
                phase = "source_details"
                detail = searcher.refresh_approved(candidates[0])
                if not detail.filename:
                    raise SdilejError("Original source filename missing")
                result.selected[single_lane] = replace(
                    detail, language_tier=LanguageTier.UNKNOWN, audio_language=None,
                    language_probability=None, language_evidence=None,
                    match_evidence={**detail.match_evidence, "marketa": {"policy": SINGLE_SOURCE_POLICY}},
                )
                result.statuses[single_lane] = "verified"
            return result
    except PremiumRequiredError:
        raise
    except (SdilejError, requests.RequestException, TimeoutError) as error:
        print(f"source_discovery_error phase={phase} error={type(error).__name__}", flush=True)
        return SearchResult(dict.fromkeys(wanted, type(error).__name__), search_failed=phase == "search")
    result.to_verify = candidates
    return result


def verify_for_lanes(film, wanted, providers, candidates, deadline, *, clock=time.monotonic):
    print(f"source_verification_started film={film.cr_film_id}", flush=True)
    selected = {}
    statuses = dict.fromkeys(wanted, "not_found")
    for kind, lanes in (("cz", [v for v in wanted if v == "cz"]),
                        ("original", [v for v in wanted if v != "cz"])):
        if not lanes:
            continue
        remaining = deadline - clock()
        if remaining <= 0:
            statuses.update(dict.fromkeys(lanes, "TimeoutError"))
            continue
        provider = providers[kind]
        provider.discovery_timeout_seconds = min(600, remaining)
        try:
            if kind == "cz":
                result = provider.discover(film, candidates)
                choices = {"cz": result[0]} if result else {}
            else:
                choices = provider.discover_variants(film, candidates)
            for lane in lanes:
                if lane in choices:
                    selected[lane] = choices[lane]
                    statuses[lane] = "verified"
        except PremiumRequiredError:
            raise
        except (SdilejError, LanguageDetectionError, SubtitleUnavailable, requests.RequestException, TimeoutError) as error:
            print(f"source_discovery_error phase={kind}_verification error={type(error).__name__}", flush=True)
            statuses.update(dict.fromkeys(lanes, type(error).__name__))
    return selected, statuses


def discover_for_lanes(film, wanted, providers, deadline, *, single_lane=None, clock=time.monotonic):
    searcher = providers["cz" if "cz" in wanted else "original"]
    result = search_for_lanes(film, wanted, searcher, deadline, single_lane=single_lane, clock=clock)
    if result.to_verify:
        return verify_for_lanes(film, wanted, providers, result.to_verify, deadline, clock=clock)
    return result.selected, result.statuses


def display_name(english_title: str, variant: str, candidate: Candidate) -> str:
    if candidate.match_evidence.get("marketa", {}).get("policy") == SINGLE_SOURCE_POLICY:
        return candidate.filename or candidate.title
    if variant == "cz":
        if candidate.audio_language != "cs":
            raise ValueError("Czech dubbing requires verified Czech audio")
        return with_resolution(f"{english_title} CZ Dabing", candidate.width, candidate.height)
    if not allowed_audio(candidate):
        raise ValueError("Original variant requires verified English or original audio")
    title = f"{english_title} CZ titulky" if has_subtitles(candidate) else english_title
    return with_resolution(title, candidate.width, candidate.height)
