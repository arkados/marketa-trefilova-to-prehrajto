import pytest
import requests

from marketa_sync.discovery import EnglishProvider
from marketa_sync.media.models import Film, MatchTier
from marketa_sync.runtime_reference import RuntimeReference, tmdb_runtime, wikidata_runtime


def film(runtime, **kwargs):
    return Film(1, "don-giovanni", "Don Giovanni", None, 2009, runtime, "it", **kwargs)


def provider(reference):
    return EnglishProvider(None, None, english_titles={1: "Don Giovanni"}, runtime_reference=reference)


def test_wrong_catalogue_runtime_is_checked_against_independent_length():
    # Catalogue says 179 min, the real film (and the file) is 122-127 min.
    f = film(179)
    assert provider(lambda _: None)._match(f, "Don Giovanni (2009) CZ Titulky.mp4", 122 * 60).tier is MatchTier.REJECT
    match = provider(lambda _: 127)._match(f, "Don Giovanni (2009) CZ Titulky.mp4", 122 * 60)
    assert match.tier in {MatchTier.STRONG, MatchTier.SOLID}
    assert match.evidence["runtime_reference_min"] == 127 and match.evidence["catalogue_runtime_min"] == 179


@pytest.mark.parametrize(("title", "minutes", "reference"), [
    ("Don Giovanni (2010) CZ.mp4", 122, 127),       # wrong year stays rejected
    ("Don Giovanni 2 (2009).mp4", 122, 127),        # sequel stays rejected
    ("Don Giovanni (2009).mp4", 86, 127),           # still too short for the reference
    ("Don Giovanni (2009).mp4", 122, 179),          # reference agrees with the catalogue
])
def test_reference_runtime_never_lifts_other_checks(title, minutes, reference):
    assert provider(lambda _: reference)._match(film(179), title, minutes * 60).tier is MatchTier.REJECT


def test_matching_runtime_does_not_consult_the_reference():
    def boom(_):
        raise AssertionError("not needed")
    assert provider(boom)._match(film(122), "Don Giovanni (2009).mp4", 122 * 60).tier is MatchTier.STRONG


class Reply:
    def __init__(self, text="", data=None):
        self.text, self.data = text, data

    def raise_for_status(self):
        pass

    def json(self):
        return self.data


class Session:
    def __init__(self, tmdb=None, wikidata=None, fail=False):
        self.tmdb, self.wikidata, self.fail, self.calls = tmdb, wikidata, fail, 0

    def get(self, url, **kwargs):
        self.calls += 1
        if self.fail:
            raise requests.ConnectionError("down")
        if "themoviedb" in url:
            return Reply(text=self.tmdb or "")
        bindings = [{"d": {"value": str(self.wikidata)}}] if self.wikidata else []
        return Reply(data={"results": {"bindings": bindings}})


def test_tmdb_page_and_wikidata_parsers(monkeypatch):
    monkeypatch.delenv("TMDB_API_KEY", raising=False)
    assert tmdb_runtime(1, Session(tmdb='<span class="runtime">\n 2h 7m\n</span>')) == 127
    assert tmdb_runtime(1, Session(tmdb='<span class="runtime">5m</span>')) is None  # implausibly short
    assert tmdb_runtime(1, Session(tmdb="no runtime")) is None
    assert wikidata_runtime("tt0458515", Session(wikidata="127")) == 127
    assert wikidata_runtime("not-an-id", Session()) is None


def test_reference_falls_back_caches_and_survives_outages(monkeypatch):
    monkeypatch.delenv("TMDB_API_KEY", raising=False)
    f = film(179, tmdb_id=78207, imdb_id="tt0458515")
    session = Session(tmdb="", wikidata=127)
    reference = RuntimeReference(session)
    assert reference(f) == (127,) and reference(f) == (127,)
    assert session.calls == 2  # tmdb + wikidata once, then cached
    down = RuntimeReference(Session(fail=True))
    assert down(f) == () and 1 not in down.cache  # an outage is retried later
    assert RuntimeReference(Session())(film(179)) == ()  # no ids, no network


def test_a_source_repeating_the_catalogue_does_not_hide_the_next_one(monkeypatch):
    # The catalogue copies TMDB (141 min); Wikidata knows the real 84 min.
    monkeypatch.delenv("TMDB_API_KEY", raising=False)
    reference = RuntimeReference(Session(tmdb='<span class="runtime">2h 21m</span>', wikidata=84))
    f = film(141, tmdb_id=362046, imdb_id="tt4510398")
    assert reference(f) == (141, 84)
    match = provider(reference)._match(f, "Don Giovanni (2009) CZ.mp4", 5048)
    assert match.tier in {MatchTier.STRONG, MatchTier.SOLID}
    assert match.evidence["runtime_reference_min"] == 84


@pytest.mark.parametrize(("title", "minutes"), [
    ("Don Giovanni 2 (2009).mp4", 84),   # sequel
    ("Don Giovanni (2010).mp4", 84),     # another year
    ("Don Giovanni (2009).mp4", 60),     # short of every length
])
def test_several_lengths_never_lift_other_checks(title, minutes):
    assert provider(lambda _: (141, 84))._match(film(141), title, minutes * 60).tier is MatchTier.REJECT
