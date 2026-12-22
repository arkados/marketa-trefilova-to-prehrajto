"""FastShare.cz source: JSON search API and cookie-authorized downloads.

FastShare serves the same kind of files as Sdílej, but its catalog is a
separate namespace. Every source ID therefore carries the ``fastshare:``
prefix, so a FastShare file can never be mistaken for a Sdílej file with the
same number in manifests, ledgers or the duplicate guards built on them.
"""
from __future__ import annotations

from dataclasses import replace
from html import unescape
import mimetypes
import os
import re
import time
import unicodedata
import urllib.parse

from bs4 import BeautifulSoup
import requests

from . import media_auth
from .http_recovery import retry_after_seconds
from .matching import INTERNAL_TITLE_SLASH
from .models import Candidate
from .ranking import infer_video_codec
from .sdilej import (
    USER_AGENT,
    VIDEO_EXTENSIONS,
    PremiumRequiredError,
    SdilejError,
    SdilejProvider,
    SourceLoginRateLimited,
    SourceUnavailable,
    parse_resolution,
)

API_URL = "https://fastshare.cz/api/api_kodi.php"
ACCOUNT_URL = "https://fastshare.cz/user"
DETAIL_HOST = "fastshare.cloud"
COOKIE_NAME = "FASTSHARE"
COOKIE_DOMAINS = ("fastshare.cz", "fastshare.cloud")
ID_PREFIX = "fastshare:"
PAGE_SIZE = 200
MAX_PAGES = 50
# A lookup searches the file's own name, so its file is on the first pages.
LOOKUP_PAGES = 5
TOKEN_RE = re.compile(r"^[A-Za-z0-9]{16,128}$")
DOWNLOAD_RE = re.compile(
    r"https://((?:data\d{0,3}|s\d{1,3})\.fastshare\.cloud)/download\.php\?id=(\d+)"
)
REMOVED_MARKER = "Tento soubor již není dostupný"
LOGGED_IN_MARKER = "Odhlásit se"
UNLIMITED_MARKER = "Neomezené stahování: Aktivní"
TITLE_SUFFIX = re.compile(r"\s+online ke zhlédnutí.*$", re.I | re.S)


class FastShareError(SdilejError):
    """A FastShare failure; subclasses SdilejError for the shared handlers."""

    def __init__(self, message: str, *, permanent: bool = False,
                 log_reason: str | None = None, http_status: int | None = None):
        super().__init__(message, permanent=permanent)
        # Journal fields only accept internal reason codes and a numeric HTTP status.
        self.log_reason = log_reason
        self.http_status = http_status


def source_id(file_id: int | str) -> str:
    value = str(file_id)
    if not value.isdigit():
        raise FastShareError("FastShare file ID must be numeric")
    return f"{ID_PREFIX}{int(value)}"


def is_source_id(value: object) -> bool:
    text = str(value or "")
    return text.startswith(ID_PREFIX) and text[len(ID_PREFIX):].isdigit()


def file_id(value: object) -> str:
    if not is_source_id(value):
        raise FastShareError("Not a FastShare source ID")
    return str(value)[len(ID_PREFIX):]


