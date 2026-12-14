"""Channels: the switch that chooses each new clip's format from the stream's game is off by default, saves
the ticked games, and the clip page says how a clip's format was chosen. Mock API, synthetic data."""

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.ui


def test_the_game_routing_switch_starts_on_and_saves_the_ticked_games(seeded_server, make_page):
    page = make_page()
    page.goto(seeded_server.url + "/#/channels")
    panel = page.locator("#routing")
    expect(panel.get_by_role("heading", name="Choose the format from the stream's game")).to_be_visible()
    switch = panel.get_by_role("switch", name="Use the game in the live category")
    expect(switch).to_be_checked()                       # a fresh install follows the live content
    expect(panel.get_by_label("GTA VI")).to_be_checked()
    expect(panel).to_contain_text("A format locked on a channel's Edit page comes first.")
    for name in ("GTA VI", "Marvel Rivals", "Rainbow Six Siege", "League of Legends", "Just Chatting"):
        panel.get_by_label(name).uncheck()
    panel.get_by_role("button", name="Save").click()
    expect(panel.get_by_role("status")).to_have_text("Saved. New clips use 1 ticked game.")
    page.reload()
    expect(page.locator("#routing").get_by_role("switch")).to_be_checked()
    expect(page.locator("#routing").get_by_label("Fortnite")).to_be_checked()
    expect(page.locator("#routing").get_by_label("GTA VI")).not_to_be_checked()
    assert not page.js_errors


def test_a_clip_held_by_routing_says_why_on_its_page(tmp_path, monkeypatch, make_page):
    import mock_api

    import conftest

    seed = mock_api._seed_clips

    def held():
        clips, deliveries = seed()
        clips[1]["trigger"]["routing"] = {
            "by": "category",
            "held": "no chosen format matches the live category 'Just Chatting'",
            "format_id": "unrouted",
            "category": "Just Chatting",
        }
        clips[2]["trigger"]["routing"] = {"by": "category", "format_id": "fortnite", "category": "Fortnite"}
        return clips, deliveries

    monkeypatch.setattr(mock_api, "_seed_clips", held)
    srv = conftest._make_server(tmp_path, seed=True, state=conftest.DONE)
    try:
        page = make_page()
        page.goto(srv.url + "/#/clips/1")
        expect(page.locator("#clip-editor")).to_contain_text(
            "Held: the game could not be chosen automatically (no chosen format matches the live category "
            "'Just Chatting')."
        )
        page.goto(srv.url + "/#/clips/2")
        expect(page.locator("#clip-editor")).to_contain_text(
            'Format: fortnite, chosen from the live category "Fortnite".'
        )
        assert not page.js_errors
    finally:
        srv.stop()
