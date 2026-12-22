"""FastShare source: search, login, stored session, switching and duplicate guards."""
from dataclasses import replace
import json
from pathlib import Path
import time
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

from marketa_sync import cli, source_access, source_provider
from marketa_sync.catalog import stable_source
from marketa_sync.cli import make_pipeline, ordered_plans
from marketa_sync.discovery import EnglishProvider, FastShareEnglishProvider, probe_original
from marketa_sync.history import VARIANTS
from marketa_sync.media import fastshare, media_auth
from marketa_sync.media.git_state import FASTSHARE_LOGIN_COOLDOWN, SOURCE_LOGIN_COOLDOWN
from marketa_sync.media.language import WhisperLanguageDetector
from marketa_sync.media.matching import classify_candidate, normalize_title
from marketa_sync.media.models import Candidate, Film, MatchTier
from marketa_sync.media.prehrajto import PrehrajtoError, relay_upload
from marketa_sync.media.sdilej import (
    PremiumRequiredError, SdilejError, SourceLoginRateLimited, SourceUnavailable,
)
from marketa_sync.media.subtitle_media import SubtitleUnavailable, extract_original
from marketa_sync.producer import english_provider_type, prepare_films
from marketa_sync.source_session import FastShareSessionCache
from test_marketa import candidate as sdilej_candidate
from test_source_repair import setup

TOKEN = "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6"
SECRET = "fixture-password-never-logged"
DETAIL = """<html><head><title>The.Film.2000.1080p.CZ.titulky.mkv online ke zhlédnutí a stažení| FastShare.cloud</title></head>
<body><a href="https://data7.fastshare.cloud/download.php?id=4242&the.film.2000.1080p.mkv">Stáhnout</a></body></html>"""
REMOVED = "<html><head><title>FastShare.cloud</title></head><body><p>Tento soubor již není dostupný</p></body></html>"
# What FastShare serves a logged-in GitHub runner (US address) for every file.
GEO_BLOCKED = ("<html><head><title>The.Film.2000.1080p.CZ.titulky.mkv online ke zhlédnutí a stažení| FastShare.cloud"
               "</title></head><body><a href='/odhlasit'>Odhlásit se</a><p>Soubor byl smazán.</p></body></html>")
ACCOUNT = "<html><body><a href='/odhlasit'>Odhlásit se</a><p>Neomezené stahování: Aktivní</p></body></html>"


class Reply:
    def __init__(self, status=200, *, text="", payload=None, headers=None, url=""):
        self.status_code = status
        self.text = text
        self._payload = payload
        self.headers = headers or {}
        self.url = url
        self.closed = False

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            error = requests.HTTPError(f"HTTP {self.status_code}")
            error.response = self
            raise error

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


@pytest.fixture(autouse=True)
def clean_media_auth(monkeypatch):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    media_auth.clear()
    yield
    media_auth.clear()


def api_file(number, filename, *, download_id=None, resolution="1080p"):
    return {
        "id": str(number), "filename": filename, "url": filename.lower(),
        "data": {"unit": "B", "value": "5000000000"},
        "duration": {"unit": "s", "value": "7200"},
        "resolution": resolution,
        "download_url": f"https://data7.fastshare.cloud/download.php?id={download_id or number}",
    }


def search_payload(files, total):
    return {"search": {"total": str(total), "file": files}}


def lookup_reply(number=4242, filename="The.Film.2000.1080p.CZ.titulky.mkv", host="data7"):
    row = api_file(number, filename)
    row["download_url"] = f"https://{host}.fastshare.cloud/download.php?id={number}"
    return Reply(payload=search_payload([row], 1))


def fs_candidate(number="4242", **changes):
    base = Candidate(
        f"fastshare:{number}", f"https://fastshare.cloud/{number}/the.film.2000.1080p.mkv",
        "The.Film.2000.1080p.mkv", filename="The.Film.2000.1080p.mkv",
        size_bytes=5_000_000_000, duration_sec=7200, width=1920, height=1080,
    )
    return replace(base, **changes)


# --- search -------------------------------------------------------------


def test_search_term_drops_diacritics_and_punctuation():
    assert fastshare.search_term("Pelíšky: Čtvrtý díl (1999)") == "Pelisky Ctvrty dil 1999"
    assert fastshare.search_term("  !!  ") == ""


def test_search_results_get_prefixed_ids_and_stable_detail_urls():
    rows, total = fastshare.parse_search_json(search_payload([
        api_file(4242, "The.Film.2000.1080p.mkv"),
        api_file(77, "The.Film.2000.srt"),                         # not a video
        api_file(78, "The.Film.2000.720p.mkv", download_id=99),    # download of another file
    ], 211), query="The Film")
    assert total == 211
    assert [row.source_id for row in rows] == ["fastshare:4242", "fastshare:78"]
    first, second = rows
    assert first.url == "https://fastshare.cloud/4242/the.film.2000.1080p.mkv"
    assert first.download_url == "https://data7.fastshare.cloud/download.php?id=4242"
    assert (first.width, first.height, first.size_bytes, first.duration_sec) == (1920, 1080, 5_000_000_000, 7200)
    assert second.download_url is None
    assert stable_source({"source_id": first.source_id, "source_url": first.url})


def test_fastshare_ids_never_collide_with_sdilej_ids():
    row, = fastshare.parse_search_json(search_payload([api_file(123, "The.Film.mkv")], 1))[0]
    assert row.source_id == "fastshare:123" != sdilej_candidate("123").source_id
    assert source_provider.provider_of(row.source_id) == "fastshare"
    assert source_provider.provider_of("123") == "sdilej"
    assert source_provider.provider_of("fastshare:x") is None