def detail_url(file_number: str, slug: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", slug or "").strip("-") or "video"
    return f"https://{DETAIL_HOST}/{int(file_number)}/{slug}"


def stable_detail_url(url: str, source: object) -> bool:
    """A reusable FastShare detail address that cannot point at another file."""
    if not is_source_id(source):
        return False
    parsed = urllib.parse.urlsplit(url or "")
    parts = parsed.path.split("/")
    return (parsed.scheme == "https" and parsed.hostname == DETAIL_HOST
            and not parsed.query and not parsed.fragment
            and len(parts) == 3 and parts[1] == file_id(source) and bool(parts[2]))


# Zero-width characters some uploads carry after every accented letter.
INVISIBLE = re.compile("[\u00ad\u200b-\u200f\u2060\ufeff]")


def _ascii_words(text: str) -> str:
    return " ".join(re.sub(r"[^A-Za-z0-9]+", " ", text).split())


def search_term(query: str) -> str:
    """The API matches plain ASCII words; it does not fold diacritics itself."""
    normalized = unicodedata.normalize("NFKD", INVISIBLE.sub("", query or ""))
    return _ascii_words("".join(c for c in normalized if not unicodedata.combining(c)))


def split_search_term(query: str) -> str:
    """The query for uploads indexed with a word break after each accent.

    Some file names carry a zero-width space after every accented letter
    ("Tatí\u200bnka Do Polepš\u200bovny"), and the index splits the word
    there: "Jak dostat tatinka do polepsovny" lists no file, while
    "Jak dostat tati nka do poleps ovny" finds the upload.
    """
    normalized = unicodedata.normalize("NFKD", INVISIBLE.sub("", query or ""))
    return _ascii_words("".join(" " if unicodedata.combining(c) else c for c in normalized))


def search_terms(query: str) -> list[str]:
    """Every distinct query form of one title, the plain form first."""
    joined = re.sub(r"(?<=[^\W\d_])['’](?=[^\W\d_])", "", query or "")
    terms: dict[str, str] = {}
    forms = dict.fromkeys((query, joined))
    for normalize in (search_term, split_search_term):
        for form in forms:
            term = normalize(form)
            if term:
                terms.setdefault(term.casefold(), term)
    slash_joined = INTERNAL_TITLE_SLASH.sub("", joined)
    if slash_joined != joined:
        for normalize in (search_term, split_search_term):
            term = normalize(slash_joined)
            if term:
                terms.setdefault(term.casefold(), term)
    return list(terms.values())


def search_url(term: str, page: int) -> str:
    return API_URL + "?" + urllib.parse.urlencode({
        "process": "search", "term": term, "pagination": PAGE_SIZE,
        "page": page, "adult": "false",
    })


def _integer(value: object) -> int | None:
    if isinstance(value, dict):
        if value.get("unit", "B" if "value" in value else None) not in {"B", "s", None}:
            return None
        value = value.get("value")
    text = str(value or "").strip()
    return int(text) if text.isdigit() and int(text) > 0 else None


def parse_search_json(payload: object, query: str | None = None) -> tuple[list[Candidate], int]:
    """Return video candidates and the total number of matches the API reports."""
    search = payload.get("search") if isinstance(payload, dict) else None
    if not isinstance(search, dict):
        raise FastShareError("Unrecognized FastShare search response")
    total = search.get("total")
    if not str(total).isdigit():
        raise FastShareError("FastShare search response has no total")
    files = search.get("file") or []
    if isinstance(files, dict):
        files = [files]
    if not isinstance(files, list):
        raise FastShareError("Unrecognized FastShare search file list")
    results = []
    for item in files:
        if not isinstance(item, dict) or not str(item.get("id", "")).isdigit():
            continue
        number = str(int(item["id"]))
        filename = unescape(str(item.get("filename") or "")).strip()
        extension = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        if not filename or extension not in VIDEO_EXTENSIONS:
            continue
        download = None
        match = DOWNLOAD_RE.fullmatch(str(item.get("download_url") or ""))
        if match and match.group(2) == number:
            download = f"https://{match.group(1)}/download.php?id={number}"
        width, height = parse_resolution(str(item.get("resolution") or ""))
        if not width:
            width, height = parse_resolution(filename)
        results.append(Candidate(
            source_id=source_id(number),
            url=detail_url(number, str(item.get("url") or filename)),
            title=filename,
            size_bytes=_integer(item.get("data") or item.get("size")),
            duration_sec=_integer(item.get("duration")),
            width=width,
            height=height,
            query=query,
            filename=filename,
            mime_type=mimetypes.guess_type(filename)[0] or "application/octet-stream",
            video_codec=infer_video_codec(filename),
            download_url=download,
            sample_url=download,
        ))
    return results, int(total)


def visible_text(html_text: str) -> str:
    soup = BeautifulSoup(html_text or "", "html.parser")
    for element in soup.select("script, style"):
        element.decompose()
    return " ".join(soup.get_text(" ", strip=True).split())


def parse_detail_page(html_text: str, candidate: Candidate) -> Candidate:
    """Read the current download host and original filename of one file."""
    number = file_id(candidate.source_id)
    if REMOVED_MARKER in visible_text(html_text):
        raise SourceUnavailable(f"FastShare source was removed; source_id={candidate.source_id}")
    hosts = {host for host, found in DOWNLOAD_RE.findall(html_text or "") if found == number}
    if len(hosts) != 1:
        raise FastShareError(
            f"FastShare detail has no unique download link; source_id={candidate.source_id}")
    soup = BeautifulSoup(html_text, "html.parser")
    heading = soup.title.get_text(" ", strip=True) if soup.title else ""
    filename = TITLE_SUFFIX.sub("", heading).strip() or candidate.filename or candidate.title
    download = f"https://{hosts.pop()}/download.php?id={number}"
    return replace(
        candidate,
        title=filename,
        filename=filename,
        mime_type=mimetypes.guess_type(filename)[0] or candidate.mime_type or "application/octet-stream",
        video_codec=infer_video_codec(filename) or candidate.video_codec,
        download_url=download,
        sample_url=download,
    )


def _lookup_name(candidate: Candidate) -> str:
    name = candidate.filename or candidate.title or ""
    stem, _, extension = name.rpartition(".")
    return stem if stem and extension.lower() in VIDEO_EXTENSIONS else name


def lookup_term(candidate: Candidate) -> str:
    return search_term(_lookup_name(candidate))


def lookup_terms(candidate: Candidate) -> list[str]:
    """Query forms that find one file again by its own name."""
    return search_terms(_lookup_name(candidate))


def resolve_download(get, candidate: Candidate) -> Candidate:
    """Find the current download link of one file.

    The detail page shows a deleted-file notice instead of the link to
    clients outside Czechia and Slovakia, such as GitHub runners, although
    the data hosts serve them. The search API lists the link everywhere, so
    the file is looked up there by its own name; the page is only a fallback.
    """
    if not stable_detail_url(candidate.url, candidate.source_id):
        raise FastShareError("Unexpected FastShare detail address")
    for term in lookup_terms(candidate):
        for page in range(1, LOOKUP_PAGES + 1):
            try:
                rows, total = parse_search_json(get(search_url(term, page)).json(), term)
            except ValueError:
                raise FastShareError("Unrecognized FastShare search response") from None
            found = next((row for row in rows if row.source_id == candidate.source_id and row.download_url), None)
            if found:
                return replace(
                    candidate,
                    title=found.filename,
                    filename=found.filename,
                    mime_type=found.mime_type,
                    video_codec=found.video_codec or candidate.video_codec,
                    download_url=found.download_url,
                    sample_url=found.download_url,
                )
            if page * PAGE_SIZE >= total:
                break
    response = get(candidate.url)
    final = urllib.parse.urlsplit(str(getattr(response, "url", "") or candidate.url))
    if final.hostname != DETAIL_HOST or final.path.split("/")[1:2] != [file_id(candidate.source_id)]:
        raise FastShareError("FastShare detail address changed")
    return parse_detail_page(response.text, candidate)


def session_token(session: requests.Session) -> str | None:
    cookies = getattr(session, "cookies", None)
    if not isinstance(cookies, requests.cookies.RequestsCookieJar):
        return None
    for cookie in cookies:
        if (cookie.name == COOKIE_NAME and cookie.domain.lstrip(".") in COOKIE_DOMAINS
                and TOKEN_RE.fullmatch(cookie.value or "")):
            return cookie.value
    return None


def activate(session: requests.Session, token: str) -> requests.Session:
    """Authorize the session and the media tools with one login token."""
    if not TOKEN_RE.fullmatch(token or ""):
        raise FastShareError("FastShare returned an invalid session token",
                             log_reason="login_invalid_token")
    if os.environ.get("GITHUB_ACTIONS") == "true":
        # Keep the token out of every later log line of this job.
        print(f"::add-mask::{token}", flush=True)
    session.headers.update({"User-Agent": USER_AGENT})
    for domain in COOKIE_DOMAINS:
        session.cookies.set(COOKIE_NAME, token, domain=f".{domain}", path="/", secure=True)
    media_auth.register(DETAIL_HOST, f"Cookie: {COOKIE_NAME}={token}\r\n")
    return session


def verify_account(session: requests.Session) -> bool:
    """True for an unlimited account, False when the cookie is not logged in."""
    try:
        response = session.get(ACCOUNT_URL, allow_redirects=False, timeout=30)
    except requests.RequestException:
        raise FastShareError("FastShare account check failed", log_reason="account_request_failed") from None
    if response.status_code == 429:
        raise SourceLoginRateLimited(retry_after_seconds(response), "FastShare")
    if response.status_code != 200:
        raise FastShareError(f"FastShare account check returned HTTP {response.status_code}",
                             log_reason="account_http_error", http_status=response.status_code)
    text = visible_text(response.text)
    if LOGGED_IN_MARKER not in text:
        return False
    if UNLIMITED_MARKER not in text:
        raise PremiumRequiredError("FastShare account has no active unlimited downloads")
    return True


def login(email: str, password: str, *, session: requests.Session | None = None) -> requests.Session:
    if not email or not password:
        raise FastShareError("FASTSHARE_EMAIL and FASTSHARE_PASSWORD are required",
                             log_reason="login_missing_credentials")
    client = session or requests.Session()
    client.headers.update({"User-Agent": USER_AGENT})
    try:
        # The API accepts credentials only as query parameters. Never let the
        # request URL reach an exception message or a log.
        response = client.get(API_URL, params={"process": "login", "login": email, "password": password},
                              timeout=30)
    except requests.RequestException:
        raise FastShareError("FastShare login request failed", log_reason="login_request_failed") from None
    if response.status_code == 429:
        raise SourceLoginRateLimited(retry_after_seconds(response), "FastShare")
    if response.status_code in {400, 401, 403}:
        try:
            payload = response.json()
        except ValueError:
            payload = None
        invalid_login = isinstance(payload, dict) and payload.get("response") == "INVALID_LOGIN"
        raise FastShareError("FastShare rejected the login", permanent=True,
                             log_reason="login_invalid_credentials" if invalid_login else "login_rejected",
                             http_status=response.status_code)
    if response.status_code != 200:
        raise FastShareError(f"FastShare login returned HTTP {response.status_code}",
                             log_reason="login_http_error", http_status=response.status_code)
    try:
        user = response.json()["user"]
        token = str(user["hash"])
    except (ValueError, KeyError, TypeError):
        raise FastShareError("FastShare login response is not recognized",
                             log_reason="login_invalid_response", http_status=response.status_code) from None
    if user.get("unlimited") is not True:
        raise PremiumRequiredError("FastShare account has no active unlimited downloads")
    activate(client, token)
    if not verify_account(client):
        raise FastShareError("FastShare login verification failed", log_reason="account_not_authenticated")
    return client


def verify_download(session: requests.Session, candidate: Candidate) -> None:
    """Prove that this session receives media, not an HTML error page."""
    try:
        with session.get(candidate.download_url, headers={
            "Range": "bytes=0-0", "Referer": candidate.url, "Accept-Encoding": "identity",
        }, stream=True, allow_redirects=True, timeout=(20, 45)) as response:
            status = response.status_code
            content_type = response.headers.get("Content-Type", "").lower()
            content_range = response.headers.get("Content-Range", "")
    except requests.RequestException:
        raise FastShareError("FastShare download check failed") from None
    if status in {404, 410}:
        raise SourceUnavailable(f"FastShare download is unavailable; source_id={candidate.source_id}")
    if content_type.startswith("text/html"):
        raise PremiumRequiredError("FastShare download returned a page instead of media; "
                                   "an unlimited login is required")
    if status != 206 or not content_range.rsplit("/", 1)[-1].isdigit():
        raise FastShareError(f"FastShare download check returned HTTP {status}")


class FastShareSource:
    """FastShare site access. Mix in before a SdilejProvider subclass."""

    def search(self, query: str, quality: str | None = None) -> list[Candidate]:
        return self.search_by_quality(query)

    def search_by_quality(self, query: str) -> list[Candidate]:
        terms = search_terms(query)
        if not terms:
            raise FastShareError("No searchable FastShare term")
        candidates: dict[str, Candidate] = {}
        # Try the other index spellings for apostrophes and invisible breaks.
        for index, term in enumerate(terms):
            page = 1
            while True:
                if page > MAX_PAGES or ((page > 1 or index > 0) and time.monotonic() >= getattr(
                    self, "discovery_deadline", float("inf")
                )):
                    raise FastShareError("Source search pagination incomplete")
                response = self._get(search_url(term, page))
                try:
                    rows, total = parse_search_json(response.json(), query)
                except (ValueError, FastShareError):
                    # A challenge page or a changed API is not proof of no sources.
                    self.discovery_throttle.search_failed()
                    raise FastShareError("Unrecognized FastShare search response") from None
                for candidate in rows:
                    candidates.setdefault(candidate.source_id, candidate)
                # The API hides some files of a page, so a short page is not the
                # end. Only the reported total decides whether pages remain.
                if page * PAGE_SIZE >= total:
                    break
                page += 1
        self.discovery_throttle.search_succeeded()
        return list(candidates.values())

    def detail_page(self, candidate: Candidate, *, session: requests.Session | None = None):
        # FastShare pages carry no subtitle tracks to attach. Return no page
        # HTML so that nothing on it can be taken as subtitle evidence.
        return "", self.refresh_approved(candidate, session=session)

    def refresh_approved(self, candidate: Candidate, *, session: requests.Session | None = None) -> Candidate:
        detail = resolve_download(
            (lambda url: self._get(url, session=session)) if session is not None else self._get, candidate)
        if session is not None:
            # Upload workers stream the file next. Never relay an error page.
            verify_download(session, detail)
        return detail


class FastShareProvider(FastShareSource, SdilejProvider):
    """Upload-side provider: refreshes approved FastShare sources."""
