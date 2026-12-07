"""The library shows, beside "Ready", where each clip stands for posting, and the clip page says it too; a
qualified clip is not shown as posted. Mock API, synthetic data."""

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.ui


def test_the_library_and_clip_page_show_the_posting_outcome(tmp_path, monkeypatch, make_page):
    import conftest
    import mock_api

    seed = mock_api._seed_clips

    def with_claims():
        clips, deliveries = seed()
        clips[2]["_claims"] = [
            {"owner": "metricool:2:tiktok", "network": "tiktok", "occupies": 1, "pending": 0}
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
        page.goto(srv.url + "/#/clips/3")
        expect(page.locator("#posting-outcome")).to_have_text(
            "Posting: Qualified for posting; no send is recorded."
        )
        assert not page.js_errors
    finally:
        srv.stop()
