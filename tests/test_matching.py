from marketa_sync.media.matching import classify_candidate
from marketa_sync.media.models import Film, MatchTier
from marketa_sync.media.sdilej import VIDEO_EXTENSIONS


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


def test_rejects_shorter_cut_over_ten_percent() -> None:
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


import pytest


@pytest.mark.parametrize("minutes", [94, 92, 90.5])
def test_accepts_five_to_ten_percent_shorter_file_with_exact_year(minutes) -> None:
    result = classify_candidate(
        film(), "Angelika a král (1966) CZ Dabing.mp4", duration_sec=int(minutes * 60))
    assert result.tier == MatchTier.SOLID
    assert result.evidence["short_cut"] is True


def test_short_cut_without_file_year_stays_rejected() -> None:
    result = classify_candidate(film(), "Angelika a král CZ.mp4", duration_sec=92 * 60)
    assert result.tier == MatchTier.REJECT
    assert result.reason == "wrong_runtime"


def test_short_cut_of_remake_with_different_year_stays_rejected() -> None:
    result = classify_candidate(film(), "Angelika a král (2024) CZ.mp4", duration_sec=92 * 60)
    assert result.tier == MatchTier.REJECT
    assert result.reason == "wrong_year"


def test_short_cut_of_sequel_or_other_subtitle_stays_rejected() -> None:
    for name in ("Angelika a král 2 (1966) CZ.mp4", "Angelika a král - Mediterráneo (1966) CZ.mp4"):
        result = classify_candidate(film(), name, duration_sec=92 * 60)
        assert result.tier == MatchTier.REJECT, name
        assert result.reason == "wrong_runtime"


def test_short_cut_accepts_bracketed_alias_and_release_noise() -> None:
    result = classify_candidate(
        film(), "Angelika a král (Angélique et le Roy) (1966) 1080p TVRip CZ.mkv", duration_sec=92 * 60)
    assert result.tier == MatchTier.SOLID


@pytest.mark.parametrize("minutes", [89, 85, 75])
def test_shorter_cut_over_ten_percent_stays_rejected(minutes) -> None:
    result = classify_candidate(
        film(), "Angelika a král (1966) CZ Dabing.mp4", duration_sec=minutes * 60)
    assert result.tier == MatchTier.REJECT
    assert result.reason == "wrong_runtime"


def test_five_percent_shorter_boundary_is_strong() -> None:
    result = classify_candidate(
        film(), "Angelika a král (1966) CZ Dabing.mp4", duration_sec=int(95.5 * 60))
    assert result.tier == MatchTier.STRONG


def test_much_longer_file_stays_rejected() -> None:
    result = classify_candidate(
        film(), "Angelika a král (1966) CZ.mp4", duration_sec=145 * 60)
    assert result.tier == MatchTier.REJECT
    assert result.reason == "wrong_runtime"


def test_unclosed_bracket_before_year_does_not_explain_a_foreign_word() -> None:
    movie = Film(cr_film_id=3, slug="dudak", title="Strakonický dudák", original_title=None,
                 year=1955, runtime_min=112, original_language="cs")
    result = classify_candidate(movie, "Strakonický dudák (ČSR, 1955).mp4", duration_sec=106 * 60)
    assert result.tier == MatchTier.SOLID and result.evidence.get("short_cut") is True
    sequel = classify_candidate(movie, "Strakonický dudák 2 (1955).mp4", duration_sec=106 * 60)
    assert sequel.tier == MatchTier.REJECT
    one_year_off = classify_candidate(movie, "Strakonický dudák (ČSR, 1956).mp4", duration_sec=112 * 60)
    assert one_year_off.reason == "wrong_year"


def test_film_title_that_looks_like_an_episode_number() -> None:
    movie = Film(7245, "4x4", "4x4", "4x4", 2019, 87, "es")

    assert classify_candidate(
        movie, "4x4.2019.1080p.WEBRip.CZ.dabing.mkv", duration_sec=5299,
    ).tier == MatchTier.STRONG

    for filename in (
        "Jak si nepodělat život 4x4 Beze stopy (2019).mp4",
        "4x4 (2019) S01E02 CZ.mkv",
        "4x4 (2019) 1x02 CZ.mkv",
    ):
        assert classify_candidate(movie, filename, duration_sec=5299).reason == "tv_episode"


def test_compact_audio_and_codec_tags_are_not_a_film_subtitle() -> None:
    movie = Film(90645794, "franklyn", "Franklyn", "Franklyn", 2008, 98, "en")

    assert classify_candidate(
        movie, "Franklyn.DVDRip.5.1cz.xvid.-havo.avi", duration_sec=5642,
    ).tier == MatchTier.SOLID
    assert classify_candidate(
        movie, "Franklyn.The.Hidden.City.DVDRip.5.1cz.xvid.avi", duration_sec=5642,
    ).reason == "unexpected_title_extension"
    assert classify_candidate(
        movie, "Franklyn.DVDRip.5.1cz.xvid.avi", duration_sec=5246,
    ).reason == "wrong_runtime"


@pytest.mark.parametrize("extension", sorted(VIDEO_EXTENSIONS - {"ts"}))  # "ts" is also a word
def test_a_video_extension_is_never_part_of_the_title(extension) -> None:
    film = Film(1, "ed", "Ed", None, 1996, 94, "en")

    result = classify_candidate(film, f"Ed (1996) CZ Dabing.{extension}", duration_sec=90 * 60)

    assert result.tier in {MatchTier.STRONG, MatchTier.SOLID}
