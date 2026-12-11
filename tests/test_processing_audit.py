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


def test_cli_accepts_the_audit_mode(monkeypatch, tmp_path):
    from marketa_sync import cli, processing_audit
    class Session:
        def get(self, url, params=None, timeout=0):
            return type("Response", (), {"text": HTML})()

    monkeypatch.setattr(cli, "target_session", lambda: Session())
    monkeypatch.setattr(processing_audit, "crawl_listing", lambda session: parse_listing(HTML))
    for variant in ("cz", "en", "en_plain"):
        path = tmp_path / "variants" / variant / "state"
        path.mkdir(parents=True)
        (path / "sync.json").write_text(json.dumps({"films": {}}))
    monkeypatch.setattr("sys.argv", ["marketa-sync", "--root", str(tmp_path), "audit-processing"])
    assert cli.main() == 0


def test_crawl_survives_a_failing_page():
    import requests
    from marketa_sync.processing_audit import crawl_listing

    class Resp:
        def __init__(self, text, code=200):
            self.text, self.code = text, code

        def raise_for_status(self):
            if self.code != 200:
                raise requests.HTTPError("504")

    pages = {None: HTML, "2": "", "3": HTML.replace("11", "21").replace("12", "22").replace("14", "24")}

    class Session:
        def get(self, url, params=None, timeout=0):
            key = (params or {}).get("uploadedVideoListing-visualPaginator-page")
            if key == "2":
                return Resp("", 504)
            return Resp(pages.get(key, ""))

    skipped = []
    videos = crawl_listing(Session(), sleep=lambda _: None, skipped=skipped)
    assert skipped == [2] and {"11", "21"} <= set(videos)


def test_block_actions_redact_tokens():
    from marketa_sync.processing_audit import block_actions
    html = ('<div id="snippet-uploadedVideoListing-video-5"><a href="/x?do=uploadedVideoListing-delete'
            '&uploadedVideoListing-videoId=5&_token=SECRET123">Smazat</a></div>')
    out = block_actions(html)
    assert "SECRET123" not in json.dumps(out) and "delete" in json.dumps(out)