@pytest.mark.parametrize("payload", [None, {}, {"search": {"file": []}}, {"search": {"total": "x"}}])
def test_unrecognized_search_response_is_an_error_not_an_empty_result(payload):
    with pytest.raises(fastshare.FastShareError):
        fastshare.parse_search_json(payload)


def provider_with(monkeypatch, replies, cls=fastshare.FastShareProvider):
    provider = cls(None, None) if cls is fastshare.FastShareProvider else cls(
        None, None, english_titles={1: "The Film"})
    calls = []

    def get(url, **_):
        calls.append(url)
        return replies.pop(0)
    monkeypatch.setattr(provider, "_get", get)
    return provider, calls


def test_search_reads_one_based_pages_until_the_reported_total(monkeypatch):
    # The API hides some files of a page: a short first page is not the end.
    first = Reply(payload=search_payload([api_file(n, f"The.Film.{n}.mkv") for n in range(1, 138)], 211))
    second = Reply(payload=search_payload([api_file(n, f"The.Film.{n}.mkv") for n in range(130, 141)], 211))
    provider, calls = provider_with(monkeypatch, [first, second, Reply(payload=search_payload([], 0))])
    found = provider.search_by_quality("Počátek 2010")
    pages = [parse_qs(urlsplit(url).query) for url in calls]
    assert [(p["term"], p["page"]) for p in pages] == [
        (["Pocatek 2010"], ["1"]), (["Pocatek 2010"], ["2"]), (["Poc a tek 2010"], ["1"])]
    assert all(p["pagination"] == ["200"] for p in pages)
    assert len(found) == 140 and len({c.source_id for c in found}) == 140


def test_search_failure_defers_instead_of_reporting_no_sources(monkeypatch):
    provider, _ = provider_with(monkeypatch, [Reply(text="<html>challenge</html>")])
    with pytest.raises(fastshare.FastShareError):
        provider.search_by_quality("The Film")


# Live upload fastshare:35773650: a zero-width space follows each accented
# letter, so the index holds "tati nka" and "poleps ovny", never "tatinka".
SPLIT_NAME = "Jak Dostat Tatí\u200bnka Do Polepš\u200bovny_1978\u200b_.mp4"
SPLIT_FILM = Film(996, "jak-dostat-tatinka-do-polepsovny", "Jak dostat tatínka do polepšovny",
                  "Jak dostat tatínka do polepšovny", 1978, 120, "cs")


def routed(monkeypatch, provider, rows_by_term):
    """The live index: rows only for the exact terms it answers."""
    terms = []

    def get(url, **_):
        query = parse_qs(urlsplit(url).query)
        if "term" not in query:
            raise AssertionError(f"unexpected page fetch {url}")
        terms.append(query["term"][0])
        rows = rows_by_term.get(query["term"][0], [])
        # The plain form reports hidden matches but lists no file, as live.
        return Reply(payload=search_payload(rows, len(rows) or 3))
    monkeypatch.setattr(provider, "_get", get)
    return terms


def test_titles_with_accents_are_also_searched_split_at_each_accent():
    assert fastshare.search_terms("Jak dostat tatínka do polepšovny 1978") == [
        "Jak dostat tatinka do polepsovny 1978", "Jak dostat tati nka do poleps ovny 1978"]
    assert fastshare.search_terms("The Film 2000") == ["The Film 2000"]
    assert fastshare.search_term("Tatí\u200bnka") == "Tatinka"
    assert fastshare.split_search_term("Tatí\u200bnka") == "Tati nka"
    assert fastshare.search_terms("  !!  ") == []


def test_search_finds_an_upload_indexed_only_with_split_words(monkeypatch):
    # Regression: the film was not_found although FastShare had it.
    provider, _ = provider_with(monkeypatch, [])
    terms = routed(monkeypatch, provider, {
        "Jak dostat tati nka do poleps ovny 1978": [api_file(35773650, SPLIT_NAME)]})
    found = provider.search_by_quality("Jak dostat tatínka do polepšovny 1978")
    assert [c.source_id for c in found] == ["fastshare:35773650"]
    assert terms == ["Jak dostat tatinka do polepsovny 1978", "Jak dostat tati nka do poleps ovny 1978"]


def test_split_word_upload_matches_the_film_after_invisible_breaks_are_dropped():
    assert normalize_title(SPLIT_NAME) == "jak dostat tatinka do polepsovny"
    match = classify_candidate(SPLIT_FILM, SPLIT_NAME, duration_sec=7200)
    assert match.tier in (MatchTier.STRONG, MatchTier.SOLID) and match.evidence["title_contains_alias"]
    # A visible break inside a word still matches the whole title.
    spaced = classify_candidate(SPLIT_FILM, "Jak Dostat Tati nka Do Poleps ovny (1978).mkv", duration_sec=7200)
    assert spaced.tier in (MatchTier.STRONG, MatchTier.SOLID) and spaced.evidence["title_contains_alias"]
    # Joining words never accepts another film of a different year.
    assert classify_candidate(SPLIT_FILM, SPLIT_NAME.replace("1978", "2011"), duration_sec=7200).reason == "wrong_year"


def test_discovery_finds_the_split_word_upload_for_the_film(monkeypatch):
    provider = FastShareEnglishProvider(None, None, english_titles={996: "Jak dostat tatínka do polepšovny"})
    terms = routed(monkeypatch, provider, {
        "Jak dostat tati nka do poleps ovny 1978": [api_file(35773650, SPLIT_NAME)]})
    found = provider.search_candidates(SPLIT_FILM, time.monotonic() + 60)
    assert [c.source_id for c in found] == ["fastshare:35773650"]
    assert "Jak dostat tati nka do poleps ovny 1978" in terms


