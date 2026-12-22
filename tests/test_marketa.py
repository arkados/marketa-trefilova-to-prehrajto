import json
import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout, wait
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from marketa_sync.catalog import EnglishTitles, VariantSourceStore, combined_title, film_editions, import_sources, named_films
from marketa_sync.cli import make_pipeline, ordered_plans, followup_report, drain_queue, checkpoint_paths, prepare, run_subtitles
from marketa_sync.discovery import choose_english, display_name, POLICY, LEGACY_POLICY, EnglishProvider, FastShareEnglishProvider
from marketa_sync.media.fastshare import parse_search_json
from marketa_sync.media.models import Candidate, Film, LanguageTier, MatchTier
from marketa_sync.media.prehrajto import _uploaded_video_id_from_html, login, PrehrajtoError
from marketa_sync.media.ranking import quality_acceptable
from marketa_sync.media.state import StateStore
from marketa_sync.media.subtitle_backfill import Backfill, source_map
from marketa_sync.media.subtitle_media import SubtitleUnavailable


def candidate(source_id="123", language="en", width=1920, subtitles=False):
    return Candidate(source_id, f"https://sdilej.cz/{source_id}/film.mkv", "The Film 2000",
                     size_bytes=5_000_000_000, duration_sec=7200, width=width, height=1080,
                     audio_language=language, language_probability=0.99, language_evidence="verified",
                     language_tier=LanguageTier.CZECH_AUDIO if language == "cs" else LanguageTier.FOREIGN_AUDIO,
                     match_tier=MatchTier.STRONG, match_evidence={"marketa": {
                         "policy": POLICY, "czech_subtitles": subtitles}})


@pytest.mark.parametrize(("film", "title", "duration"), [
    (Film(3497, "the-new-world", "Nový svět", "The New World", 2005, 151, "en"),
     "Nový svět - The New World (2005) USA dobrod Cz dab DvdRip.mkv", 7795),
    (Film(4193, "the-humorist", "Humorista", "The Humorist", 2018, 100, "ru"),
     "Humorista (2019) CZ Dabing.mp4", 6121),
    (Film(25023, "the-good-shepherd", "Kauza CIA", "The Good Shepherd", 2006, 167, "en"),
     "Kauza CIA (2006) CZ Dabing.mp4", 7998),
    (Film(95207282, "lilys-ritual", "El ritual de Lily", "Lily's Ritual", 2026, 105, "es"),
     "El ritual de Lily (2025) 1080p SK titulky.mkv", 6113),
    (Film(13748, "getting-home", "Getting Home", "落叶归根", 2007, 110, "zh"),
     "Getting Home (2007) CZ Dabing.mp4", 5958),
    (Film(28604, "maries-story", "Příběh Marie", "Marie's Story", 2014, 95, "fr"),
     "Příběh Marie 2014 CZ tit.mkv", 5398),
    (Film(31807, "far-from-men", "Daleko od lidí", "Loin des hommes", 2015, 110, "fr"),
     "Daleko.od.lidi.2014.1080p.BRRip.x264.CZ.dabing.mkv", 6092),
    (Film(11068, "trinity-is-still-my-name", "Malý unavený Joe", "...continuavano a chiamarlo Trinità", 1971, 117, "it"),
     "Malý unavený Joe (1972) FHD cz it.mkv", 7565),
    (Film(11068, "trinity-is-still-my-name", "Malý unavený Joe", "...continuavano a chiamarlo Trinità", 1971, 117, "it"),
     "Malý unavený Joe (1971) CZ Dabing.mp4", 6420),
    (Film(11267, "interiors", "Interiéry", "Interiors", 1978, 93, "en"),
     "Interiéry (1978).mp4", 5282),
    (Film(29243, "the-cakemaker", "Cukrář", "The Cakemaker", 2017, 113, "he"),
     "Cukrář (2017) DE CS subtitles (1080p).mp4", 6275),
    (Film(33775, "another-woman", "Jiná žena", "Another Woman", 1988, 84, "en"),
     "Jiná žena (1988) CZ.mp4", 4664),
    (Film(34427, "s4", "S4: The Bob Lazar Story", "S4: The Bob Lazar Story", 2026, 154, "en"),
     "S4 The Bob Lazar Story (2026).mkv", 6841),
    (Film(1440, "hasta-la-vista", "Hasta la vista!", "Hasta la Vista", 2011, 115, "nl"),
     "Hasta-la-vista!.CZ.2011.avi", 6552),
    (Film(21810, "dacii", "Dákové", "The Dacians", 1967, 110, "ro"),
     "Dakove 1967.HD.RO.DE.CZ.mkv", 6099),
    (Film(24993, "iron-jawed-angels", "Andělé s ocelovým hlasem", "Iron Jawed Angels", 2004, 125, "en"),
     "Andělé s ocelovým hlasem (2004 Dráma-1080p.) Cz dabing.mp4", 7095),
    (Film(25383, "the-secret-life-of-bees", "Tajný život včel", "The Secret Life of Bees", 2008, 114, "en"),
     "Tajný život včel (2008) CZ.mp4", 6319),
    (Film(29363, "what-the-health", "What the Health", None, 2017, 97, "en"),
     "What the Health (2017).mp4", 5521),
    (Film(29813, "woodstock-2019", "Woodstock", "Woodstock: Three Days That Defined a Generation", 2019, 106, "en"),
     "Woodstock.2019.1080p.AMZN.WEB-DL.DDP5.1.H.264-NTG.mkv", 5846),
    (Film(1176, "big-bad-fox", "Velký zlý lišák", "Le Grand Méchant Renard et autres contes", 2017, 83, "fr"),
     "Velký.zlý.lišák.2017.720p.WEBRip-Gogoll.mkv", 4648),
    (Film(1576, "the-brutalist", "Brutalista", "The Brutalist", 2024, 215, "en"),
     "Brutalista - The Brutalist 2024 CZ JRK.mkv", 12064),
    (Film(12919, "quidam", "Cirque du Soleil: Quidam", None, 1996, 90, "fr"),
     "Cirque du Soleil: Quidam (1999) CS subtitles (1080p).mp4", 5430),
    (Film(22912, "escape-from-sobibor", "Útěk ze Sobiboru", "Escape from Sobibor", 1987, 169, "en"),
     "Útěk ze Sobiboru (1987) CZ-Dabing 1080p.mkv", 8562),
    (Film(24920, "kitchen-stories", "Povídky z kuchyně", "Kitchen Stories", 2003, 95, "no"),
     "Povidky z kuchyne-2003,NOR,SWE-drama,komedie.avi", 5360),
    (Film(28681, "soaked-in-bleach", "Soaked in Bleach", None, 2015, 100, "en"),
     "Soaked in Bleach (2015).mp4", 5366),
    (Film(1330, "the-bombardment", "Bombardování", "Skyggen i mit øje", 2021, 107, "da"),
     "Bombardovani.2021.1080p.mkv", 6053),
    (Film(21361, "the-cruel-sea", "Kruté moře", "The Cruel Sea", 1953, 131, "en"),
     "Kruté moře-The Cruel Sea (1953) CZ,EN dabing-CZ titulky.mkv", 7273),
    (Film(21361, "the-cruel-sea", "Kruté moře", "The Cruel Sea", 1953, 131, "en"),
     "Kruté moře_The Cruel Sea (1953) CZE.eng.DVDRip.x264.aac-JrK.mkv", 7273),
    (Film(21945, "the-things-of-life", "Věci života", "Les choses de la vie", 1970, 89, "fr"),
     "Věci života (1970) CZ.mp4", 4870),
    (Film(30035, "the-big-gundown", "Velká přestřelka", "The Big Gundown", 1967, 111, "it"),
     "Velká přestřelka (1966) Western CZ 480p.mkv", 6352),
    (Film(22267, "deep-red", "Tmavě červená", "Deep Red", 1975, 126, "it"),
     "Tmavě červená (Profondo rosso) (1975) CZ dabing", 6289),
    (Film(19680, "dio", "Dio: Dreamers Never Die", None, 2022, 127, "en"),
     "Dio Dreamers Never Die 2022 1080p WEB h264 CZ tit", 6950),
    (Film(34513, "touch-of-zen", "Dotek zenu", "A Touch of Zen", 1970, 179, "zh"),
     "A Touch of Zen 1971 1080p BluRay CZ tit", 10779),
    (Film(19017, "rammstein-in-amerika", "Rammstein in Amerika", None, 2015, 143, "de"),
     "Rammstein in Amerika (2015) CZ Dabing.mp4", 7345),
    (Film(21035, "coldplay", "Coldplay: A Head Full of Dreams", None, 2018, 115, "en"),
     "Coldplay A Head Full Of Dreams (2018) - CZ titulky.mkv", 6276),
    (Film(29669, "cyborgs", "Kyborgové", "Cyborgs", 2017, 112, "uk"),
     "Kyborgové (2017) cz.titl.avi", 5428),
    (Film(32819, "one-hundred-steps", "Sto kroků", "I cento passi", 2000, 114, "it"),
     "Sto kroků (2000) CZ Dabing.mp4", 6415),
    (Film(32977, "gadjo-dilo", "Gádžo dilo", "Gadjo Dilo", 1998, 102, "fr"),
     "Gádžo dilo %2F Gadjo dilo 1997, RO - F - CZ tit.avi", 5794),
    (Film(35663, "westward-the-women", "Westward the Women", None, 1951, 118, "en"),
     "Westward the Women (1951) CZ.mp4", 6701),
    (Film(1736, "spacewalker", "Čas dobyvatelů", "Время первых", 2017, 140, "ru"),
     "Čas dobyvatelů (2017).mkv", 7888),
    (Film(21242, "in-which-we-serve", "Moře – náš osud", "In Which We Serve", 1942, 122, "en"),
     "Moře – náš osud (1942) CZ.mp4", 6575),
    (Film(24319, "king-of-comedy", "Cesta na trůn komedie", "喜劇之王", 1999, 89, "zh"),
     "Cesta na trůn komedie (1999) Hongkong, Romantický - Komedie - SkTonline.mp4", 5038),
    (Film(29138, "being-17", "V sedmnácti", "Quand on a 17 ans", 2016, 116, "fr"),
     "V sedmnácti (2016) CZ.mp4", 6556),
    (Film(34252, "agony-and-the-ecstasy", "Ve službách papeže", "The Agony and the Ecstasy", 1965, 138, "en"),
     "Ve službách papeže (1965) CZ Dabing.mp4", 7686),
    (Film(2062, "miracles-from-heaven", "Zázraky z nebe", "Miracles from Heaven", 2016, 119, "en"),
     "Zázraky z nebe (2016) CZ.mkv", 6542),
    (Film(21379, "therese-raquin", "Tereza Raquinová", "Thérèse Raquin", 1953, 113, "fr"),
     "Tereza Raquinová (1953) CZ Titulky.mp4", 6146),
    (Film(21493, "les-miserables", "Bídníci", "Les Misérables", 1958, 217, "fr"),
     "Bídníci - 1958 - czdab.avi", 10632),
    (Film(22058, "nicholas-and-alexandra", "Mikuláš a Alexandra", "Nicholas and Alexandra", 1971, 189, "en"),
     "Mikuláš a Alexandra (1971) CZ.mp4", 10014),
    (Film(24922, "shattered-glass", "Jak nezískat Pulitzera", "Shattered Glass", 2003, 94, "en"),
     "Jak nezískat Pulitzera (2003) CZ.mp4", 5178),
    (Film(10898, "pharaoh", "Faraon", None, 1966, 180, "pl"),
     "Faraon 1965 CZ dab 1080p.mkv", 8775),
    (Film(10898, "pharaoh", "Faraon", None, 1966, 180, "pl"),
     "Faraon (1966) Cz.avi", 8709),
    (Film(12909, "code-unknown", "Code inconnu", None, 2000, 118, "fr"),
     "Code inconnu (2000) CZ Titulky.mp4", 6725),
    (Film(21193, "triumph-of-the-will", "Triumf vůle", "Triumph of the Will", 1935, 114, "de"),
     "Triumf vůle (1935) CZ Titulky.mp4", 6359),
    (Film(33687, "vlad-tepes", "Kníže zvaný Dracula", "Vlad Tepes", 1979, 134, "ro"),
     "Kníže zvaný Dracula (1979) CZ Titulky.mp4", 6154),
    (Film(14706, "popieluszko", "Popiełuszko. Wolność jest w nas", None, 2009, 180, "pl"),
     "Popiełuszko. Wolność jest w nas (2009) CZ Dabing.mp4", 8922),
    (Film(17668, "los-minutos-negros", "Temné chvíle", "Los minutos negros", 2021, 96, "es"),
     "Temné chvíle 2021 CZ dab 1080p.mkv", 5130),
    (Film(13998, "cest-magnifique", "Je to nádhera", "C'est magnifique !", 2022, 107, "fr"),
     "Je to nádhera (2022) CZ Dabing.mp4", 5631),
    (Film(13998, "cest-magnifique", "Je to nádhera", "C'est magnifique !", 2022, 107, "fr"),
     "Je to nádhera! 2021 CZ dabing 1080p FHD.mkv", 5630),
    (Film(13636, "a-house-divided", "Činy a sláva 3: Rozdělení",
          "The Work and the Glory III: A House Divided", 2006, 100, None),
     "Činy a sláva 3: Rozdělení (2006).mp4", 5322),
    (Film(26842, "ice-dreams", "Ledové snění", "Ice Dreams", 2009, 120, "en"),
     "Ledové snění (2009).mp4", 5122),
    (Film(15475, "marinette", "Marinette", None, 2023, 104, "fr"),
     "Marinette 2023 HD 5.1 CZ Dabing.mkv", 5525),
    (Film(8142, "juniors", "Junioři", "Juniors", 2023, 95, "fr"),
     "Junioři 2022 CZ dabing 1080p.mp4", 5526),
    (Film(32260, "klondike-fever", "Zlatá horečka na Klondiku", "Klondike Fever", 1980, 119, "en"),
     "Zlatá horečka na Klondiku - Klondike Fever (1980) 1080p cz dabing.mkv", 6011),
    (Film(33261, "the-nanny-express", "Hledá se chůva", "The Nanny Express", 2009, 120, "en"),
     "Hledá se chůva (2009) CZ.mp4", 5431),
    (Film(14222, "youre-bacon-me-crazy", "You're Bacon Me Crazy", None, 2020, 88, None),
     "Youre Bacon Me Crazy (2020) CZ Dabing.mp4", 4692),
    (Film(12638, "secret-ninja", "Secret Ninja, Roaring Tiger", "인자문살수", 1982, 95, "ko"),
     "Secret Ninja, Roaring Tiger (1982) CZ Dabing.mp4", 4805),
    (Film(14347, "his-fatal-fixation", "Jizva na duši", "His Fatal Fixation", 2020, 119, None),
     "Jizva na duši (2020) CZ Dabing.mp4", 4948),
    (Film(14347, "his-fatal-fixation", "Jizva na duši", "His Fatal Fixation", 2020, 119, None),
     "Jizva na duši-drama.thriller.US.2020.TVRip.CZ.mkv", 4879),
    (Film(12548, "war-of-the-ewings", "Dallas: Válka Ewingů", "Dallas: War of The Ewings", 1998, 120, "en"),
     "Dallas: Válka Ewingů (1998) CZ Dabing.mp4", 5162),
    (Film(30274, "salt-in-the-wound", "Otevřená rána", "Salt in the Wound", 1969, 98, "it"),
     "Otevřená rána (1969) válečný czdab.avi", 5267),
    (Film(37270, "too-late-the-hero", "Příliš pozdní hrdina", "Too Late the Hero", 1970, 145, "en"),
     "Příliš pozdní hrdina - (Hrají Michael Caine)(1970) CZ dab Leg.mkv", 7692),
    (Film(37270, "too-late-the-hero", "Příliš pozdní hrdina", "Too Late the Hero", 1970, 145, "en"),
     "Příliš pozdní hrdina (1970).mp4", 7692),
    (Film(15621, "summer-frost", "Letní mráz", "Un Hiver en été", 2022, 112, "fr"),
     "Letní mráz (2023) CZ titulky.mp4", 6434),
    (Film(5466, "mistletoe-magic", "Nejkrásnější vánoční polibek", "Mistletoe Magic", 2020, 85, "en"),
     "Nejkrásnější vánoční polibek (2019) CZ Dabing.mp4", 4763),
    (Film(29899, "scharf-wie-chili", "90 dní bez sexu", "Scharf wie Chili", 2005, 107, "de"),
     "90 dní bez sexu (2005).mp4", 5502),
    (Film(35364, "sketch", "Sketch", "Sketch", 2025, 93, "en"),
     "Sketch (2024).mkv", 5579),
    (Film(15895, "best-century", "Nejlepších sto let mého života", "Il più bel secolo della mia vita", 2023, 90, "it"),
     "Nejlepších sto let mého života (2023) WEBRip CZ IT 720p.mkv", 4844),
    (Film(23535, "a-perfect-stranger", "Danielle Steel: Srdce si nedá poroučet", "A Perfect Stranger", 1994, 105, "en"),
     "Danielle Steel: Srdce si nedá poroučet (1994) CZ.mp4", 5255),
    (Film(33798, "mission-of-the-shark", "Operace Žralok", "Mission of the Shark: The Saga of the U.S.S. Indianapolis", 1991, 100, "en"),
     "Operace Žralok - Mission of the Shark: The Saga of the U.S.S. Indianapolis 1991 CZ SK WEBRip HEVC 576p.mkv", 5397),
    (Film(77073375, "babette-goes-to-war", "Babeta jde do války", "Babette s'en va-t-en guerre", 1959, 106, "fr"),
     "Babeta jde do války_ Babette s'en va-t-en guerre (1959) CZT válečný_x1.avi", 5934),
    (Film(24101, "recipe-for-revenge", "Harlequin 12 - Návod k pomstě", "Recipe for Revenge", 1998, 120, "en"),
     "Harlequin 12 - Návod k pomstě (1998) CZ.mp4", 5247),
    (Film(81243925, "sinbad-and-the-caliph", "Sindibád a kalif z Bagdádu",
          "Simbad e il califfo di Bagdad", 1973, 101, "it"),
     "Simbad e il califfo di Bagdad (1973).mkv", 5266),
    (Film(35531, "gruppenbild-mit-dame", "Gruppenbild mit Dame", None, 1977, 100, "de"),
     "Gruppenbild mit Dame (1977) CZ Titulky.mp4", 5307),
    (Film(14255, "joey-and-ella", "Příběh klokanice Joey", "Joey and Ella", 2021, 99, "en"),
     "Pribeh klokanice Joey Joey and Ella A Kangaroo Tail 2021 HD 5.1 CZ dabing.mkv", 5337),
    (Film(14255, "joey-and-ella", "Příběh klokanice Joey", "Joey and Ella", 2021, 99, "en"),
     "Příběh klokanice Joey (2021) CZ dabing.mkv", 5124),
    (Film(13094, "winter-hunt", "Svéráz národního lovu v zimě",
          "Особенности национальной охоты в зимний период", 2000, 98, "ru"),
     "Svéráz národního lovu v zimě (2000) CZ Dabing.mp4", 4251),
    (Film(13094, "winter-hunt", "Svéráz národního lovu v zimě",
          "Особенности национальной охоты в зимний период", 2000, 98, "ru"),
     "Svéráz národního lovu v zimě (2001) FHD cz ru.mkv", 4251),
    (Film(25609, "princess-of-the-sun", "Princezna slunce", "Princess of the Sun", 2007, 92, "fr"),
     "Princezna slunce (2007).mp4", 4429),
    (Film(30373, "dark-sister", "Dark Sister", None, 2014, 109, "en"),
     "Dark Sister (2014) CZ Titulky.mp4", 5778),
    (Film(33044, "to-write-love-on-her-arms", "To Write Love on Her Arms", None, 2015, 118, "en"),
     "To Write Love on Her Arms (2015) CZ Dabing.mp4", 6146),
    (Film(8608, "cyril-and-methodius", "Cyril a Metoděj – Apoštolové Slovanů", None, 2013, 105, "cs"),
     "Cyril a Metoděj — Apoštolové Slovanů (2013) (1080p).mp4", 4827),
    (Film(29530, "clara", "Clara", None, 2018, 106, "en"),
     "Clara (2019) CZ Titulky.mp4", 6308),
    (Film(30838, "king-of-boys", "Král chlapců", "King of Boys", 2018, 169, "en"),
     "King.of.Boys.2018.1080p.NF.WEB-DL.H264.DD5.1.(Ac3).CZ.Titulky.mkv", 10948),
    (Film(11340, "golem", "Golem", "Golem", 1980, 93, "pl"),
     "Golem (1980) CZ Dabing.mp4", 5210),
    (Film(22666, "champions", "Závod se smrtí", "Champions", 1984, 106, "en"),
     "Závod se smrtí (1984) CZ Titulky.mp4", 6856),
    (Film(21894, "les-cracks", "Cvokové", "The Hotshots", 1968, 110, "fr"),
     "Cvokové (1968) CZ Titulky.mp4", 5768),
    (Film(35173, "sturmtruppen", "Sturmtruppen", "Sturmtruppen", 1976, 110, "it"),
     "Sturmtruppen (1976) CZ Dabing.mp4", 5741),
    (Film(23547, "sister-my-sister", "Sesterská láska", "Sister My Sister", 1994, 104, "en"),
     "Sister My Sister -1994 [ENG1080p].mp4", 5378),
    (Film(14025, "topside", "Topside", "Topside", 2020, 85, "en"),
     "Topside (2022) CZ Dabing.mp4", 5194),
    (Film(35322, "in-your-dreams", "In Your Dreams", None, 2009, 100, "en"),
     "In Your Dreams (2009).mp4", 5256),
    (Film(23565, "yankee-zulu", "Yankee Zulu", "Yankee Zulu", 1993, 100, "en"),
     "Yankee.Zulu.1993.1080p.WEB-DL.x264.mkv", 5381),
    (Film(17349, "a-womans-nightmare", "Soumrak letní lásky", "A Woman's Nightmare", 2018, 83, None),
     "Soumrak letní lásky (2019) CZ Dabing.mp4", 5059),
    (Film(24911, "miracle-dogs", "Zázrační pejsci", "Miracle Dogs", 2003, 120, "en"),
     "Zázrační pejsci (2003) CZ Dabing.mp4", 5407),
    (Film(32262, "pilgrims-progress", "Poutníkova cesta", "Pilgrim's Progress", 1978, 72, "en"),
     "Poutníkova cesta (1978).mp4", 3884),
    (Film(4737, "the-oath", "Eiðurinn", "The Oath", 2016, 110, "is"),
     "Eiðurinn (2016) SK Dabing.mp4", 6233),
    (Film(9767, "deadly-ex-next-door", "Eskalace smrti", "Deadly Ex Next Door", 2022, 90, "en"),
     "Eskalace smrti-thriller.Kan.2022.TVRip.CZ.mkv", 4734),
    (Film(13215, "superfire", "Oheň", "Superfire", 2002, 210, "en"),
     "Oheň (2002) cz.mp4", 10395),
    (Film(14480, "alors-on-danse", "Alors on danse", "Alors on danse", 2021, 105, "fr"),
     "Alors on danse (2021).mp4", 5267),
    (Film(14921, "christopher-roth", "Podivné vraždy", "Christopher Roth", 2010, 100, "en"),
     "Podivné vraždy (2010) CZ Dabing.mp4", 5268),
    (Film(25874, "past-sins", "Hříchy minulosti", "Past Sins", 2006, 120, "en"),
     "Hříchy minulosti (2006) CZ.mp4", 5463),
    (Film(32197, "the-winning-season", "The Winning Season", None, 2009, 119, "en"),
     "The Winning Season (2009) CZ Titulky.mp4", 6178),
    (Film(9078, "obsessed-with-the-babysitter", "Zlověstné tajemství", "Obsessed With the Babysitter", 2021, 123, None),
     "Zlovestne.tajemstvi.WEBRip.CZ.2021.1080p.mkv", 5360),
    (Film(25572, "falling-in-love-next-door", "Zamilovaní sousedé", "Falling in Love with the Girl Next Door", 2006, 92, "en"),
     "Zamilovaní sousedé (2006) CZ Dabing.mp4", 5040),
    (Film(33367, "spring-1941", "Jaro 1941", "Spring 1941", 2007, 120, "en"),
     "Jaro 1941 - Spring 1941 (2008)(CZ).mp4", 5781),
    (Film(34250, "satin-panties", "Die liebestollen Apothekerstöchter", None, 1972, 90, "de"),
     "Die liebestollen Apothekerstöchter (1972).mp4", 4643),
    (Film(30503, "the-soul-of-a-spy", "Duše špióna", "The Soul of a Spy", 2015, 125, "ru"),
     "Duse spiona (2015) 1080p x264 CZ.mkv", 6279),
    (Film(94921617, "into-the-badlands", "Into the Badlands", None, 1991, 89, "en"),
     "Volání pustiny - Into the Badlands - (1991) - Cz Dabing.avi", 4961),
])
def test_documented_film_edition_passes_discovery_match(film, title, duration):
    provider = EnglishProvider(None, None, english_titles={film.cr_film_id: film.title},
                               runtime_reference=lambda _: None)
    undocumented = provider._match(film, title, duration)
    assert undocumented.tier in {MatchTier.REJECT, MatchTier.SOLID}
    assert "edition_reference" not in undocumented.evidence
    provider.editions = film_editions(Path(__file__).resolve().parents[1])
    match = provider._match(film, title, duration)
    assert match.tier is MatchTier.STRONG
    assert match.evidence["edition_reference"].startswith("https://")


