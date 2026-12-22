from __future__ import annotations

import difflib
import re
import unicodedata
from dataclasses import dataclass

from .models import Film, MatchTier


YEAR_TOLERANCE = 0
RUNTIME_TOLERANCE = 0.05
# A file shorter than the catalogue runtime by up to this share is a normal
# release (catalogue runtimes are often longer than the real film). It is
# accepted only with the exact year and a clear title match.
RUNTIME_SHORTFALL_REJECT = 0.10
RUNTIME_HARD_REJECT = 0.40
SIMILARITY_GATE = 0.58
SHORT_CUT_TITLE_SCORE = 0.85
INTERNAL_TITLE_SLASH = re.compile(r"(?<=[^\W\d_])/(?=[^\W\d_])")
EPISODE_RE = re.compile(r"\bS\d{1,2}E\d{1,3}\b|\b(?P<numeric>\d{1,2}x\d{1,3})\b", re.I)
YEAR_RE = re.compile(r"(?<!\d)(19\d{2}|20\d{2})(?!\d)")
RELEASE_NOISE_RE = re.compile(
    r"\b(?:4320p|2160p|1440p|1080p|720p|576p|480p|4k|uhd|full[ ._-]?hd|"
    r"bluray|bdrip|webrip|web[ ._-]?dl|hdrip|dvdrip|hdtv|remux|"
    r"cz(?:ech)?|cs|sk|fra|fre|eng|dab(?:ing)?|tit(?:ulky)?|subs?|"
    r"x26[45]|h26[45]|hevc|avc|xvid|ac3|dts|aac|mkv|mp4|avi|mpg|mpeg|m4v|m2ts|mov|webm|wmv)\b",
    re.I,
)


