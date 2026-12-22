from dataclasses import replace
import json
from types import SimpleNamespace
import time

import pytest

from marketa_sync.cli import make_pipeline, ordered_plans
from marketa_sync.discovery import EnglishProvider, FastShareEnglishProvider, discover_for_lanes
from marketa_sync.history import VARIANTS
from marketa_sync.media.prehrajto import relay_upload, uploaded_video_id_by_name
from marketa_sync.media.sdilej import SdilejError
from marketa_sync.media.subtitle_backfill import source_map
from marketa_sync.source_repair import FEED_PATH, apply_replacements, repair_sources
from test_marketa import candidate
from test_source_repair import failed, setup
from test_transfer_state import SourceSession, TargetSession


def test_later_search_page_requires_language_check_and_all_lanes_share_search(tmp_path, monkeypatch):
    film, _ = setup(tmp_path)
    cz = EnglishProvider(None, None, english_titles={1: "The Film"}, czech_audio=True)
    original = EnglishProvider(None, None, english_titles={1: "The Film"})
    pages = []
    def get(url):
        pages.append(url)
        second_page = url.endswith("?page=2")
        source = "2" if second_page else "1"
        html = (f'<div class="videobox"><a href="/{source}/film.mkv" title="The Film 2000"></a>'
                '<p>Délka 02:00:00</p></div>')
        if not second_page:
            html += '<a rel="next" href="?page=2">Next</a>'
        return SimpleNamespace(text=html)
    monkeypatch.setattr(cz, "_get", get)
    checked = []
    def verify(provider, _, c):
        checked.append((provider.czech_audio, c.source_id))
        if provider.czech_audio == (c.source_id == "1"):
            return candidate(c.source_id, language="cs" if provider.czech_audio else "en")
    monkeypatch.setattr(EnglishProvider, "verify_english", verify)
    selected, statuses = discover_for_lanes(film, VARIANTS, {"cz": cz, "original": original},
                                             time.monotonic() + 40, single_lane="en_plain")
    assert set(checked) == {(cz_audio, source_id) for cz_audio in [True, False] for source_id in ["1", "2"]}
    assert len(pages) == len(set(pages)) and any("page=2" in page for page in pages)
    assert {v: c.source_id for v, c in selected.items()} == {"cz": "1", "en_plain": "2"}
    assert statuses == {"cz": "verified", "en": "not_found", "en_plain": "verified"}


@pytest.mark.parametrize("next_link", ["?page=2", "https://example.org/other"])
def test_failed_or_untrusted_next_page_cannot_promote_a_lone_hit(tmp_path, monkeypatch, next_link):
    film, _ = setup(tmp_path)
    p = EnglishProvider(None, None, english_titles={1: "The Film"})
    def get(url):
        if url.endswith("?page=2"):
            raise SdilejError("Search unavailable")
        assert "example.org" not in url
        return SimpleNamespace(text=f'<div class="videobox"><a href="/1/f.mkv" title="The Film 2000"></a></div>'
                                    f'<a rel="next" href="{next_link}">Next</a>')
    monkeypatch.setattr(p, "_get", get)
    monkeypatch.setattr(p, "refresh_approved", lambda _: pytest.fail("Incomplete result must be deferred"))
    choices, statuses = discover_for_lanes(film, ["en_plain"], {"original": p}, time.monotonic() + 60,
                                            single_lane="en_plain")
    assert choices == {} and statuses == {"en_plain": "SdilejError"}


