"""Channels shows whether chat reaches the app, apart from recording: receiving with the last message time,
waiting for the first message, and a quiet chat with its next step."""

import json
import time

from playwright.sync_api import expect

STEP = "Open the public webhook address from Sources > Kick in a browser."


def test_each_channel_says_whether_its_chat_arrives(seeded_server, make_page):
    page = make_page()
    chats = {
        1: {
            "state": "healthy",
            "detail": "receiving",
            "last_message_at": time.time() - 120,
            "action_needed": "",
        },
        2: {
            "state": "connecting",
            "detail": "subscribed; waiting for first webhook delivery",
            "last_message_at": None,
            "action_needed": "",
        },
        3: {
            "state": "connecting",
            "detail": "subscribed, but no chat has arrived in 20 min",
            "last_message_at": None,
            "action_needed": STEP,
        },
    }

    def add_chat(route):
        rows = json.loads(route.fetch().text())
        for c in rows:
            if c["id"] in chats:
                c["chat"] = chats[c["id"]]
        route.fulfill(json=rows)

    page.route("**/api/channels", add_chat)
    page.goto(seeded_server.url + "/#/channels")
    lines = page.locator("[data-chat]")
    expect(lines.nth(0)).to_have_text("Chat: receiving, last message 2 min ago")
    expect(lines.nth(1)).to_have_text("Chat: subscribed; waiting for first webhook delivery")
    expect(lines.nth(2)).to_contain_text("no chat has arrived in 20 min")
    expect(lines.nth(2)).to_contain_text(STEP)
    expect(page.locator("[data-chat]")).to_have_count(3)  # a channel without a chat reader shows no line
    assert not page.js_errors


def test_a_channel_says_when_its_own_format_does_not_match_the_live_category(seeded_server, make_page):
    page = make_page()

    def add_pin(route):
        rows = json.loads(route.fetch().text())
        rows[0].update(format_id="gta-vi", format_name="GTA VI", format_mismatch="Just Chatting")
        route.fulfill(json=rows)

    page.route("**/api/channels", add_pin)
    page.goto(seeded_server.url + "/#/channels")
    line = page.locator("[data-format-mismatch]")
    expect(line).to_have_text("Format GTA VI does not match the live category Just Chatting. "
                              "Clips are still judged as GTA VI.")
    expect(line).to_have_count(1)
    assert not page.js_errors