@pytest.mark.parametrize(("title", "term", "filename", "year"), [
    ("Juste une question d’amour", "Juste une question damour 2000",
     "Juste une question damour (2000) CZ titulky.mp4", 2000),
    ("The Pervert's Guide to Ideology", "The Perverts Guide to Ideology 2012",
     "The Perverts Guide to Ideology (2012).mp4", 2012),
])
def test_discovery_finds_files_indexed_with_an_elided_apostrophe(monkeypatch, title, term, filename, year):
    film = Film(1, "film", title, title, year, 120, "en")
    provider = FastShareEnglishProvider(None, None, english_titles={1: title})
    terms = routed(monkeypatch, provider, {
        term: [api_file(123, filename), api_file(456, filename.replace(str(year), "1999"))],
    })
    found = provider.search_candidates(film, time.monotonic() + 60)
    assert [candidate.source_id for candidate in found] == ["fastshare:123"]
    assert term in terms


def test_discovery_finds_a_title_indexed_without_its_internal_slash(monkeypatch):
    film = Film(31257, "slashback", "Slash/Back", "Slash/Back", 2022, 87, "en")
    provider = FastShareEnglishProvider(None, None, english_titles={31257: "Slash/Back"})
    filenames = (
        "SlashBack (2022) CZ titulky -.mkv",
        "SlashBack (2018).mkv",
        "SlashBack 2 (2022).mkv",
        "SlashBack (2022) S01E01.mkv",
    )
    rows = [api_file(34845646 + offset, name) for offset, name in enumerate(filenames)]
    for row in rows:
        row["duration"]["value"] = "5233"
    terms = routed(monkeypatch, provider, {"SlashBack 2022": rows})

    found = provider.search_candidates(film, time.monotonic() + 60)

    assert terms[:2] == ["Slash Back 2022", "SlashBack 2022"]
    assert [row.source_id for row in found] == ["fastshare:34845646"]
    assert fastshare.search_terms("Romeo / Juliet 2022") == ["Romeo Juliet 2022"]
    assert fastshare.search_terms("L’amour/Haïr 2022") == [
        "L amour Hair 2022", "Lamour Hair 2022", "L amour Hai r 2022",
        "Lamour Hai r 2022", "LamourHair 2022", "LamourHai r 2022",
    ]


def test_transfer_lookup_finds_a_split_word_upload_again(monkeypatch):
    provider, _ = provider_with(monkeypatch, [])
    row = api_file(35773650, SPLIT_NAME)
    terms = routed(monkeypatch, provider, {"Jak Dostat Tati nka Do Poleps ovny 1978": [row]})
    candidate = fs_candidate("35773650", url="https://fastshare.cloud/35773650/jak-dostat-tati-nka-do-poleps-ovny-1978-.mp4",
                             title=SPLIT_NAME, filename=SPLIT_NAME)
    detail = provider.refresh_approved(candidate)
    assert detail.download_url == "https://data7.fastshare.cloud/download.php?id=35773650"
    assert terms == ["Jak Dostat Tatinka Do Polepsovny 1978", "Jak Dostat Tati nka Do Poleps ovny 1978"]


# --- detail and download --------------------------------------------------


def test_detail_page_reads_the_original_filename_and_current_download_host():
    detail = fastshare.parse_detail_page(DETAIL, fs_candidate())
    assert detail.filename == "The.Film.2000.1080p.CZ.titulky.mkv"
    assert detail.download_url == "https://data7.fastshare.cloud/download.php?id=4242"
    assert detail.sample_url == detail.download_url


def test_removed_file_is_unavailable_and_a_page_without_its_link_is_an_error():
    with pytest.raises(SourceUnavailable):
        fastshare.parse_detail_page(REMOVED, fs_candidate())
    with pytest.raises(fastshare.FastShareError):
        fastshare.parse_detail_page(DETAIL.replace("id=4242", "id=4243"), fs_candidate())


def test_discovery_claims_no_page_subtitles_for_fastshare(monkeypatch):
    provider, _ = provider_with(monkeypatch, [lookup_reply()], cls=FastShareEnglishProvider)
    html, detail = provider.detail_page(fs_candidate())
    assert html == "" and detail.download_url.endswith("id=4242")


def download_session(reply):
    session = Mock()
    session.get.return_value = reply
    return session


def test_upload_refresh_proves_media_with_a_one_byte_range(monkeypatch):
    media = Reply(206, headers={"Content-Type": "application/force-download",
                                "Content-Range": "bytes 0-0/1989632275"})
    session = download_session(media)
    provider, _ = provider_with(monkeypatch, [lookup_reply()])
    detail = provider.refresh_approved(fs_candidate(), session=session)
    assert detail.download_url == "https://data7.fastshare.cloud/download.php?id=4242"
    assert session.get.call_args.kwargs["headers"]["Range"] == "bytes=0-0"


@pytest.mark.parametrize("reply, error", [
    (Reply(200, headers={"Content-Type": "text/html; charset=utf-8"}), PremiumRequiredError),
    (Reply(404), SourceUnavailable),
    (Reply(200, headers={"Content-Type": "video/x-matroska"}), fastshare.FastShareError),
])
def test_upload_refresh_refuses_a_page_or_missing_file(monkeypatch, reply, error):
    provider, _ = provider_with(monkeypatch, [lookup_reply()])
    with pytest.raises(error):
        provider.refresh_approved(fs_candidate(), session=download_session(reply))


@pytest.mark.parametrize("url", ["https://fastshare.cloud/9999/x", "https://evil.example/4242/x"])
def test_upload_refresh_refuses_a_redirect_to_another_file(monkeypatch, url):
    provider, _ = provider_with(monkeypatch, [Reply(payload=search_payload([], 0)), Reply(text=DETAIL, url=url)])
    with pytest.raises(fastshare.FastShareError):
        provider.refresh_approved(fs_candidate(), session=download_session(Reply(206)))