@pytest.mark.parametrize(("title", "indexed", "actual", "probe_expected", "status"), [
    ("The Film (2000).mkv", 3600, 7200, True, "verified"),
    ("The Film (2000).mkv", 3600, 3600, True, "not_found"),
    ("The Film (2000).mkv", 3599, 7200, False, "not_found"),
    ("The Film (1994).mkv", 3600, 7200, False, "not_found"),
    # No year in the name: a bare title is still checked against the real file.
    ("The Film.mp4", 3600, 7200, True, "verified"),
    ("The Film Part Two.mp4", 3600, 7200, False, "not_found"),
    ("The Film S01E01 (2000).mkv", 3600, 7200, False, "not_found"),
    ("An Unrelated Film (2000).mkv", 3600, 7200, False, "not_found"),
])
def test_fastshare_one_hour_search_runtime_requires_original_file_check(
    tmp_path, monkeypatch, title, indexed, actual, probe_expected, status
):
    film, _ = setup(tmp_path)
    source = replace(candidate("fastshare:123"), title=title, duration_sec=indexed)
    language = SimpleNamespace(detect_consensus=lambda *args, **kwargs: ("cs", 0.99))
    probes = []

    def probe(url):
        probes.append(url)
        return {
            "streams": [
                {"codec_type": "audio", "tags": {"language": "ces"}},
                {"codec_type": "video", "width": 1920, "height": 1080, "codec_name": "h264"},
            ],
            "format": {"duration": actual, "size": 5_000_000_000},
        }

    provider = FastShareEnglishProvider(
        None, language, english_titles={1: "The Film"}, czech_audio=True, probe=probe,
    )
    monkeypatch.setattr(provider, "search_by_quality", lambda _: [source])
    monkeypatch.setattr(
        provider, "detail_page",
        lambda candidate: ("", replace(candidate, download_url="https://example.test/film.mkv")),
    )
    monkeypatch.setattr(provider, "refresh_approved", lambda _: pytest.fail("Must check media before selection"))

    selected, statuses = discover_for_lanes(
        film, ["cz"], {"cz": provider}, time.monotonic() + 60, single_lane="cz",
    )

    assert statuses == {"cz": status}
    assert bool(probes) == probe_expected
    if status == "verified":
        assert selected["cz"].duration_sec == actual
        assert selected["cz"].audio_language == "cs"
    else:
        assert selected == {}


@pytest.mark.parametrize(("title", "indexed", "actual", "reviewed", "probe_expected", "status"), [
    ("The Film (2001).mkv", 3600, 5875, False, True, "verified"),
    ("The Film (2001).mkv", 3600, 3600, False, True, "not_found"),
    ("The Film (2001).mkv", 3600, 3600, True, True, "not_found"),
    ("The Film (2001).mkv", 3600, 5875, True, True, "verified"),
    ("The Film (2001).mkv", 3599, 5875, False, False, "not_found"),
    ("The Film (2002).mkv", 3600, 5875, False, False, "not_found"),
    ("The Film (2001) Part 1.mkv", 3600, 5875, False, False, "not_found"),
    ("The Film S01E01 (2001).mkv", 3600, 5875, False, False, "not_found"),
    ("The Other Film (2001).mkv", 3600, 5875, False, False, "not_found"),
])
def test_fastshare_one_hour_release_year_requires_original_file_check(
    tmp_path, monkeypatch, title, indexed, actual, reviewed, probe_expected, status
):
    film, _ = setup(tmp_path)
    film = replace(film, runtime_min=95)
    source = replace(candidate("fastshare:123"), title=title, duration_sec=indexed)
    probes = []

    def probe(url):
        probes.append(url)
        return {
            "streams": [
                {"codec_type": "audio", "tags": {"language": "ces"}},
                {"codec_type": "video", "width": 1920, "height": 1080, "codec_name": "h264"},
            ],
            "format": {"duration": actual, "size": 5_000_000_000},
        }

    provider = FastShareEnglishProvider(
        None, SimpleNamespace(detect_consensus=lambda *args, **kwargs: ("cs", 0.99)),
        english_titles={1: film.title}, czech_audio=True, probe=probe,
        editions={"1": [{"catalog_year": 2000, "release_year": 2001, "runtime_min": 95,
                         "reference": "https://example.test/edition"}]},
    )
    if reviewed:
        provider.review = SimpleNamespace(
            suggestion=lambda _: (source.source_id, "The Film 2001"),
            note_near_misses=lambda *_: None,
        )
    monkeypatch.setattr(provider, "search_by_quality", lambda _: [source])
    monkeypatch.setattr(provider, "detail_page",
                        lambda c: ("", replace(c, download_url="https://example.test/film.mkv")))
    monkeypatch.setattr(provider, "refresh_approved", lambda _: pytest.fail("Must check media before selection"))

    selected, statuses = discover_for_lanes(
        film, ["cz"], {"cz": provider}, time.monotonic() + 60, single_lane="cz",
    )

    assert statuses == {"cz": status}
    assert bool(probes) == probe_expected
    if status == "verified":
        assert selected["cz"].duration_sec == actual
        assert selected["cz"].match_evidence["edition_reference"] == "https://example.test/edition"
    else:
        assert selected == {}


