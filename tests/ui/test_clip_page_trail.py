"""The clip page's "What happened" section lists each stage with its status and reason, then the next step,
from GET /api/clips/{id}/trail. Mock API, synthetic data."""

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.ui


def test_the_clip_page_shows_what_happened_and_the_next_step(tmp_path, monkeypatch, make_page):
    import mock_api

    import conftest

    seed = mock_api._seed_clips

    def with_claims():
        clips, deliveries = seed()
        clips[2]["_claims"] = [
            {"owner": "metricool:2:tiktok", "network": "tiktok", "occupies": 1, "pending": 0},
            {"owner": "metricool:2:instagram", "network": "instagram", "occupies": 0, "pending": 0},
        ]
        return clips, deliveries

    monkeypatch.setattr(mock_api, "_seed_clips", with_claims)
    srv = conftest._make_server(tmp_path, seed=True, state=conftest.DONE)
    try:
        page = make_page()
        page.goto(srv.url + "/#/clips/1")
        box = page.locator("#clip-trail")
        expect(box.locator("#trail-next")).to_have_text(
            "Next step: held for a person: gameplay not confirmed"
        )
        expect(box.locator('[data-stage="selection:en"]')).to_contain_text("held · gameplay not confirmed")
        expect(box.locator('[data-stage^="delivery:"]')).to_contain_text("Waiting for you")
        page.goto(srv.url + "/#/clips/2")
        expect(page.locator("#trail-next")).to_have_text(
            "Next step: no public post: TikTok handed to the companion sender, not confirmed here; "
            "Instagram released by the companion sender, no confirmed post (reason with the sender)"
        )
        assert not page.js_errors
    finally:
        srv.stop()


def test_the_trail_shows_the_senders_receipts_with_the_public_link(tmp_path, monkeypatch, make_page):
    import mock_api

    import conftest

    seed = mock_api._seed_clips
    url = "https://www.instagram.com/reel/example/"

    def with_receipts():
        clips, deliveries = seed()
        clips[2]["_receipts"] = [
            {"network": "instagram", "state": "accepted", "planner": "PUBLISHED", "url": url},
            {"network": "tiktok", "state": "accepted", "planner": "ERROR", "detail": "daily limit reached",
             "cooldown_until": mock_api.NOW + 3600},
        ]
        return clips, deliveries

    monkeypatch.setattr(mock_api, "_seed_clips", with_receipts)
    srv = conftest._make_server(tmp_path, seed=True, state=conftest.DONE)
    try:
        page = make_page()
        page.goto(srv.url + "/#/clips/2")
        ig = page.locator('#clip-trail [data-stage="receipt:instagram"]')
        expect(ig).to_contain_text("Companion sender on Instagram public")
        expect(ig.get_by_role("link", name="Open the public post")).to_have_attribute("href", url)
        expect(page.locator('#clip-trail [data-stage="receipt:tiktok"]')).to_contain_text(
            "cooling down · refused by the network, cooling down until"
        )
        assert not page.js_errors
    finally:
        srv.stop()
