import gzip
import json

from marketa_sync import site_catalog
from marketa_sync.catalog import EnglishTitles, named_films, read_rows

LISTING = '''<a href="/filmy-online/akcni/" class="genre">x</a>
<a href="/filmy-online/old-film/" class="film-card"></a>
<a href="/filmy-online/new-film/" class="film-card"></a>
<a href="/filmy-online/czech-only/" class="film-card"></a>
<a href="?strana=2">2</a><a href="?strana=2">2</a>'''
PAGES = {
    "new-film": '<h1>Nový film</h1><div class="film-meta"><h2>x <span class="year">(2024)</span></h2>'
                '<p class="original-title">Новый фильм</p><div class="meta-row">'
                '<a class="meta-badge imdb" href="https://www.imdb.com/title/tt1234567/">IMDb 7.1 · 1200 hodnocení</a>'
                '<a class="meta-badge tmdb" href="https://www.themoviedb.org/movie/42">TMDB 6.9 · 50 hodnocení</a>'
                '<span class="meta-badge runtime">101 min</span>',
    "czech-only": '<h1>Jen česky</h1><div class="film-meta"><h2>x <span class="year">(2020)</span></h2><div class="meta-row">',
}


class Response:
    def __init__(self, text, status=200):
        self.text, self.status_code = text, status

    def raise_for_status(self):
        pass


class FakeSession:
    headers = {}

    def get(self, url, params=None, timeout=0):
        if url.endswith("/filmy-online"):
            return Response(LISTING)
        return Response(PAGES[url.rstrip("/").rsplit("/", 1)[1]])


def write_backlog(root):
    (root / "backlog").mkdir()
    (root / "config").mkdir()
    (root / "config/english-titles.json").write_text("{}")
    row = {"cr_film_id": 5, "cr_slug": "old-film", "title": "Starý", "priority_score": 7.0, "priority_rank": 1}
    with gzip.open(root / "backlog/films.jsonl.gz", "wt", encoding="utf-8") as out:
        out.write(json.dumps(row) + "\n")


def test_sync_adds_only_films_missing_from_the_backlog(tmp_path):
    write_backlog(tmp_path)
    result = site_catalog.sync_catalog(tmp_path, FakeSession(), gap=0, clock_sleep=lambda _: None)
    rows = read_rows(tmp_path / "backlog/films.jsonl.gz")
    assert (result["missing"], result["added"], result["catalog_after"]) == (2, 2, 3)
    assert [r["cr_slug"] for r in rows] == ["old-film", "new-film", "czech-only"]
    new = rows[1]
    assert new["cr_film_id"] >= site_catalog.PROVISIONAL_ID_BASE
    assert (new["imdb_id"], new["tmdb_id"], new["year"], new["runtime_min"]) == ("tt1234567", 42, 2024, 101)
    assert new["priority_rank"] == 2 or new["priority_rank"] == 1
    # Idempotent: a second run adds nothing and keeps the ids.
    again = site_catalog.sync_catalog(tmp_path, FakeSession(), gap=0, clock_sleep=lambda _: None)
    assert again["added"] == 0
    assert read_rows(tmp_path / "backlog/films.jsonl.gz")[1]["cr_film_id"] == new["cr_film_id"]


def test_new_films_are_named_original_then_czech(tmp_path):
    write_backlog(tmp_path)
    site_catalog.sync_catalog(tmp_path, FakeSession(), gap=0, clock_sleep=lambda _: None)
    _, names = named_films(read_rows(tmp_path / "backlog/films.jsonl.gz"), EnglishTitles(tmp_path))
    by_slug = {r["cr_slug"]: names[r["cr_film_id"]] for r in read_rows(tmp_path / "backlog/films.jsonl.gz")}
    assert by_slug["new-film"] != "Nový film" and by_slug["new-film"].isascii()
    assert by_slug["czech-only"] == "Jen česky"


def test_truncated_listing_is_refused(tmp_path):
    write_backlog(tmp_path)

    class Many(FakeSession):
        def get(self, url, params=None, timeout=0):
            return Response('<a href="/filmy-online/a/" class="film-card"></a><a href="?strana=50">50</a>')

    try:
        site_catalog.sync_catalog(tmp_path, Many(), gap=0, clock_sleep=lambda _: None)
    except RuntimeError:
        return
    raise AssertionError("incomplete crawl must not be accepted")


def test_films_added_later_are_planned_by_rank_not_after_the_backlog():
    from marketa_sync.catalog import by_priority
    rows = [{"cr_film_id": 1, "priority_rank": 1}, {"cr_film_id": 2, "priority_rank": 5},
            {"cr_film_id": 3, "priority_rank": 5}, {"cr_film_id": 10_000_001, "priority_rank": 3},
            {"cr_film_id": 4}]
    assert [r["cr_film_id"] for r in by_priority(rows)] == [1, 10_000_001, 2, 3, 4]