@pytest.mark.parametrize("size,expected", [(800_000_000, "verified"), (250_000_000, "not_found")])
@pytest.mark.parametrize("title,edition", [
    ("The Film - komedie.Fr.It.US.2000.TVRip.CZ.mkv", True),
    ("The Film (2000) CZ.mkv", True),
    ("The Film (2000) CZ.mkv", False),
])
def test_lone_source_with_alternative_runtime_still_checks_media(
    tmp_path, monkeypatch, size, expected, title, edition
):
    film, _ = setup(tmp_path)
    source = replace(candidate("fastshare:123"), title=title, duration_sec=4920)
    provider = FastShareEnglishProvider(
        None, SimpleNamespace(detect_consensus=lambda *args, **kwargs: ("cs", 0.99)),
        english_titles={1: film.title}, czech_audio=True, runtime_reference=lambda _: None if edition else 82,
        editions={"1": [{"catalog_year": 2000, "release_year": 2000, "runtime_min": 82,
                         "reference": "https://example.test/edition"}]} if edition else None,
        probe=lambda _: {
            "streams": [{"codec_type": "audio", "tags": {"language": "ces"}},
                        {"codec_type": "video", "width": 960, "height": 540, "codec_name": "hevc"}],
            "format": {"duration": 4920, "size": size},
        },
    )
    monkeypatch.setattr(provider, "search_by_quality", lambda _: [source])
    monkeypatch.setattr(provider, "detail_page", lambda c: ("", replace(c, download_url="https://example.test/video")))
    monkeypatch.setattr(provider, "refresh_approved", lambda _: pytest.fail("Must check media"))
    selected, statuses = discover_for_lanes(
        film, ["cz"], {"cz": provider}, time.monotonic() + 60, single_lane="cz",
    )
    assert statuses["cz"] == expected
    assert bool(selected) == (expected == "verified")