def test_runner_outside_czechia_takes_the_link_from_the_api_not_the_page(monkeypatch):
    # Regression: the detail page shows GitHub runners "Soubor byl smazán."
    # without a link, so every FastShare candidate failed and no film passed.
    provider, calls = provider_with(monkeypatch, [lookup_reply(host="data3"), Reply(text=GEO_BLOCKED)],
                                    cls=FastShareEnglishProvider)
    html, detail = provider.detail_page(fs_candidate(filename="The.Film.2000.1080p.CZ.titulky.mkv"))
    assert html == ""
    assert detail.download_url == detail.sample_url == "https://data3.fastshare.cloud/download.php?id=4242"
    assert detail.filename == "The.Film.2000.1080p.CZ.titulky.mkv"
    assert len(calls) == 1 and parse_qs(urlsplit(calls[0]).query)["term"] == ["The Film 2000 1080p CZ titulky"]


def test_lookup_skips_other_files_and_pages_on_to_the_one_asked_for(monkeypatch):
    first = Reply(payload=search_payload([api_file(n, f"The.Film.{n}.mkv") for n in range(1, 200)], 250))
    second = Reply(payload=search_payload([api_file(4242, "The.Film.2000.1080p.mkv")], 250))
    provider, calls = provider_with(monkeypatch, [first, second])
    detail = provider.refresh_approved(fs_candidate())
    assert detail.download_url == "https://data7.fastshare.cloud/download.php?id=4242"
    assert [parse_qs(urlsplit(url).query)["page"] for url in calls] == [["1"], ["2"]]


def test_a_file_the_api_does_not_list_falls_back_to_its_detail_page(monkeypatch):
    provider, calls = provider_with(monkeypatch, [Reply(payload=search_payload([api_file(1, "Other.mkv")], 1)),
                                                  Reply(text=DETAIL, url="https://fastshare.cloud/4242/x")])
    detail = provider.refresh_approved(fs_candidate())
    assert detail.download_url == "https://data7.fastshare.cloud/download.php?id=4242"
    assert calls[1] == fs_candidate().url


def test_a_blocked_page_is_a_retryable_error_never_a_removed_source(monkeypatch):
    # Outside Czechia the page claims every file is deleted. That must not
    # drop a source as removed; the film is only retried.
    provider, _ = provider_with(monkeypatch, [Reply(payload=search_payload([], 0)),
                                              Reply(text=GEO_BLOCKED, url="https://fastshare.cloud/4242/x")])
    with pytest.raises(fastshare.FastShareError) as raised:
        provider.refresh_approved(fs_candidate())
    assert not isinstance(raised.value, SourceUnavailable)


def test_an_unrecognized_lookup_reply_is_an_error(monkeypatch):
    provider, _ = provider_with(monkeypatch, [Reply(text="<html>challenge</html>")])
    with pytest.raises(fastshare.FastShareError):
        provider.refresh_approved(fs_candidate())


def test_lookup_term_is_the_filename_without_its_extension():
    assert fastshare.lookup_term(fs_candidate(filename="Mazací hlava (1977).mkv")) == "Mazaci hlava 1977"
    assert fastshare.lookup_term(fs_candidate(filename=None, title="Film 2000 mkv")) == "Film 2000 mkv"


def test_fastshare_subtitles_work_where_the_detail_page_is_blocked(monkeypatch):
    session = requests.Session()
    fastshare.activate(session, TOKEN)
    replies = [lookup_reply(host="data3"),
               Reply(206, headers={"Content-Type": "application/force-download", "Content-Range": "bytes 0-0/10"})]
    requested = []

    def get(url, *a, **k):
        requested.append(url)
        return replies.pop(0)
    session.get = get
    seen = []
    monkeypatch.setattr("marketa_sync.media.subtitle_media._extract_embedded",
                        lambda resolved, source_id, *, deadline: seen.append(resolved) or (b"1", {}))
    extract_original(session, {"source_id": "fastshare:4242", "source_url": "https://fastshare.cloud/4242/x",
                               "source_filename": "The.Film.2000.1080p.CZ.titulky.mkv"})
    assert seen == ["https://data3.fastshare.cloud/download.php?id=4242"]
    assert not any(url.startswith("https://fastshare.cloud/") for url in requested)


def test_unstable_fastshare_rows_are_not_sources():
    assert not stable_source({"source_id": "fastshare:4242", "source_url": "https://fastshare.cz/4242/x"})
    assert not stable_source({"source_id": "fastshare:4242", "source_url": "https://fastshare.cloud/4243/x"})
    assert not stable_source({"source_id": "fastshare:4242", "source_url": "https://fastshare.cloud/4242/x?a=1"})
    assert stable_source({"source_id": "123", "source_url": "https://sdilej.cz/123/film.mkv"})


def test_relay_never_uploads_an_html_page_as_the_film():
    target = Mock()
    source = download_session(Reply(200, headers={"Content-Type": "text/html"}))
    allocating = Mock()
    with pytest.raises(PrehrajtoError, match="web page"):
        relay_upload(target, source, fs_candidate(download_url="https://data7.fastshare.cloud/download.php?id=4242"),
                     "The Film", on_allocating=allocating, require_gateway_receipt=True)
    allocating.assert_not_called()
    target.post.assert_not_called()


# --- login and stored session --------------------------------------------


class LoginSession(requests.Session):
    def __init__(self, replies):
        super().__init__()
        self.replies = list(replies)
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.replies.pop(0)


