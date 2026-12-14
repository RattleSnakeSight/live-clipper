"""Temporary publishing pauses on Destinations, using only the local mock API and a simulated clock."""

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.ui


def test_sender_pause_updates_and_expires_without_changing_connections(seeded_server, make_page):
    page = make_page()
    page.clock.install()
    base = seeded_server.url
    state = page.request.put(base + "/api/_mock/social", data={
        "sender": {"networks": ["instagram", "tiktok"]},
    }).json()
    page.route("**/api/social/route", lambda route: route.fulfill(json=state))
    page.goto(base + "/#/destinations")
    panel = page.locator("#social-route")
    expect(panel).to_contain_text("Connected: the local sender is running and verified")
    badge = page.get_by_role("navigation", name="Account pages")
    before = badge.inner_text()
    expect(page.locator("[data-cooldown]")).to_have_count(0)

    now = page.evaluate("Date.now() / 1000")
    local = page.evaluate("""t => new Date(t * 1000).toLocaleString(undefined,
        { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' })""", now + 30)
    state["cooldowns"] = {"tiktok": now + 30, "instagram": now - 1, "youtube": now + 20}
    back = "() => window.dispatchEvent(new Event('focus'))"
    page.evaluate(back)  # only the cooldown changed
    notice = panel.locator('[data-cooldown="tiktok"]')
    expect(notice).to_contain_text("TikTok is still connected. Publishing is paused.")
    expect(notice).to_contain_text(f"Next check on {local} (local time)")
    expect(page.locator("#dest-tiktok [data-cooldown]")).to_have_text(notice.inner_text())
    expect(page.locator("[data-cooldown]")).to_have_count(2)
    assert badge.inner_text() == before

    state["cooldowns"] = {"instagram": now + 60, "tiktok": now + 30}
    page.evaluate(back)
    expect(panel.locator("[data-cooldown]")).to_have_count(2)
    page.clock.run_for(31000)
    expect(page.locator('[data-cooldown="tiktok"]')).to_have_count(0)
    expect(page.locator("#dest-instagram [data-cooldown]")).to_contain_text("Instagram is still connected")
    page.evaluate(back)  # even a cached response cannot bring back the elapsed time
    page.clock.run_for(31000)
    expect(page.locator("[data-cooldown]")).to_have_count(0)
    expect(panel).to_contain_text("Connected: the local sender is running and verified")
    assert badge.inner_text() == before
    assert not page.js_errors


def test_bad_or_inactive_sender_pauses_are_hidden(seeded_server, make_page):
    page = make_page()
    state = page.request.put(seeded_server.url + "/api/_mock/social", data={
        "sender": {"networks": ["instagram"], "owned": ["tiktok"]},
    }).json()
    future = page.evaluate("Date.now() / 1000 + 3600")
    state["cooldowns"] = {"instagram": {"reason": "private text"}, "tiktok": future}
    page.route("**/api/social/route", lambda route: route.fulfill(json=state))
    page.goto(seeded_server.url + "/#/destinations")
    expect(page.locator("#dest-tiktok [data-via]")).to_contain_text("not counted as connected")
    expect(page.locator("[data-cooldown]")).to_have_count(0)
    expect(page.locator("main")).not_to_contain_text("private text")
    assert not page.js_errors
