from marketa_sync.media.matching import classify_candidate
from marketa_sync.media.models import Film, MatchTier


def film() -> Film:
    return Film(
        cr_film_id=1,
        slug="angelika-a-kral",
        title="Angelika a král",
        original_title="Angélique et le Roy",
        year=1966,
        runtime_min=100,
        original_language="fr",
    )


def test_accepts_numbered_release_with_matching_year_and_runtime() -> None:
    result = classify_candidate(
        film(),
        "Angelika 3 Angelika a král (1966) 4K h265 AC3 5.1 CZ.mkv",
        duration_sec=6005,
    )
    assert result.tier == MatchTier.STRONG


def test_rejects_different_angelika_film_by_year() -> None:
    result = classify_candidate(
        film(),
        "Angelika 4 Nezkrotná Angelika (1967) 4K CZ.mkv",
        duration_sec=4934,
    )
    assert result.tier == MatchTier.REJECT
    assert result.reason == "wrong_year"


def test_rejects_wrong_cut_even_when_title_and_year_match() -> None:
    result = classify_candidate(
        film(),
        "Angelika 3 Angelika a král (1966) 4K.mkv",
        duration_sec=3600,
    )
    assert result.tier == MatchTier.REJECT
    assert result.reason == "wrong_runtime"


def test_rejects_incomplete_release_shorter_by_more_than_quarter() -> None:
    result = classify_candidate(
        film(),
        "Angelika 3 Angelika a král (1966) 4K.mkv",
        duration_sec=3600 * 1 + 14 * 60,
    )
    assert result.tier == MatchTier.REJECT
    assert result.reason == "wrong_runtime"


def test_rejects_shorter_cut_even_when_difference_is_under_twenty_percent() -> None:
    result = classify_candidate(
        film(),
        "Angelika 3 Angelika a král (1966) 1080p.mkv",
        duration_sec=83 * 60,
    )
    assert result.tier == MatchTier.REJECT
    assert result.reason == "wrong_runtime"


def test_accepts_longer_extended_cut_with_matching_title_and_year() -> None:
    result = classify_candidate(
        film(),
        "Angelika 3 Angelika a král (1966) Extended 4K.mkv",
        duration_sec=130 * 60,
    )
    assert result.tier == MatchTier.SOLID


def test_title_only_match_is_not_uploadable() -> None:
    result = classify_candidate(film(), "Angelika a král.mkv")
    assert result.tier == MatchTier.AMBIGUOUS


def test_rejects_sequel_subtitle_without_year_for_one_word_film() -> None:
    avengers = Film(
        cr_film_id=324,
        slug="avengers",
        title="Avengers",
        original_title="The Avengers",
        year=2012,
        runtime_min=143,
        original_language="en",
    )

    result = classify_candidate(
        avengers,
        "Avengers - Age of Ultron.mkv",
        duration_sec=8478,
    )

    assert result.tier == MatchTier.REJECT
    assert result.reason == "unexpected_title_extension"


def test_year_between_filename_underscores_is_recognized() -> None:
    trainspotting = Film(
        cr_film_id=230,
        slug="trainspotting",
        title="Trainspotting",
        original_title="Trainspotting",
        year=1996,
        runtime_min=94,
        original_language="en",
    )

    result = classify_candidate(
        trainspotting,
        "Trainspotting_1996_2160p_CZ_Dabing_h265.mkv",
        duration_sec=5640,
    )

    assert result.tier == MatchTier.STRONG


def test_year_inside_the_film_title_is_not_the_files_release_year():
    from marketa_sync.media.models import Film, MatchTier
    film = Film(116, "2001", "2001: Vesmírná Odysea", "2001: A Space Odyssey", 1968, 149, "en")
    assert classify_candidate(film, "2001 Vesmírná odysea - 2001 A Space Odyssey (1968).mkv",
                              duration_sec=8932).tier is MatchTier.STRONG
    assert classify_candidate(film, "2001 Vesmírná odysea.mkv", duration_sec=8932).reason != "wrong_year"
    assert classify_candidate(film, "2001 A Space Odyssey 1999.mkv", duration_sec=8932).reason == "wrong_year"
