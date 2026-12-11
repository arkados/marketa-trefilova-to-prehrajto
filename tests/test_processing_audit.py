import json

from marketa_sync.processing_audit import classify, last_page, parse_listing

HTML = '''
<div id="snippet-uploadedVideoListing-video-11"><h3 id="snippet-uploadedVideoListing-videoName-11">Alpha 1080p CZ Dabing (Zpracovává se)</h3>5 GB</div>
<div id="snippet-uploadedVideoListing-video-12"><h3 id="snippet-uploadedVideoListing-videoName-12">Beta 720p CZ Dabing</h3></div>
<div id="snippet-uploadedVideoListing-video-14"><h3 id="snippet-uploadedVideoListing-videoName-14">Gamma</h3></div>
<a href="?uploadedVideoListing-visualPaginator-page=7">7</a>
'''


def state(root, films):
    path = root / "variants/cz/state"
    path.mkdir(parents=True)
    (path / "sync.json").write_text(json.dumps({"films": films}))


def film(video, name):
    return {"attempts": [{"status": "target_processing", "target_video_id": video}],
            "last_plan": {"display_name": name}}


def test_listing_is_parsed_and_paginated():
    videos = parse_listing(HTML)
    assert videos["11"]["processing"] and videos["11"]["name"] == "Alpha 1080p CZ Dabing"
    assert not videos["12"]["processing"]
    assert last_page(HTML) == 7


def test_stuck_films_are_classified_against_the_listing(tmp_path):
    state(tmp_path, {
        "1": film("11", "Alpha 1080p CZ Dabing"),
        "2": film("12", "Beta 720p CZ Dabing"),
        "3": film("14", "Delta 1080p CZ Dabing"),
        "4": film("99", "Beta 720p CZ Dabing"),
        "5": film("98", "Zeta 1080p CZ Dabing"),
        "6": {"attempts": [{"status": "target_processing", "target_video_id": "11"}], "upload": {"x": 1}},
    })
    counts = classify(tmp_path, parse_listing(HTML))["variants"]["cz"]
    assert counts == {"listing_says_processing": 1, "listing_complete_same_name": 1,
                      "listing_complete_other_name": 1, "id_missing_but_same_name_exists": 1,
                      "id_missing_from_listing": 1}