def test_login_activates_the_token_for_the_site_and_media_tools(monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    printed = []
    monkeypatch.setattr("builtins.print", lambda *a, **_: printed.append(" ".join(map(str, a))))
    session = LoginSession([
        Reply(payload={"user": {"hash": TOKEN, "unlimited": True}}),
        Reply(text=ACCOUNT),
    ])
    assert fastshare.login("user@example.com", SECRET, session=session) is session
    assert session.calls[0][1]["params"]["process"] == "login"
    assert fastshare.session_token(session) == TOKEN
    assert {c.domain for c in session.cookies} == {".fastshare.cz", ".fastshare.cloud"}
    assert media_auth.input_options("https://data7.fastshare.cloud/download.php?id=1") == [
        "-headers", f"Cookie: FASTSHARE={TOKEN}\r\n"]
    assert printed == [f"::add-mask::{TOKEN}"]


@pytest.mark.parametrize("reply, error", [
    (Reply(401, payload={"response": "INVALID_LOGIN"}), SdilejError),
    (Reply(400, payload={"response": "INVALID_LOGIN"}), SdilejError),
    (Reply(429, headers={"Retry-After": "2400"}), SourceLoginRateLimited),
    (Reply(payload={"user": {"hash": TOKEN, "unlimited": False}}), PremiumRequiredError),
    (Reply(payload={"user": {}}), SdilejError),
    (Reply(text="<html></html>"), SdilejError),
])
def test_login_errors_never_contain_the_credentials(reply, error):
    with pytest.raises(error) as raised:
        fastshare.login("user@example.com", SECRET, session=LoginSession([reply]))
    text = f"{raised.value!r} {raised.value} {raised.value.__cause__!r} {raised.value.__context__!r}"
    assert SECRET not in text and "user@example.com" not in text and "api_kodi" not in text
    if error is SourceLoginRateLimited:
        assert raised.value.retry_after == 2400 and "FastShare" in str(raised.value)
    if reply.status_code in {400, 401}:
        assert raised.value.permanent


def test_login_transport_error_hides_the_request_url():
    session = LoginSession([])
    session.get = Mock(side_effect=requests.ConnectionError(f"https://fastshare.cz/api?password={SECRET}"))
    with pytest.raises(SdilejError) as raised:
        fastshare.login("user@example.com", SECRET, session=session)
    assert raised.value.__cause__ is None and raised.value.__suppress_context__
    assert SECRET not in str(raised.value)


@pytest.mark.parametrize("replies, diagnostic", [
    ([Reply(400, payload={"response": "INVALID_LOGIN"})], "login_invalid_credentials http_status=400"),
    ([Reply(403, text=SECRET)], "login_rejected http_status=403"),
    ([Reply(503, text=SECRET)], "login_http_error http_status=503"),
    ([Reply(text=SECRET)], "login_invalid_response http_status=200"),
    ([Reply(payload={"user": {"hash": SECRET, "unlimited": True}})],
     "login_invalid_token"),
    ([Reply(payload={"user": {"hash": TOKEN, "unlimited": True}}), Reply(503, text=SECRET)],
     "account_http_error http_status=503"),
    ([Reply(payload={"user": {"hash": TOKEN, "unlimited": True}}), Reply(text=SECRET)],
     "account_not_authenticated"),
])
def test_command_logs_safe_fastshare_failure_reason(replies, diagnostic, monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(cli, "main", lambda: fastshare.login(
        "user@example.com", SECRET, session=LoginSession(replies)))
    with pytest.raises(SystemExit) as raised:
        cli.run()
    assert raised.value.code == 1
    assert capsys.readouterr().out == f"failed=FastShareError reason={diagnostic}\n"


def test_command_hides_unstructured_fastshare_error(monkeypatch, capsys):
    def fail():
        raise fastshare.FastShareError(SECRET)

    monkeypatch.setattr(cli, "main", fail)
    with pytest.raises(SystemExit) as raised:
        cli.run()
    assert raised.value.code == 1
    assert capsys.readouterr().out == "failed=FastShareError\n"


def cache(tmp_path, key=None):
    import base64
    return FastShareSessionCache(tmp_path, key or base64.urlsafe_b64encode(b"k" * 32).decode(), "user", SECRET)


def test_stored_session_is_encrypted_and_reused_without_a_new_login(tmp_path, monkeypatch):
    stored = requests.Session()
    fastshare.activate(stored, TOKEN)
    cache(tmp_path).save(stored)
    [path] = tmp_path.iterdir()
    assert TOKEN.encode() not in path.read_bytes() and b"user" not in path.read_bytes()
    monkeypatch.setattr(requests.Session, "get", lambda self, url, **_: Reply(text=ACCOUNT))
    restored = cache(tmp_path).restore()
    assert fastshare.session_token(restored) == TOKEN and restored.source_session_restored


def test_expired_stored_session_is_deleted(tmp_path, monkeypatch):
    stored = requests.Session()
    fastshare.activate(stored, TOKEN)
    cache(tmp_path).save(stored)
    monkeypatch.setattr(requests.Session, "get", lambda self, url, **_: Reply(text="<a>Přihlásit</a>"))
    assert cache(tmp_path).restore() is None
    assert list(tmp_path.iterdir()) == []


def test_stored_session_of_a_downgraded_account_or_rate_limit_is_reported(tmp_path, monkeypatch):
    stored = requests.Session()
    fastshare.activate(stored, TOKEN)
    cache(tmp_path).save(stored)
    monkeypatch.setattr(requests.Session, "get", lambda self, url, **_: Reply(text="Odhlásit se"))
    with pytest.raises(PremiumRequiredError):
        cache(tmp_path).restore()
    monkeypatch.setattr(requests.Session, "get", lambda self, url, **_: Reply(429, headers={"Retry-After": "60"}))
    with pytest.raises(SourceLoginRateLimited):
        cache(tmp_path).restore()


def test_another_key_cannot_read_the_stored_session(tmp_path):
    import base64
    stored = requests.Session()
    fastshare.activate(stored, TOKEN)
    cache(tmp_path).save(stored)
    assert cache(tmp_path, base64.urlsafe_b64encode(b"x" * 32).decode()).restore() is None


def test_session_cache_and_login_follow_the_active_provider(tmp_path, monkeypatch):
    import base64
    monkeypatch.setenv("SOURCE_PROVIDER", "fastshare")
    monkeypatch.setenv("FASTSHARE_SESSION_CACHE_DIR", str(tmp_path / "fastshare"))
    monkeypatch.setenv("FASTSHARE_SESSION_CACHE_KEY", base64.urlsafe_b64encode(b"k" * 32).decode())
    monkeypatch.setenv("FASTSHARE_EMAIL", "user")
    monkeypatch.setenv("FASTSHARE_PASSWORD", SECRET)
    monkeypatch.delenv("SDILEJ_EMAIL", raising=False)
    fresh = requests.Session()
    fastshare.activate(fresh, TOKEN)
    login = Mock(return_value=fresh)
    sdilej_login = Mock()
    monkeypatch.setattr(cli.fastshare, "login", login)
    monkeypatch.setattr(cli, "source_login", sdilej_login)
    assert cli.source_session() is fresh
    login.assert_called_once_with("user", SECRET)
    sdilej_login.assert_not_called()
    assert len(list((tmp_path / "fastshare").iterdir())) == 1
    # The next run reuses the stored token instead of logging in again.
    monkeypatch.setattr(requests.Session, "get", lambda self, url, **_: Reply(text=ACCOUNT))
    assert fastshare.session_token(cli.source_session()) == TOKEN
    login.assert_called_once()


def test_provider_switch_selects_fastshare_classes(monkeypatch):
    monkeypatch.delenv("SOURCE_PROVIDER", raising=False)
    assert source_provider.active() == "sdilej"
    assert english_provider_type() is EnglishProvider
    assert type(cli.upload_provider(None)).__name__ == "SdilejProvider"
    monkeypatch.setenv("SOURCE_PROVIDER", "fastshare")
    assert english_provider_type() is FastShareEnglishProvider
    assert isinstance(cli.upload_provider(None), fastshare.FastShareProvider)
    monkeypatch.setenv("SOURCE_PROVIDER", "other")
    with pytest.raises(SystemExit):
        source_provider.active()


# --- cooldowns -------------------------------------------------------------


def test_sdilej_cooldown_never_delays_fastshare_logins(tmp_path, monkeypatch):
    (tmp_path / "state").mkdir()
    (tmp_path / SOURCE_LOGIN_COOLDOWN).write_text(f"{int(time.time()) + 86400}\n")
    (tmp_path / FASTSHARE_LOGIN_COOLDOWN).write_text("0\n")
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    login = Mock(return_value="fastshare-session")
    monkeypatch.setenv("SOURCE_PROVIDER", "fastshare")
    assert source_access.session_or_defer(tmp_path, login, durable=False) == "fastshare-session"
    monkeypatch.setenv("SOURCE_PROVIDER", "sdilej")
    assert source_access.session_or_defer(tmp_path, login, durable=False) is None
    login.assert_called_once()


def test_fastshare_429_cools_down_only_fastshare(tmp_path, monkeypatch):
    (tmp_path / "state").mkdir()
    (tmp_path / SOURCE_LOGIN_COOLDOWN).write_text("0\n")
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.setenv("SOURCE_PROVIDER", "fastshare")
    limited = Mock(side_effect=SourceLoginRateLimited(60, "FastShare"))
    assert source_access.session_or_defer(tmp_path, limited, durable=False) is None
    assert int((tmp_path / FASTSHARE_LOGIN_COOLDOWN).read_text()) > time.time() + 1700
    assert (tmp_path / SOURCE_LOGIN_COOLDOWN).read_text() == "0\n"


def test_repository_starts_with_an_open_fastshare_cooldown():
    assert (Path(__file__).parents[1] / FASTSHARE_LOGIN_COOLDOWN).read_text().strip() == "0"


# --- duplicate guards ------------------------------------------------------


def named(pipelines):
    for pipeline in pipelines.values():
        pipeline.name_builder = lambda film, _: f"Film {film.cr_film_id}"
    return pipelines


def fs_source(number, language="cs", subtitles=False):
    base = sdilej_candidate("1", language=language, subtitles=subtitles)
    return replace(base, source_id=f"fastshare:{number}",
                   url=f"https://fastshare.cloud/{number}/the.film.2000.mkv")


def test_fastshare_mode_uploads_only_fastshare_rows_but_keeps_sdilej_rows_bound(tmp_path, monkeypatch):
    film, pipelines = setup(tmp_path)
    second = replace(film, cr_film_id=2, priority_rank=2)
    third = replace(film, cr_film_id=3, priority_rank=3)
    cz = named(pipelines)["cz"]
    cz._record_verified_source(film, sdilej_candidate("123", language="cs"), "The Film CZ Dabing")
    cz._record_verified_source(second, fs_source(77), "Second CZ Dabing")
    # A FastShare alias of a Sdílej-era source ID can never be uploaded twice.
    cz._record_verified_source(third, fs_source(88), "Third CZ Dabing")
    cz.state.film(3).update({"upload": {"target_video_id": "999", "source_id": "fastshare:88"}})
    monkeypatch.setenv("SOURCE_PROVIDER", "fastshare")
    plans = ordered_plans(pipelines, [film, second, third], 10)
    assert [(lane, row["selected"]["source_id"]) for lane, row in plans] == [("cz", "fastshare:77")]
    monkeypatch.setenv("SOURCE_PROVIDER", "sdilej")
    plans = ordered_plans(pipelines, [film, second, third], 10)
    assert [(lane, row["selected"]["source_id"]) for lane, row in plans] == [("cz", "123")]


def test_reserved_sdilej_source_still_blocks_its_alias_in_fastshare_mode(tmp_path, monkeypatch):
    film, pipelines = setup(tmp_path)
    alias = replace(film, cr_film_id=2, priority_rank=2)
    named(pipelines)["cz"]._record_verified_source(alias, fs_source(77), "Alias CZ Dabing")
    monkeypatch.setenv("SOURCE_PROVIDER", "fastshare")
    assert ordered_plans(pipelines, [alias], 10, reserved_sources={"fastshare:77"}) == []


class Checkpoints:
    def __init__(self, root):
        self.root = root

    def read_remote_files(self, paths):
        return {p: (self.root / p).read_text() for p in paths}

    def __call__(self, path, event):
        pass


def search_only(films, monkeypatch, found):
    providers = {kind: FastShareEnglishProvider(None, None, english_titles={f.cr_film_id: f.title for f in films},
                                                czech_audio=kind == "cz")
                 for kind in ("cz", "original")}
    searched = []
    for provider in providers.values():
        def search(query, provider=provider):
            searched.append(query)
            return list(found)
        monkeypatch.setattr(provider, "search_by_quality", search)
    return providers, searched


def test_fastshare_search_replaces_a_waiting_sdilej_row_but_never_an_owned_target(tmp_path, monkeypatch):
    film, pipelines = setup(tmp_path)
    uploaded = replace(film, cr_film_id=2, priority_rank=2)
    names = {1: "The Film", 2: "The Film"}
    for number, (lane, pipeline) in enumerate(named(pipelines).items(), 101):
        source = sdilej_candidate(str(number), language="cs" if lane == "cz" else "en", subtitles=lane == "en")
        pipeline._record_verified_source(film, source, "The Film")
        pipeline.state.film(2).update({"upload": {"target_video_id": f"7{number}", "source_id": str(number + 10)}})
        pipeline.state.save("success")
        pipeline.selected_sources.compact()
    monkeypatch.setenv("SOURCE_PROVIDER", "fastshare")
    found = fs_source(555)
    providers, searched = search_only([film, uploaded], monkeypatch, [found, fs_source(556)])
    monkeypatch.setattr(FastShareEnglishProvider, "discover",
                        lambda self, f, c=None: [found] if self.czech_audio else [])
    monkeypatch.setattr(FastShareEnglishProvider, "discover_variants", lambda self, f, c=None: {})
    monkeypatch.setattr(FastShareEnglishProvider, "refresh_approved", lambda self, c, session=None: c)
    prepare_films(tmp_path, [film, uploaded], names, None, 0, 1, Checkpoints(tmp_path), providers)
    assert searched  # the waiting Sdílej film was searched on FastShare
    progress = json.loads((tmp_path / "state/film-discovery.json").read_text())
    assert set(progress) == {"1"}
    rows = {lane: make_pipeline(tmp_path, lane, names).selected_sources for lane in VARIANTS}
    assert rows["cz"].get(1)["source_id"] == "fastshare:555"
    assert rows["en"].get(1)["source_id"] == "102"
    # Film 2 owns a target in every lane, so FastShare never searches it.
    assert rows["cz"].get(2) is None


def test_fastshare_source_already_known_is_never_recorded_twice(tmp_path, monkeypatch):
    film, pipelines = setup(tmp_path)
    other = replace(film, cr_film_id=2, priority_rank=2)
    named(pipelines)["cz"]._record_verified_source(other, fs_source(555), "Other CZ Dabing")
    pipelines["cz"].selected_sources.compact()
    monkeypatch.setenv("SOURCE_PROVIDER", "fastshare")
    found = fs_source(555)
    providers, _ = search_only([film], monkeypatch, [found, fs_source(556)])
    monkeypatch.setattr(FastShareEnglishProvider, "discover",
                        lambda self, f, c=None: [found] if self.czech_audio else [])
    monkeypatch.setattr(FastShareEnglishProvider, "discover_variants", lambda self, f, c=None: {})
    monkeypatch.setattr(FastShareEnglishProvider, "refresh_approved", lambda self, c, session=None: c)
    prepare_films(tmp_path, [film], {1: "The Film", 2: "The Film"}, None, 0, 1, Checkpoints(tmp_path), providers)
    progress = json.loads((tmp_path / "state/film-discovery.json").read_text())
    assert progress["1"]["variants"]["cz"] == "not_found"
    assert make_pipeline(tmp_path, "cz", {1: "x"}).selected_sources.get(1) is None


# --- media tools -------------------------------------------------------------


def test_media_headers_only_reach_https_fastshare_hosts():
    media_auth.register("fastshare.cloud", "Cookie: FASTSHARE=x\r\n")
    assert media_auth.input_options("https://data7.fastshare.cloud/download.php?id=1")
    assert media_auth.input_options("https://fastshare.cloud/1/x")
    assert media_auth.input_options("http://data7.fastshare.cloud/download.php?id=1") == []
    assert media_auth.input_options("https://evilfastshare.cloud/x") == []
    assert media_auth.input_options("https://sdilej.cz/1/x") == []
    with pytest.raises(ValueError):
        media_auth.register("fastshare.cloud", "Cookie: no-crlf")


def test_ffprobe_and_whisper_sampling_send_the_fastshare_cookie(monkeypatch, tmp_path):
    media_auth.register("fastshare.cloud", "Cookie: FASTSHARE=x\r\n")
    url = "https://data7.fastshare.cloud/download.php?id=1"
    commands = []

    def run(arguments, *args, **kwargs):
        commands.append(arguments)
        return '{"streams": []}'
    monkeypatch.setattr("marketa_sync.discovery.run_media", run)
    with pytest.raises(SdilejError):
        probe_original(url)  # no video stream in the fake reply

    def ffmpeg(command, **_):
        commands.append(command)
        return SimpleNamespace(returncode=1)
    monkeypatch.setattr("marketa_sync.media.language.subprocess.run", ffmpeg)
    detector = WhisperLanguageDetector.__new__(WhisperLanguageDetector)
    detector.seconds = 30
    with pytest.raises(Exception):
        detector._detect_at(url, 60)
    for command in commands:
        position = command.index(url)
        assert command[position - 2:position] == ["-headers", "Cookie: FASTSHARE=x\r\n"] or \
            command[position - 3:position - 1] == ["-headers", "Cookie: FASTSHARE=x\r\n"]


def test_subtitles_never_contact_the_inactive_host():
    session = Mock()
    session.cookies = requests.cookies.RequestsCookieJar()
    with pytest.raises(SubtitleUnavailable, match="source_provider_inactive"):
        extract_original(session, {"source_id": "fastshare:1", "source_url": "https://fastshare.cloud/1/x"})
    fastshare_session = requests.Session()
    fastshare.activate(fastshare_session, TOKEN)
    fastshare_session.get = Mock()
    with pytest.raises(SubtitleUnavailable, match="source_provider_inactive"):
        extract_original(fastshare_session, {"source_id": "123", "source_url": "https://sdilej.cz/123/x"})
    session.get.assert_not_called()
    fastshare_session.get.assert_not_called()


def test_fastshare_subtitles_read_the_embedded_track(monkeypatch):
    session = requests.Session()
    fastshare.activate(session, TOKEN)
    replies = [lookup_reply(),
               Reply(206, headers={"Content-Type": "application/force-download",
                                   "Content-Range": "bytes 0-0/10"})]
    session.get = lambda *a, **k: replies.pop(0)
    seen = []

    def embedded(resolved, source_id, *, deadline):
        seen.append((resolved, source_id))
        return b"1\r\n", {"method": "original_embedded_track"}
    monkeypatch.setattr("marketa_sync.media.subtitle_media._extract_embedded", embedded)
    extract_original(session, {"source_id": "fastshare:4242", "source_url": "https://fastshare.cloud/4242/x"})
    assert seen == [("https://data7.fastshare.cloud/download.php?id=4242", "fastshare:4242")]


def test_subtitle_extraction_rejects_unstable_fastshare_rows():
    session = requests.Session()
    fastshare.activate(session, TOKEN)
    session.get = Mock()
    with pytest.raises(SubtitleUnavailable, match="source_provenance_invalid"):
        extract_original(session, {"source_id": "fastshare:1", "source_url": "https://fastshare.cz/1/x"})
    session.get.assert_not_called()


def test_workflows_switch_the_source_host_by_repository_variable():
    root = Path(__file__).parents[1]
    action = (root / ".github/actions/source-session/action.yml").read_text()
    assert "SOURCE_PROVIDER: ${{ inputs.provider }}" in action
    assert "FASTSHARE_SESSION_CACHE_KEY: ${{ inputs.fastshare-cache-key }}" in action
    health = (root / ".github/workflows/pipeline-health.yml").read_text()
    assert FASTSHARE_LOGIN_COOLDOWN in health and SOURCE_LOGIN_COOLDOWN in health
    for name in ("sync.yml", "repair.yml"):
        workflow = (root / ".github/workflows" / name).read_text()
        assert "fastshare-password: ${{ secrets.FASTSHARE_PASSWORD }}" in workflow
        assert workflow.count("FASTSHARE_PASSWORD: ${{ secrets.FASTSHARE_PASSWORD }}") == workflow.count(
            "SDILEJ_PASSWORD: ${{ secrets.SDILEJ_PASSWORD }}")


def test_title_the_source_does_not_list_is_not_searched_again_with_extra_words(monkeypatch):
    film = Film(7, "film", "Unlisted Film", "Unlisted Film", 2001, 100, "en")
    provider = FastShareEnglishProvider(None, None, english_titles={7: "Unlisted Film"})
    terms = routed(monkeypatch, provider, {})
    assert provider.search_candidates(film, time.monotonic() + 60) == []
    # The year query and the plain title cannot be skipped; the suffix queries
    # only narrow the plain title, which already lists nothing.
    assert terms == ["Unlisted Film 2001", "Unlisted Film"]


def test_listed_title_still_runs_every_narrowing_query(monkeypatch):
    film = Film(8, "film", "Listed Film", "Listed Film", 2001, 100, "en")
    provider = FastShareEnglishProvider(None, None, english_titles={8: "Listed Film"})
    terms = routed(monkeypatch, provider, {"Listed Film": [api_file(5, "Listed Film (2001).mp4")]})
    provider.search_candidates(film, time.monotonic() + 60)
    assert terms == ["Listed Film 2001", "Listed Film", "Listed Film en", "Listed Film eng",
                     "Listed Film cz titulky", "Listed Film cz tit"]


def test_non_conjunctive_source_keeps_the_full_query_list(monkeypatch):
    film = Film(9, "film", "Unlisted Film", "Unlisted Film", 2001, 100, "en")
    provider = EnglishProvider(None, None, english_titles={9: "Unlisted Film"})
    queried = []
    monkeypatch.setattr(provider, "search_by_quality", lambda query: queried.append(query) or [])
    provider.search_candidates(film, time.monotonic() + 60)
    assert len(queried) == 6


@pytest.mark.parametrize(("filename", "decoded"), [
    ("Harry &amp; Meghan (2019).mp4", "Harry & Meghan (2019).mp4"),
    ("Rock &#38; Roll (2010).mkv", "Rock & Roll (2010).mkv"),
    ("Rock & Roll (2010).mkv", "Rock & Roll (2010).mkv"),
])
def test_search_results_decode_html_entities_in_filenames(filename, decoded):
    rows, _ = fastshare.parse_search_json(search_payload([api_file(4242, filename)], 1))

    assert rows[0].title == rows[0].filename == decoded
    assert fastshare.lookup_term(rows[0]) == fastshare.search_term(decoded.rsplit(".", 1)[0])
