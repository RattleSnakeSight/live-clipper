"""The library shows, beside "Ready", where each clip stands for posting, and the clip page says it too; a
qualified clip is not shown as posted. Mock API, synthetic data."""

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.ui


def test_the_library_and_clip_page_show_the_posting_outcome(tmp_path, monkeypatch, make_page):
    import mock_api

    import conftest

    seed = mock_api._seed_clips

    def with_claims():
        clips, deliveries = seed()
        clips[2]["_claims"] = [
            {"owner": "metricool:2:tiktok", "network": "tiktok", "occupies": 1, "pending": 0}
        ]
        clips[2]["_confirmed"] = {"tiktok": "https://www.tiktok.com/@example_clips/video/2"}
        clips[1]["_claims"] = [  # settled too, but no receipt shows it public
            {"owner": "metricool:1:tiktok", "network": "tiktok", "occupies": 1, "pending": 0}
        ]
        return clips, deliveries

    monkeypatch.setattr(mock_api, "_seed_clips", with_claims)
    srv = conftest._make_server(tmp_path, seed=True, state=conftest.DONE)
    try:
        page = make_page()
        page.goto(srv.url + "/#/clips")
        lib = page.locator("#clip-library")
        expect(lib.locator('[data-key="clip-3"]').locator("xpath=ancestor::tr")).to_contain_text(
            "Qualified for posting; no send is recorded"
        )
        expect(lib.locator('[data-key="clip-2"]').locator("xpath=ancestor::tr")).to_contain_text(
            "TikTok posted (confirmed by the Metricool sender)"
        )
        expect(lib.locator('[data-key="clip-1"]').locator("xpath=ancestor::tr")).to_contain_text(
            "YouTube waiting for you to press Post"
        )
        expect(lib.locator('[data-key="clip-1"]').locator("xpath=ancestor::tr")).to_contain_text(
            "TikTok handed to the Metricool sender, no receipt shows it public"
        )
        page.goto(srv.url + "/#/clips/3")
        expect(page.locator("#posting-outcome")).to_have_text(
            "Posting: Qualified for posting; no send is recorded."
        )
        assert not page.js_errors
    finally:
        srv.stop()