@pytest.mark.parametrize(("film", "english_title", "listing", "seconds", "different_film"), [
    (Film(28893203, "happily-ever-after", "Sněhurka a jak to bylo dál", "Happily Ever After", 1989, 75, "en"),
     "Happily Ever After", "Sněhurka a jak to bylo dál 1990 CZ.avi", 4271,
     "Sněhurka (ne)šťastná až navěky 2009 CZ.mkv"),
    (Film(57960701, "dark-horse", "Černý kůň", "Dark Horse", 2012, 85, "en"),
     "Dark Horse", "Dark Horse 2011 720p BluRay x264-SPARKS.mkv", 5160,
     "Dark Horse (2015).mkv"),
    (Film(50706561, "raid-on-rommel", "Útok na Rommela", "Raid on Rommel", 1971, 99, "en"),
     "Raid on Rommel", "Nájezd na Rommela_Raid on Rommel (1971) CZ dabing válečný_A&V.mkv", 5635,
     "Nájezd na Rommela (1971) S01E01.mkv"),
    (Film(17707, "island-of-fire", "Zajatec", "Huo shao dao", 1990, 125, "cn"),
     "Island of Fire (Huo shao dao)", "Huo shao dao_Zajatec 1990 zhi ger cze 1080p bluray x265 ac3-fun.mkv", 5781,
     "Island of Fire 2 (1990).mkv"),
    (Film(31860, "creators-the-past", "Creators: The Past", "Creators: The Past", 2020, 114, "en"),
     "Creators: The Past", "Creators: The Past (2020).mp4", 5619,
     "Creators: The Past (2020) Part 1.mp4"),
    (Film(65504332, "one-spoon-of-chocolate", "One Spoon of Chocolate", "One Spoon of Chocolate", 2026, 114, "en"),
     "One Spoon of Chocolate", "One Spoon of Chocolate 2025 1080p SCREENER WEB-DL H264 AAC-AOC.mkv", 6856,
     "One Spoon of Chocolate 2 (2025).mp4"),
])
def test_documented_fastshare_editions_match_without_accepting_other_films(
    film, english_title, listing, seconds, different_film,
):
    provider = FastShareEnglishProvider(
        None, None, english_titles={film.cr_film_id: english_title},
        editions=film_editions(Path(__file__).resolve().parents[1]),
        runtime_reference=lambda _: None,
    )

    match = provider._match(film, listing, seconds)
    assert match.tier is MatchTier.STRONG
    assert match.evidence["edition_reference"].startswith("https://")
    assert provider._match(film, different_film, seconds).tier is MatchTier.REJECT
    assert provider._match(film, listing, seconds // 2).tier is MatchTier.REJECT


def test_documented_miracle_dogs_edition_preserves_identity_and_quality_checks():
    film = Film(24911, "miracle-dogs", "Zázrační pejsci", "Miracle Dogs", 2003, 120, "en")
    provider = EnglishProvider(None, None, english_titles={24911: "Miracle Dogs"},
                               editions=film_editions(Path(__file__).resolve().parents[1]),
                               runtime_reference=lambda _: None)
    for title in (
        "Zázrační pejsci 2 (2006) CZ Dabing.mp4",
        "Zázrační pejsci (2013) CZ Dabing.mp4",
        "Zázrační pejsci (2003) Part 1.mp4",
    ):
        assert provider._match(film, title, 5407).tier is MatchTier.REJECT

    low_quality_copy = replace(candidate(), title="Zázrační pejsci (2003) CZ Dabing.mp4",
                               duration_sec=5407, size_bytes=541_000_000, width=512, height=384,
                               video_codec="h264")
    assert not quality_acceptable(low_quality_copy)


@pytest.mark.parametrize(("film", "title", "duration"), [
    (Film(32262, "pilgrims-progress", "Poutníkova cesta", "Pilgrim's Progress", 1978, 72, "en"),
     "The Pilgrims Progress (2019).mp4", 6520),
    (Film(32262, "pilgrims-progress", "Poutníkova cesta", "Pilgrim's Progress", 1978, 72, "en"),
     "Poutníkova cesta (1978) Part 1.mp4", 3884),
    (Film(4737, "the-oath", "Eiðurinn", "The Oath", 2016, 110, "is"),
     "The Oath S01E01 (2018).mkv", 6238),
    (Film(13215, "superfire", "Oheň", "Superfire", 2002, 210, "en"),
     "Oheň (2002) Část 2.mp4", 10395),
    (Film(25874, "past-sins", "Hříchy minulosti", "Past Sins", 2006, 120, "en"),
     "Fatal Seduction S01E11 - Sins of the Past.mkv", 5463),
    (Film(32197, "the-winning-season", "The Winning Season", None, 2009, 119, "en"),
     "The Winning Season (2009) Part 1.mp4", 6178),
    (Film(32197, "the-winning-season", "The Winning Season", None, 2009, 119, "en"),
     "The Winning Season (2004).mp4", 6178),
])
def test_documented_shorter_editions_reject_other_films_parts_and_episodes(film, title, duration):
    provider = EnglishProvider(None, None, english_titles={film.cr_film_id: film.title},
                               editions=film_editions(Path(__file__).resolve().parents[1]),
                               runtime_reference=lambda _: None)
    assert provider._match(film, title, duration).tier is MatchTier.REJECT


@pytest.mark.parametrize("filename", [
    "Pribeh klokanice Joey Joey and Ella A Kangaroo Tail 2 2021 CZ.mkv",
    "Pribeh klokanice Joey Joey and Ella A Kangaroo Tail 2021 Part 1.mkv",
    "Pribeh klokanice Joey Joey and Ella A Kangaroo Tail 2019 CZ.mkv",
    "Pribeh klokanice Joey Unrelated A Kangaroo Tail 2021 CZ.mkv",
])
def test_documented_adjacent_release_titles_keep_identity_checks(filename):
    film = Film(14255, "joey-and-ella", "Příběh klokanice Joey", "Joey and Ella", 2021, 99, "en")
    provider = EnglishProvider(None, None, english_titles={14255: film.title},
                               editions=film_editions(Path(__file__).resolve().parents[1]),
                               runtime_reference=lambda _: None)
    assert provider._match(film, filename, 5337).tier is MatchTier.REJECT


def test_discovery_uses_the_documented_local_release_title(monkeypatch):
    film = Film(31550, "passion-in-the-desert", "Passion in the Desert",
                "Passion in the Desert", 1997, 91, "en")
    provider = EnglishProvider(None, None, english_titles={31550: film.title},
                               editions=film_editions(Path(__file__).resolve().parents[1]),
                               runtime_reference=lambda _: None)
    queries = []
    filenames = (
        "Vasen.v.Pousti.1997.cz.avi",
        "Vasen.v.Pousti.2007.cz.avi",
        "Vasen.v.Pousti.1997.Part.1.avi",
        "Vasen.v.Pousti.2.1997.cz.avi",
        "Vasen.v.Pousti.cz.avi",
    )

    def search(query):
        queries.append(query)
        if query != "Vášeň v poušti 1997":
            return []
        found = [replace(candidate(str(number)), title=filename, duration_sec=5496)
                 for number, filename in enumerate(filenames, start=1)]
        return [*found, replace(found[0], source_id="6", duration_sec=4200)]

    monkeypatch.setattr(provider, "search_by_quality", search)
    accepted = provider.search_candidates(film, float("inf"))
    assert [row.source_id for row in accepted] == ["1"]
    assert accepted[0].match_evidence["edition_reference"].startswith("https://")
    assert "Vášeň v poušti" in queries
    queries.clear()
    assert provider.search_candidates(replace(film, year=2007), float("inf")) == []
    assert all("Vášeň" not in query for query in queries)


@pytest.mark.parametrize(("film", "local_title", "release_year", "filename", "duration"), [
    (Film(34620, "ach-du-lieber-harry", "Ach du lieber Harry", None, 1981, 85, "de"),
     "Ach, milý Harry!", 1980, "Ach, milý Harry (1980) CZ Dabing.avi", 4812),
    (Film(14250, "grandma-dearest", "Grandma Dearest", None, 2020, 87, "en"),
     "Vražedná péče", 2020, "Vražedná péče (2020) thriller USA CZdab 1080p.mkv", 5002),
    (Film(39588256, "where-the-red-fern-grows", "Where the Red Fern Grows",
          "Where the Red Fern Grows", 2003, 86, "en"),
     "Kde roste červené kapradí", 2003, "Kde roste červené kapradí (2003) USA Drama.mp4", 4903),
    (Film(29058381, "once-a-thief", "Once a Thief", None, 1965, 107, None),
     "Jednou zlodějem", 1965, "Jednou zlodějem (1965) cz dabing.mkv", 6130),
    (Film(59674710, "hostile-guns", "Hostile Guns", "Hostile Guns", 1967, 91, "en"),
     "Nepřátelské pušky", 1967, "Nepratelske pusky (1967).avi", 5460),
    (Film(17631646, "the-slap", "La Gifle", "La Gifle", 1974, 99, "fr"),
     "Facka", 1974, "Facka 1974 Isabelle Adjani Cz Fr dabong Zdeno791.mkv", 6236),
    (Film(97442683, "children-of-the-century", "Děti století", "Les Enfants du Siècle", 1999, 135, "fr"),
     "Děti svého věku", 1999, "Děti svého věku (1999) CS FR (1080p).mp4", 7861),
    (Film(35216, "hunt-for-the-i-5-killer", "The Hunt for the I-5 Killer", None, 2011, 89, "en"),
     "Zabiják z dálnice I-5", 2011, "Zabiják z dálnice I-5 - 2011 - czdab.avi", 5121),
    (Film(58512775, "gawain-and-the-green-knight", "Gawain and the Green Knight",
          "Gawain and the Green Knight", 1973, 93, "en"),
     "Sir Gawain a Zelený rytíř", 1973, "Sir Gawain a Zelený rytíř 1973.mp4", 5343),
    (Film(31648, "napoleon-and-me", "N - Io e Napoleone", "Napoleon and Me", 2006, 110, "it"),
     "Napoleon a já", 2006, "Napoleon a já (2006) CZdab DVD Rip.mkv", 6252),
    (Film(36850, "bad-luck-banging", "Smolný pich aneb Pitomý porno",
          "Babardeala cu bucluc sau porno balamuc", 2021, 106, "ro"),
     "Bad Luck Banging or Loony Porn", 2021, "Bad Luck Banging or Loony Porn (2021).mkv", 6364),
    (Film(36850, "bad-luck-banging", "Smolný pich aneb Pitomý porno",
          "Babardeala cu bucluc sau porno balamuc", 2021, 106, "ro"),
     "Bad Luck Banging", 2021, "Bad Luck Banging... (2021) 1080p_cz.tit.mkv", 6364),
    (Film(35685, "mickeys-big-splash", "Mickey Mouse Clubhouse: Mickey's Big Splash",
          None, 2009, 96, None),
     "Mickeyho velká koupačka", 2009, "Mickeyho velka koupacka (2009).mp4", 5510),
    (Film(16507, "gold-rush-gang", "Zlato na kolejích", "เขาชุมทอง คะนองชุมโจร", 2025, 120, None),
     "Gold Rush Gang", 2025, "Gold Rush Gang 2025 1080p cz tit by PEFTO⭐⭐⭐.mkv", 7222),
])
def test_documented_release_title_finds_the_complete_edition(
        monkeypatch, film, local_title, release_year, filename, duration):
    provider = EnglishProvider(None, None, english_titles={film.cr_film_id: film.title},
                               editions=film_editions(Path(__file__).resolve().parents[1]),
                               runtime_reference=lambda _: None)

    def search(query):
        if query != f"{local_title} {release_year}":
            return []
        base = replace(candidate("1"), title=filename, duration_sec=duration)
        return [base,
                replace(base, source_id="2", title=f"{local_title} ({release_year + 3}).mkv"),
                replace(base, source_id="3", title=f"{local_title} ({release_year}) Part 1.mkv"),
                replace(base, source_id="4", title=f"{local_title}.mkv"),
                replace(base, source_id="5", duration_sec=duration // 2),
                replace(base, source_id="6", title=f"{local_title} ({release_year - 29}).mkv")]

    monkeypatch.setattr(provider, "search_by_quality", search)
    accepted = provider.search_candidates(film, float("inf"))
    assert [row.source_id for row in accepted] == ["1"]
    assert accepted[0].match_evidence["edition_reference"].startswith("https://")


def test_discovery_finds_the_documented_alternate_release_year(monkeypatch):
    film = Film(35497, "3615-code-pere-noel", "36.15 code Père Noël", "36.15 code Père Noël",
                1990, 88, "fr")
    provider = EnglishProvider(
        None, None, english_titles={35497: "3615 code Père Noël (36.15 code Père Noël)"},
        editions=film_editions(Path(__file__).resolve().parents[1]), runtime_reference=lambda _: None,
    )

    def search(query):
        if query != "3615 Code Père Noël 1989":
            return []
        base = replace(candidate("1"), title="3615 code Père Noël (1989).mkv", duration_sec=5484)
        return [base,
                replace(base, source_id="2", title="3615 Code Père Noël (2004).mkv"),
                replace(base, source_id="3", title="3615 Code Père Noël (1989) Part 1.mkv"),
                replace(base, source_id="4", duration_sec=2742)]

    monkeypatch.setattr(provider, "search_by_quality", search)
    accepted = provider.search_candidates(film, float("inf"))
    assert [row.source_id for row in accepted] == ["1"]
    assert accepted[0].match_evidence["edition_reference"].startswith("https://")



def test_fastshare_finds_the_documented_czech_alias_and_release_year(monkeypatch):
    film = Film(33048, "romeo-and-juliet", "Romeo & Juliet", "Romeo & Juliet", 2013, 118, "en")
    provider = FastShareEnglishProvider(
        None, None, english_titles={33048: "Romeo & Juliet (2013)"},
        editions=film_editions(Path(__file__).resolve().parents[1]), runtime_reference=lambda _: None,
    )

    def search(query):
        if query == "Romeo a Julie 2014":
            return [
                replace(candidate("fastshare:34776256"), title="Romeo a Julie (2014).mp4",
                        duration_sec=7113),
                replace(candidate("fastshare:2"), title="Romeo a Julie (2014).mp4",
                        duration_sec=8100),
                replace(candidate("fastshare:3"), title="Romeo a Julie (2014) Part 1.mp4",
                        duration_sec=7113),
            ]
        if query == "Romeo & Juliet":
            return [
                replace(candidate("fastshare:34757161"), title="Romeo & Juliet (2013) SK Dabing.mp4",
                        duration_sec=5640),
                replace(candidate("fastshare:34720864"), title="Romeo and Juliet: A Love Song (2013) CZ Dabing.mp4",
                        duration_sec=6240),
                replace(candidate("fastshare:34675546"), title="Romeo a Julie (1996) CZ Dabing.mp4",
                        duration_sec=7200),
            ]
        return []

    monkeypatch.setattr(provider, "search_by_quality", search)
    accepted = provider.search_candidates(film, float("inf"))
    assert [row.source_id for row in accepted] == ["fastshare:34776256"]
    assert accepted[0].match_evidence["edition_reference"] == "https://www.captive-entertainment.com/romeo-juliet"

@pytest.mark.parametrize(("film", "query", "filename", "duration", "other_file", "excerpt_seconds"), [
    (Film(48676592, "", "Stockholm Bloodbath", "Stockholm Bloodbath", 2024, 145, "en"),
     "Stockholm Bloodbath 2023", "Stockholm Bloodbath (2023) 1080p Bluray x265 ⁺ odkaz na ƈƶ titulky.mkv",
     9017, "Stockholm Bloodbath (1998).mp4", 7200),
    (Film(24607, "", "Úkol zabít", "The Point Men", 2001, 100, "en"),
     "Úkol zabít 2001", "Úkol zabít (Christopher Lambert, Kerry Fox-2001 Akční-Bdrip.-1080p.) Cz dabing.mkv",
     5204, "The Point Men (2023) CZ Titulky.mp4", 3400),
    (Film(9385, "", "Příběh koček", "猫与桃花源", 2018, 105, "zh"),
     "Příběh koček 2018", "Příběh koček 2018 CZ, SK.mkv",
     5128, "Cats (2019).mp4", 3400),
    (Film(31607, "", "Birth of the Dragon", "Birth of the Dragon", 2017, 103, "en"),
     "Birth of the Dragon 2016", "Birth of the Dragon_2016_HC titulky CZ_1080p.avi",
     5736, "Birth of the Dragon 2 (2016).avi", 5010),
    (Film(17306, "", "Harry a Meghan: Královská romance", "Harry & Meghan: A Royal Romance", 2018, 120, "en"),
     "Harry a Meghan: Královská romance 2018", "Harry a Meghan: Královská romance (2018).mp4",
     5993, "Harry a Meghan: Královská romance (2019).mp4", 5350),
    (Film(18606232, "", "Jade", "Jade", 2024, 88, "en"),
     "Jade 2025", "Jade (2025) CZ.mkv", 5098, "Jade (1995).mkv", 4420),
    (Film(62379649, "", "Nebezpečná známost", "Swimfan", 2002, 84, "en"),
     "Nebezpečná známost 2002", "Nebezpečná známost CZ Dabing (2002).avi",
     4658, "Nebezpečné známosti CZ Dabing (2002).avi", 4100),
    (Film(26723, "", "Barbarossa", "Barbarossa", 2009, 139, "it"),
     "Barbarossa 2009", "Barbarossa (2009) CZ Dabing.mp4",
     7412, "Barbarosa (1982) CZ Dabing.mp4", 6750),
    (Film(8822, "", "Diagnóza žárlivost", "Lovesick", 2014, 100, "en"),
     "Diagnóza žárlivost 2014", "Diagnóza žárlivost (2014)CZdab.avi",
     5088, "Lovesick 2 (2014).avi", 4500),
    (Film(14267, "", "Tsunami", "해운대", 2009, 120, "ko"),
     "Tsunami 2009", "Tsunami Tidal wave 2009 1080p CZ.mkv",
     6412, "2022 Tsunami (2009) CZ Titulky.avi", 5370),
    (Film(15876274, "", "Čtyři z Texasu", "4 for Texas", 1963, 124, "en"),
     "Čtyři z Texasu 1963", "ctyri-z-texasu-western-komedie-1963-frank-sinatra-d-martin-a-ekberg-cz-sten-ok.avi",
     6617, "Čtyři z Texasu 2 (1963).avi", 6000),
    (Film(15876274, "", "Čtyři z Texasu", "4 for Texas", 1963, 124, "en"),
     "4 for Texas 1963", "4 for Texas (1963) DVDRip CZ Tit.mkv",
     6910, "4 for Texas 2 (1963).mkv", 6000),
])
def test_fastshare_finds_documented_editions_at_their_measured_runtime(
        monkeypatch, film, query, filename, duration, other_file, excerpt_seconds):
    provider = FastShareEnglishProvider(
        None, None, english_titles={film.cr_film_id: film.original_title},
        editions=film_editions(Path(__file__).resolve().parents[1]), runtime_reference=lambda _: None,
    )
    complete = replace(candidate("fastshare:1"), title=filename, duration_sec=duration)
    results = [
        complete,
        replace(complete, source_id="fastshare:2", title=other_file),
        replace(complete, source_id="fastshare:3", duration_sec=excerpt_seconds),
        replace(complete, source_id="fastshare:4", title=f"{Path(filename).stem} Part 1{Path(filename).suffix}"),
    ]
    monkeypatch.setattr(provider, "search_by_quality", lambda text: results if text == query else [])
    accepted = provider.search_candidates(film, float("inf"))
    assert [row.source_id for row in accepted] == ["fastshare:1"]
    assert accepted[0].match_evidence["edition_reference"].startswith("https://")



@pytest.mark.parametrize(("filename", "expected"), [
    ("Example-western-komedie-2009-cast.avi", MatchTier.STRONG),
    ("Example.western.komedie.2009.cast.avi", MatchTier.STRONG),
    ("Example 2-western-komedie-2009-cast.avi", MatchTier.REJECT),
    ("Example-western-komedie-2009-Part-1.avi", MatchTier.REJECT),
    ("Example-western-2009-cast.avi", MatchTier.REJECT),
])
def test_documented_edition_recognizes_compact_genre_metadata(filename, expected):
    film = Film(99001, "", "Example", "Example", 2009, 124, "en")
    provider = FastShareEnglishProvider(
        None, None, english_titles={99001: film.title}, runtime_reference=lambda _: None,
        editions={"99001": [{"catalog_year": 2009, "release_year": 2009, "runtime_min": 110,
                             "reference": "https://example.com/edition"}]},
    )
    assert provider._match(film, filename, 6617).tier is expected


def test_fastshare_searches_the_documented_spoken_title(monkeypatch):
    film = Film(6718, "", "xXx", "xXx", 2002, 124, "en")
    provider = FastShareEnglishProvider(
        None, None, english_titles={6718: film.title},
        editions=film_editions(Path(__file__).resolve().parents[1]), runtime_reference=lambda _: None,
    )
    complete = replace(candidate("fastshare:33000147"), title="Triple X 2002 1080p SK.mkv", duration_sec=7449)
    results = [
        complete,
        replace(complete, source_id="fastshare:2", title="Triple X 2 (2002).mkv"),
        replace(complete, source_id="fastshare:3", title="Triple X (2002) Part 1.mkv"),
        replace(complete, source_id="fastshare:4", duration_sec=3601),
    ]
    monkeypatch.setattr(provider, "search_by_quality", lambda query: results if query == "Triple X 2002" else [])
    accepted = provider.search_candidates(film, float("inf"))
    assert [row.source_id for row in accepted] == ["fastshare:33000147"]


def test_fastshare_searches_the_documented_joined_title(monkeypatch):
    film = Film(8199, "", "Sex Appeal", "Sex Appeal", 2022, 90, "en")
    provider = FastShareEnglishProvider(
        None, None, english_titles={8199: film.title},
        editions=film_editions(Path(__file__).resolve().parents[1]), runtime_reference=lambda _: None,
    )
    filename = ("Sexappeal (Mika Abdalla, Paris Jackson-2022 Komedie Drama Romantický "
                "Bdrip.-1080p.) Cz dabing.mkv")
    complete = replace(candidate("fastshare:34650862"), title=filename, duration_sec=5436)
    results = [
        complete,
        replace(complete, source_id="fastshare:2", title="Sexappeal 2 (2022).mkv"),
        replace(complete, source_id="fastshare:3", duration_sec=4770),
        replace(complete, source_id="fastshare:4", title=f"{Path(filename).stem} Part 1.mkv"),
    ]
    monkeypatch.setattr(provider, "search_by_quality", lambda query: results if query == "Sexappeal 2022" else [])
    accepted = provider.search_candidates(film, float("inf"))
    assert [row.source_id for row in accepted] == ["fastshare:34650862"]


def test_discovery_uses_the_czech_release_title_of_premiere_affaire(monkeypatch):
    film = Film(15846, "premiere-affaire", "Première affaire", "Première affaire", 2023, 98, "fr")
    provider = EnglishProvider(None, None, english_titles={15846: film.title},
                               editions=film_editions(Path(__file__).resolve().parents[1]),
                               runtime_reference=lambda _: None)

    def search(query):
        if query != "První případ 2023":
            return []
        return [replace(candidate("1"), title="První.případ.WEB-DL.CZ.FR.2023.1080p.mkv", duration_sec=5870),
                replace(candidate("2"), title="Maigretův první případ (1991) CZ Dabing.mp4", duration_sec=5870),
                replace(candidate("3"), title="První případ S05E16 (2023).mkv", duration_sec=5870),
                replace(candidate("4"), title="První případ 2.WEB-DL.CZ.FR.2023.mkv", duration_sec=5870),
                replace(candidate("5"), title="První případ.WEB-DL.CZ.FR.2023.Part.1.mkv", duration_sec=5870),
                replace(candidate("6"), title="První případ.FR (2023).mkv", duration_sec=5870),
                replace(candidate("7"), title="První případ WEB-DL.CZ.FR (2023).mkv", duration_sec=5870)]

    monkeypatch.setattr(provider, "search_by_quality", search)
    assert [row.source_id for row in provider.search_candidates(film, float("inf"))] == ["1", "7"]


@pytest.mark.parametrize(("title", "expected"), [
    ("1941 Krylya Nad Berlinom (2022).mkv", MatchTier.STRONG),
    ("(1941) Krylya Nad Berlinom (2022).mkv", MatchTier.STRONG),
    ("1942 Krylya Nad Berlinom (2022).mkv", MatchTier.REJECT),
    ("(1942) Krylya Nad Berlinom (2022).mkv", MatchTier.REJECT),
    ("1941 Krylya Nad Berlinom (2022) Part 1.mkv", MatchTier.REJECT),
    ("1941 Krylya Nad Berlinom (2023).mkv", MatchTier.REJECT),
])
def test_documented_edition_distinguishes_the_year_in_the_title(title, expected):
    film = Film(31228, "wings-over-berlin", "Krylya nad Berlinom", "Wings Above Berlin", 2022, 120, "ru")
    provider = EnglishProvider(None, None, english_titles={31228: film.original_title},
                               editions=film_editions(Path(__file__).resolve().parents[1]),
                               runtime_reference=lambda _: None)
    assert provider._match(film, title, 6006).tier is expected


def test_documented_thai_title_preserves_the_year_at_the_end():
    film = Film(34597, "necromancer-2020", "Nekromant 2020", "จอมขมังเวทย์ 2020", 2019, 119, "th")
    provider = EnglishProvider(None, None, english_titles={34597: "Cho Mok Mang Wet 2020"},
                               editions=film_editions(Path(__file__).resolve().parents[1]),
                               runtime_reference=lambda _: None)
    assert provider._match(film, "Necromancer 2020 (2019).mkv", 6833).tier is MatchTier.STRONG
    assert provider._match(film, "Necromancer 2021 (2019).mkv", 6833).tier is MatchTier.REJECT


def test_discovery_searches_the_documented_festival_year(monkeypatch):
    film = Film(35364, "sketch", "Sketch", "Sketch", 2025, 93, "en")
    provider = EnglishProvider(None, None, english_titles={35364: film.title},
                               editions=film_editions(Path(__file__).resolve().parents[1]),
                               runtime_reference=lambda _: None)

    def search(query):
        if query != "Sketch 2024":
            return []
        return [replace(candidate("1"), title="Sketch (2024).mkv", duration_sec=5579),
                replace(candidate("2"), title="Sketch 2 (2024).mkv", duration_sec=5579),
                replace(candidate("3"), title="Sketch S01E01 (2024).mkv", duration_sec=5579)]

    monkeypatch.setattr(provider, "search_by_quality", search)
    assert [row.source_id for row in provider.search_candidates(film, float("inf"))] == ["1"]


@pytest.mark.parametrize(("film", "title", "duration"), [
    (Film(15475, "marinette", "Marinette", None, 2023, 104, "fr"),
     "Marionette (2020) CZ Titulky.mp4", 6468),
    (Film(8142, "juniors", "Junioři", "Juniors", 2023, 95, "fr"),
     "Junioři 2 (2022) CZ Dabing.mp4", 5526),
    (Film(32260, "klondike-fever", "Zlatá horečka na Klondiku", "Klondike Fever", 1980, 119, "en"),
     "Klondike Fever (1980) Part 1.mkv", 6011),
    (Film(33261, "the-nanny-express", "Hledá se chůva", "The Nanny Express", 2009, 120, "en"),
     "Hledá se chůva (2018) CZ.mp4", 5431),
    (Film(33261, "the-nanny-express", "Hledá se chůva", "The Nanny Express", 2009, 120, "en"),
     "Melissa a Joey 01x01 Hledá se chůva (2009).avi", 5431),
    (Film(14222, "youre-bacon-me-crazy", "You're Bacon Me Crazy", None, 2020, 88, None),
     "Youre Bacon Me Crazy (2020) CZ Dabing.mp4", 3600),
    (Film(12638, "secret-ninja", "Secret Ninja, Roaring Tiger", "인자문살수", 1982, 95, "ko"),
     "Secret Ninja, Roaring Tiger 2 (1982) CZ Dabing.mp4", 4805),
    (Film(12638, "secret-ninja", "Secret Ninja, Roaring Tiger", "인자문살수", 1982, 95, "ko"),
     "Secret Ninja, Roaring Tiger (1982) Part 1.mkv", 4805),
    (Film(14347, "his-fatal-fixation", "Jizva na duši", "His Fatal Fixation", 2020, 119, None),
     "Jizva na duši (2010) CZ Dabing.mp4", 4948),
    (Film(14347, "his-fatal-fixation", "Jizva na duši", "His Fatal Fixation", 2020, 119, None),
     "Jizva na duši (2020) CZ Dabing.mp4", 4200),
    (Film(12548, "war-of-the-ewings", "Dallas: Válka Ewingů", "Dallas: War of The Ewings", 1998, 120, "en"),
     "Dallas: Válka Ewingů S01E01 (1998) CZ.mp4", 5162),
    (Film(12548, "war-of-the-ewings", "Dallas: Válka Ewingů", "Dallas: War of The Ewings", 1998, 120, "en"),
     "Dallas: Válka Ewingů (1998) Part 1.mp4", 5162),
    (Film(30274, "salt-in-the-wound", "Otevřená rána", "Salt in the Wound", 1969, 98, "it"),
     "Otevřená rána (2019) CZ.mp4", 5267),
    (Film(30274, "salt-in-the-wound", "Otevřená rána", "Salt in the Wound", 1969, 98, "it"),
     "Otevřená rána.MPG", 5267),
    (Film(37270, "too-late-the-hero", "Příliš pozdní hrdina", "Too Late the Hero", 1970, 145, "en"),
     "Příliš pozdní hrdina 2 (1970) CZ.mkv", 7692),
    (Film(37270, "too-late-the-hero", "Příliš pozdní hrdina", "Too Late the Hero", 1970, 145, "en"),
     "Příliš pozdní hrdina (1970) CZ.mkv", 6800),
    (Film(15621, "summer-frost", "Letní mráz", "Un Hiver en été", 2022, 112, "fr"),
     "Letní mráz (2023) Part 1.mp4", 6434),
    (Film(15621, "summer-frost", "Letní mráz", "Un Hiver en été", 2022, 112, "fr"),
     "Letní mráz (2021) CZ titulky.mp4", 6434),
    (Film(5466, "mistletoe-magic", "Nejkrásnější vánoční polibek", "Mistletoe Magic", 2020, 85, "en"),
     "Vánoční polibek (2019) CZ Dabing.mp4", 4763),
    (Film(5466, "mistletoe-magic", "Nejkrásnější vánoční polibek", "Mistletoe Magic", 2020, 85, "en"),
     "Nejkrásnější vánoční polibek (2019) CZ Dabing.mp4", 3600),
    (Film(77073375, "babette-goes-to-war", "Babeta jde do války", "Babette s'en va-t-en guerre", 1959, 106, "fr"),
     "Babeta jde do války_ Babette s'en va-t-en guerre (1959) Part 1.avi", 5934),
    (Film(21894, "les-cracks", "Cvokové", "The Hotshots", 1968, 110, "fr"),
     "Cvokové (1968) Part 1.mp4", 5768),
    (Film(35173, "sturmtruppen", "Sturmtruppen", "Sturmtruppen", 1976, 110, "it"),
     "Sturmtruppen 2 (1982).mp4", 5741),
    (Film(29058381, "once-a-thief", "Once a Thief", None, 1965, 107, None),
     "Once A Thief - Zloději (1991).avi", 6130),
    (Film(59674710, "hostile-guns", "Hostile Guns", "Hostile Guns", 1967, 91, "en"),
     "Nepratelske pusky (1967).avi", 5181),
    (Film(23547, "sister-my-sister", "Sesterská láska", "Sister My Sister", 1994, 104, "en"),
     "S08E17_My Sister, My Sitter.mkv", 1368),
    (Film(23565, "yankee-zulu", "Yankee Zulu", "Yankee Zulu", 1993, 100, "en"),
     "Yankee Zulu (1993) Part 1.mkv", 5381),
    (Film(17349, "a-womans-nightmare", "Soumrak letní lásky", "A Woman's Nightmare", 2018, 83, None),
     "Soumrak letní lásky (2019) Part 1.mp4", 5059),
    (Film(14025, "topside", "Topside", "Topside", 2020, 85, "en"),
     "Topside (2022) Part 1.mp4", 5194),
    (Film(14025, "topside", "Topside", "Topside", 2020, 85, "en"),
     "Topside (2024).mp4", 5194),
    (Film(35322, "in-your-dreams", "In Your Dreams", None, 2009, 100, "en"),
     "In Your Dreams (2025).mp4", 5473),
    (Film(35322, "in-your-dreams", "In Your Dreams", None, 2009, 100, "en"),
     "In Your Dreams S01E01 (2009).mp4", 5256),
])
def test_documented_releases_exclude_lookalikes_and_incomplete_films(film, title, duration):
    provider = EnglishProvider(None, None, english_titles={film.cr_film_id: film.title},
                               runtime_reference=lambda _: None,
                               editions=film_editions(Path(__file__).resolve().parents[1]))
    assert provider._match(film, title, duration).tier is MatchTier.REJECT


@pytest.mark.parametrize("title", [
    "Jizva na duši 2-drama.thriller.US.2020.TVRip.CZ.mkv",
    "Jizva na duši-S01E01-drama.thriller.US.2020.TVRip.CZ.mkv",
    "Jizva na duši-drama.thriller.US.2020.Part.1.TVRip.CZ.mkv",
    "Jizva na duši-drama.thriller.US.2018.TVRip.CZ.mkv",
    "Jizva na duši - Another Story.drama.US.2020.TVRip.CZ.mkv",
    "Jizva na duši-drama.II.2020.TVRip.CZ.mkv",
    "Jizva na duši (2010)-drama.US.2020.TVRip.CZ.mkv",
    "Jizva na duši-drama.US.2020.2010.TVRip.CZ.mkv",
    "Jizva na duši 2 drama.US.2020.TVRip.CZ.mkv",
    "Jizva na duši romant.US.2020.Part.1.TVRip.CZ.mkv",
    "Jizva na duši romant.US.2020.2010.TVRip.CZ.mkv",
    "Jizva na duši romant.Kane.2020.TVRip.CZ.mkv",
])
def test_edition_release_labels_do_not_hide_another_title_part_or_year(title):
    film = Film(14347, "his-fatal-fixation", "Jizva na duši", "His Fatal Fixation", 2020, 119, None)
    provider = EnglishProvider(None, None, english_titles={14347: "His Fatal Fixation"},
                               runtime_reference=lambda _: None,
                               editions=film_editions(Path(__file__).resolve().parents[1]))
    assert provider._match(film, title, 4879).tier is MatchTier.REJECT


@pytest.mark.parametrize("title", [
    "Eskalace smrti 2-thriller.Kan.2022.TVRip.CZ.mkv",
    "Eskalace smrti-thriller.Kan.2019.TVRip.CZ.mkv",
    "Eskalace smrti-thriller.Kan.2022.Part.1.TVRip.CZ.mkv",
    "Eskalace smrti-thriller.Kane.2022.TVRip.CZ.mkv",
])
def test_local_country_abbreviation_preserves_title_year_and_part_checks(title):
    film = Film(9767, "deadly-ex-next-door", "Eskalace smrti", "Deadly Ex Next Door", 2022, 90, "en")
    provider = EnglishProvider(None, None, english_titles={9767: "Deadly Ex Next Door"},
                               runtime_reference=lambda _: None,
                               editions=film_editions(Path(__file__).resolve().parents[1]))
    assert provider._match(film, title, 4734).tier is MatchTier.REJECT


@pytest.mark.parametrize(("film", "title", "duration"), [
    (Film(3497, "the-new-world", "Nový svět", "The New World", 2005, 151, "en"),
     "Captain America - Nový svět (2025) CZ.mkv", 7795),
    (Film(4193, "the-humorist", "Humorista", "The Humorist", 2018, 100, "ru"),
     "Humorista (2019) část II.mp4", 6121),
    (Film(25023, "the-good-shepherd", "Kauza CIA", "The Good Shepherd", 2006, 167, "en"),
     "Kauza CIA (2006) CZ Dabing.mp4", 6800),
    (Film(95207282, "lilys-ritual", "El ritual de Lily", "Lily's Ritual", 2026, 105, "es"),
     "El ritual de Lily (2024) 1080p SK titulky.mkv", 6113),
    (Film(14706, "popieluszko", "Popiełuszko. Wolność jest w nas", None, 2009, 180, "pl"),
     "Popiełuszko. Wolność jest w nas (2009) část II.mp4", 8922),
    (Film(17668, "los-minutos-negros", "Temné chvíle", "Los minutos negros", 2021, 96, "es"),
     "Temné dítě_The Hollow Child_2017_titulky.CZ_720p.HD.mkv", 5280),
    (Film(17668, "los-minutos-negros", "Temné chvíle", "Los minutos negros", 2021, 96, "es"),
     "Temné chvíle 2021 CZ dab 1080p.mkv", 4500),
    (Film(13998, "cest-magnifique", "Je to nádhera", "C'est magnifique !", 2022, 107, "fr"),
     "Je to nádhera (2022) část II.mp4", 5631),
    (Film(13998, "cest-magnifique", "Je to nádhera", "C'est magnifique !", 2022, 107, "fr"),
     "Je to nádhera! 2020 CZ dabing 1080p FHD.mkv", 5630),
    (Film(13636, "a-house-divided", "Činy a sláva 3: Rozdělení",
          "The Work and the Glory III: A House Divided", 2006, 100, None),
     "Činy a sláva 2: Rozdělení (2006).mp4", 5322),
    (Film(26842, "ice-dreams", "Ledové snění", "Ice Dreams", 2009, 120, "en"),
     "Ledové snění (2019).mp4", 5122),
    (Film(26842, "ice-dreams", "Ledové snění", "Ice Dreams", 2009, 120, "en"),
     "Ice Cream Man (2026) CZ titulky.mkv", 5220),
    (Film(13094, "winter-hunt", "Svéráz národního lovu v zimě",
          "Особенности национальной охоты в зимний период", 2000, 98, "ru"),
     "Svéráz národního lovu (1995).mkv", 4251),
    (Film(13094, "winter-hunt", "Svéráz národního lovu v zimě",
          "Особенности национальной охоты в зимний период", 2000, 98, "ru"),
     "Svéráz národního lovu v zimě (2001) Part 1.mkv", 4251),
    (Film(25609, "princess-of-the-sun", "Princezna slunce", "Princess of the Sun", 2007, 92, "fr"),
     "Princezna slunce (2007) S01E01.mp4", 4429),
    (Film(25609, "princess-of-the-sun", "Princezna slunce", "Princess of the Sun", 2007, 92, "fr"),
     "Princezna slunce (1990).mp4", 4429),
    (Film(30373, "dark-sister", "Dark Sister", None, 2014, 109, "en"),
     "Dark Sister (2014).mp4", 2889),
    (Film(30373, "dark-sister", "Dark Sister", None, 2014, 109, "en"),
     "Dark Sister (2017).mp4", 5778),
    (Film(33044, "to-write-love-on-her-arms", "To Write Love on Her Arms", None, 2015, 118, "en"),
     "To Write Love on Her Arms (2015) Part 1.mp4", 6146),
    (Film(33044, "to-write-love-on-her-arms", "To Write Love on Her Arms", None, 2015, 118, "en"),
     "To Write Love on Her Arms (2018).mp4", 6146),
    (Film(8608, "cyril-and-methodius", "Cyril a Metoděj – Apoštolové Slovanů", None, 2013, 105, "cs"),
     "Cyril a Metodej - Apostolove Slovanu 1 (2013) TV doku-drama CZ pDNA.avi", 3099),
    (Film(8608, "cyril-and-methodius", "Cyril a Metoděj – Apoštolové Slovanů", None, 2013, 105, "cs"),
     "2013 - Cyril a Metoděj - Apoštolové Slovanů 1. - Dobrodružný Drama Historický Životopisný.avi", 4814),
    (Film(8608, "cyril-and-methodius", "Cyril a Metoděj – Apoštolové Slovanů", None, 2013, 105, "cs"),
     "Cyril a Metoděj — Apoštolové Slovanů (2013).mp4", 3129),
    (Film(29530, "clara", "Clara", None, 2018, 106, "en"),
     "Čiara (2017) SK.avi", 6308),
    (Film(29530, "clara", "Clara", None, 2018, 106, "en"),
     "Clara (2019) Part 1.mp4", 6308),
    (Film(30838, "king-of-boys", "Král chlapců", "King of Boys", 2018, 169, "en"),
     "King of Boys: The Return of the King (2021).mkv", 10948),
    (Film(30838, "king-of-boys", "Král chlapců", "King of Boys", 2018, 169, "en"),
     "King of Boys (2018) Part 1.mkv", 10948),
    (Film(30838, "king-of-boys", "Král chlapců", "King of Boys", 2018, 169, "en"),
     "King of Boys (2018).mkv", 4800),
    (Film(11340, "golem", "Golem", "Golem", 1980, 93, "pl"),
     "Golem (1936).mp4", 5210),
    (Film(11340, "golem", "Golem", "Golem", 1980, 93, "pl"),
     "The Golem (2018).mp4", 5210),
    (Film(11340, "golem", "Golem", "Golem", 1980, 93, "pl"),
     "Golem (1980) Part 1.mp4", 5210),
    (Film(22666, "champions", "Závod se smrtí", "Champions", 1984, 106, "en"),
     "Champions (2023) CZ Titulky.mp4", 6856),
    (Film(22666, "champions", "Závod se smrtí", "Champions", 1984, 106, "en"),
     "Kurýr S01E11 - Závod se smrtí (1984).mp4", 6856),
    (Film(22666, "champions", "Závod se smrtí", "Champions", 1984, 106, "en"),
     "Závod se smrtí (1984) Part 1.mp4", 6856),
    (Film(9078, "obsessed-with-the-babysitter", "Zlověstné tajemství", "Obsessed With the Babysitter", 2021, 123, None),
     "Zlověstné tajemství (2021) CZ Dabing.avi", 5204),
    (Film(9078, "obsessed-with-the-babysitter", "Zlověstné tajemství", "Obsessed With the Babysitter", 2021, 123, None),
     "Zlovestne.tajemstvi.WEBRip.CZ.2021.Part.1.mkv", 5360),
    (Film(25572, "falling-in-love-next-door", "Zamilovaní sousedé", "Falling in Love with the Girl Next Door", 2006, 92, "en"),
     "Zamilovaní sousedé (2006) CZ Dabing.mp4", 4783),
    (Film(33367, "spring-1941", "Jaro 1941", "Spring 1941", 2007, 120, "en"),
     "Jaro 1941 - Spring 1941 (2006)(CZ).mp4", 5781),
    (Film(34250, "satin-panties", "Die liebestollen Apothekerstöchter", None, 1972, 90, "de"),
     "Die liebestollen Apothekerstöchter (1972) Part 1.mp4", 4643),
    (Film(30503, "the-soul-of-a-spy", "Duše špióna", "The Soul of a Spy", 2015, 125, "ru"),
     "Duse spiona (2015) Part 1.mkv", 6279),
    (Film(30503, "the-soul-of-a-spy", "Duše špióna", "The Soul of a Spy", 2015, 125, "ru"),
     "Duse spiona (2012).mkv", 6279),
    (Film(30503, "the-soul-of-a-spy", "Duše špióna", "The Soul of a Spy", 2015, 125, "ru"),
     "Duse spiona (2015).mkv", 6000),
    (Film(94921617, "into-the-badlands", "Into the Badlands", None, 1991, 89, "en"),
     "Into the Badlands (2015) S01E03.avi", 4961),
    (Film(94921617, "into-the-badlands", "Into the Badlands", None, 1991, 89, "en"),
     "Volání pustiny (1991) Part 2.avi", 4961),
])
def test_review_batch_editions_reject_other_films_parts_and_runtimes(film, title, duration):
    provider = EnglishProvider(
        None, None, english_titles={film.cr_film_id: film.title},
        editions=film_editions(Path(__file__).resolve().parents[1]),
        runtime_reference=lambda _: None,
    )
    assert provider._match(film, title, duration).tier is MatchTier.REJECT


@pytest.mark.parametrize(("title", "duration"), [
    ("Faraon (1966).mp4", 4380),
    ("Faraon 1965 Part 2.mp4", 8775),
    ("Faraon-1966-cz-Part2.avi", 8709),
    ("Faraon (1966) část II.mp4", 8709),
    ("Země faraonů - Land of the Pharaohs (1955) Cz.avi", 8709),
    ("Faraon (2004) CZ.avi", 8709),
])
def test_documented_pharaoh_editions_still_reject_partial_or_unrelated_sources(title, duration):
    film = Film(10898, "pharaoh", "Faraon", None, 1966, 180, "pl")
    provider = EnglishProvider(None, None, english_titles={10898: "Pharaoh"})
    assert provider._match(film, title, duration).tier is MatchTier.REJECT
    provider.editions = film_editions(Path(__file__).resolve().parents[1])
    assert provider._match(film, title, duration).tier is MatchTier.REJECT


@pytest.mark.parametrize(("title", "duration"), [
    ("Tmavě červená (1975) CZ dabing", 5600),
    ("Tmavě červená (1974) CZ dabing", 6289),
    ("Tmavě červená 2 (1975) CZ dabing", 6289),
    ("Canyon Aerie 4K Deep Red (1975)", 6289),
    ("Tmavě červená S01E01 (1975)", 6289),
    ("Tmavě červená CZ dabing", 6289),
])
def test_documented_film_edition_keeps_title_year_and_runtime_checks(title, duration):
    film = Film(22267, "deep-red", "Tmavě červená", "Deep Red", 1975, 126, "it")
    provider = EnglishProvider(None, None, english_titles={film.cr_film_id: film.title},
                               editions=film_editions(Path(__file__).resolve().parents[1]))
    assert provider._match(film, title, duration).tier is MatchTier.REJECT


@pytest.mark.parametrize(("title", "duration"), [
    ("Cesta na trůn komedie (1999) CZ.mp4", 4583),
    ("Cesta na trůn komedie 2 (1999).mp4", 5038),
    ("Cesta na trůn komedie (2019).mp4", 5038),
])
def test_documented_hong_kong_cut_still_rejects_short_copy_sequel_and_remake(title, duration):
    film = Film(24319, "king-of-comedy", "Cesta na trůn komedie", "喜劇之王", 1999, 89, "zh")
    provider = EnglishProvider(None, None, english_titles={24319: "King of Comedy"},
                               editions=film_editions(Path(__file__).resolve().parents[1]))
    assert provider._match(film, title, duration).tier is MatchTier.REJECT


@pytest.mark.parametrize(("title", "duration"), [
    ("Bídníci part 2 - Les Misérables - 1958 DVDrip CZdabing.avi", 5400),
    ("Bídníci - 1958 - část 2.avi", 5490),
    ("Bídníci (2012) CZ.mp4", 10632),
])
def test_documented_les_miserables_edition_excludes_parts_and_other_adaptations(title, duration):
    film = Film(21493, "les-miserables", "Bídníci", "Les Misérables", 1958, 217, "fr")
    provider = EnglishProvider(None, None, english_titles={21493: "Les Misérables"},
                               editions=film_editions(Path(__file__).resolve().parents[1]))
    assert provider._match(film, title, duration).tier is MatchTier.REJECT


@pytest.mark.parametrize(("title", "duration"), [
    ("Jiná žena (1994)..avi", 4664),
    ("Jiná žena (2023) CZ Dabing.mp4", 4664),
    ("Jiná žena (1988) trailer.mp4", 120),
])
def test_documented_shorter_edition_still_rejects_other_films_and_trailers(title, duration):
    film = Film(33775, "another-woman", "Jiná žena", "Another Woman", 1988, 84, "en")
    provider = EnglishProvider(None, None, english_titles={33775: "Another Woman"},
                               editions=film_editions(Path(__file__).resolve().parents[1]))
    assert provider._match(film, title, duration).tier is MatchTier.REJECT


@pytest.mark.parametrize(("title", "duration"), [
    ("Daleko od lidí (2014) trailer.mp4", 120),
    ("Daleko od lidí (2013) CZ dabing.mkv", 6092),
    ("Daleko od lidí 2 (2014) CZ dabing.mkv", 6092),
])
def test_documented_festival_release_still_rejects_trailers_wrong_years_and_sequels(title, duration):
    film = Film(31807, "far-from-men", "Daleko od lidí", "Loin des hommes", 2015, 110, "fr")
    provider = EnglishProvider(None, None, english_titles={31807: "Far from Men"},
                               editions=film_editions(Path(__file__).resolve().parents[1]))
    assert provider._match(film, title, duration).tier is MatchTier.REJECT


def test_documentary_edition_does_not_match_the_concert_from_the_same_release():
    film = Film(19017, "rammstein-in-amerika", "Rammstein in Amerika", None, 2015, 143, "de")
    provider = EnglishProvider(None, None, english_titles={film.cr_film_id: film.title},
                               editions=film_editions(Path(__file__).resolve().parents[1]))
    concert = "Rammstein In Amerika 2015 Live from Madison Square Garden 2010.mkv"
    assert provider._match(film, concert, 6116).tier is MatchTier.REJECT


@pytest.mark.parametrize("title", [
    "Gádžo dilo %2F Aferim 1997 CZ tit.avi",
    "Gádžo dilo %2F Gadjo dilo 1997 S01E01 CZ tit.avi",
    "Gádžo dilo %2F Gadjo dilo 1996 CZ tit.avi",
])
def test_documented_edition_with_two_titles_still_rejects_unrelated_releases(title):
    film = Film(32977, "gadjo-dilo", "Gádžo dilo", "Gadjo Dilo", 1998, 102, "fr")
    provider = EnglishProvider(None, None, english_titles={32977: "The Crazy Stranger"},
                               editions=film_editions(Path(__file__).resolve().parents[1]))
    assert provider._match(film, title, 5794).tier is MatchTier.REJECT


@pytest.mark.parametrize(("title", "duration"), [
    ("Kruté moře-The Cruel Sea (2021) CZ.mkv", 7273),
    ("Kruté moře_The Cruel Sea (1953) S01E01 CZ.mkv", 7273),
    ("Kruté moře-The Cruel Sea 2 (1953) CZ.mkv", 7273),
    ("Kruté moře-Mediterráneo (1953) CZ.mkv", 7273),
    ("Kruté moře-The Cruel Sea (1953) CZ.mkv", 3600),
])
def test_documented_edition_with_hyphen_requires_two_matching_aliases(title, duration):
    film = Film(21361, "the-cruel-sea", "Kruté moře", "The Cruel Sea", 1953, 131, "en")
    provider = EnglishProvider(None, None, english_titles={21361: "The Cruel Sea"},
                               editions=film_editions(Path(__file__).resolve().parents[1]))
    assert provider._match(film, title, duration).tier is MatchTier.REJECT


@pytest.mark.parametrize(("title", "duration"), [
    ("Cirque du Soleil: Quidam (1998) CS subtitles.mp4", 5430),
    ("Cirque du Soleil: Quidam (1999) trailer.mp4", 180),
    ("Cirque du Soleil: Full Circle: The Making of Quidam (1999).mp4", 5430),
])
def test_documented_recording_rejects_confusable_quidam_releases(title, duration):
    film = Film(12919, "quidam", "Cirque du Soleil: Quidam", None, 1996, 90, "fr")
    provider = EnglishProvider(None, None, english_titles={12919: film.title},
                               editions=film_editions(Path(__file__).resolve().parents[1]))
    assert provider._match(film, title, duration).tier is MatchTier.REJECT


@pytest.mark.parametrize(("title", "duration"), [
    ("Woodstock (1970).mp4", 5846),
    ("Woodstock (2019) CZ Dabing.mp4", 4703),
    ("Woodstock (2019) Trailer.mp4", 120),
])
def test_documented_woodstock_edition_rejects_other_year_and_shorter_files(title, duration):
    film = Film(29813, "woodstock-2019", "Woodstock",
                "Woodstock: Three Days That Defined a Generation", 2019, 106, "en")
    provider = EnglishProvider(None, None, english_titles={29813: film.title},
                               editions=film_editions(Path(__file__).resolve().parents[1]))
    assert provider._match(film, title, duration).tier is MatchTier.REJECT


@pytest.mark.parametrize(
    ("film", "title", "duration", "accepted"),
    [
        (Film(15269, "taped", "Nahranej", "Taped", 2012, 90, "nl"),
         "Nahranej (2012) CZ Dabing.mp4", 4851, True),
        (Film(15269, "taped", "Nahranej", "Taped", 2012, 90, "nl"),
         "Greystone Park - The Asylum Tapes (2012) cz.tit.avi", 4740, False),
        (Film(35508, "flight-of-black-angel", "Let černého anděla", "Flight of Black Angel", 1991, 115, "en"),
         "Let.cierneho.anjela.1991.cz.avi", 5865, True),
        (Film(35508, "flight-of-black-angel", "Let černého anděla", "Flight of Black Angel", 1991, 115, "en"),
         "Let černého anděla (1991) Part 1.mp4", 5865, False),
        (Film(35508, "flight-of-black-angel", "Let černého anděla", "Flight of Black Angel", 1991, 115, "en"),
         "Flight of Black Angel (1991).mp4", 5100, False),
        (Film(93796172, "parachute", "Parachute", "Parachute", 2024, 108, "en"),
         "Parachute 2023 CZ dabing 1080p FHD.mkv", 6491, True),
        (Film(93796172, "parachute", "Parachute", "Parachute", 2024, 108, "en"),
         "Parachute 2 (2023) CZ dabing.mkv", 6491, False),
        (Film(93796172, "parachute", "Parachute", "Parachute", 2024, 108, "en"),
         "Parachute (2025) CZ dabing.mkv", 6491, False),
        (Film(25473, "land-of-the-blind", "Země slepých", "Land of the Blind", 2006, 110, "en"),
         "Země slepých Británie 2006.mp4", 5659, True),
        (Film(25473, "land-of-the-blind", "Země slepých", "Land of the Blind", 2006, 110, "en"),
         "Země slepých 2 Británie 2006.mp4", 5659, False),
        (Film(25473, "land-of-the-blind", "Země slepých", "Land of the Blind", 2006, 110, "en"),
         "Země slepých Británie 2005.mp4", 5659, False),
        (Film(25473, "land-of-the-blind", "Země slepých", "Land of the Blind", 2006, 110, "en"),
         "Země slepých Británie 2006.mp4", 4200, False),
        (Film(25473, "land-of-the-blind", "Země slepých", "Land of the Blind", 2006, 110, "en"),
         "Země slepých Británie 2006 část 1.mp4", 5659, False),
        (Film(28581165, "frozen-silence", "Silencio en la nieve", "Silencio en la nieve", 2012, 106, "es"),
         "Silencio en la nieve (2011) CZtitulky -.mkv", 6335, True),
        (Film(28581165, "frozen-silence", "Silencio en la nieve", "Silencio en la nieve", 2012, 106, "es"),
         "Silencio en la nieve (2011) Part 2.mkv", 6335, False),
        (Film(28581165, "frozen-silence", "Silencio en la nieve", "Silencio en la nieve", 2012, 106, "es"),
         "Silencio en la nieve (2010).mkv", 6335, False),
    ],
)
def test_documented_short_and_festival_editions_keep_identity_checks(film, title, duration, accepted):
    provider = EnglishProvider(
        None, None, english_titles={film.cr_film_id: film.original_title},
        runtime_reference=lambda _: None, editions=film_editions(Path(__file__).resolve().parents[1]),
    )
    match = provider._match(film, title, duration)
    if accepted:
        assert match.tier is MatchTier.STRONG
        assert match.evidence.get("edition_reference")
    else:
        assert match.tier is MatchTier.REJECT


@pytest.mark.parametrize(("film", "title", "duration", "accepted"), [
    (Film(16824, "eternal-beauty", "Věčná krása", "Eternal Beauty", 2019, 94, "en"),
     "Věčná krása (2020) CZ Dabing.mp4", 5646, True),
    (Film(16824, "eternal-beauty", "Věčná krása", "Eternal Beauty", 2019, 94, "en"),
     "Komisařka Florence S07E01 Věčná krása (2020).mp4", 5646, False),
    (Film(16824, "eternal-beauty", "Věčná krása", "Eternal Beauty", 2019, 94, "en"),
     "Věčná krása (2020) část 1.mp4", 5646, False),
    (Film(32267, "the-last-challenge", "The Last Challenge", "The Last Challenge", 1967, 105, "en"),
     "The Last Challenge (1967).mp4", 5508, True),
    (Film(32267, "the-last-challenge", "The Last Challenge", "The Last Challenge", 1967, 105, "en"),
     "The Last Challenge (1967).mp4", 5200, False),
    (Film(32267, "the-last-challenge", "The Last Challenge", "The Last Challenge", 1967, 105, "en"),
     "The Last Challenge (1967) Part 2.mp4", 5508, False),
    (Film(32873, "catherine-the-great", "Kateřina Veliká", "Catherine the Great", 1996, 180, "en"),
     "Kateřina Veliká (1996) CZ.mp4", 6139, True),
    (Film(32873, "catherine-the-great", "Kateřina Veliká", "Catherine the Great", 1996, 180, "en"),
     "Kateřina Veliká (1996) 2.díl.mp4", 6139, False),
    (Film(32873, "catherine-the-great", "Kateřina Veliká", "Catherine the Great", 1996, 180, "en"),
     "Catherine the Great (2019).mp4", 6139, False),
    (Film(25901, "the-crocodiles", "Krokodýlové z předměstí", "The Crocodiles", 2009, 98, "de"),
     "Krokodýlové z předměstí (2009) CZ.mp4", 5253, True),
    (Film(25901, "the-crocodiles", "Krokodýlové z předměstí", "The Crocodiles", 2009, 98, "de"),
     "Krokodýlové z předměstí 2 (2010) CZ.mp4", 5308, False),
    (Film(29986, "if-its-tuesday", "Jestliže je úterý, musíme být v Belgii",
          "If It's Tuesday, This Must Be Belgium", 1969, 105, "en"),
     "If.its.Tuesday.this.must.be.Belgium_Jestliže.je.úterý,musíme.být.v.Belgii.1969.eng.spa.cze.1080p.bdrip.x264.ac3.mkv",
     5911, True),
    (Film(29986, "if-its-tuesday", "Jestliže je úterý, musíme být v Belgii",
          "If It's Tuesday, This Must Be Belgium", 1969, 105, "en"),
     "If It's Tuesday This Must Be Belgium (1969) Part 2.mkv", 5911, False),
    (Film(30717, "to-dust", "V prach", "To Dust", 2018, 105, "en"),
     "To.Dust.2018.1080p.WEBRip.CZ.dabing.mkv", 5507, True),
    (Film(30717, "to-dust", "V prach", "To Dust", 2018, 105, "en"),
     "To Dust (2018).mkv", 4900, False),
    (Film(13967, "romance-retreat", "Romantické útočiště", "Romance Retreat", 2019, 90, None),
     "Romanticke utociste - Romance.Retreat.2019.1080p CZ dabing.mkv", 4822, True),
    (Film(13967, "romance-retreat", "Romantické útočiště", "Romance Retreat", 2019, 90, None),
     "Romance Retreat (2019) S01E01.mkv", 4822, False),
    (Film(86851523, "the-rivals-of-amziah-king", "Rivalové z Oklahomy",
          "The Rivals of Amziah King", 2026, 131, "en"),
     "Rivalové z Oklahomy - The Rivals of Amziah King (2025) CZ-Titulky 1080p.mkv", 7852, True),
    (Film(86851523, "the-rivals-of-amziah-king", "Rivalové z Oklahomy",
          "The Rivals of Amziah King", 2026, 131, "en"),
     "Rivalové z Oklahomy (2026).mp4", 32, False),
    (Film(13661, "diggers", "Lovci mušlí", "Diggers", 2006, 96, "en"),
     "Lovci musli - Diggers.2006.1080p.HDTV.CZ.dabing.mkv", 5139, True),
    (Film(13661, "diggers", "Lovci mušlí", "Diggers", 2006, 96, "en"),
     "Lovci musli - Diggers (2006) Part 1.mkv", 5139, False),
    (Film(13661, "diggers", "Lovci mušlí", "Diggers", 2006, 96, "en"),
     "The Diggers (2017).mkv", 5139, False),
    (Film(26885, "flower-girl", "Květinářka", "Flower Girl", 2009, 120, "en"),
     "Květinářka (2009) CZ.mp4", 5012, True),
    (Film(26885, "flower-girl", "Květinářka", "Flower Girl", 2009, 120, "en"),
     "Květinářka (2009) část 2.mp4", 5012, False),
    (Film(26885, "flower-girl", "Květinářka", "Flower Girl", 2009, 120, "en"),
     "Flower Girl (2013).mp4", 5012, False),
    (Film(30278, "styx-the-grand-illusion", "Styx - The Grand Illusion - Pieces of Eight Live",
          None, 2012, 131, "en"),
     "Styx - The Grand Illusion - Pieces of Eight Live (2012).mp4", 6091, True),
    (Film(30278, "styx-the-grand-illusion", "Styx - The Grand Illusion - Pieces of Eight Live",
          None, 2012, 131, "en"),
     "Styx - The Grand Illusion - Pieces of Eight Live (2012) Part 1.mp4", 6091, False),
    (Film(35685, "mickeys-big-splash", "Mickey Mouse Clubhouse: Mickey's Big Splash",
          None, 2009, 96, None),
     "Mickey Mouse Clubhouse: Mickeys Adventures in Wonderland (2009).mp4", 5537, False),
    (Film(35685, "mickeys-big-splash", "Mickey Mouse Clubhouse: Mickey's Big Splash",
          None, 2009, 96, None),
     "Mickey Mouse Clubhouse Mickeys Big Splash (2009) S01E01.mp4", 5537, False),
    (Film(13881, "vanocni-vrah", "Vánoční vrah", "The Merry Gentleman", 2008, 110, "en"),
     "Vánoční vrah (2008) CZ Dabing.mp4", 5802, True),
    (Film(13881, "vanocni-vrah", "Vánoční vrah", "The Merry Gentleman", 2008, 110, "en"),
     "Vánoční vrah - The.Merry.Gentleman.2008.720p.BluRay.CZ.dabing.mkv", 5802, True),
    (Film(13881, "vanocni-vrah", "Vánoční vrah", "The Merry Gentleman", 2008, 110, "en"),
     "The Merry Gentlemen (2024).mp4", 5802, False),
    (Film(13881, "vanocni-vrah", "Vánoční vrah", "The Merry Gentleman", 2008, 110, "en"),
     "Vánoční vrah (2008) Part 1.mp4", 5802, False),
    (Film(17998, "devyataev", "Děvjatajev", "Devyataev", 2021, 118, "ru"),
     "Devyatayev (2021).mkv", 6357, True),
    (Film(17998, "devyataev", "Děvjatajev", "Devyataev", 2021, 118, "ru"),
     "Devyatayev (2021) Part 1.mkv", 6357, False),
    (Film(25200, "dc-sniper", "DC Sniper - 23 dní strachu", "D.C. Sniper: 23 Days of Fear", 2003, 120, "en"),
     "D.C. Sniper - 23 dní strachu - D.C. Sniper 23 Days of Fear (2003) USA Krimi Cz dab.avi", 5138, True),
    (Film(25200, "dc-sniper", "DC Sniper - 23 dní strachu", "D.C. Sniper: 23 Days of Fear", 2003, 120, "en"),
     "D.C. Sniper: 23 Days of Fear (2003) S01E01.mp4", 5138, False),
    (Film(17600, "evil-of-the-rat", "Evil of the Rat", "鼠王", 2025, 129, None),
     "Evil of the Rat (2025) CZ titulky.mp4", 5548, True),
    (Film(17600, "evil-of-the-rat", "Evil of the Rat", "鼠王", 2025, 129, None),
     "Evil of the Rat (2025) Part 2.mp4", 5548, False),
    (Film(31501, "the-omro-heist", "The Omro Heist", None, 2025, 120, "en"),
     "The Omro Heist (2025) CZ Titulky.mp4", 5815, True),
    (Film(31501, "the-omro-heist", "The Omro Heist", None, 2025, 120, "en"),
     "The Omro Heist (2025) CZ Titulky.mp4", 4920, False),
    (Film(14468, "doc-west", "Nejlepší vyhrává", "Doc West", 2009, 180, "en"),
     "Nejlepší vyhrává (2009) (Hrají Terence Hill,Ornella Muti) Full HD CZ dab.mkv", 5992, True),
    (Film(14468, "doc-west", "Nejlepší vyhrává", "Doc West", 2009, 180, "en"),
     "Doc West 2 (2009).mkv", 5992, False),
    (Film(14468, "doc-west", "Nejlepší vyhrává", "Doc West", 2009, 180, "en"),
     "Doc (1971) West CZ.avi", 6090, False),
    (Film(28563, "learning-to-drive", "Řidičský průkaz", "Learning to Drive", 2014, 105, "en"),
     "Řidičský průkaz (2014) CZ.mkv", 5412, True),
    (Film(28563, "learning-to-drive", "Řidičský průkaz", "Learning to Drive", 2014, 105, "en"),
     "Řidičský průkaz (2014) Part 1.mkv", 5412, False),
    (Film(28563, "learning-to-drive", "Řidičský průkaz", "Learning to Drive", 2014, 105, "en"),
     "Řidičský průkaz (2014) CZ.mkv", 4200, False),
])
def test_documented_distribution_editions_match_complete_films(film, title, duration, accepted):
    provider = FastShareEnglishProvider(
        None, None, english_titles={film.cr_film_id: film.original_title or film.title},
        runtime_reference=lambda _: None, editions=film_editions(Path(__file__).resolve().parents[1]),
    )
    match = provider._match(film, title, duration)
    if accepted:
        assert match.tier is MatchTier.STRONG
        assert match.evidence.get("edition_reference")
    else:
        assert match.tier is MatchTier.REJECT


@pytest.mark.parametrize(("title", "duration", "accepted"), [
    ("Až na konec světa CZ dabing (2023).mkv", 7429, True),
    ("The Dead Don't Hurt (2023) CZ dabing.mkv", 7429, True),
    ("The Dead Dont Hurt (2023) CZtit V OBRAZE 1080p.mkv", 7772, True),
    ("Až na konec světa (1991) scifi czdab.avi", 9060, False),
    ("Až na konec světa (2005) CZ.avi", 7772, False),
    ("Až na konec světa (2023) Part 1.mkv", 7429, False),
    ("The Dead Don't Hurt (2023) CZ dabing.mkv", 5400, False),
])
def test_documented_festival_year_and_runtime_preserve_film_identity(title, duration, accepted):
    film = Film(34172, "the-dead-dont-hurt", "Až na konec světa", "The Dead Don't Hurt",
                2024, 130, "en")
    provider = FastShareEnglishProvider(
        None, None, english_titles={film.cr_film_id: film.original_title},
        runtime_reference=lambda _: None, editions=film_editions(Path(__file__).resolve().parents[1]),
    )
    match = provider._match(film, title, duration)
    if accepted:
        assert match.tier is MatchTier.STRONG
        assert match.evidence.get("edition_reference")
    else:
        assert match.tier is MatchTier.REJECT


@pytest.mark.parametrize(("film", "title", "duration", "accepted"), [
    (Film(11289, "", "To já ne, to on", "C'est pas moi, c'est lui", 1980, 105, "fr"),
     "To já ne, to on (1980) CS (1080p).mp4", 5416, True),
    (Film(11289, "", "To já ne, to on", "C'est pas moi, c'est lui", 1980, 105, "fr"),
     "To já ne, to on (1980) část 1.mp4", 5416, False),
    (Film(11289, "", "To já ne, to on", "C'est pas moi, c'est lui", 1980, 105, "fr"),
     "C'est pas moi (2024).mkv", 5416, False),
    (Film(31953, "", "Rodina policajtů III", "Family of Cops III", 1999, 120, "en"),
     "Rodina policajtů 3 - Podezření (1999) [juraison+].avi", 5208, True),
    (Film(31953, "", "Rodina policajtů III", "Family of Cops III", 1999, 120, "en"),
     "Rodina policajtů II (1997) CZ.mp4", 5208, False),
    (Film(31953, "", "Rodina policajtů III", "Family of Cops III", 1999, 120, "en"),
     "Rodina policajtů 3 - Podezření (1999) 2.díl.avi", 5208, False),
])
def test_documented_distributor_and_tv_editions_keep_full_film_identity(
        film, title, duration, accepted):
    provider = FastShareEnglishProvider(
        None, None, english_titles={film.cr_film_id: film.original_title},
        runtime_reference=lambda _: None, editions=film_editions(Path(__file__).resolve().parents[1]),
    )
    match = provider._match(film, title, duration)
    if accepted:
        assert match.tier is MatchTier.STRONG
        assert match.evidence.get("edition_reference")
    else:
        assert match.tier is MatchTier.REJECT


@pytest.mark.parametrize(("film", "title", "duration", "accepted"), [
    (Film(21161, "final-descent", "Katastrofa letu č.19", "Final Descent", 1997, 100, "en"),
     "Katastrofa letu č. 19 =1997-TV-CZ.avi", 5213, True),
    (Film(21161, "final-descent", "Katastrofa letu č.19", "Final Descent", 1997, 100, "en"),
     "Katastrofa letu č. 19 (1997) 2.díl.avi", 5213, False),
    (Film(21161, "final-descent", "Katastrofa letu č.19", "Final Descent", 1997, 100, "en"),
     "Katastrofa letu č. 19 (1997).avi", 4480, False),
    (Film(21500, "raintree-county", "Zlatý kraj", "Raintree County", 1957, 188, "en"),
     "Zlatý kraj romant.US.1957.TVRiPCZ.mkv", 9570, True),
    (Film(21500, "raintree-county", "Zlatý kraj", "Raintree County", 1957, 188, "en"),
     "Zlatý kraj (1957).mp4", 9579, True),
    (Film(21500, "raintree-county", "Zlatý kraj", "Raintree County", 1957, 188, "en"),
     "Zlatý kraj (1957) část 1.mp4", 9579, False),
    (Film(21500, "raintree-county", "Zlatý kraj", "Raintree County", 1957, 188, "en"),
     "Zlatý kraj (1967).mp4", 9579, False),
    (Film(14347, "his-fatal-fixation", "Jizva na duši", "His Fatal Fixation", 2020, 119, None),
     "Jizva na duši drama.thriller.US.2020.TVRip.CZ.mkv", 4879, True),
    (Film(52345381, "a-costa-rican-wedding", "Svatba v Kostarice",
          "A Costa Rican Wedding", 2025, 84, None),
     "Svatba v Kostarice CZ dabing (2024).mkv", 4831, True),
    (Film(52345381, "a-costa-rican-wedding", "Svatba v Kostarice",
          "A Costa Rican Wedding", 2025, 84, None),
     "A.Costa.Rican.Wedding.WEB-DL.CZ.2024.1080p.mkv", 4831, True),
    (Film(52345381, "a-costa-rican-wedding", "Svatba v Kostarice",
          "A Costa Rican Wedding", 2025, 84, None),
     "A Costa Rican Wedding (2024) Trailer.mkv", 120, False),
    (Film(38158207, "alien-contact", "V říši manty obrovské", "Alien Contact", 2024, 51, None),
     "V risi manty obrovske (2023)(CZ)[TvRip][1080p].mkv", 3039, True),
    (Film(38158207, "alien-contact", "V říši manty obrovské", "Alien Contact", 2024, 51, None),
     "V risi manty obrovske (2023) 2.díl.mkv", 3039, False),
    (Film(38158207, "alien-contact", "V říši manty obrovské", "Alien Contact", 2024, 51, None),
     "Alien Contact (2018).mkv", 3039, False),
    (Film(26926, "vanoce-v-cesminove", "Vánoce v Cesmínově", "Christmas Town", 2008, 90, "en"),
     "Vánoce v Cesmínově 2008 vánoční, komedie CZdab..mp4", 4743, True),
    (Film(26926, "vanoce-v-cesminove", "Vánoce v Cesmínově", "Christmas Town", 2008, 90, "en"),
     "Vánoce v Cesmínově (2008) 2.díl.mp4", 4743, False),
    (Film(26926, "vanoce-v-cesminove", "Vánoce v Cesmínově", "Christmas Town", 2008, 90, "en"),
     "S otevřeným srdcem (Christmas Town) (2019).mp4", 4743, False),
])
def test_documented_broadcast_and_streaming_editions_match_complete_films(
        film, title, duration, accepted):
    provider = FastShareEnglishProvider(
        None, None, english_titles={film.cr_film_id: film.original_title},
        runtime_reference=lambda _: None, editions=film_editions(Path(__file__).resolve().parents[1]),
    )
    match = provider._match(film, title, duration)
    if accepted:
        assert match.tier is MatchTier.STRONG
        assert match.evidence.get("edition_reference")
    else:
        assert match.tier is MatchTier.REJECT


@pytest.mark.parametrize(("film", "release_title", "release_year", "filename", "duration"), [
    (Film(12507, "", "The Lake", "The Lake", 1998, 95, "en"),
     "The Lake", 1998, "The Lake (1998).mp4", 4929),
    (Film(32853, "", "Kapitán Kronos - lovec úpírů", "Captain Kronos: Vampire Hunter",
          1973, 91, "en"),
     "Captain Kronos: Vampire Hunter", 1974,
     "Captain Kronos - Vampire Hunter 1974_BRRip_Audio.Eng_Tit.Cz,Eng_by.serzent.mkv", 5473),
    (Film(8929, "", "Leo Da Vinci: Mise Mona Lisa", "Leo Da Vinci: Mission Mona Lisa",
          2018, 85, "it"),
     "Leo Da Vinci: Misia Mona Líza", 2018,
     "Leo Da Vinci - Misia Mona Líza 2018 novinka CZ dabing Full HD 1080p Pucci film.mp4", 4724),
    (Film(50663901, "", "I Believe in Unicorns", "I Believe in Unicorns", 2015, 80, "en"),
     "I Believe in Unicorns", 2014,
     "I.Believe.in.Unicorns.2014.1080p.AMZN.WEB-DL.DD+5.1.x264 - sk tit.mkv", 4690),
    (Film(88028434, "", "Rumový bulvár", "Boulevard du Rhum", 1971, 135, "fr"),
     "Rumový bulvár", 1971, "rumovy.bulvar.1971.tvrip.xvid.cz.avi", 7185),
    (Film(99031635, "", "Twisted Marriage Therapist", None, 2023, 90, None),
     "Ve spárech terapeutky", 2023, "Ve spárech terapeutky CZ dabing (2023).mkv", 4903),
    (Film(69268523, "", "The 13th Sign", "The 13th Sign", 2000, 85, "en"),
     "13. znamení", 2000, "13 Znameni-2000,GB-horor.avi", 4728),
    (Film(92635389, "", "Reckless", "Reckless", 1984, 94, "en"),
     "Lehkomyslní", 1984, "Lehkomyslní (1984) 1080p, cz.mp4", 5607),
    (Film(13771, "", "Modrý slon", "ก้านกล้วย", 2006, 95, "th"),
     "Modrý slon", 2006, "Modrý slon 2006 CZ dabing 1080p FHD.mkv", 4413),
    (Film(13771, "", "Modrý slon", "ก้านกล้วย", 2006, 95, "th"),
     "Modrý slon", 2008, "modry slon (2008 cz) [the blue elephant].mkv", 4424),
    (Film(58693194, "", "Barron's Cove", "Barron's Cove", 2025, 116, "en"),
     "Barron's Cove", 2024, "Barrons Cove (2024) CZ tit.mkv", 7005),
    (Film(12724312, "", "Křiváci", "I crudeli", 1967, 90, "it"),
     "Křiváci", 1966, "Křiváci-1966 (western) ita+cz dab., cz ttl..mkv", 5276),
    (Film(33151701, "", "Byl jednou jeden policajt", "Il était une fois un flic...", 1972, 95, "fr"),
     "Byl jednou jeden policajt", 1971, "Byl jednou jeden policajt-1971 cz dab..mkv", 5764),
    (Film(96699681, "", "Kaktus Hotel", "Cactus Hotel", 2023, None, "de"),
     "Hotel Kaktus", 2023, "Hotel Kaktus 2023 CZ dabing 1080p FHD.mkv", 3000),
    (Film(22167415, "", "Skřivánčí ticho", None, 1990, 98, None),
     "Skřivánčí ticho", 1989, "Skřivánčí ticho (1989).mp4", 5880),
    (Film(23603663, "", "Erupcja", "Erupcja", 2026, 71, "en"),
     "Erupcja", 2025, "Erupcja (2025) 1080p WEB-DL HEVC ⁺ odkaz na ƈƶ titulky.mkv", 4280),
    (Film(84265469, "", "Jak se zbavit Helenky", "Jak se zbavit Helenky", 1968, 74, "cs"),
     "Jak se zbavit Helenky", 1967, "Jak se zbavit Helenky 1967.mkv", 4086),
    (Film(71999888, "", "Pemukiman Setan", None, 2024, 95, None),
     "The Devils Lair", 2023, "The Devils Lair (2023).mp4", 5785),
    (Film(77630786, "", "The Players Club", "The Players Club", 1998, 104, "en"),
     "Klub hráčů", 1998, "Klub hracu-1998,USA-drama,komedie.avi", 6185),
    (Film(26477, "", "Desátý kruh", "The Tenth Circle", 2008, 120, "en"),
     "Desátý kruh", 2008, "Desátý kruh (2008) CZ.mp4", 5130),
    (Film(12384, "", "Tví přátelé a sousedé", "Your Friends & Neighbors", 1998, 107, "en"),
     "Tví přátelé a sousedé", 1998, "Tví přátelé a sousedé (1998) CZ.mp4", 5744),
    (Film(13677, "", "Sluha Jeho Veličenstva", "Слуга Государев", 2007, 131, "ru"),
     "Sluha Jeho Veličenstva", 2007, "Sluha Jeho Velicenstva (2007) Cz.avi", 7017),
    (Film(24325, "", "Pokémon: První film", "Pokémon: The First Movie", 1998, 96, "ja"),
     "Pokémon: První film", 1998, "pokemon-prvni-film-1998-CZ.avi", 4318),
    (Film(51582489, "", "Rosamunde Pilcher: Liebe ist unberechenbar",
          "Rosamunde Pilcher: Liebe ist unberechenbar", 2022, 89, "de"),
     "Rosamunde Pilcher: Algoritmus lásky", 2022,
     "Rosamunde Pilcher-Algoritmus lásky-romant.SRN.2022.TVRip.CZ.mkv", 5318),
    (Film(15771, "", "Zip & Zap a kuličkový gang", "Zipi y Zape y el club de la canica",
          2013, 97, "es"),
     "Zip & Zap a kuličkový gang", 2013, "Zip & Zap a kuličkový gang 2013 CZdab..mkv", 5526),
    (Film(16114, "", "Ztracený v horách", "Lost on a Mountain in Maine", 2024, 115, "en"),
     "Ztracený v horách", 2024, "Ztracený v horách (2024)(CZ).mp4", 5650),
    (Film(29794, "", "Vánoční vesnička", "A Christmas Village", 2018, 90, "en"),
     "Vánoční vesnička", 2018, "Vánoční vesnička (2018) CZ Dabing.mp4", 4849),
    (Film(26504648, "", "Earthquake Underground", "Earthquake Underground", 2025, 82, "en"),
     "Earthquake Underground", 2024, "Earthquake Underground 2024 720p WEB-DL x264 BONE-sk tit.mkv",
     4962),
    (Film(65540956, "", "Evil Nun", "Evil Nun", 2025, 101, "en"),
     "Evil Nun", 2025, "Evil.Nun.2025.720p.WEBRip.x264.AAC-[YTS.BZ].cstit.mkv", 4920),
    (Film(16242, "", "Nejlepší kámošky", "Adult Best Friends", 2024, 90, "en"),
     "Nejlepší kámošky", 2024, "Nejlepší kámošky (2024) CZ Dabing.mp4", 4795),
    (Film(19462, "", "Sexy párty", "National Lampoon's Van Wilder", 2002, 92, "en"),
     "Van Wilder", 2002, "Van Wilder (2002).mkv", 5633),
    (Film(48447367, "", "A Royal Christmas on Ice", "A Royal Christmas on Ice", 2022, 85, "en"),
     "Královské Vánoce na ledě", 2022, "Královské Vánoce na ledě (2022) cz dabing.mkv", 4703),
    (Film(12318574, "", "Crime and Punishment", "Crime and Punishment", 2002, 126, "en"),
     "Zločin a trest", 2002, "Zločin a trest - Crime and Punishment (2002).mkv", 7049),
    (Film(26862, "", "Natalee Hollowayová", "Natalee Holloway", 2009, 96, "en"),
     "Natalee Hollowayová", 2009, "Natalee Hollowayová =2009-HBO-CZ.avi", 5011),
    (Film(15467, "", "Adopce smrti", "Possessing Piper Rose", 2011, 120, "en"),
     "Adopce smrti", 2011, "Adopce smrti - Possessing.Piper.Rose.2011.WEBRip.CZ.dabing.mkv", 5355),
    (Film(17897, "", "Přestřelka v Palermu", "Palermo Shooting", 2008, 124, "de"),
     "Přestřelka v Palermu", 2008, "Přestřelka v Palermu (2008)CZdab.avi", 6212),
    (Film(35521, "", "Hush Little Baby", "Hush Little Baby", 2007, 89, "en"),
     "Spi, holčičko, spi", 2007, "Spi, holčičko, spi (2007) cz dabing.avi", 5013),
    (Film(30616, "", "Mountain Fever", "Mountain Fever", 2017, 92, "en"),
     "Mountain Fever", 2017, "Mountain Fever (2017) CZ Titulky.mp4", 4666),
    (Film(35688, "", "惊天大营救", "JingTianDaYingJiu", 2024, 111, None),
     "Striking Rescue", 2024, "Striking.Rescue.2024.1080p.CHN+CZ.EN.Titulky.mkv", 6649),
    (Film(35002, "", "Vaincre ou mourir", "Vanquish or Die", 2023, 115, "fr"),
     "Vaincre ou mourir", 2022, "Vaincre ou mourir 2022 CZ Titulky 1080p.mp4", 5958),
    (Film(35002, "", "Vaincre ou mourir", "Vanquish or Die", 2023, 115, "fr"),
     "Vaincre ou mourir", 2023, "Vaincre ou mourir (2023) CZ Titulky.mp4", 5958),
    (Film(26369, "", "Mexický kartel", "Walking Vengeance", 2008, 129, "es"),
     "Mexický kartel", 2008, "Mexický Kartel (2008) CZ Dabing -.mp4", 6573),
    (Film(45539507, "", "Jsi pro mě vším", "All of You", 2025, 98, "en"),
     "Jsi pro mě vším", 2024, "Jsi pro mě vším.All of You.2024.CZ.TITULKY.1080p.mkv", 5898),
    (Film(45714302, "", "Mārama", "Mārama", 2026, 89, "en"),
     "Mārama", 2025, "Marama (2025) 1080p WEB-DL x264.mkv", 5346),
    (Film(25064421, "", "Il signor Robinson - Mostruosa storia d'amore e d'avventure",
          "Il signor Robinson - Mostruosa storia d'amore e d'avventure", 1976, 107, "it"),
     "Il signor Robinson", 1976, "Il-Signor-Robinson-1976)-cz dab.avi", 6146),
    (Film(29409, "", "S terčem na zádech", "The Archer", 2017, 86, "en"),
     "S terčem na zádech", 2016, "S tercem na zadech -The.Archer.2016.1080p.HDTV.CZ.dabing.mkv", 4762),
    (Film(29137, "", "Love Jacked", "Love Jacked", 2018, 100, "en"),
     "Love Jacked", 2018, "Love Jacked EN (vložene titulky) 2018 Komedie 1080p.mkv", 5625),
    (Film(31857, "", "Asistentka", "The Assistant", 2020, 124, "en"),
     "Asistentka", 2019, "Asistentka - The Assistant (2019) CZ Dabing.avi", 5271),
    (Film(60617321, "", "The Glenarma Tapes", None, 2024, 96, None),
     "The Glenarma Tapes", 2023, "The Glenarma Tapes 2023 CZ titulky 1080p.mkv", 4684),
    (Film(11572, "", "Dostanu tě!", "Gotcha!", 1985, 1, "en"),
     "Dostanu tě!", 1985, "Dostanu tě! (1985) 1080p, cz.mp4", 6037),
    (Film(19001, "", "Go North", "Go North", 2017, 105, "en"),
     "Go North", 2017, "Go North (2017).mp4", 5650),
    (Film(21102, "", "Hi-Lo Country", "The Hi-Lo Country", 1998, 114, "en"),
     "Poslední kovboj", 1998, "Poslední kovboj 1998 CZ.mkv", 6594),
    (Film(21759, "", "Lady L", "Lady L", 1965, 117, "en"),
     "Lady L", 1965, "Lady L - komedie.Fr.It.US.1965.TVRip.CZ.mkv", 6238),
    (Film(25018, "", "Zamilovaný kněz", "Miffo", 2003, 105, "sv"),
     "Zamilovaný kněz", 2003, "Zamilovaný kněz (2003).mp4", 5613),
    (Film(30212, "", "Pomsta ze záhrobí", "Gonger", 2009, 115, "de"),
     "Pomsta ze záhrobí", 2008, "Pomsta ze zahrobi-2008,GER-horor,mysteriozny,thriller.avi", 5660),
    (Film(25626544, "", "Prasátko a jeho velký příběh", "Piglet's Big Movie", 2003, 79, "en"),
     "Prasátko a jeho velký příběh", 2003, "Prasátko a jeho velký příběh (2003).avi", 4318),
    (Film(30288110, "", "If a Tree Falls", None, 2010, 84, None),
     "If a Tree Falls", 2010, "If a Tree Falls (2010).mp4", 4680),
    (Film(22475, "", "Laura, les ombres de l'été", "Laura", 1979, 95, "fr"),
     "Laura, les ombres de l'été", 1979, "Laura, les ombres de lété (1979) CZ titulky.mp4", 5172),
    (Film(26342, "", "Snowglobe", "Snowglobe", 2007, 120, "en"),
     "Snowglobe", 2007, "Snowglobe (2007).mp4", 5157),
    (Film(10365, "", "Čelisti strachu", "Nightmare Shark", 2018, 120, "en"),
     "Čelisti strachu", 2018, "Čelisti strachu.2018.WEBRip.1080p.CZ..mkv", 5083),
    (Film(10365, "", "Čelisti strachu", "Nightmare Shark", 2018, 120, "en"),
     "Curse of the Dream Witch", 2018, "Curse.Of.The.Dream.Witch.WEBRip.CZ.2018.1080p.mkv", 5083),
    (Film(56040992, "", "Už vidím světlo", "I'm Beginning To See the Light", 2024, 104, "en"),
     "Už vidím světlo", 2025, "Už vidím světlo 2025 CZ dabing 1080p FHD.mkv", 5845),
    (Film(30996, "", "The Islands", "The Islands", 2019, 124, "en"),
     "The Islands", 2019, "The Islands (2019) SK Titulky.mp4", 5352),
    (Film(30299, "", "Barbie - Princezna a zpěvačka", "Barbie: The Princess & the Popstar", 2012, 86, "en"),
     "Barbie The Princess and the Popstar", 2012,
     "Barbie The Princess and the Popstar (2012) [imdbid-tt2396690] - [WEBDL-1080p][EAC3 5.1][h264]-GPRS.mkv",
     4558),
    (Film(33568, "", "Девятая", "The Ninth (Devyataya)", 2019, 99, "ru"),
     "Devjataja", 2019, "Devjataja RUS (vložene titulky) 2019 Thriller 720p.mkv", 5498),
    (Film(29013, "", "S tímto prstenem", "With This Ring", 2015, 105, "en"),
     "With This Ring", 2015, "S tímto prstenem [With This Ring] (2015) HD 720p CZ dabing.avi", 5283),
    (Film(14731217, "", "Daň za svědomí", "Felony", 2014, 105, "en"),
     "Daň za svědomí", 2013,
     "Daň za svědomí (Melissa George,Joel Edgerton,Jai Courtney-2013 Drama-Thriller) Cz dabing.mp4", 6077),
    (Film(19968, "", "Co dál, Bene?", "Any Questions for Ben?", 2012, 114, "en"),
     "Co dál, Bene?", 2012, "Co dál, Bene? (2012) CZ Dabing.mp4", 5915),
    (Film(32382, "", "Bermudský trojúhelník", "Bermuda Triangle", 1996, 96, "en"),
     "Bermudský trojúhelník", 1996, "Bermudský trojúhelník =1996-CZ.avi", 5066),
    (Film(33265, "", "Podlomená vůle", "Psych-Out", 1968, 101, "en"),
     "Podlomená vůle", 1968, "Podlomená vůle (1968) CZ.mp4", 5148),
    (Film(56495729, "", "Beaten to Death", "Beaten to Death", 2023, 92, "en"),
     "Beaten to Death", 2022, "Beaten.to.Death.2022.1080p.WEB-DL.DD+5.1.H264-BobDobbs.mkv", 5567),
    (Film(31378, "", "Aha, já rostu!", "Oei, ik groei!", 2023, 110, "nl"),
     "Aha, já rostu!", 2023, "Aha, já rostu! (2023) CZ Titulky.mp4", 5463),
    (Film(20106396, "", "Toxický mstitel 4: Masakr ve městě", "Citizen Toxie: The Toxic Avenger IV",
          2001, 109, "en"),
     "Toxický mstitel 4", 2000, "Toxický mstitel 4 2000 CZ dab°.mp4", 6271),
    (Film(13151, "", "Counterstrike", "Counterstrike", 2002, 96, "en"),
     "Counterstrike", 2002, "Counterstrike (2002) CZ Dabing.mp4", 5158),
    (Film(32385, "", "Goal of the Dead", "Goal of the Dead", 2014, 140, "fr"),
     "Goal of the Dead", 2014, "Goal of the Dead (2014)-Bluray cz tit.mkv", 7265),
    (Film(24710, "", "Quo Vadis", "Quo Vadis", 2001, 170, "pl"),
     "Quo Vadis", 2001, "Quo Vadis (2001).mp4", 8042),
    (Film(35194, "", "На игре", "На игре", 2009, 97, "ru"),
     "Na igre", 2009, "Na.igre.2009.BDRip.MKV.-cz tit.mkv", 5647),
    (Film(33180, "", "Shootfighter 1: Smrtelný sport", "Shootfighter: Fight to the Death", 1993, 100, "en"),
     "Shootfighter Smrtelný sport", 1992, "Shootfighter - Smrtelný sport 1992 CZ dabing 1080p FHD.mkv", 5746),
    (Film(64277421, "", "Sedm závojů", "Seven Veils", 2025, 107, "en"),
     "Seven Veils", 2023, "Seven.Veils.WEB-DL.CZ.EN.2023.1080p.mkv", 6567),
    (Film(37332, "", "Nová Francie", "Battle of the Brave", 2004, 143, "fr"),
     "Nová Francie", 2004, "Nová Francie (2004).mp4", 7313),
    (Film(19322, "", "Mory Vratislavi", "Plagi Breslau", 2018, 110, "pl"),
     "Plagi Breslau", 2018, "Plagi.Breslau.2018.1080p.titulky CZ.mkv", 5589),
    (Film(25204, "", "Vánoční návštěva", "A Carol Christmas", 2003, 92, "en"),
     "Vánoční návštěva", 2003, "Vánoční návštěva (2003) CZ.mp4", 4771),
    (Film(30795, "", "El Chicano", "El Chicano", 2018, 148, "en"),
     "El Chicano", 2018, "El.Chicano.2018.cz.sub.1080p.DTS.x264.mkv", 6504),
    (Film(13839, "", "Nemilosrdný střelec", "Sukiyaki Western Django", 2007, 121, "ja"),
     "Nemilosrdný střelec", 2007, "Nemilosrdný střelec (2007) akční-western Japonsko CZdab BluRay.1080p.mkv", 5924),
    (Film(33157, "", "Gomez a Tavaréz", "Gomez & Tavarès", 2003, 72, "fr"),
     "Gomez a Tavaréz", 2003, "Gomez a Tavaréz (2003) CZ.mp4", 6300),
    (Film(33136, "", "Август. Восьмого", "Август. Восьмого", 2012, 120, "ru"),
     "Avgust Vosmogo", 2012, "Avgust. Vosmogo (2012) dvdrip-cz tit.mkv", 7930),
    (Film(28447, "", "Oltre il guado", "Across the River", 2013, 102, "it"),
     "Across the River", 2013, "Across the River 2013 CZ tit horor.avi", 5275),
])
def test_documented_release_metadata_recovers_complete_review_candidates(
        monkeypatch, film, release_title, release_year, filename, duration):
    english_title = {
        33136: "August Eighth (Avgust. Vos'mogo)",
        35194: "Hooked on the Game (Na igre)",
    }.get(film.cr_film_id, film.original_title or film.title)
    provider = FastShareEnglishProvider(
        None, None, english_titles={film.cr_film_id: english_title},
        runtime_reference=lambda _: None, editions=film_editions(Path(__file__).resolve().parents[1]),
    )

    def search(query):
        if query not in {release_title, f"{release_title} {release_year}"}:
            return []
        complete = replace(candidate("1"), title=filename, duration_sec=duration)
        return [
            complete,
            replace(complete, source_id="2", title=f"{release_title} ({release_year + 3}).mkv"),
            replace(complete, source_id="3", title=f"{release_title} ({release_year}) 2.díl.mkv"),
            replace(complete, source_id="4", duration_sec=duration // 2),
            replace(complete, source_id="5", title=f"{release_title}.Unrelated Film.{release_year}.mkv"),
            replace(complete, source_id="6", title=f"{release_title} 2 ({release_year}).mkv"),
        ]

    monkeypatch.setattr(provider, "search_by_quality", search)
    accepted = provider.search_candidates(film, float("inf"))
    assert [row.source_id for row in accepted] == ["1"]
    assert accepted[0].match_evidence.get("edition_reference")


def test_documented_pal_edition_confirms_antares_without_matching_other_releases():
    film = Film(98857782, "", "Antares", "Antares", 2004, 105, "de")
    provider = FastShareEnglishProvider(
        None, None, english_titles={film.cr_film_id: film.title},
        runtime_reference=lambda _: None, editions=film_editions(Path(__file__).resolve().parents[1]),
    )

    match = provider._match(film, "Antares-2004 cz titulky.mkv", 6893)
    assert match.tier is MatchTier.STRONG
    assert match.evidence.get("edition_reference")
    for title, duration in [
        ("Antares de la Luz: La secta del fin del mundo 2024.mkv", 6893),
        ("Antares (2004) 2.díl.mkv", 6893),
        ("Antares (2004).mkv", 3446),
    ]:
        assert provider._match(film, title, duration).tier is MatchTier.REJECT


@pytest.mark.parametrize("filename", [
    "Daň za svědomí 2 (Melissa George,Joel Edgerton,Jai Courtney-2013 Drama-Thriller).mp4",
    "Daň za svědomí (Melissa George,Joel Edgerton,Jai Courtney-2016 Drama-Thriller).mp4",
    "Daň za svědomí (Melissa George,Joel Edgerton,Jai Courtney-2013 Drama-Thriller) 2.díl.mp4",
])
def test_documented_edition_cast_group_preserves_title_checks(filename):
    film = Film(14731217, "", "Daň za svědomí", "Felony", 2014, 105, "en")
    provider = FastShareEnglishProvider(
        None, None, english_titles={film.cr_film_id: film.original_title},
        runtime_reference=lambda _: None, editions=film_editions(Path(__file__).resolve().parents[1]),
    )

    assert provider._match(film, filename, 6077).tier is MatchTier.REJECT


@pytest.mark.parametrize("filename", [
    "Love Jacked 2 EN (vložené titulky) (2018).mkv",
    "Love Jacked EN (Jiný film) (2018).mkv",
    "Love Jacked EN (vložené titulky) (2018) 2.díl.mkv",
])
def test_documented_edition_subtitle_label_preserves_title_checks(filename):
    film = Film(29137, "", "Love Jacked", "Love Jacked", 2018, 100, "en")
    provider = FastShareEnglishProvider(
        None, None, english_titles={film.cr_film_id: film.title},
        runtime_reference=lambda _: None, editions=film_editions(Path(__file__).resolve().parents[1]),
    )

    assert provider._match(film, filename, 5625).tier is MatchTier.REJECT


def test_documented_short_alias_recovers_miasma_when_full_titles_are_unlisted(monkeypatch):
    film = Film(23264422, "", "Sex a smrt v kempu Miasma", "Teenage Sex and Death at Camp Miasma",
                2026, 112, "en")
    provider = FastShareEnglishProvider(
        None, None, english_titles={film.cr_film_id: film.original_title},
        runtime_reference=lambda _: None, editions=film_editions(Path(__file__).resolve().parents[1]),
    )
    complete = replace(candidate("1"), title="Camp Miasma (2026).mkv", duration_sec=6747)

    def search(query):
        if query in {"Camp Miasma", "Camp Miasma 2026"}:
            return [
                complete,
                replace(complete, source_id="2", title="Camp Miasma (2019).mkv"),
                replace(complete, source_id="3", title="Camp Miasma (2026) Trailer.mkv", duration_sec=95),
                replace(complete, source_id="4", title="Camp Miasma (2026) S01E01.mkv"),
            ]
        return []

    monkeypatch.setattr(provider, "search_by_quality", search)
    assert [row.source_id for row in provider.search_candidates(film, float("inf"))] == ["1"]


@pytest.mark.parametrize(("film", "query", "filename", "duration", "rejected"), [
    (Film(91915526, "", "The Pride and the Passion", "The Pride and the Passion", 1957, 132, "en"),
     "Pýcha a vášeň", "Pýcha a vášeň 1957 CZ dabing 1080p FHD.mkv", 7910,
     [("Pýcha a předsudek (2005) CZ dabing.mkv", 7910),
      ("Pýcha a vášeň (1957) část 2.mkv", 7910)]),
    (Film(32768, "", "The Last Days of Frankie the Fly", "The Last Days of Frankie the Fly", 1996, 96, "en"),
     "Poslední dny Frankieho Flye",
     "Poslední dny Frankieho Flye (Dennis Hopper, Daryl Hannah-1996 Krimi Drama-hdrip.-1080p.) Cz dabing.avi",
     5765, [("Poslední dny Frankieho Flye (1996) Trailer.avi", 90),
            ("Poslední dny Frankieho Flye (1996) S01E01.avi", 5765),
            ("Poslední dny Frankieho Flye 2 (Dennis Hopper, Daryl Hannah-1996 Krimi HDRip.1080p).avi", 5765),
            ("Poslední dny Frankieho Flye (Dennis Hopper, Daryl Hannah-1996 Krimi HDRip.1080p) Part 2.avi", 5765),
            ("Poslední dny Frankieho Flye (Dennis Hopper, Daryl Hannah-1996 Krimi Unrelated Scene.1080p).avi", 5765)]),
    (Film(31872, "", "Don't Tell Her It's Me", "Don't Tell Her It's Me", 1990, 101, "en"),
     "The Boyfriend School", "The Boyfriend School-1990 (Jak najít přítele-Shelley Long,Steve Guttenberg) eng+cz dab..mkv",
     6138, [("Dont Tell Her Its Me (1990) CZ Dabing.mp4", 10136),
            ("The Boyfriend School (2019).mkv", 6138)]),
    (Film(31872, "", "Don't Tell Her It's Me", "Don't Tell Her It's Me", 1990, 101, "en"),
     "Neprozraď mě", "Neprozraď mě (1990) 1080p, cz.mp4", 6115,
     [("Neprozraď mě (1990) část 1.mp4", 6115)]),
    (Film(89162293, "", "Den zlomu", "Killer Flood: The Day the Dam Broke", 2003, 120, "en"),
     "Den zlomu", "Den zlomu (2003 Dráma-Thriller) Cz dabing.avi", 5452,
     [("Den zlomu (2007) CZ Dabing.mp4", 5340),
      ("Den zlomu (2003) Part 2.mp4", 5452),
      ("Den zlomu (2003) CZ Dabing.avi", 3000)]),
    (Film(34374, "", "Finish Line", "Finish Line", 2008, 93, "en"),
     "Finish Line", "Finish Line (2008) CZ Dabing.mp4", 4889,
     [("Finish Line (2008) Part 2.mp4", 4889),
      ("Finish Line (1989).mp4", 4889),
      ("Finish Line (2008) CZ Dabing.mp4", 3000)]),
    (Film(11325, "", "Black Cat: Gatto nero", "Black Cat: Gatto nero", 1981, 92, "it"),
     "Gatto nero", "Gatto nero_Cerna.kocka.1981.eng.ita.cze.1080p.brrip.x264.ac3.mkv", 5516,
     [("Gatto nero (1934).mkv", 5516), ("Gatto nero (1981) Trailer.mkv", 90)]),
    (Film(26630, "", "Tanec draků", "Kites", 2010, 123, "hi"),
     "Tanec draků", "Tanec draků (2010).mp4", 5515,
     [("Tanec ohnivých draků (2010) CZ Dabing.avi", 6358),
      ("Tanec draků (2010) S01E01.mp4", 5515), ("Tanec draků (2010).mp4", 4300)]),
    (Film(79209082, "", "The Thirteenth Year", "The Thirteenth Year", 1999, 95, "en"),
     "Třináctý rok", "Třináctý rok - Komedie Fantasy 1999 Cz dab.avi", 5159,
     [("Třinácté patro (1999) Cz dab.avi", 5159),
      ("Třináctý rok (1999) S01E01.avi", 5159), ("Třináctý rok (1999).avi", 2579)]),
    (Film(30069, "", "Biggles", "Biggles", 1986, 108, "en"),
     "Biggles", "Biggles 1986 CZ dab 1080p.mkv", 5528,
     [("Biggles (1986) S01E01.mkv", 5528), ("Biggles (1986).mkv", 2764)]),
    (Film(35554, "", "Furnace", "Furnace", 2007, 90, "en"),
     "Výheň", "Výheň - Horor Krimi Mysteriózní 2007 Cz dab.avi", 4904,
     [("Výheň (2011) Cz dab.avi", 4904), ("Výheň (2007) Part 2.avi", 4904),
      ("Výheň (2007).avi", 2452)]),
    (Film(33140, "", "Vše o Adamovi", "About Adam", 2001, 105, "en"),
     "Vše o Adamovi", "Vše o Adamovi (2001) CZ.mp4", 5566,
     [("Vše o Adamovi (2001) Part 2.mp4", 5566), ("Vše o Adamovi (2012).mp4", 5566),
      ("Vše o mé matce (2001).mp4", 5566), ("Vše o Adamovi (2001).mp4", 2783)]),
    (Film(35746, "", "Inunaki Mura", "犬鳴村", 2020, 108, "ja"),
     "Inunaki Mura", "INUNAKI MURA [2019].mkv", 6502,
     [("INUNAKI MURA [2019] S01E01.mkv", 6502), ("INUNAKI MURA 2 [2019].mkv", 6502),
      ("INUNAKI MURA [2022].mkv", 6502), ("INUNAKI MURA [2019].mkv", 3251)]),
    (Film(35746, "", "Inunaki Mura", "犬鳴村", 2020, 108, "ja"),
     "Howling Village 2019", "HOWLING VILLAGE [2019].mkv", 6502,
     [("HOWLING VILLAGE [2019] Part 1.mkv", 6502), ("HOWLING VILLAGE 2 [2019].mkv", 6502)]),
    (Film(84779933, "", "Sirény", "Sirens", 1994, 94, "en"),
     "Sirény 1993", "Sirény-1993 (Tara Fitzgerald,Hugh Grant) eng+cz dab.,multi ttl..mkv", 5415,
     [("Siréna (1947).mkv", 5415), ("Sirény (1993) Part 2.mkv", 5415)]),
    (Film(13496, "", "Král dobyvatel", "กบฏ ท้าวศรีสุดาจัน", 2005, 100, "th"),
     "Král dobyvatel", "Král dobyvatel (2005).mp4", 5303,
     [("Král a dobyvatel (2025) S01E01.mp4", 3000), ("Král dobyvatel (2005) Part 2.mp4", 5303)]),
    (Film(23081, "", "Otčím 2", "Stepfather 2", 1989, 93, "en"),
     "Stepfather II", "Otčím II - Stepfather II (1989).mkv", 4777,
     [("Otčím III - Stepfather III (1992).mkv", 4777), ("Otčím II (1989) Part 1.mkv", 4777)]),
    (Film(35735, "", "Приворот. Чёрное венчание", "Приворот. Чёрное венчание", 2021, 93, "ru"),
     "Privorot Chernoe venchanie",
     "Privorot.Chernoe.venchanie.2020.WEB-DL.1080p.titulky CZ.mkv", 5336,
     [("Privorot Chernoe venchanie 2 (2020).mkv", 5336),
      ("Privorot Chernoe venchanie (2020) Part 1.mkv", 5336)]),
    (Film(26731725, "", "Summer Lovers", "Summer Lovers", 1982, 98, "en"),
     "Letní milenci", "Letní milenci (1982) [drama].avi", 5671,
     [("Letní milenci (2021).avi", 5671), ("Letní milenci (1982) Part 2.avi", 5671)]),
    (Film(68301566, "", "Jsou ženy vášnivější než muži?", "Do Women Have a Higher Sex Drive?", 2018, 69, "en"),
     "Jsou ženy vášnivější než muži?", "Jsou zeny vasnivejsi nez muzi (2018)(CZ)[TvRip][1080p].mkv", 3161,
     [("Jsou zeny vasnivejsi nez muzi (2018) S01E01.mkv", 3161),
      ("Jsou zeny vasnivejsi nez muzi (2018) Part 2.mkv", 3161),
      ("Jsou zeny vasnivejsi nez muzi (2018).mkv", 2400)]),
    (Film(15377, "", "Dobrák Deeds", "Good Deeds", 2012, 129, "en"),
     "Dobrák Deeds", "Dobrák Deeds (Thandiwe Newton, Rebecca Romijn, Tyler Perry-2012 "
     "Komedie Drama Romantický Bdrip.-1080p.) Cz dabing.mkv", 6604,
     [("Stvůry (All the Good Deeds 2025) 1080p h264 AC3 CZ.mkv", 6604),
      ("Dobrák Deeds (Thandiwe Newton, Tyler Perry-2012 Komedie Romantický Bdrip) Part 2.mkv", 6604),
      ("Dobrák Deeds 2 (Thandiwe Newton, Tyler Perry-2012 Komedie Romanticky Bdrip).mkv", 6604),
      ("Dobrák Deeds (Thandiwe Newton, Tyler Perry-2012 Komedie Jiný film Bdrip).mkv", 6604)]),
    (Film(30741, "", "Asher", "Asher", 2018, 117, "en"),
     "Asher", "Asher-(Perlman)-(2018)--cz-titulky.avi", 6241,
     [("Ashes in the Snow (2018) CZ Titulky.mp4", 6241),
      ("Asher (2018) Part 2.mkv", 6241),
      ("Asher (2018).mkv", 3000)]),
    (Film(13967, "", "Romantické útočiště", "Romance Retreat", 2019, 90, "en"),
     "Romantické útočiště", "Romantické útočiště (Amanda Schull, Morgan David Jones-2019 "
     "Romantický Bdrip.-1080p.) Cz dabing.mkv", 4800,
     [("Romantické útočiště (Amanda Schull, Morgan David Jones-2019 "
       "Romantický Bdrip.-1080p.) Part 2.mkv", 4800)]),
])
def test_reviewed_release_titles_and_pal_edition_search(film, query, filename, duration, rejected, monkeypatch):
    provider = FastShareEnglishProvider(
        None, None, english_titles={film.cr_film_id: (
            'Dark Spell (Privorot. Chernoe venchanie)' if film.original_language == 'ru' else film.original_title
        )},
        runtime_reference=lambda _: None, editions=film_editions(Path(__file__).resolve().parents[1]),
    )
    complete = replace(candidate("1"), title=filename, duration_sec=duration)
    distractors = [replace(candidate(str(index)), title=title, duration_sec=seconds)
                   for index, (title, seconds) in enumerate(rejected, start=2)]
    monkeypatch.setattr(provider, "search_by_quality",
                        lambda terms: [complete, *distractors] if terms in {query, f"{query} {film.year}"} else [])

    result = provider.search_candidates(film, float("inf"))

    assert [row.source_id for row in result] == ["1"]
    assert result[0].match_evidence["edition_reference"].startswith("https://")


@pytest.mark.parametrize(("film", "query", "filename", "duration", "rejected"), [
    (Film(85400747, "", "The Blackening", "The Blackening", 2023, 97, "en"),
     "The Blackening 2022", "The.Blackening.2022.1080p.mkv", 5818,
     "The Blackening 2 (2022).mkv"),
    (Film(25236, "", "Ztracený ráj", "Haven", 2004, 115, "en"),
     "Ztracený ráj 2004", "Ztracený ráj (2004) CZ.mp4", 5687,
     "Ztracený ráj (2004) 2.díl.mp4"),
    (Film(30493, "", "Rangoon", "रंगून", 2017, 167, "hi"),
     "Rangoon 2017", "Rangoon (2017) CZ Titulky.mp4", 8790,
     "Rango (2011) CZ Titulky.mp4"),
])
def test_documented_festival_and_local_editions_from_review(film, query, filename, duration, rejected, monkeypatch):
    provider = FastShareEnglishProvider(
        None, None, english_titles={film.cr_film_id: film.title},
        runtime_reference=lambda _: None, editions=film_editions(Path(__file__).resolve().parents[1]),
    )
    complete = replace(candidate("1"), title=filename, duration_sec=duration)
    other_film = replace(complete, source_id="2", title=rejected)
    excerpt = replace(complete, source_id="3", duration_sec=duration // 2)
    monkeypatch.setattr(provider, "search_by_quality",
                        lambda terms: [complete, other_film, excerpt] if terms == query else [])

    [result] = provider.search_candidates(film, float("inf"))

    assert result.source_id == "1"
    assert result.match_evidence.get("edition_reference")


def test_censored_release_search_distinguishes_numbered_installments(monkeypatch):
    film = Film(10256, "", "Don't Fuck in the Woods 2", "Don't Fuck in the Woods 2", 2022, 87, "en")
    provider = FastShareEnglishProvider(
        None, None, english_titles={film.cr_film_id: film.title},
        runtime_reference=lambda _: None, editions=film_editions(Path(__file__).resolve().parents[1]),
    )
    filenames = (
        "Dont F. In The Woods 2 (2022) - Legendado - 1080p.mp4",
        "Dont F. In The Woods (2022).mp4",
        "Dont F. In The Woods 3 (2022).mp4",
        "Dont F. In The Woods 2 (2022) Part 2.mp4",
    )
    candidates = [replace(candidate(str(index)), title=filename, duration_sec=5251)
                  for index, filename in enumerate(filenames, start=1)]
    monkeypatch.setattr(provider, "search_by_quality",
                        lambda terms: candidates if terms == "Don't F in the Woods 2 2022" else [])

    assert [row.source_id for row in provider.search_candidates(film, float("inf"))] == ["1"]


@pytest.mark.parametrize(("filename", "duration", "size", "width", "height", "codec"), [
    ("Skřivánčí Ticho, Film (1989).mp4", 5495, 195, 490, 360, "h264"),
    ("Jak se zbavit Helenky 1967.mkv", 4086, 549, 640, 480, "mpeg4"),
    ("Desátý kruh (2008) CZ.mp4", 5130, 414, 610, 368, "h264"),
    ("Poslední kovboj 1998 CZ.mkv", 6594, 928, 716, 432, "h264"),
    ("Tví přátelé a sousedé (1998) CZ.mp4", 5744, 751, 1280, 720, "h264"),
    ("Pokémon - První film (1998).mkv", 4466, 278, 1920, 1040, "hevc"),
    ("Vánoční vesnička (2018) CZ Dabing.mp4", 4849, 972, 1280, 720, "h264"),
    ("Earthquake Underground 2024 720p WEB-DL x264 BONE-sk tit.mkv", 4962, 701, 1280, 536, "h264"),
    ("Vánoční návštěva - Rod.Komedie - .avi", 4772, 1359, 1280, 720, "h264"),
    ("Vánoční návštěva (2003) CZ.mp4", 4771, 498, 716, 398, "h264"),
    ("Vánoční+návštěva+[CZ+dabing,+2003]+VÁNOČNÍ.avi", 4754, 1066, 1280, 720, "h264"),
    ("Jake a Jake (2014) CZ Dabing.mp4", 5817, 241, 640, 360, "h264"),
    ("Avgust. Vosmogo (2012) dvdrip-cz tit.mkv", 7930, 971, 720, 304, "h264"),
    ("Pokémon film: Kyurem vs. Meč spravedlnosti (2012) CZ Dabing.mp4", 6518, 285, 688, 360, "h264"),
    ("Oltre il guado (2013).mp4", 5275, 427, 668, 316, "h264"),
])
def test_documented_historical_releases_still_require_acceptable_quality(
        filename, duration, size, width, height, codec):
    source = replace(candidate(), title=filename, duration_sec=duration, size_bytes=size * 1024**2,
                     width=width, height=height, video_codec=codec)
    assert not quality_acceptable(source)


def test_documented_shorter_release_keeps_original_runtime_and_rejects_an_excerpt():
    film = Film(69268523, "", "The 13th Sign", "The 13th Sign", 2000, 85, "en")
    provider = FastShareEnglishProvider(
        None, None, english_titles={film.cr_film_id: film.title},
        runtime_reference=lambda _: None, editions=film_editions(Path(__file__).resolve().parents[1]),
    )
    assert provider._match(film, "The 13th Sign (2000).mp4", 5100).tier is MatchTier.STRONG
    assert provider._match(film, "13 Znameni-2000.avi", 4020).tier is MatchTier.REJECT


@pytest.mark.parametrize(("film", "title", "duration", "accepted"), [
    (Film(18527030, "", "Stepfordské paničky", "The Stepford Wives", 1975, 117, "en"),
     "- Komedie Stepfordské paničky(1975)DvDRip.XviD.CZ.by DeeJay Snoopy77.avi", 6605, True),
    (Film(18527030, "", "Stepfordské paničky", "The Stepford Wives", 1975, 117, "en"),
     "- Komedie Stepfordské paničky(2004)DvDRip.XviD.CZ.avi", 6605, False),
    (Film(18527030, "", "Stepfordské paničky", "The Stepford Wives", 1975, 117, "en"),
     "- Komedie Stepfordské paničky(1975)2.díl.DvDRip.XviD.CZ.avi", 6605, False),
    (Film(99954783, "", "The Big Trail", "The Big Trail", 1930, 122, "en"),
     "the big trail 25265.vostfr.Dvdrip-zone-telechargement.ws.Xvid.avi", 6234, True),
    (Film(99954783, "", "The Big Trail", "The Big Trail", 1930, 122, "en"),
     "the big trail 2 25265.vostfr.Dvdrip-zone-telechargement.ws.Xvid.avi", 6234, False),
    (Film(99954783, "", "The Big Trail", "The Big Trail", 1930, 122, "en"),
     "the big trail 25265.vostfr.Dvdrip-zone-telechargement.ws.Xvid.avi", 3600, False),
    (Film(99954783, "", "The Big Trail", "The Big Trail", 1930, 122, "en"),
     "the big trail 1980 25265.vostfr.Dvdrip-zone-telechargement.ws.Xvid.avi", 6234, False),
    (Film(99954783, "", "The Big Trail", "The Big Trail", 1930, 122, "en"),
     "the big trail 25265.vostfr.Dvdrip-zone-telechargement.ws.Xvid.part2.avi", 6234, False),
    (Film(23342284, "", "Le Viager", "Le Viager", 1972, 100, "fr"),
     "1972 - Doživotní renta - Komedie - 79% - Michel Serrault - CZ titulky.mp4", 6120, True),
    (Film(23342284, "", "Le Viager", "Le Viager", 1972, 100, "fr"),
     "1972 - Doživotní renta 2 - Komedie - CZ titulky.mp4", 6120, False),
    (Film(23342284, "", "Le Viager", "Le Viager", 1972, 100, "fr"),
     "1972 - Doživotní renta - Komedie - 2.díl - CZ titulky.mp4", 6120, False),
    (Film(23342284, "", "Le Viager", "Le Viager", 1972, 100, "fr"),
     "1999 - Doživotní renta - Komedie - CZ titulky.mp4", 6120, False),
    (Film(23342284, "", "Le Viager", "Le Viager", 1972, 100, "fr"),
     "1972 - Doživotní renta - Komedie - S01E02 - CZ titulky.mp4", 6120, False),
    (Film(25023, "", "Kauza CIA", "The Good Shepherd", 2006, 167, "en"),
     "2006 - Kauza CIA - Thriller - 65% - Matt Damon.mp4", 7980, True),
    (Film(4193, "", "Humorista", "The Humorist", 2018, 100, "ru"),
     "2019 - Humorista - Drama Životopisný - 72%.avi", 6120, True),
])
def test_documented_disc_editions_validate_release_labels(film, title, duration, accepted):
    provider = FastShareEnglishProvider(
        None, None, english_titles={film.cr_film_id: film.original_title},
        runtime_reference=lambda _: None, editions=film_editions(Path(__file__).resolve().parents[1]),
    )
    match = provider._match(film, title, duration)
    if accepted:
        assert match.tier in {MatchTier.STRONG, MatchTier.SOLID}
        assert match.evidence.get("edition_reference")
    else:
        assert match.tier is MatchTier.REJECT


def test_same_series_runtime_and_year_still_require_the_right_subtitle():
    film = Film(35685, "mickeys-big-splash", "Mickey Mouse Clubhouse: Mickey's Big Splash",
                None, 2009, 96, None)
    provider = FastShareEnglishProvider(None, None, english_titles={film.cr_film_id: film.title})
    correct = provider._match(film, "Mickey Mouse Clubhouse Mickeys Big Splash (2009).mp4", 5537)
    wrong = provider._match(film, "Mickey Mouse Clubhouse Mickeys Adventures in Wonderland (2009).mp4", 5537)
    assert correct.tier is MatchTier.STRONG
    assert wrong.tier is MatchTier.REJECT
    assert wrong.reason == "wrong_title_subtitle"


@pytest.mark.parametrize("subtitles,width,expected", [(True,1280,"sub"),(False,1280,"4k"),(True,3840,"sub")])
def test_subtitles_outrank_resolution(subtitles, width, expected):
    high = candidate("4k",width=3840)
    sub = candidate("sub",width=width,subtitles=subtitles)
    assert choose_english([high,sub]).source_id == expected


def test_only_english_can_be_an_english_variant():
    assert choose_english([candidate(language="de"),candidate(language="cs")]) is None
    with pytest.raises(ValueError):
        display_name("The Film", "en", candidate(language="cs"))


@pytest.mark.parametrize("variant,language,subtitles,title", [
    ("cz","cs",False,"The Film 1080p CZ Dabing"),
    ("en","en",True,"The Film 1080p CZ titulky"),
    ("en","en",False,"The Film 1080p"),
])
def test_exact_names(variant,language,subtitles,title):
    assert display_name("The Film", variant, candidate(language=language,subtitles=subtitles)) == title


@pytest.mark.parametrize("wanted,visible", [
    ("The Film", "The Film CZ Dabing"), ("The Film CZ Dabing", "The Film CZ titulky"),
    ("The Film (2000) CZ Dabing", "The Film (2001) CZ Dabing"),
])
def test_target_lookup_never_merges_variants_or_remakes(wanted, visible):
    html=f'<h3 id="snippet-uploadedVideoListing-videoName-777">{visible}.mkv</h3>'
    assert _uploaded_video_id_from_html(html,wanted) is None


def test_old_target_account_is_rejected_before_network():
    with pytest.raises(PrehrajtoError):
        login("other-account@example.invalid", "irrelevant")


def seed_source(root, variant, film_id, source):
    pipeline=make_pipeline(root,variant,{film_id:"The Film"})
    film=Film(film_id,"film","Film","The Film",2000,120,"en",priority_rank=film_id)
    pipeline._record_verified_source(film,source,display_name("The Film",variant,source))
    return pipeline,film


def test_same_film_uploads_independently_by_variant(tmp_path):
    cz, film=seed_source(tmp_path,"cz",1,candidate(language="cs"))
    en,_=seed_source(tmp_path,"en",1,candidate("456", subtitles=True))
    assert [v for v,_ in ordered_plans({"cz":cz,"en":en},[film],10)] == ["cz","en"]
    cz.state.record_success(1,{"target_video_id":"777"})
    assert [v for v,_ in ordered_plans({"cz":cz,"en":en},[film],10)] == ["en"]


def test_completed_upload_keeps_exact_source_and_subtitle_followup(tmp_path):
    pipeline,film=seed_source(tmp_path,"en",1,candidate(subtitles=True))
    plan=pipeline.build_plan([film],1,verified_only=True)
    pipeline._finish_success(film,candidate(subtitles=True),plan[0],{
        "target_video_id":"777","source_id":"123","source_url":"https://sdilej.cz/123/film.mkv",
        "display_name":"The Film CZ titulky","needs_czech_subtitles":True,
        "completion_evidence":"reconciled_owned_prepared",
    })
    assert source_map(tmp_path/"variants/en")["777"]["source_id"]=="123"
    followup_report(tmp_path)
    assert "The Film CZ titulky" in (tmp_path/"reports/subtitle-followup.md").read_text()


def test_import_drops_target_state_and_prefers_actual_uploaded_source(tmp_path):
    upstream=tmp_path/"old"
    (upstream/"manifests").mkdir(parents=True)
    (upstream/"state").mkdir()
    (tmp_path/"variants/cz/state").mkdir(parents=True)
    (tmp_path/"variants/cz/state/sync.json").write_text('{"schema_version":1,"films":{}}')
    uploaded=candidate("111",language="cs")
    current={"cr_film_id":1,"source_id":"222","source_url":"https://sdilej.cz/222/film.mkv",
             "source_title":"The Film","audio_language":"cs","language_tier":"czech_audio",
             "match_tier":"strong","upload_status":"success","target_video_id":"999"}
    (upstream/"manifests/selected-sources.jsonl").write_text(json.dumps(current)+'\n')
    (upstream/"state/sync.json").write_text(json.dumps({"films":{"1":{
        "last_plan":{"selected":uploaded.to_dict()},"upload":{
            "source_id":"111","source_url":uploaded.url,"target_video_id":"999"}}}}))
    import_sources(tmp_path,upstream)
    store=VariantSourceStore(tmp_path/"variants/cz/manifests/selected-sources.jsonl","cz")
    assert store.candidate(1).source_id=="111"
    assert not store.uploaded(1)
    assert "target_video_id" not in store.get(1)
    assert StateStore(tmp_path/"variants/cz/state/sync.json").data["films"]=={}
    assert import_sources(tmp_path,upstream)["new_czech_sources"]==0


def test_original_title_is_not_assumed_to_be_english(tmp_path):
    (tmp_path/"config").mkdir()
    (tmp_path/"config/english-titles.json").write_text('{}')
    titles=EnglishTitles(tmp_path)
    row={"cr_film_id":1,"title":"Amélie","original_title":"Le Fabuleux Destin d'Amélie Poulain"}
    assert titles.get(row) is None


@pytest.mark.parametrize(("film", "title", "duration", "language", "language_tag"), [
    (Film(16507, "", "Zlato na kolejích", "เขาชุมทอง คะนองชุมโจร", 2025, 120, None),
     "Gold Rush Gang 2025 1080p cz tit by PEFTO.mkv", 7222, "th", "tha"),
    (Film(71999888, "", "Pemukiman Setan", None, 2024, 95, None),
     "The Devils Lair (2023).mp4", 5785, "id", "ind"),
])
@pytest.mark.parametrize(("track", "accepted"), [
    ("original", True),
    ("eng", False),
    ("und", False),
])
def test_documented_original_language_checks_default_audio(
        monkeypatch, film, title, duration, language, language_tag, track, accepted):
    root = Path(__file__).resolve().parents[1]
    film_id = film.cr_film_id
    row = vars(film)
    titles = EnglishTitles(root)
    titles.rows = {}
    films, _ = named_films([row], titles)
    assert titles.get(row) is None
    assert films[0].original_language == language

    source = replace(candidate(), title=title, duration_sec=duration)
    tag = language_tag if accepted else track
    detected_language = language if accepted else "en"
    preferred = []

    def detect(_url, _seconds, *, preferred_language):
        preferred.append(preferred_language)
        return detected_language, 0.99

    detector = SimpleNamespace(detect_consensus=detect)
    probe = lambda _: {"streams": [
        {"codec_type": "video", "width": 1920, "height": 1080, "codec_name": "h264"},
        {"codec_type": "audio", "tags": {"language": tag}, "disposition": {"default": 1}},
        {"codec_type": "subtitle", "codec_name": "subrip", "index": 2, "tags": {"language": "ces"}},
    ]}
    provider = EnglishProvider(None, detector, english_titles={film_id: titles.name_title(row)},
                               editions=film_editions(root), probe=probe)
    monkeypatch.setattr(provider, "detail_page", lambda item: ("", replace(item, download_url="local-fixture")))
    result = provider.verify_english(films[0], source)
    if accepted:
        assert result.audio_language == language
        assert result.match_evidence["marketa"]["czech_subtitles"] is True
    else:
        assert result is None
    assert preferred == ([] if tag == "eng" else [language])


def test_film_without_english_title_is_named_by_original_then_czech_title(tmp_path):
    (tmp_path/"config").mkdir()
    (tmp_path/"config/english-titles.json").write_text('{"4":{"title":"Known English"}}')
    titles=EnglishTitles(tmp_path)
    rows=[{"cr_film_id":1,"title":"Amélie z Montmartru","original_title":"Le Fabuleux Destin d'Amélie Poulain","year":2001},
          {"cr_film_id":2,"title":"Tým na hraně","year":2010},
          {"cr_film_id":3,"title":"Cesta","original_title":"Путь","year":2000},
          {"cr_film_id":4,"title":"Cesta domů","original_title":"Home","year":2002},
          {"cr_film_id":5,"title":"  ","original_title":"!!!"}]
    films,names=named_films(rows,titles)
    assert names[1]=="Le Fabuleux Destin d'Amélie Poulain"
    assert names[2]=="Tým na hraně"
    assert names[3]=="Put'" or names[3].isascii()
    assert names[4]=="Known English (Home)"
    assert 5 not in names and [f.cr_film_id for f in films]==[1,2,3,4]


def test_fallback_name_collision_never_renames_english_titled_film(tmp_path):
    (tmp_path/"config").mkdir()
    (tmp_path/"config/english-titles.json").write_text('{"1":{"title":"Forrest Gump"}}')
    rows=[{"cr_film_id":1,"title":"Forrest Gump","year":1994},
          {"cr_film_id":2,"title":"Forrest Gump","original_title":"Forrest Gump","year":1994}]
    _,names=named_films(rows,EnglishTitles(tmp_path))
    assert names[1]=="Forrest Gump"
    assert names[2]=="Forrest Gump (1994) [ID 2]"


def test_processing_keeps_relay_source_binding(tmp_path):
    state=StateStore(tmp_path/"state.json")
    state.record_plan(1,{"selected":{"source_id":"123"},"display_name":"The Film"})
    state.record_prepared(1,"777",100)
    state.record_target_processing(1,video_id="777",size=100,source_id="123")
    assert StateStore(state.path).snapshot(1)["prepared"]["relay_source_id"]=="123"


def test_unverified_english_manifest_is_not_uploadable(tmp_path):
    store=VariantSourceStore(tmp_path/"manifest.jsonl","en")
    store.record({"cr_film_id":1,"source_id":"123","source_url":"https://sdilej.cz/123/film.mkv",
                  "audio_language":"en","match_tier":"strong"})
    assert store.candidate(1) is None


def test_identical_english_titles_and_years_get_distinct_target_names(tmp_path):
    (tmp_path/"config").mkdir()
    (tmp_path/"config/english-titles.json").write_text(json.dumps({
        "1":{"title":"The Film"},"2":{"title":"The Film"}}))
    films=[{"cr_film_id":i,"title":"Film","year":2000} for i in [1,2]]
    _,names=named_films(films,EnglishTitles(tmp_path))
    assert names[1]!=names[2]


def test_punctuation_collision_does_not_reconcile_a_different_film(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config/english-titles.json").write_text(json.dumps({
        "1415": {"title": "It"},
        "8008": {"title": "I.T."},
    }))
    rows = [
        {"cr_film_id": 1415, "title": "To", "original_title": "It", "year": 2017},
        {"cr_film_id": 8008, "title": "Skrytý nepřítel", "original_title": "I.T.", "year": 2016},
    ]
    _, names = named_films(rows, EnglishTitles(tmp_path))
    selected = candidate(language="cs")
    wanted = display_name(names[8008], "cz", selected)
    listing = '<h3 id="snippet-uploadedVideoListing-videoName-777">It 1080p CZ Dabing.mkv</h3>'

    assert _uploaded_video_id_from_html(listing, wanted) is None
    assert names == {1415: "It (2017)", 8008: "I.T. (2016)"}


def test_source_timeout_never_selects_an_unsubtitled_fallback(monkeypatch):
    from marketa_sync.media.sdilej import SdilejError
    film=Film(1,"film","The Film","The Film",2000,120,"en")
    provider=EnglishProvider(None,None,english_titles={1:"The Film"},discovery_timeout_seconds=900)
    plain=candidate("123",width=3840)
    unknown=candidate("456",width=1920)
    monkeypatch.setattr(provider,"search_by_quality",lambda _: [plain,unknown])
    def verify(_film, item):
        if item.source_id=="456": raise SdilejError("unavailable")
        return item
    monkeypatch.setattr(provider,"verify_english",verify)
    with pytest.raises(SdilejError): provider.discover(film)


def test_resume_processing_upload_preserves_subtitle_provenance(tmp_path, monkeypatch):
    pipeline,film=seed_source(tmp_path,"en",1,candidate(subtitles=True))
    plan=pipeline.build_plan([film],1,verified_only=True)
    pipeline.state.record_prepared(1,"777",5_000_000_000)
    pipeline.state.record_target_processing(1,video_id="777",size=5_000_000_000,source_id="123")
    monkeypatch.setattr(pipeline,"_target_id_by_name",lambda *_: "777")
    monkeypatch.setattr(pipeline,"_existing_target_complete",lambda *_: True)
    monkeypatch.setattr("marketa_sync.media.pipeline.relay_upload",lambda *_args,**_kwargs: pytest.fail("No second relay"))
    pipeline.execute(plan)
    upload=pipeline.state.snapshot(1)["upload"]
    assert upload["completion_evidence"]=="reconciled_owned_prepared"
    queue=json.loads((tmp_path/"variants/en/plans/subtitle-followup.jsonl").read_text())
    assert queue["source_binding_verified"] is True
    assert source_map(tmp_path/"variants/en")["777"]["source_id"]=="123"


@pytest.mark.parametrize("codec,visual_status,subtitled", [
    ("subrip", "no_text_detected", True),
    ("hdmv_pgs_subtitle", "no_text_detected", False),
    ("hdmv_pgs_subtitle", "czech_burned_in_verified", True),
])
def test_only_text_tracks_or_verified_pixels_justify_the_subtitle_label(monkeypatch, codec, visual_status, subtitled):
    film=Film(1,"film","The Film","The Film",2000,120,"en")
    detector=SimpleNamespace(detect_consensus=lambda *_args,**_kwargs: ("en",0.99))
    payload={"format":{"duration":"7200"},"streams":[
        {"codec_type":"video","width":1920,"height":1080,"codec_name":"h264"},
        {"codec_type":"audio","tags":{"language":"eng"}},
        {"codec_type":"subtitle","index":2,"codec_name":codec,"tags":{"language":"ces"}},
    ]}
    provider=EnglishProvider(None,detector,english_titles={1:"The Film"},probe=lambda _: payload,
        visual_inspector=lambda *_args, **_kwargs: {"visual_policy": "burned-in-czech-v1", "visual_status": visual_status})
    monkeypatch.setattr(provider,"_get",lambda _: SimpleNamespace(text="<html></html>"))
    monkeypatch.setattr("marketa_sync.discovery.parse_detail_html",lambda *_: candidate())
    result=provider.verify_english(film,candidate())
    assert result.match_evidence["marketa"]["czech_subtitles"] is subtitled
    assert result.match_evidence["marketa"]["subtitle_codec"]==codec
    assert display_name("The Film", "en", result) == ("The Film 1080p CZ titulky" if subtitled else "The Film 1080p")


@pytest.mark.parametrize("visual_status,expected", [
    ("czech_burned_in_verified", "The Film 1080p CZ titulky"),
    ("no_text_detected", "The Film 1080p"),
    ("foreign_text_detected", "The Film 1080p"),
    ("uncertain", None),
])
def test_visual_evidence_controls_names_and_unknown_results_are_deferred(monkeypatch, visual_status, expected):
    film = Film(1, "film", "The Film", "The Film", 2000, 120, "en")
    detector = SimpleNamespace(detect_consensus=lambda *_args, **_kwargs: ("en", 0.99))
    payload = {"format": {"duration": "7200"}, "streams": [
        {"codec_type": "video", "width": 1920, "height": 1080, "codec_name": "h264"},
        {"codec_type": "audio", "tags": {"language": "eng"}}]}
    provider = EnglishProvider(None, detector, english_titles={1: "The Film"}, probe=lambda _: payload,
                               visual_inspector=lambda *_args, **_kwargs: {"visual_status": visual_status})
    monkeypatch.setattr(provider, "_get", lambda _: SimpleNamespace(text="<html></html>"))
    monkeypatch.setattr("marketa_sync.discovery.parse_detail_html", lambda *_: candidate())
    if expected is None:
        with pytest.raises(SubtitleUnavailable, match="burned_in_or_external_subtitles_require_review"):
            provider.verify_english(film, candidate())
    else:
        result = provider.verify_english(film, candidate())
        assert display_name("The Film", "en", result) == expected


def test_uncertain_visual_result_is_reported_without_selecting_the_source(tmp_path, monkeypatch):
    film = Film(1, "film", "The Film", "The Film", 2000, 120, "en")
    detector = SimpleNamespace(detect_consensus=lambda *_args, **_kwargs: ("en", 0.99))
    payload = {"format": {"duration": "7200"}, "streams": [
        {"codec_type": "video", "width": 1920, "height": 1080, "codec_name": "h264"},
        {"codec_type": "audio", "tags": {"language": "eng"}}]}
    report = tmp_path / "visual.json"
    evidence = {"visual_status": "uncertain", "visual_samples": 6, "visual_uncertain_samples": 2}
    provider = EnglishProvider(None, detector, english_titles={1: "The Film"}, probe=lambda _: payload,
                               visual_inspector=lambda *_args, **_kwargs: evidence, visual_report_path=report)
    monkeypatch.setattr(provider, "_get", lambda _: SimpleNamespace(text="<html></html>"))
    monkeypatch.setattr("marketa_sync.discovery.parse_detail_html", lambda *_: candidate())
    with pytest.raises(SubtitleUnavailable):
        provider.verify_english(film, candidate())
    saved = json.loads(report.read_text())["1"]
    assert saved["visual_samples"] == 6 and saved["visual_uncertain_samples"] == 2
    assert saved["source_id"] == "123" and saved["visual_status"] == "uncertain"
    assert "https://" not in report.read_text()


def test_resolution_precedes_subtitle_encoding_method():
    bitmap = candidate("bitmap", width=3840, subtitles=True)
    bitmap.match_evidence["marketa"]["subtitle_method"] = "original_embedded_bitmap"
    text = candidate("text", width=1920, subtitles=True)
    text.match_evidence["marketa"]["subtitle_method"] = "original_embedded_text"
    assert choose_english([bitmap, text], "en").source_id == "bitmap"


def test_processing_reconciliation_is_not_starved_by_fresh_films(tmp_path):
    pipeline,first=seed_source(tmp_path,"cz",1,candidate(language="cs"))
    later=replace(first,cr_film_id=10,priority_rank=10)
    pipeline._record_verified_source(later,candidate("456",language="cs"),"Later CZ Dabing")
    pipeline.name_builder=lambda film,_: f"Film {film.cr_film_id} CZ Dabing"
    pipeline.state.record_plan(10,{"selected":{"source_id":"456"},"display_name":"Later CZ Dabing"})
    pipeline.state.record_prepared(10,"777",100)
    plans=ordered_plans({"cz":pipeline},[first,later],2)
    assert [row["film"]["cr_film_id"] for _,row in plans]==[10,1]


def test_continuous_single_slot_alternates_fresh_transfers_and_reconciliation(tmp_path, monkeypatch):
    pipeline, first = seed_source(tmp_path, "cz", 1, candidate(language="cs"))
    films = [replace(first, cr_film_id=i, priority_rank=i) for i in range(1, 5)]
    pipeline.name_builder = lambda film, _: f"Film {film.cr_film_id} CZ Dabing"
    for film in films[1:]:
        source = candidate(str(film.cr_film_id), language="cs")
        pipeline._record_verified_source(film, source, "Film CZ Dabing")
        if film.cr_film_id >= 3:
            pipeline.state.record_plan(film.cr_film_id, {
                "selected": {"source_id": source.source_id}, "display_name": "Film CZ Dabing",
            })
            pipeline.state.record_prepared(film.cr_film_id, str(700 + film.cr_film_id), 100)

    calls = []

    def execute(plan):
        film_id = plan[0]["film"]["cr_film_id"]
        pipeline.state.record_success(film_id, {"target_video_id": str(700 + film_id)})
        calls.append(film_id)

    monkeypatch.setattr(pipeline, "execute", execute)
    drain_queue(tmp_path, {"cz": pipeline}, films, limit=1, runtime_minutes=1,
                continuous=True, clock=lambda: 60 if len(calls) == 3 else 0)
    assert calls == [1, 3, 2]


def test_continuous_upload_refreshes_sources_when_a_worker_becomes_available(tmp_path, monkeypatch):
    pipeline, film = seed_source(tmp_path, "cz", 1, candidate(language="cs"))
    second = replace(film, cr_film_id=2)
    pipeline.name_builder = lambda film, _: f"Film {film.cr_film_id}"
    release = threading.Event()
    now = [0]
    refresh_times = []

    def refresh():
        refresh_times.append(now[0])
        if release.is_set() and not pipeline.selected_sources.get(2):
            pipeline._record_verified_source(second, candidate("456", language="cs"), "Second")
        return [film, second]

    def execute(rows):
        film_id = rows[0]["film"]["cr_film_id"]
        if film_id == 1:
            assert release.wait(timeout=5)
        pipeline.state.record_success(film_id, {"target_video_id": str(700 + film_id)})

    def poll(active, **kwargs):
        if now[0] == 0:
            now[0] = 20  # The refresh interval expires while the only slot is busy.
            return
        if now[0] == 20:
            now[0] = 40
            release.set()
        else:
            now[0] = 60
        wait(active, timeout=5)

    monkeypatch.setattr(pipeline, "execute", execute)
    monkeypatch.setattr("marketa_sync.cli.wait", poll)
    counts = drain_queue(tmp_path, {"cz": pipeline}, [film], limit=1, runtime_minutes=1,
                         continuous=True, refresh=refresh, clock=lambda: now[0])
    assert counts["uploaded"] == 2
    assert refresh_times == [0, 40]


@pytest.mark.parametrize("english,original,expected", [
    ("The Shawshank Redemption", "The Shawshank Redemption", "The Shawshank Redemption"),
    ("Goodfellas", "GoodFellas", "Goodfellas"),
    ("The Film", "  the   film  ", "The Film"),
    ("Seven", "Se7en", "Seven (Se7en)"),
    ("Spirited Away", "千と千尋の神隠し", "Spirited Away (QiantoQianXunnoShenYinshi)"),
    ("The Film", None, "The Film"),
])
def test_combined_names_preserve_both_database_values_without_duplicates(english, original, expected):
    assert combined_title(english, original) == expected


def test_all_variants_use_both_titles_before_language_suffix():
    title = combined_title("The Good, the Bad and the Ugly", "Il buono, il brutto, il cattivo")
    assert display_name(title, "cz", candidate(language="cs")) == title + " 1080p CZ Dabing"
    assert display_name(title, "en", candidate(subtitles=True)) == title + " 1080p CZ titulky"
    assert display_name(title, "en", candidate()) == title + " 1080p"


def test_display_names_do_not_replace_individual_search_names(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()
    (tmp_path / "config/english-titles.json").write_text(json.dumps({"1": {"title": "English Film"}}))
    titles = EnglishTitles(tmp_path)
    rows = [{"cr_film_id": 1, "title": "Cesky Film", "original_title": "Original Film", "year": 2000, "runtime_min": 120}]
    films, names = named_films(rows, titles)
    assert names[1] == "English Film (Original Film)"
    assert films[0].original_title == "Original Film"
    queries = []
    provider = EnglishProvider(None, None, english_titles={1: titles.get(rows[0])})
    monkeypatch.setattr(provider, "search_by_quality", lambda query: queries.append(query) or [])
    assert provider.discover(films[0]) == []
    assert {"English Film", "Original Film", "Cesky Film"}.issubset(queries)
    assert not any("English Film (Original Film)" in query for query in queries)
    for title in ("English Film 2000", "Original Film 2000", "Cesky Film 2000"):
        assert provider._match(films[0], title, 7200).tier in {MatchTier.STRONG, MatchTier.SOLID}
    assert provider._match(films[0], "Original Film 2001", 7200).tier == MatchTier.REJECT


@pytest.mark.parametrize("response_id,response_imdb,accepted", [(12,"tt0000012",True),(13,"tt0000012",False),(12,"tt0000013",False)])
def test_missing_original_is_filled_only_from_matching_database_identity(tmp_path, monkeypatch, response_id, response_imdb, accepted):
    (tmp_path / "config").mkdir()
    (tmp_path / "config/english-titles.json").write_text(json.dumps({"1": {"title": "English Film"}}))
    monkeypatch.setenv("TMDB_API_KEY", "test-secret")
    data = {"id": response_id, "imdb_id": response_imdb, "original_title": "Original Film"}
    session = SimpleNamespace(headers={}, get=lambda *_args, **_kwargs: SimpleNamespace(raise_for_status=lambda: None, json=lambda: data))
    titles = EnglishTitles(tmp_path, session=session)
    film = {"cr_film_id": 1, "tmdb_id": 12, "imdb_id": "tt0000012"}
    assert titles.fill_originals([film], 10) == int(accepted)
    assert titles.original(film) == ("Original Film" if accepted else None)
    assert "test-secret" not in titles.path.read_text()
    if accepted:
        assert titles.rows["1"]["original_source"] == "https://www.themoviedb.org/movie/12"
        assert titles.original({**film, "original_title": "Exported Original"}) == "Exported Original"


class FakeClock:
    def __init__(self):
        self.seconds = 0
        self.waits = []

    def __call__(self):
        return self.seconds

    def sleep(self, seconds):
        self.waits.append(seconds)
        self.seconds += seconds


@pytest.mark.parametrize("continuous,expected", [(False, [1]), (True, [1, 2, 3])])
def test_continuous_upload_drains_more_than_one_batch(tmp_path, monkeypatch, continuous, expected):
    pipeline, first = seed_source(tmp_path, "cz", 1, candidate(language="cs"))
    films = [replace(first, cr_film_id=i, priority_rank=i) for i in [1, 2, 3]]
    pipeline.name_builder = lambda film, _: f"Film {film.cr_film_id} CZ Dabing"
    for film in films[1:]:
        pipeline._record_verified_source(film, candidate(str(100 + film.cr_film_id), language="cs"), "Film")
    executed = []
    clock = FakeClock()
    def execute(plan):
        film_id = plan[0]["film"]["cr_film_id"]
        executed.append(film_id)
        pipeline.state.record_success(film_id, {"target_video_id": str(700 + film_id)})
        clock.seconds += 1
    monkeypatch.setattr(pipeline, "execute", execute)
    counts = drain_queue(tmp_path, {"cz": pipeline}, films, limit=1, runtime_minutes=1,
                         continuous=continuous, clock=clock, sleep=clock.sleep)
    assert executed == expected
    assert counts["uploaded"] == len(expected)
    assert counts["failed"] == 0


def test_continuous_upload_waits_for_newly_prepared_sources(tmp_path, monkeypatch):
    pipeline = make_pipeline(tmp_path, "cz", {1: "The Film"})
    film = Film(1, "film", "Film", "The Film", 2000, 120, "en", priority_rank=1)
    clock = FakeClock()
    refreshed = []
    def refresh():
        refreshed.append(clock.seconds)
        if clock.seconds >= 30 and not pipeline.selected_sources.candidate(1):
            pipeline._record_verified_source(film, candidate(language="cs"), "The Film CZ Dabing")
        return [film]
    monkeypatch.setattr(pipeline, "execute", lambda _: pipeline.state.record_success(1, {"target_video_id": "777"}))
    counts = drain_queue(tmp_path, {"cz": pipeline}, [film], limit=1, runtime_minutes=1,
                         continuous=True, refresh=refresh, clock=clock, sleep=clock.sleep)
    assert counts["uploaded"] == 1
    assert refreshed[:2] == [0, 30]
    assert clock.seconds == 60


def test_producer_and_uploader_checkpoint_files_do_not_overlap(tmp_path):
    producer = set(checkpoint_paths(tmp_path, "prepare"))
    uploader = set(checkpoint_paths(tmp_path, "continuous"))
    assert producer.isdisjoint(uploader)
    assert tmp_path / "state/english-titles.json" in producer
    assert tmp_path / "variants/cz/state/sync.json" in uploader
    assert tmp_path / "variants/en/plans/subtitle-followup.jsonl" in uploader


@pytest.mark.parametrize("original,tag,detected,accepted", [
    ("ja", "jpn", "ja", True), ("de", "ger", "de", True),
    ("ja", "eng", "en", False), ("ja", "ger", "de", False),
    (None, "ger", "de", False), ("ja", "ces", "cs", False),
])
def test_original_audio_is_verified_against_the_movie_language(monkeypatch, original, tag, detected, accepted):
    film = Film(1, "film", "The Film", "The Film", 2000, 120, original)
    detector = SimpleNamespace(detect_consensus=lambda *args, **kwargs: (detected, 0.99))
    payload = {"format": {"duration": "7200"}, "streams": [
        {"codec_type": "video", "width": 1920, "height": 1080, "codec_name": "h264"},
        {"codec_type": "audio", "tags": {"language": tag}},
        {"codec_type": "subtitle", "index": 2, "codec_name": "subrip", "tags": {"language": "ces"}},
    ]}
    provider = EnglishProvider(None, detector, english_titles={1: "The Film"}, probe=lambda _: payload)
    monkeypatch.setattr(provider, "_get", lambda _: SimpleNamespace(text="<html></html>"))
    monkeypatch.setattr("marketa_sync.discovery.parse_detail_html", lambda *_: candidate())
    result = provider.verify_english(film, candidate())
    assert (result is not None) == accepted
    if accepted:
        assert result.audio_language == detected
        assert result.match_evidence["marketa"]["policy"] == (LEGACY_POLICY if detected == "en" else POLICY)
        assert display_name("The Film", "en", result) == "The Film 1080p CZ titulky"
        assert choose_english([result]) is result


def test_broken_candidate_does_not_prevent_verifying_and_resuming_later_candidates(tmp_path, monkeypatch):
    from marketa_sync.media.sdilej import SdilejError
    film = Film(1, "film", "The Film", "The Film", 2000, 120, "en")
    cache_path = tmp_path / "cache.json"
    provider = EnglishProvider(None, None, english_titles={1: "The Film"}, cache_path=cache_path)
    broken, good = candidate("broken", width=3840), candidate("good")
    monkeypatch.setattr(provider, "search_by_quality", lambda _: [broken, good])
    calls = []
    def verify(_film, item):
        calls.append(item.source_id)
        if item.source_id == "broken":
            raise SdilejError("unavailable https://example.test/private-token")
        item.match_evidence["marketa"]["visual_policy"] = "burned-in-czech-v1"
        return item
    monkeypatch.setattr(provider, "verify_english", verify)
    with pytest.raises(SdilejError):
        provider.discover(film)
    assert calls == ["broken", "good"]
    assert "private-token" not in cache_path.read_text()
    assert provider.cache["1"]["good"]["candidate"]["source_id"] == "good"
    calls.clear()
    with pytest.raises(SdilejError):
        provider.discover(film)
    assert calls == []
    provider.cache["1"]["broken"]["retry_after"] = "2000-01-01T00:00:00+00:00"
    monkeypatch.setattr(provider, "verify_english", lambda *_: None)
    assert provider.discover(film)[0].source_id == "good"


def test_repeatedly_unverifiable_source_backs_off_instead_of_retrying_hourly():
    from datetime import datetime, timezone
    from marketa_sync.discovery import failed_verification_record
    from marketa_sync.media.language import AudioSampleTimeout, NoSpeechInSample
    from marketa_sync.media.sdilej import SdilejError
    def delay_hours(record):
        return round((datetime.fromisoformat(record["retry_after"]) - datetime.now(timezone.utc)).total_seconds() / 3600, 1)
    record = None
    hours = []
    for _ in range(6):
        record = failed_verification_record(record, "en", AudioSampleTimeout("timed out"))
        hours.append(delay_hours(record))
    # Transient faults double from one hour and stop at half a day, never hourly forever.
    assert hours == [1.0, 2.0, 4.0, 8.0, 12.0, 12.0] and record["failures"] == 6
    verdict = None
    hours = []
    for _ in range(5):
        verdict = failed_verification_record(verdict, "en", NoSpeechInSample("none"))
        hours.append(delay_hours(verdict))
    # A verdict about the file itself waits longer and is capped at two days.
    assert hours == [6.0, 12.0, 24.0, 48.0, 48.0]
    # A legacy record without a counter still counts as one earlier failure.
    assert failed_verification_record({"error": "SdilejError"}, "en", SdilejError("x"))["failures"] == 2


def test_unresolved_higher_quality_defers_subtitled_selection(monkeypatch):
    from marketa_sync.media.sdilej import SdilejError
    film = Film(1, "film", "The Film", "The Film", 2000, 120, "en")
    provider = EnglishProvider(None, None, english_titles={1: "The Film"})
    broken, good = candidate("broken", width=3840), candidate("good", subtitles=True)
    monkeypatch.setattr(provider, "search_by_quality", lambda _: [broken, good])
    def verify(_film, item):
        if item.source_id == "broken":
            raise SdilejError("unavailable")
        return item
    monkeypatch.setattr(provider, "verify_english", verify)
    with pytest.raises(SdilejError):
        provider.discover(film)


def czech_lane_selection(monkeypatch, candidates, failing):
    from marketa_sync.media.sdilej import SdilejError
    film = Film(1, "film", "The Film", "The Film", 2000, 120, "en")
    provider = EnglishProvider(None, None, english_titles={1: "The Film"}, czech_audio=True)
    monkeypatch.setattr(provider, "search_by_quality", lambda _: candidates)
    checked = []
    def verify(_film, item):
        checked.append(item.source_id)
        if item.source_id in failing:
            raise SdilejError("unavailable")
        return item
    monkeypatch.setattr(provider, "verify_english", verify)
    return provider, film, checked


def test_czech_lane_does_not_wait_for_files_it_could_never_choose(monkeypatch):
    # A broken lower-resolution file used to defer a film whose best source was
    # already verified, so the film stayed out of the upload queue.
    full, hd, sd = (replace(candidate(name, width=width), height=height)
                    for name, width, height in (("full", 1920, 1080), ("hd", 1280, 720), ("sd", 720, 480)))
    provider, film, checked = czech_lane_selection(monkeypatch, [sd, hd, full], failing={"sd", "hd"})
    assert [c.source_id for c in provider.discover(film)] == ["full"]
    # The files advertised below the verified class are not even downloaded.
    assert checked == ["full"]


def test_czech_lane_verifies_files_that_advertise_no_resolution(monkeypatch):
    full = candidate("full", width=1920)
    unknown = replace(candidate("unknown", width=0), height=0)
    provider, film, checked = czech_lane_selection(monkeypatch, [full, unknown], failing=set())
    provider.discover(film)
    assert sorted(checked) == ["full", "unknown"]


def test_czech_lane_still_defers_for_an_unresolved_file_that_could_win(monkeypatch):
    from marketa_sync.media.sdilej import SdilejError
    broken = replace(candidate("broken", "cs", width=3840), height=2160)
    good = candidate("good", "cs", width=1920)
    provider, film, _ = czech_lane_selection(monkeypatch, [broken, good], failing={"broken"})
    with pytest.raises(SdilejError):
        provider.discover(film)
    # A file that advertises no resolution could be 4K; one failure is not enough.
    unknown = replace(candidate("unknown", "cs", width=0), height=0)
    provider, film, _ = czech_lane_selection(monkeypatch, [unknown, good], failing={"unknown"})
    with pytest.raises(SdilejError):
        provider.discover(film)
    # Without a verified Czech source nothing may be passed over.
    twin, foreign = candidate("twin", "cs", width=1920), candidate("foreign", "sk", width=1920)
    provider, film, _ = czech_lane_selection(monkeypatch, [twin, foreign], failing={"twin"})
    with pytest.raises(SdilejError):
        provider.discover(film)


def test_czech_lane_selects_verified_source_beside_a_repeatedly_failing_twin(monkeypatch):
    # Production 21 Dec 2026: 14 of 94 deferred films already had a verified
    # Czech source, e.g. 1080p Czech audio at 0.98 beside one 1080p file whose
    # audio sample timed out. The broken file failed again after every backoff,
    # so the film never reached the upload queue.
    from datetime import datetime, timedelta, timezone
    from marketa_sync.media.sdilej import SdilejError
    twin, good = candidate("twin", "cs", width=1920), candidate("good", "cs", width=1920)
    provider, film, checked = czech_lane_selection(monkeypatch, [twin, good], failing={"twin"})
    assert [c.source_id for c in provider.discover(film)] == ["good"]
    assert sorted(checked) == ["good", "twin"]
    # While the failed file waits for its retry it is not downloaded again and
    # the verified source is still selected.
    assert provider.cache["1"]["twin"]["retry_after"] > datetime.now(timezone.utc).isoformat()
    checked.clear()
    assert [c.source_id for c in provider.discover(film)] == ["good"]
    assert checked == []
    # A lower class that failed changes nothing either.
    low = replace(candidate("low", "cs", width=1280), height=720)
    provider, film, _ = czech_lane_selection(monkeypatch, [low, good], failing={"low"})
    assert [c.source_id for c in provider.discover(film)] == ["good"]
    # A file without an advertised resolution is passed over after its second failure.
    unknown = replace(candidate("unknown", "cs", width=0), height=0)
    provider, film, _ = czech_lane_selection(monkeypatch, [unknown, good], failing={"unknown"})
    with pytest.raises(SdilejError):
        provider.discover(film)
    provider.cache["1"]["unknown"]["retry_after"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    assert [c.source_id for c in provider.discover(film)] == ["good"]
    assert provider.cache["1"]["unknown"]["failures"] == 2
    # A candidate that was never checked (deadline) still defers the film.
    provider, film, _ = czech_lane_selection(monkeypatch, [twin, good], failing=set())
    provider.cache = {"1": {"good": {"policy": POLICY, "original_language": "en", "candidate": good.to_dict()}}}
    provider.discovery_timeout_seconds = 0
    with pytest.raises(SdilejError):
        provider.discover(film)


def test_cached_subtitles_cannot_prove_best_quality_after_deadline(monkeypatch):
    from marketa_sync.media.sdilej import SdilejError
    clock = FakeClock()
    monkeypatch.setattr("marketa_sync.discovery.time.monotonic", clock)
    film = Film(1, "film", "The Film", "The Film", 2000, 120, "en")
    provider = EnglishProvider(None, None, english_titles={1: "The Film"}, discovery_timeout_seconds=1)
    broken, good = candidate("broken", width=3840), candidate("good", subtitles=True)
    provider.cache = {"1": {"good": {"policy": POLICY, "original_language": "en", "candidate": good.to_dict()}}}
    monkeypatch.setattr(provider, "search_by_quality", lambda _: [broken, good])
    def verify(*_):
        clock.seconds = 2
        raise SdilejError("unavailable")
    monkeypatch.setattr(provider, "verify_english", verify)
    with pytest.raises(SdilejError):
        provider.discover(film)


def test_original_language_metadata_is_filled_even_when_original_title_exists(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()
    (tmp_path / "config/english-titles.json").write_text(json.dumps({"1": {"title": "The Film"}}))
    monkeypatch.setenv("TMDB_API_KEY", "test-secret")
    data = {"id": 12, "imdb_id": "tt0000012", "original_title": "Original Film", "original_language": "ja"}
    session = SimpleNamespace(headers={}, get=lambda *args, **kwargs: SimpleNamespace(raise_for_status=lambda: None, json=lambda: data))
    titles = EnglishTitles(tmp_path, session=session)
    film = {"cr_film_id": 1, "title": "The Film", "original_title": "Original Film", "tmdb_id": 12, "imdb_id": "tt0000012"}
    assert titles.fill_originals([film], 10) == 1
    assert named_films([film], titles)[0][0].original_language == "ja"
    assert titles.fill_originals([film], 10) == 0


@pytest.mark.parametrize("limit,expected", [(2, [3, 4]), (7, [3, 4, 5, 6, 1, 7, 2])])
def test_preparation_balances_fresh_films_and_resumable_early_failures(tmp_path, monkeypatch, limit, expected):
    (tmp_path / "config").mkdir()
    (tmp_path / "config/english-titles.json").write_text('{}')
    state_path = tmp_path / "variants/en/state/discovery.json"
    state_path.parent.mkdir(parents=True)
    state_path.write_text(json.dumps({str(i): {"checked_at": "2000-01-01T00:00:00+00:00", "failures": 9} for i in (1, 2)}))
    first = Film(1, "film", "The Film", "The Film", 2000, 120, "en")
    films = [replace(first, cr_film_id=i) for i in range(1, 8)]
    calls = []
    monkeypatch.setattr("marketa_sync.cli.source_session", lambda: None)
    monkeypatch.setattr(EnglishProvider, "discover", lambda self, film: calls.append(film.cr_film_id) or [])
    prepare(tmp_path, films, {i: "The Film" for i in range(1, 8)}, limit, None, 40)
    assert calls == expected


def test_existing_verified_english_source_remains_uploadable_after_policy_upgrade(tmp_path):
    pipeline, film = seed_source(tmp_path, "en", 1, candidate(subtitles=True))
    row = pipeline.selected_sources.get(1)
    row["match_evidence"]["marketa"]["policy"] = LEGACY_POLICY
    pipeline.selected_sources.record(row)
    assert pipeline.selected_sources.candidate(1).source_id == "123"


def test_both_variants_can_transfer_concurrently_with_private_sessions(tmp_path, monkeypatch):
    cz, film = seed_source(tmp_path, "cz", 1, candidate(language="cs"))
    en, _ = seed_source(tmp_path, "en", 1, candidate("456", subtitles=True))
    barrier = threading.Barrier(2)
    sessions = []
    lock = threading.Lock()
    for variant, pipeline in (("cz", cz), ("en", en)):
        def execute(plan, *, session_pairs, pipeline=pipeline, variant=variant):
            with lock:
                sessions.append((variant, session_pairs[0]))
            barrier.wait(timeout=3)
            pipeline.state.record_success(1, {"target_video_id": variant + "777"})
        monkeypatch.setattr(pipeline, "execute", execute)
    counts = drain_queue(tmp_path, {"cz": cz, "en": en}, [film], limit=2, runtime_minutes=1,
                         session_pairs=[("source-1", "target-1"), ("source-2", "target-2")])
    assert counts["uploaded"] == 2
    assert {pair for _, pair in sessions} == {("source-1", "target-1"), ("source-2", "target-2")}


def test_fast_slot_refills_before_a_slow_transfer_finishes(tmp_path, monkeypatch):
    pipeline, first = seed_source(tmp_path, "cz", 1, candidate(language="cs"))
    films = [replace(first, cr_film_id=i, priority_rank=i) for i in (1, 2, 3)]
    pipeline.name_builder = lambda film, _: f"Film {film.cr_film_id} CZ Dabing"
    for film in films[1:]:
        pipeline._record_verified_source(film, candidate(str(film.cr_film_id), language="cs"), "Film")
    third_started = threading.Event()
    lock = threading.Lock()
    calls, completed, sessions = [], [], {}
    active = maximum_active = 0
    def execute(plan, *, session_pairs):
        nonlocal active, maximum_active
        film_id = plan[0]["film"]["cr_film_id"]
        with lock:
            calls.append(film_id)
            sessions[film_id] = session_pairs[0]
            active += 1
            maximum_active = max(maximum_active, active)
        try:
            if film_id == 1:
                assert third_started.wait(3), "A slow transfer blocked the free slot"
            elif film_id == 3:
                third_started.set()
            pipeline.state.record_success(film_id, {"target_video_id": str(700 + film_id)})
            with lock:
                completed.append(film_id)
        finally:
            with lock:
                active -= 1
    monkeypatch.setattr(pipeline, "execute", execute)
    counts = drain_queue(tmp_path, {"cz": pipeline}, films, limit=3, runtime_minutes=1,
                         session_pairs=[("source-1", "target-1"), ("source-2", "target-2")])
    assert sorted(calls) == [1, 2, 3]
    assert maximum_active == 2
    assert completed.index(2) < completed.index(1)
    assert sessions[2] == sessions[3] != sessions[1]
    assert counts["uploaded"] == 3


def test_idle_slot_polls_new_sources_while_another_transfer_is_running(tmp_path, monkeypatch):
    pipeline, first = seed_source(tmp_path, "cz", 1, candidate(language="cs"))
    second = replace(first, cr_film_id=2, priority_rank=2)
    pipeline.name_builder = lambda film, _: f"Film {film.cr_film_id} CZ Dabing"
    first_started, second_started = threading.Event(), threading.Event()
    calls = []
    def refresh():
        if first_started.is_set() and not pipeline.selected_sources.candidate(2):
            pipeline._record_verified_source(second, candidate("456", language="cs"), "Film 2 CZ Dabing")
        return [first, second]
    def execute(plan, *, session_pairs):
        film_id = plan[0]["film"]["cr_film_id"]
        calls.append(film_id)
        if film_id == 1:
            first_started.set()
            assert second_started.wait(3), "New sources were not polled during the slow transfer"
        else:
            second_started.set()
        pipeline.state.record_success(film_id, {"target_video_id": str(700 + film_id)})
    monkeypatch.setattr(pipeline, "execute", execute)
    counts = drain_queue(tmp_path, {"cz": pipeline}, [first, second], limit=2, runtime_minutes=1,
                         refresh=refresh, poll_interval_seconds=0.01,
                         session_pairs=[("source-1", "target-1"), ("source-2", "target-2")])
    assert sorted(calls) == [1, 2]
    assert counts["uploaded"] == 2


def test_variant_and_subtitle_files_cannot_change_during_another_checkpoint(tmp_path):
    lock = threading.RLock()
    publishing, release = threading.Event(), threading.Event()
    en_attempted, subtitles_attempted = threading.Event(), threading.Event()
    def persist(path, event):
        if path.parts[-3] == "cz" and event == "prepared":
            publishing.set()
            assert release.wait(3)
    cz = make_pipeline(tmp_path, "cz", {1: "The Film"}, persist=persist, checkpoint_lock=lock)
    en = make_pipeline(tmp_path, "en", {1: "The Film"}, persist=persist, checkpoint_lock=lock)
    en.state.save("initial")
    lane = tmp_path / "variants/en"
    subtitles = Backfill(None, None, lane, lane / "state/subtitle-backfill.json",
                         tmp_path / "reports/subtitle-backfill.md", checkpoint_lock=lock)
    def save_en():
        en_attempted.set()
        en.state.record_prepared(1, "222", 100)
    def save_subtitles():
        subtitles_attempted.set()
        subtitles.save()
    with ThreadPoolExecutor(max_workers=3) as executor:
        first = executor.submit(cz.state.record_prepared, 1, "111", 100)
        assert publishing.wait(3)
        second = executor.submit(save_en)
        third = executor.submit(save_subtitles)
        try:
            assert en_attempted.wait(3) and subtitles_attempted.wait(3)
            with pytest.raises(FutureTimeout):
                second.result(timeout=0.05)
            with pytest.raises(FutureTimeout):
                third.result(timeout=0.05)
            assert json.loads(en.state.path.read_text())["films"] == {}
            assert not subtitles.state_path.exists()
        finally:
            release.set()
        first.result(timeout=3)
        second.result(timeout=3)
        third.result(timeout=3)
    assert json.loads(cz.state.path.read_text())["films"]["1"]["prepared"]["target_video_id"] == "111"
    assert json.loads(en.state.path.read_text())["films"]["1"]["prepared"]["target_video_id"] == "222"
    assert subtitles.state_path.is_file()


def test_subtitle_polling_starts_immediately_and_repeats_without_any_uploads(tmp_path):
    pipeline = make_pipeline(tmp_path, "cz", {})
    clock = FakeClock()
    calls = []
    counts = drain_queue(tmp_path, {"cz": pipeline}, [], limit=3, runtime_minutes=22,
                         continuous=True, subtitles=lambda _: calls.append(clock()),
                         clock=clock, sleep=clock.sleep)
    assert calls == [0, 600, 1200]
    assert counts["planned"] == 0


@pytest.mark.parametrize("fail_first", [False, True])
@pytest.mark.parametrize("runtime,drain", [(20, 0), (10, 10)])
def test_subtitles_repeat_while_a_transfer_is_busy_and_recover_after_failure(tmp_path, monkeypatch, fail_first, runtime, drain):
    pipeline, film = seed_source(tmp_path, "cz", 1, candidate(language="cs"))
    clock = FakeClock()
    started, release = threading.Event(), threading.Event()
    calls = []
    def execute(_):
        started.set()
        assert release.wait(3), "Subtitle polling depended on upload completion"
        pipeline.state.record_success(1, {"target_video_id": "777"})
    def subtitles(_):
        assert started.wait(3)
        assert not pipeline.state.uploaded(1)
        calls.append(clock())
        clock.seconds += 600
        if len(calls) == 1 and fail_first:
            raise RuntimeError("temporary subtitle failure")
        if len(calls) == 2:
            release.set()
    monkeypatch.setattr(pipeline, "execute", execute)
    counts = drain_queue(tmp_path, {"cz": pipeline}, [film], limit=1, runtime_minutes=runtime,
                         continuous=True, subtitles=subtitles, poll_interval_seconds=0.01,
                         clock=clock, sleep=clock.sleep, subtitle_drain_minutes=drain)
    assert calls == [0, 600]
    assert counts["uploaded"] == 1


def test_old_unsubtitled_source_is_visually_reviewed_without_reselecting_the_uploaded_file(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()
    (tmp_path / "config/english-titles.json").write_text('{}')
    pipeline, film = seed_source(tmp_path, "en", 1, candidate())
    pipeline.state.record_success(1, {"target_video_id": "777"})
    calls = []
    def verify(self, movie, source):
        calls.append((movie.cr_film_id, source.source_id))
        source.match_evidence["marketa"].update(czech_subtitles=True,
            subtitle_method="burned_in_ocr_verified", visual_policy="burned-in-czech-v1")
        return source
    monkeypatch.setattr("marketa_sync.cli.source_session", lambda: None)
    monkeypatch.setattr(EnglishProvider, "verify_english", verify)
    monkeypatch.setattr(EnglishProvider, "discover", lambda *_: pytest.fail("The uploaded source must not be reselected"))
    prepare(tmp_path, [film], {1: "The Film"}, 1, None, 5)
    stored = VariantSourceStore(tmp_path / "variants/en/manifests/selected-sources.jsonl", "en").candidate(1)
    assert calls == [(1, "123")]
    assert display_name("The Film", "en", stored) == "The Film 1080p CZ titulky"
    assert pipeline.state.snapshot(1)["upload"]["target_video_id"] == "777"


@pytest.mark.parametrize("confirmed_target,old_name,expected", [
    ("777", "The Film", "The Film CZ titulky"),
    ("wrong", "The Film", "The Film"),
    ("777", "The Film CZ Dabing", "The Film CZ Dabing"),
    ("777", "The Film CZ titulky", "The Film CZ titulky"),
])
def test_confirmed_subtitles_rename_only_the_owned_original_and_update_the_live_store(tmp_path, monkeypatch, confirmed_target, old_name, expected):
    pipeline, _ = seed_source(tmp_path, "en", 1, candidate(subtitles=True))
    pipeline.state.record_success(1, {"target_video_id": "777", "display_name": old_name})
    row = {"target_video_id": confirmed_target, "source": {"cr_film_id": 1}}
    rename_calls = []
    confirmations = iter([False, True])
    monkeypatch.setattr("marketa_sync.cli.rename_video", lambda _session, video, name: rename_calls.append((video, name)))
    monkeypatch.setattr("marketa_sync.cli.uploaded_video_confirmed", lambda *_: next(confirmations))
    def backfill(*_args, on_verified, **_kwargs):
        return SimpleNamespace(run=lambda **_: on_verified(row))
    monkeypatch.setattr("marketa_sync.cli.Backfill", backfill)
    run_subtitles(tmp_path, None, None, None, 20, 10, state_store=pipeline.state)
    assert pipeline.state.snapshot(1)["upload"]["display_name"] == expected
    assert StateStore(pipeline.state.path).snapshot(1)["upload"]["display_name"] == expected
    assert rename_calls == ([("777", expected)] if expected != old_name else [])


@pytest.mark.parametrize("prepared", [False, True])
@pytest.mark.parametrize("owned", [False, True])
def test_visually_reviewed_video_without_visible_czech_subtitles_loses_only_its_suffix(tmp_path, monkeypatch, prepared, owned):
    pipeline, _ = seed_source(tmp_path, "en", 1, candidate(subtitles=True))
    pipeline.state.record_plan(1, {"selected": {"source_id": "123"}, "display_name": "The Film CZ titulky"})
    if prepared:
        pipeline.state.record_prepared(1, "777", 100)
    else:
        pipeline.state.record_success(1, {"target_video_id": "777", "display_name": "The Film CZ titulky"})
    row = {"target_video_id": "777" if owned else "888", "source": {
        "cr_film_id": 1, "visual_subtitle_status": "no_text_detected"}}
    calls = []
    confirmations = iter([False, True])
    monkeypatch.setattr("marketa_sync.cli.rename_video", lambda _session, video, name: calls.append((video, name)))
    monkeypatch.setattr("marketa_sync.cli.uploaded_video_confirmed", lambda *_: next(confirmations))
    monkeypatch.setattr("marketa_sync.cli.Backfill", lambda *args, on_no_subtitles, **kwargs:
                        SimpleNamespace(run=lambda **_: on_no_subtitles(row)))
    run_subtitles(tmp_path, None, None, None, 20, 10, state_store=pipeline.state)
    expected = "The Film" if owned else "The Film CZ titulky"
    entry = pipeline.state.snapshot(1)
    assert entry["last_plan" if prepared else "upload"]["display_name"] == expected
    assert (entry.get("upload") or entry["prepared"])["target_video_id"] == "777"
    assert bool(entry.get("upload")) is not prepared
    assert calls == ([("777", "The Film")] if owned else [])


def test_cached_bitmap_metadata_cannot_bypass_visual_verification(monkeypatch):
    film = Film(1, "film", "The Film", "The Film", 2000, 120, "en")
    old = candidate("bitmap", subtitles=True)
    old.match_evidence["marketa"].update(subtitle_codec="hdmv_pgs_subtitle", subtitle_attachable=False)
    provider = EnglishProvider(None, None, english_titles={1: "The Film"})
    provider.cache = {"1": {"bitmap": {"policy": POLICY, "original_language": "en", "candidate": old.to_dict()}}}
    monkeypatch.setattr(provider, "search_by_quality", lambda _: [old])
    calls = []
    def verify(_film, source):
        calls.append(source.source_id)
        source.match_evidence["marketa"].update(czech_subtitles=False, visual_policy="burned-in-czech-v1", visual_status="no_text_detected")
        return source
    monkeypatch.setattr(provider, "verify_english", verify)
    selected = provider.discover(film)[0]
    assert calls == ["bitmap"]
    assert display_name("The Film", "en", selected) == "The Film 1080p"


def test_single_original_reaches_the_upload_plan_after_deduplication(tmp_path, monkeypatch):
    from marketa_sync.producer import prepare_films
    from marketa_sync.naming import reconcile_resolution_names

    film = Film(1, "film", "The Film", None, 2000, 120, "en")
    provider = EnglishProvider(None, None, english_titles={1: "The Film"}, czech_audio=True)
    matched = candidate()
    wrong_year = replace(matched, source_id="456", title="The Film 2001")
    original_name = "The.Film (2000) - CZ.mkv"
    pages = []
    def results(query):
        pages.append(query)
        return [matched, wrong_year, matched]
    def fail_probe(*_):
        pytest.fail("A single source must bypass language, subtitle and quality checks")

    monkeypatch.setattr(provider, "search_by_quality", results)
    monkeypatch.setattr(provider, "verify_english", fail_probe)
    monkeypatch.setattr(provider, "refresh_approved", lambda c: replace(c, filename=original_name, title=original_name))
    monkeypatch.setattr("marketa_sync.discovery.resolution_rank", fail_probe)
    names = {1: "The Film"}
    pipelines = {lane: make_pipeline(tmp_path, lane, names) for lane in ("cz", "en", "en_plain")}
    for pipeline in pipelines.values():
        pipeline.state.save("fixture")

    assert prepare_films(tmp_path, [film], names, None, limit=1, runtime_minutes=1,
                         providers={"cz": provider}) == 1
    assert len(pages) == len(set(pages)) > 1
    reloaded = {lane: make_pipeline(tmp_path, lane, names) for lane in pipelines}
    plan = ordered_plans(reloaded, [film], 10)
    assert [(lane, row["selected"]["source_id"]) for lane, row in plan] == [("en_plain", "123")]
    lane, row = plan[0]
    assert row["display_name"] == original_name
    assert not row["needs_czech_subtitles"] and row["selected"]["audio_language"] is None
    pipeline = reloaded[lane]
    assert pipeline.state.claim_upload(1, "first-worker")
    assert not make_pipeline(tmp_path, lane, names).state.claim_upload(1, "second-worker")
    selected = pipeline.selected_sources.candidate(1)
    upload = pipeline._upload_record(row, selected, video_id="777", size_bytes=123, completion_evidence="relay_completed")
    pipeline.state.record_success(1, upload)
    assert reconcile_resolution_names(reloaded, None) == 0
    assert pipeline.state.snapshot(1)["upload"]["display_name"] == original_name


def test_unprovable_czech_subtitle_claim_does_not_defer_the_film(monkeypatch):
    from marketa_sync.media.subtitle_media import SubtitleUnavailable
    film=Film(1,"film","The Film","The Film",2000,120,"en")
    provider=EnglishProvider(None,None,english_titles={1:"The Film"},discovery_timeout_seconds=900)
    good=candidate("123",width=1920)
    claimed=candidate("456",width=3840)
    monkeypatch.setattr(provider,"search_by_quality",lambda _: [good,claimed])
    def verify(_film, item):
        if item.source_id=="456": raise SubtitleUnavailable("burned_in_or_external_subtitles_require_review")
        return item
    monkeypatch.setattr(provider,"verify_english",verify)
    assert [c.source_id for c in provider.discover(film)]==["123"]

@pytest.mark.parametrize(("film", "query", "title", "duration", "decoy"), [
    (Film(16557, "halo-nightfall", "Halo - Soumrak", "Halo: Nightfall", 2014, 119, "en"),
     "Halo: Nightfall 2014", "Halo.Nightfall.2014.1080p.BDRip.x264.CZ.mkv", 5893,
     "Halo.Nightfall.2014.Part.1.CZ.mkv"),
    (Film(22320251, "lord-of-misrule", "Lord of Misrule", None, 2023, 104, "en"),
     "Lord of Misrule 2024", "Lord.of.Misrule.2024.1080p.WEBRip.x265.mkv", 6255,
     "Lord.of.Misrule.2025.1080p.WEBRip.x265.mkv"),
    (Film(37536, "a-very-unlucky-leprechaun", "A Very Unlucky Leprechaun", None, 1998, 85, "en"),
     "O potrhlém skřítkovi", "O potrhlém skřítkovi 1998.mkv", 5299,
     "O potrhlém skřítkovi 2 1998.mkv"),
    (Film(40208288, "time-changer", "Time Changer", None, 2002, 95, "en"),
     "Time Changer 2003", "Time Changer -2003 [ENG1080p].mp4", 5875,
     "Time Changer -2003 Part 1 [ENG1080p].mp4"),
])
def test_reviewed_home_video_editions_find_only_the_complete_film(film, query, title, duration, decoy, monkeypatch):
    provider = FastShareEnglishProvider(
        None, None, english_titles={film.cr_film_id: film.original_title or film.title},
        editions=film_editions(Path(__file__).resolve().parents[1]), runtime_reference=lambda _: None,
    )
    matching = replace(candidate("fastshare:1"), title=title, duration_sec=duration)
    misleading = replace(matching, source_id="fastshare:2", title=decoy)
    monkeypatch.setattr(provider, "search_by_quality", lambda text: [matching, misleading] if text == query else [])

    assert [row.source_id for row in provider.search_candidates(film, float("inf"))] == ["fastshare:1"]
    assert provider._match(film, title, duration).evidence.get("edition_reference")
    assert provider._match(film, title, 3600).tier is MatchTier.REJECT


@pytest.mark.parametrize(("film", "query", "title", "duration", "decoy"), [
    (Film(23424, "ruby-cairo", "Ruby Cairo", "Ruby Cairo", 1992, 91, "en"),
     "Ruby Cairo 1992", "Ruby Cairo (1992).mp4", 4905, "Ruby Cairo (1992) Part 1.mp4"),
    (Film(28312, "aloft", "Aloft", "Aloft", 2014, 112, "en"),
     "Aloft 2014", "Aloft (2014) CZ Titulky.mp4", 5814, "Loft (2014) CZ Titulky.mp4"),
    (Film(34981, "the-promise", "Úpis", "The Promise", 2005, 121, "zh"),
     "The Promise 2005", "Úpis (Promise,The 2005) Cz.avi", 5864, "Úpis (The Other Promise 2005) Cz.avi"),
    (Film(30468, "stormageddon", "Smrtící bouře", "Stormageddon", 2015, 90, "en"),
     "Smrtící bouře 2015", "Smrtící bouře (2015) Cz.avi", 4826, "Vražedné blesky (2015).avi"),
    (Film(35264, "an-invisible-sign", "An Invisible Sign", "An Invisible Sign", 2010, 96, "en"),
     "Neviditelný symbol 2010",
     "Neviditelný symbol (Jessica Alba, J.K. Simmons, Bailee Madison-2010 Romantický-Rodinný-Komedie-Drama-Bdrip.1080p.) Cz dabing.avi",
     5485, "Neviditelný symbol (Jessica Alba, J.K. Simmons-2010 Rodinný-Drama-Bdrip.1080p.) Part 1.avi"),
    (Film(59881399, "bushwhacked", "Bushwhacked", "Bushwhacked", 1995, 90, "en"),
     "Skautský výlet 1995", "Skautský Výlet (1995) HD SK Dabing!!!.mkv", 5414,
     "Skautský výlet 2 (1995).mkv"),
])
def test_reviewed_short_editions_and_local_titles(film, query, title, duration, decoy, monkeypatch):
    provider = FastShareEnglishProvider(
        None, None, english_titles={film.cr_film_id: film.original_title},
        editions=film_editions(Path(__file__).resolve().parents[1]), runtime_reference=lambda _: None,
    )
    matching = replace(candidate("fastshare:1"), title=title, duration_sec=duration)
    misleading = replace(matching, source_id="fastshare:2", title=decoy)
    monkeypatch.setattr(provider, "search_by_quality", lambda text: [matching, misleading] if text == query else [])

    assert [row.source_id for row in provider.search_candidates(film, float("inf"))] == ["fastshare:1"]
    assert provider._match(film, title, duration).evidence.get("edition_reference")
    assert provider._match(film, title, 3600).tier is MatchTier.REJECT


@pytest.mark.parametrize(("film", "english_title", "query", "title", "duration", "decoy"), [
    (Film(14343, "group-sex", "Skupinový sex", "Group Sex", 2010, 98, "en"),
     "Group Sex", "Skupinový se x 2010", "Skupinový se.x =2010-CZ.avi", 5309,
     "Skupinový se.x 2 =2010-CZ.avi"),
    (Film(28068, "run", "Běh o život", "Run", 2013, 106, "en"),
     "Run (2013)", "Běh o život 2013", "Běh o život (2013) CZ Dabing.mp4", 5437,
     "Assassins-Run- 2013 -Cz-titulky----Christian-Slater,-Sofya-Skya,-Cole-Hauser.avi"),
    (Film(32651, "lost-river", "Lost River", "Lost River", 2015, 95, "en"),
     "Lost River", "Lost River 2014", "Lost River (2014)CZtit V OBRAZE.avi", 5698,
     "Lost River (2014) Part II.avi"),
    (Film(17659, "becoming-royal", "Harry & Meghan: Becoming Royal",
          "Harry & Meghan: Becoming Royal", 2019, 120, "en"),
     "Harry & Meghan: Becoming Royal", "Harry & Meghan: Becoming Royal 2019",
     "Harry &amp; Meghan: Becoming Royal (2019) CZ Dabing.mp4", 4980,
     "Harry & Meghan: A Royal Romance (2018).mp4"),
    (Film(22852, "delta-force", "Delta Force", "The Delta Force", 1986, 129, "en"),
     "The Delta Force", "Delta F 1986",
     "Delta.F. (1986) akční USA-Izrael Chuck Norris, Lee Marvin CZdab 1080p.mkv", 7434,
     "Delta.F.2 (1986) akční Chuck Norris SKdab 1080p.mkv"),
    (Film(31777, "baba-yaga", "Яга. Кошмар тёмного леса", "Яга. Кошмар тёмного леса", 2020, 113, "ru"),
     "Baba Yaga: Terror of the Dark Forest (Yaga. Koshmar temnogo lesa)",
     "Baba Yaga: Terror of the Dark Forest 2020",
     "Baba Yaga Terror of the Dark Forest (2020) cz sub RUSSIAN DD5.1 1080p.mkv", 5794,
     "Baba Yaga Terror of the Dark Forest 2 (2020) 1080p.mkv"),
    (Film(33422, "dread", "Dread", "Dread", 2009, 108, "en"),
     "Dread", "Dread 2009", "Dread (2009) CZ Titulky.mp4", 5659,
     "Dead Snow (2009) CZ Titulky.mp4"),
])
def test_reviewed_editions_keep_distinct_same_year_releases_out(
        film, english_title, query, title, duration, decoy, monkeypatch):
    provider = FastShareEnglishProvider(
        None, None, english_titles={film.cr_film_id: english_title},
        editions=film_editions(Path(__file__).resolve().parents[1]), runtime_reference=lambda _: None,
    )
    results, _ = parse_search_json({"search": {"total": 2, "file": [
        {"id": 1, "filename": title, "duration": duration},
        {"id": 2, "filename": decoy, "duration": duration},
    ]}})
    matching, _ = results
    monkeypatch.setattr(provider, "search_by_quality", lambda text: results if text == query else [])

    assert [row.source_id for row in provider.search_candidates(film, float("inf"))] == ["fastshare:1"]
    assert provider._match(film, matching.title, duration).evidence.get("edition_reference")
    assert provider._match(film, matching.title, 3600).tier is MatchTier.REJECT


@pytest.mark.parametrize(("film", "query", "title", "duration", "decoy"), [
    (Film(75071976, "run-sweetheart-run", "Utíkej, miláčku, utíkej", "Run Sweetheart Run", 2020, 104, "en"),
     "Run Sweetheart Run 2022",
     "Utikej milacku utikej - Run Sweetheart Run webrip HD cz titulky 2022.avi", 6271,
     "Utikej milacku utikej - Run Sweetheart Run 2 webrip HD cz titulky 2022.avi"),
    (Film(10459, "the-ninth-passenger", "The Ninth Passenger", "The Ninth Passenger", 2018, 93, "en"),
     "The Ninth Passenger 2018", "The Ninth Passenger-cz tit.v obraze.hororový thriller 2018.avi", 4547,
     "The Ninth Passenger 2-cz tit.v obraze.hororový thriller 2018.avi"),
    (Film(32509, "dickie-roberts", "Dickie Roberts: Former Child Star",
          "Dickie Roberts: Former Child Star", 2003, 98, "en"),
     "Velké dítě Dickie Roberts 2003", "Velké dítě Dickie Roberts 2003 CZ dabing 360p LD.mp4", 5658,
     "Velké dítě Dickie Roberts 2 2003 CZ dabing 360p LD.mp4"),
    (Film(37128, "costa-rican-summer", "Surf, pláž a kočky", "Costa Rican Summer", 2010, 85, "en"),
     "Surf, pláž a kočky 2009", "Surf plaz a kocky_2009.avi", 5088, "Surf plaz a kocky_2008.avi"),
    (Film(22368, "game-of-death-ii", "Hra smrti 2", "Game of Death II", 1981, 96, "cn"),
     "Hra smrti 2 1981", "Hra smrti 2 (1981) CZ Dabing.mp4", 5012, "Hra smrti 3 (1981) CZ Dabing.mp4"),
])
def test_reviewed_editions_use_release_year_runtime_and_local_title(film, query, title, duration, decoy, monkeypatch):
    provider = FastShareEnglishProvider(
        None, None, english_titles={film.cr_film_id: film.original_title},
        editions=film_editions(Path(__file__).resolve().parents[1]), runtime_reference=lambda _: None,
    )
    files, _ = parse_search_json({"search": {"total": 2, "file": [
        {"id": 1, "filename": title, "duration": duration},
        {"id": 2, "filename": decoy, "duration": duration},
    ]}})
    monkeypatch.setattr(provider, "search_by_quality", lambda text: files if text == query else [])

    assert [row.source_id for row in provider.search_candidates(film, float("inf"))] == ["fastshare:1"]
    assert provider._match(film, files[0].title, duration).evidence.get("edition_reference")
    assert provider._match(film, files[0].title, 3600).tier is MatchTier.REJECT


@pytest.mark.parametrize(("film", "english", "query", "title", "duration", "decoy"), [
    (Film(23191, "delta-force-3", "Delta Force 3: Vražedná hra", "Delta Force 3: The Killing Game", 1991, 97, "en"),
     "Delta Force 3: The Killing Game", "Vražedná hra 1991",
     "Delta.F. 3 Vražedná hra (1991) akční USA Mike Norris CZdab DVD.Rip.mkv", 5636,
     "Delta.F. 2 Vražedná hra (1991) akční USA Mike Norris CZdab DVD.Rip.mkv"),
    (Film(19662, "foreign-exchange", "Puberťáci milují sex", "Foreign Exchange", 2008, 85, "en"),
     "Foreign Exchange", "Puberťáci milují 2008", "Puberťáci milují...--CZ-dabing,Komedie,2008.mp4", 4870,
     "Puberťáci milují komedie 2...--CZ-dabing,Komedie,2008.mp4"),
    (Film(32168, "zoya", "Зоя", "Зоя", 2021, 105, "ru"),
     "Zoya", "Zoya 2020", "Zoya.(2020).Web-Dlrip.(Avc), H264 1080p RU dub, SK subtitles.mkv", 6162,
     "Zoya.(2020).Part 1.Web-Dlrip.1080p RU SK subtitles.mkv"),
])
def test_reviewed_editions_resolve_subtitles_short_names_and_festival_year(
        film, english, query, title, duration, decoy, monkeypatch):
    provider = FastShareEnglishProvider(
        None, None, english_titles={film.cr_film_id: english},
        editions=film_editions(Path(__file__).resolve().parents[1]), runtime_reference=lambda _: None,
    )
    files, _ = parse_search_json({"search": {"total": 2, "file": [
        {"id": 1, "filename": title, "duration": duration},
        {"id": 2, "filename": decoy, "duration": duration},
    ]}})
    monkeypatch.setattr(provider, "search_by_quality", lambda text: files if text == query else [])

    assert [row.source_id for row in provider.search_candidates(film, float("inf"))] == ["fastshare:1"]
    assert provider._match(film, title, 3600).tier is MatchTier.REJECT


@pytest.mark.parametrize(("film", "english", "query", "title", "duration", "decoy"), [
    (Film(18956, "jarhead-3", "Mariňák 3: V obležení", "Jarhead 3: The Siege", 2016, 95, "en"),
     "Jarhead 3: The Siege", "Jarhead 3: The Siege 2016",
     "MARIŇÁK 3 JARHEAD 3 The Siege 2016 1080p BDRip DD5.1 EN DD2.0 SK dabing.mkv", 5340,
     "MARIŇÁK 3 JARHEAD 2 The Siege 2016 1080p BDRip DD5.1 EN DD2.0 SK dabing.mkv"),
    (Film(25626, "disaster-zone", "Peklo z hlubin Země", "Disaster Zone: Volcano in New York", 2006, 120, "en"),
     "Disaster Zone: Volcano in New York", "Peklo z hlubin Země 2006",
     "Peklo z hlubin Země (2006) CZ.mp4", 5525, "Peklo z hlubin Země (2006) Part 1 CZ.mp4"),
    (Film(9311, "mr-bones", "Bláznivý šaman", "Mr. Bones", 2001, 110, "en"),
     "Mr Bones (Mr. Bones)", "Bláznivý šaman 2001",
     "Bláznivý šaman 1 (2001 Komédie) Cz dabing.mkv", 5831,
     "Bláznivý šaman 2 (2001 Komédie) Cz dabing.mkv"),
    (Film(17758, "harte-jungs", "Kalhoty v pozoru", "Harte Jungs", 2000, 95, "de"),
     "Ants in the Pants (Harte Jungs)", "Kalhoty v pozoru 2000",
     "Kalhoty-v-pozoru-CZ-dabing---Komedie,-Německo,-2000-(nejlepsi-filmy.mypage.cz).avi", 4768,
     "Kalhoty-v-pozoru-2-CZ-dabing---Komedie,-Německo,-2000-(nejlepsi-filmy.mypage.cz).avi"),
    (Film(35327, "kraken", "Kraken: Tentacles of the Deep", "Kraken: Tentacles of the Deep", 2006, 88, "en"),
     "Kraken: Tentacles of the Deep", "Vražedné vody 2006",
     "Vražedné vody (Charlie O_Connell,Victoria Pratt,Jack Scalia-2006 Horor-Sci-Fi-Thriller-Bdrip.-1080p.) Cz dabing_2.mp4", 5043,
     "Útes smrti - Vražedné vody (Charlie O_Connell,Victoria Pratt,Jack Scalia-2006 Horor-Sci-Fi-Thriller-Bdrip.-1080p.) Cz dabing_2.mp4"),
])
def test_reviewed_editions_use_documented_home_video_or_broadcast_runtime(
        film, english, query, title, duration, decoy, monkeypatch):
    provider = FastShareEnglishProvider(
        None, None, english_titles={film.cr_film_id: english},
        editions=film_editions(Path(__file__).resolve().parents[1]), runtime_reference=lambda _: None,
    )
    files, _ = parse_search_json({"search": {"total": 2, "file": [
        {"id": 1, "filename": title, "duration": duration},
        {"id": 2, "filename": decoy, "duration": duration},
    ]}})
    monkeypatch.setattr(provider, "search_by_quality",
                        lambda text: files if text == query else [])

    assert [row.source_id for row in provider.search_candidates(film, float("inf"))] == ["fastshare:1"]
    assert provider._match(film, title, 3600).tier is MatchTier.REJECT


@pytest.mark.parametrize(("film", "english", "query", "title", "duration", "decoy"), [
    (Film(33958409, "deadtime-stories", "Pohádky na dobrou smrt", "Deadtime Stories", 1986, 93, "en"),
     "Deadtime Stories", "Deadtime Stories 1986",
     "Pohádky na dobrou smrt - Deadtime Stories (1986).mkv", 4953, "Bedtime Stories (1986).mkv"),
    (Film(39133085, "begotten", "Jednorozený", "Begotten", 1991, 72, "en"),
     "Begotten", "Begotten 1989",
     "E. Elias Merhige - (1989) Begotten 1080p.mkv", 4327,
     "E. Elias Merhige - (1989) Begotten 2 1080p.mkv"),
    (Film(33499, "breakaway", "Отрыв", "Отрыв", 2019, 90, "ru"),
     "Breakaway (Otryv)", "Otryv 2019",
     "Otryv - Break 2019 - vlozene CZ titulky - kst.mkv", 5109,
     "Otryv - Break 2 2019 - vlozene CZ titulky - kst.mkv"),
])
def test_reviewed_editions_use_attribution_and_verified_release_metadata(
        film, english, query, title, duration, decoy, monkeypatch):
    provider = FastShareEnglishProvider(
        None, None, english_titles={film.cr_film_id: english},
        editions=film_editions(Path(__file__).resolve().parents[1]), runtime_reference=lambda _: None,
    )
    files, _ = parse_search_json({"search": {"total": 2, "file": [
        {"id": 1, "filename": title, "duration": duration},
        {"id": 2, "filename": decoy, "duration": duration},
    ]}})
    monkeypatch.setattr(provider, "search_by_quality", lambda text: files if text == query else [])

    assert [row.source_id for row in provider.search_candidates(film, float("inf"))] == ["fastshare:1"]
    assert provider._match(film, title, duration).evidence.get("edition_reference")
    assert provider._match(film, title, 2400).tier is MatchTier.REJECT


@pytest.mark.parametrize("filename", [
    "Someone Else - (1989) Begotten 1080p.mkv",
    "E. Elias Merhige - (1989) Begotten Part 1 1080p.mkv",
    "E. Elias Merhige - (1989) Begotten (2027) 1080p.mkv",
    "E. Elias Merhige (1989) Begotten 1080p.mkv",
])
def test_documented_director_cannot_mask_another_film_or_partial_copy(filename):
    film = Film(39133085, "begotten", "Jednorozený", "Begotten", 1991, 72, "en")
    provider = FastShareEnglishProvider(
        None, None, english_titles={film.cr_film_id: "Begotten"},
        editions=film_editions(Path(__file__).resolve().parents[1]), runtime_reference=lambda _: None,
    )
    assert provider._match(film, filename, 4327).tier is MatchTier.REJECT


@pytest.mark.parametrize(("film", "english", "query", "filename", "seconds", "decoy"), [
    (Film(76281300, "good-boy", "Good Boy!", "Good Boy!", 2003, 88, "en"),
     "Good Boy! (2003)", "Pozor, hodný pes! 2003",
     "Pozor,hodný-pes!-Good-Boy!-2003.avi", 4876, "Pozor, hodný pes! (1962).avi"),
    (Film(20278722, "accused", "Accused", "अक्यूज़्ड", 2026, 107, "hi"),
     "akyuj'd", "Obviněná 2026",
     "Obviněná (2026) drama-thriler Indie CZtit 1080p.mkv", 6423,
     "Obviněná (2026) S01E01 drama-thriler Indie CZtit 1080p.mkv"),
    (Film(26131, "nine-dead", "Nine Dead", "Nine Dead", 2010, 98, "en"),
     "Nine Dead", "Nine Dead 2010", "Nine Dead (2010).mp4", 5190, "Nine Dead (2010) Part 1.mp4"),
    (Film(31631, "urban-justice", "Zákon ulice", "Urban Justice", 2007, 96, "en"),
     "Urban Justice", "Pomsta v mene syna 2007",
     "Pomsta v mene syna (Steven Seagal, Eddie Griffin, Danny Trejo-2007 Akční-Thriller-Bdrip.-1080p.) Cz dabing.mkv",
     5289, "Pomsta v mene syna 2 (2007) Cz dabing.mkv"),
    (Film(21574, "silent-star", "Mlčící hvězda", "The Silent Star", 1960, 93, "de"),
     "First Spaceship on Venus (The Silent Star)", "Mlčící hvězda",
     "Mlčící hvězda (1960) CZ.mp4", 4712, "Mlčící hvězda (1960) Část 1 CZ.mp4"),
    (Film(35380, "celtic-pride", "Celtic Pride", "Celtic Pride", 1996, 91, "en"),
     "Celtic Pride", "Blázniví fandové 1996", "Blaznivi.fandove.1996.Eridanus.dab.CZ.ENG.mkv",
     5438, "Blaznivi fandove (2009) Fanboys CZ.mkv"),
])
def test_reviewed_home_video_editions_and_localized_aliases(
        film, english, query, filename, seconds, decoy, monkeypatch):
    provider = FastShareEnglishProvider(
        None, None, english_titles={film.cr_film_id: english},
        editions=film_editions(Path(__file__).resolve().parents[1]), runtime_reference=lambda _: None,
    )
    files, _ = parse_search_json({"search": {"total": 2, "file": [
        {"id": 1, "filename": filename, "duration": seconds},
        {"id": 2, "filename": decoy, "duration": seconds},
    ]}})
    monkeypatch.setattr(provider, "search_by_quality", lambda text: files if text == query else [])

    assert [row.source_id for row in provider.search_candidates(film, float("inf"))] == ["fastshare:1"]
    assert provider._match(film, filename, 2400).tier is MatchTier.REJECT