def test_single_source_repair_keeps_one_original_filename_on_transfer_and_restart(tmp_path, monkeypatch):
    film, pipelines = failed(tmp_path)
    source = candidate("456")
    source_name = "The.Film (2000) CZ titulky.MKV"
    provider = EnglishProvider(None, None, english_titles={1: "The Film"}, czech_audio=True)
    monkeypatch.setattr(provider, "search_by_quality", lambda _: [source])
    monkeypatch.setattr(provider, "verify_english", lambda *_: pytest.fail("Single repair must bypass media checks"))
    monkeypatch.setattr(provider, "refresh_approved", lambda c: replace(c, filename=source_name, title=source_name))
    assert repair_sources(tmp_path, [film], {}, {"cz": provider}, 1, 1) == 1
    feed = json.loads((tmp_path / FEED_PATH).read_text())
    assert apply_replacements(pipelines, feed) == 1
    [(lane, plan)] = ordered_plans(pipelines, [film], 3)
    assert lane == "cz" and plan["display_name"] == source_name and not plan["needs_czech_subtitles"]
    pipelines[lane].state.record_prepared(1, "777", 7)
    restarted = {v: make_pipeline(tmp_path, v, {1: "The Film"}) for v in VARIANTS}
    assert apply_replacements(restarted, feed) == 0
    p = restarted[lane]
    assert p.selected_sources.candidate(1).source_id == "456"
    target = TargetSession()
    c = replace(p.selected_sources.candidate(1), download_url="https://data.sdilej.cz/file")
    receipt = relay_upload(target, SourceSession(b"payload"), c, plan["display_name"],
                           require_gateway_receipt=True, upload_requester=target.post)
    assert receipt.completed and b'filename="The.Film (2000) CZ titulky.MKV"' in target.uploaded_body
    assert b".MKV.mkv" not in target.uploaded_body
    target.renamed_to = source_name
    assert uploaded_video_id_by_name(target, source_name) == "777"
    p.target_session = target
    p.load_approved_plan([plan])
    p.execute([plan])
    upload = p.state.snapshot(1)["upload"]
    assert upload["target_video_id"] == "777" and upload["display_name"] == source_name
    assert upload["source_id"] == "456" and upload["preserve_source_name"]
    assert not source_map(p.state.path.parents[1])
    assert ordered_plans(restarted, [film], 3) == []


@pytest.mark.parametrize("preexisting", ["manifest", "allocated"])
def test_single_repair_cannot_duplicate_file_owned_by_another_lane(tmp_path, monkeypatch, preexisting):
    film, pipelines = failed(tmp_path)
    source = candidate("456")
    provider = EnglishProvider(None, None, english_titles={1: "The Film"}, czech_audio=True)
    monkeypatch.setattr(provider, "search_by_quality", lambda _: [source])
    monkeypatch.setattr(provider, "refresh_approved", lambda c: replace(c, filename="Original.MKV"))
    assert repair_sources(tmp_path, [film], {}, {"cz": provider}, 1, 1) == 1
    feed = json.loads((tmp_path / FEED_PATH).read_text())
    other = pipelines["en_plain"]
    if preexisting == "manifest":
        other._record_verified_source(film, source, "The Film")
    else:
        other.state.record_success(1, {"target_video_id": "42", "source_id": "456"})
    assert apply_replacements(pipelines, feed) == 0
    assert pipelines["cz"].selected_sources.candidate(1).source_id == "123"


def test_completed_source_under_another_catalog_id_is_not_uploaded_again(tmp_path, monkeypatch):
    from marketa_sync.producer import prepare_films
    film, pipelines = setup(tmp_path)
    source = candidate("456")
    pipelines["cz"].state.record_success(987, {"target_video_id": "42", "source_id": "456"})
    provider = EnglishProvider(None, None, english_titles={1: "The Film"}, czech_audio=True)
    monkeypatch.setattr(provider, "search_by_quality", lambda _: [source])
    monkeypatch.setattr(provider, "refresh_approved", lambda c: replace(c, filename="Original.MKV"))
    prepare_films(tmp_path, [film], {1: "The Film"}, None, 1, 1, providers={"cz": provider})
    fresh = {v: make_pipeline(tmp_path, v, {1: "The Film"}) for v in VARIANTS}
    assert ordered_plans(fresh, [film], 3) == []


def test_previously_verified_czech_audio_does_not_repeat_subtitle_or_language_checks(monkeypatch):
    from marketa_sync.discovery import POLICY
    from marketa_sync.media.models import Film
    film = Film(1, "film", "The Film", None, 2000, 120, "en")
    p = EnglishProvider(None, None, english_titles={1: "The Film"}, czech_audio=True)
    cached = candidate("456", language="cs")
    p.cache["1"] = {"456": {"policy": POLICY, "original_language": "en", "candidate": cached.to_dict()}}
    monkeypatch.setattr(p, "verify_english", lambda *_: pytest.fail("Czech audio needs no subtitle review"))
    assert p.discover(film, [cached]) == [cached]