def normalize_title(value: str) -> str:
    value = unicodedata.normalize("NFKD", value or "")
    # Zero-width characters inside a word ("Tatí\u200bnka") are no break.
    value = "".join(
        char for char in value
        if not unicodedata.combining(char) and unicodedata.category(char) != "Cf"
    )
    value = value.lower().replace("&", " a ")
    value = YEAR_RE.sub(" ", value)
    value = re.sub(r"\b(?:[57][ ._-]1(?=(?:cz(?:ech)?|cs|sk|eng)\b)|[57][ ._-]?1\b|\d+ch\b)", " ", value)
    value = RELEASE_NOISE_RE.sub(" ", value)
    value = re.sub(r"[^a-z0-9]+", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def compact_title(value: str) -> str:
    """The normalized title without spaces, for names split inside words."""
    return normalize_title(value).replace(" ", "")


def similarity(first: str, second: str) -> float:
    return max(
        difflib.SequenceMatcher(None, normalize_title(first), normalize_title(second)).ratio(),
        # "Tati nka do poleps ovny" is "Tatinka do polepsovny" broken apart.
        difflib.SequenceMatcher(None, compact_title(first), compact_title(second)).ratio(),
    )


EXTRA_FILE_WORDS = {"tvrip", "hd", "sd", "film", "movie", "video", "full", "complete", "color",
                    "cesky", "czech", "original"}


def unexplained_tokens(candidate_title: str, aliases: list[str]) -> list[str]:
    """Words of a file name that neither a known title nor release noise explains.

    A sequel number ("Cruel Sea 2") or a different subtitle shows up here; only a
    file whose name is just a known title (plus year and noise) has none.
    """
    # Only the name before the release year matters; what follows is release noise.
    year_at = next((m.start() for m in YEAR_RE.finditer(candidate_title)), None)
    text = candidate_title[:year_at] if year_at else candidate_title
    # "Title (CSR, 1955)": the year closes a bracket the cut left open.
    opener = max(text.rfind("("), text.rfind("["))
    if opener >= 0 and not re.search(r"[)\]]", text[opener:]):
        text = text[:opener]
    text = re.sub(r"[(\[][^)\]]*[)\]]", " ", text)
    normalized = f" {normalize_title(text)} "
    for alias in sorted((normalize_title(a) for a in aliases), key=len, reverse=True):
        if alias and f" {alias} " in normalized:
            normalized = normalized.replace(f" {alias} ", " ", 1)
    return [t for t in normalized.split() if t not in EXTRA_FILE_WORDS]


def conflicting_subtitle(alias: str, normalized_candidate: str) -> bool:
    series, separator, subtitle = alias.partition(":")
    series = normalize_title(series)
    if not separator or len(series.split()) < 2:
        return False
    candidate_subtitle = normalized_candidate.removeprefix(series + " ")
    if candidate_subtitle == normalized_candidate:
        return False
    # Series words can recur in every installment's subtitle.
    distinctive = {word for word in normalize_title(subtitle).split() if len(word) >= 3}
    distinctive.difference_update(series.split())
    return bool(distinctive and distinctive.isdisjoint(candidate_subtitle.split()))


@dataclass(frozen=True)
class MatchResult:
    tier: MatchTier
    score: float
    evidence: dict
    reason: str | None = None


def classify_candidate(
    film: Film,
    candidate_title: str,
    *,
    duration_sec: int | None = None,
    known_aliases: tuple[str, ...] = (),
) -> MatchResult:
    aliases = [alias for alias in (film.title, film.original_title) if alias]
    normalized_candidate = normalize_title(candidate_title)
    episode_markers = list(EPISODE_RE.finditer(candidate_title))
    if episode_markers:
        # A numeric marker can itself be the complete catalogue title (e.g. 4x4).
        # Any additional marker or descriptive words still indicate an episode.
        numeric_title = episode_markers[0].group("numeric")
        if (len(episode_markers) != 1 or not numeric_title
                or normalized_candidate != numeric_title.lower()
                or not any(normalize_title(alias) == normalized_candidate for alias in aliases)):
            return MatchResult(MatchTier.REJECT, 0.0, {}, "tv_episode")
    # The joined spelling of a title must not hide a numbered sequel.
    for alias in aliases:
        joined = INTERNAL_TITLE_SLASH.sub("", alias)
        if joined != alias and re.match(rf"{re.escape(normalize_title(joined))} [0-9]+\b", normalized_candidate):
            return MatchResult(MatchTier.REJECT, 0.0, {}, "unexpected_title_extension")
    scores = [similarity(candidate_title, alias) for alias in aliases]
    compact_candidate = compact_title(candidate_title)
    contains = any(
        len(normalize_title(alias)) >= 4
        and (
            normalize_title(alias) in normalized_candidate
            # Only multi-word titles: their words must all appear in order.
            or (len(normalize_title(alias).split()) > 1
                and compact_title(alias) in compact_candidate)
        )
        for alias in aliases
    )
    score = max(scores or [0.0])
    if contains:
        score = max(score, 0.9)

    # A year inside the film's own title ("2001: A Space Odyssey") is no
    # release year of the file; the real one, when present, is another number.
    years = [int(y) for y in YEAR_RE.findall(candidate_title)]
    title_years = {int(y) for alias in aliases for y in YEAR_RE.findall(alias)}
    if film.year in years:
        candidate_year = film.year
    else:
        others = [y for y in years if y not in title_years]
        candidate_year = others[0] if others else None
    if film.year and candidate_year and abs(film.year - candidate_year) > YEAR_TOLERANCE:
        return MatchResult(
            MatchTier.REJECT,
            score,
            {"film_year": film.year, "candidate_year": candidate_year},
            "wrong_year",
        )

    # A missing year must not let a sequel/subtitle masquerade as a one-word
    # film merely because its runtime happens to match.  For example,
    # "Avengers - Age of Ultron" is not "Avengers" (2012).
    if candidate_year is None:
        for alias in aliases:
            normalized_alias = normalize_title(alias)
            if len(normalized_alias.split()) != 1:
                continue
            remaining = re.sub(
                rf"\b{re.escape(normalized_alias)}\b",
                " ",
                normalized_candidate,
                count=1,
            )
            meaningful_extra = [
                token for token in remaining.split() if not token.isdigit()
            ]
            if len(meaningful_extra) >= 2:
                return MatchResult(
                    MatchTier.REJECT,
                    score,
                    {
                        "film_year": film.year,
                        "candidate_year": candidate_year,
                        "unexpected_title_tokens": meaningful_extra,
                    },
                    "unexpected_title_extension",
                )

    runtime_delta = None
    short_cut = False
    if film.runtime_min and duration_sec:
        runtime_ratio = duration_sec / 60 / film.runtime_min
        runtime_delta = abs(runtime_ratio - 1)
        short_cut = 1 - runtime_ratio > RUNTIME_TOLERANCE
        if (
            runtime_ratio <= 1 - RUNTIME_SHORTFALL_REJECT
            or runtime_delta >= RUNTIME_HARD_REJECT
        ):
            return MatchResult(
                MatchTier.REJECT,
                score,
                {"runtime_delta": round(runtime_delta, 3)},
                "wrong_runtime",
            )

    evidence = {
        "title_similarity": round(score, 3),
        "title_contains_alias": contains,
        "film_year": film.year,
        "candidate_year": candidate_year,
        "year_match": bool(
            film.year
            and candidate_year
            and abs(film.year - candidate_year) <= YEAR_TOLERANCE
        ),
        "film_runtime_min": film.runtime_min,
        "candidate_runtime_sec": duration_sec,
        "runtime_delta": round(runtime_delta, 3) if runtime_delta is not None else None,
    }
    if score < SIMILARITY_GATE and not contains:
        return MatchResult(MatchTier.REJECT, score, evidence, "title_mismatch")
    if not contains and any(conflicting_subtitle(alias, normalized_candidate) for alias in aliases):
        return MatchResult(MatchTier.REJECT, score, evidence, "wrong_title_subtitle")

    year_match = evidence["year_match"]
    if short_cut:
        # 5-10 % shorter than the catalogue: only when year and title are certain.
        if (not year_match or not (contains or score >= SHORT_CUT_TITLE_SCORE)
                or unexplained_tokens(candidate_title, [*aliases, *known_aliases])):
            return MatchResult(MatchTier.REJECT, score, evidence, "wrong_runtime")
        evidence["short_cut"] = True
    runtime_match = runtime_delta is not None and runtime_delta <= RUNTIME_TOLERANCE
    if year_match and runtime_match:
        return MatchResult(MatchTier.STRONG, score, evidence)
    if year_match or runtime_match:
        return MatchResult(MatchTier.SOLID, score, evidence)
    return MatchResult(MatchTier.AMBIGUOUS, score, evidence, "title_only")
