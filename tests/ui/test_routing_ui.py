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



def test_the_formats_page_marks_every_format_in_use_and_the_preview_follows_the_category(
    seeded_server, make_page
):
    page = make_page()
    page.goto(seeded_server.url + "/#/channels")              # leave one game out, the choice stays on
    panel = page.locator("#routing")
    panel.get_by_label("League of Legends").uncheck()
    panel.get_by_role("button", name="Save").click()
    expect(panel.get_by_role("status")).to_have_text("Saved. New clips use 5 ticked games.")

    page.goto(seeded_server.url + "/#/formats")
    box = page.locator("#format-list")
    expect(box).to_contain_text("Each new clip gets its format automatically from the stream's live category")
    expect(box).to_contain_text("whether that is a game or Just Chatting")
    for name in ("GTA VI", "Fortnite", "Marvel Rivals", "Rainbow Six Siege", "Just Chatting"):
        row = box.locator("li").filter(has_text=name)   # every format in use is marked the same way
        expect(row.get_by_text("Automatic", exact=True)).to_be_visible()
    league = box.locator("li").filter(has_text="League of Legends")
    expect(league.get_by_text("Left out", exact=True)).to_be_visible()
    expect(box.get_by_text("Active", exact=True)).to_have_count(0)      # no format is singled out
    expect(box.get_by_role("button", name="Make active")).to_have_count(0)
    expect(box.get_by_role("alert")).to_have_count(0)

    tool = page.locator("#preview-tool")
    show = tool.get_by_role("button", name="Show effective settings")
    tool.get_by_label("Category or game").fill("Fortnite")
    show.click()
    expect(tool).to_contain_text('Format: fortnite, chosen from the live category "Fortnite".')
    tool.get_by_label("Category or game").fill("Just Chatting")
    show.click()
    expect(tool).to_contain_text('Format: just-chatting, chosen from the live category "Just Chatting".')
    tool.get_by_label("Category or game").fill("Chess")
    show.click()
    expect(tool).to_contain_text("Held for review: no chosen format matches the live category 'Chess'.")
    expect(tool).to_contain_text("Its picture uses the just-chatting preset, which keeps a board whole.")
    tool.get_by_label("Category or game").fill("League of Legends")
    show.click()
    expect(tool).to_contain_text("is League of Legends, which is not chosen for routing")
    tool.get_by_label("Format").select_option("marvel-rivals")  # a format picked here is a what-if
    show.click()
    expect(tool).to_contain_text("Format: marvel-rivals.")

    page.goto(seeded_server.url + "/#/channels")              # turned off on purpose
    page.locator("#routing").get_by_role("switch").uncheck()
    page.locator("#routing").get_by_role("button", name="Save").click()
    expect(page.locator("#routing").get_by_role("status")).to_contain_text("Saved. Off:")
    page.goto(seeded_server.url + "/#/formats")
    box = page.locator("#format-list")
    expect(box).to_contain_text("The active format applies to channels that do not pick one.")
    expect(box.locator("li").filter(has_text="GTA VI").get_by_text("Active", exact=True)).to_be_visible()
    expect(box.get_by_role("button", name="Make active").first).to_be_visible()
    expect(box.get_by_text("Automatic", exact=True)).to_have_count(0)
    tool = page.locator("#preview-tool")
    tool.get_by_label("Category or game").fill("Fortnite")
    tool.get_by_role("button", name="Show effective settings").click()
    expect(tool).to_contain_text("Format: gta-vi.")
    assert not page.js_errors


def test_a_choice_that_cannot_be_loaded_is_said_so_and_never_shown_as_off(seeded_server, make_page):
    page = make_page()
    page.route("**/api/formats/routing", lambda route: route.abort())
    page.goto(seeded_server.url + "/#/formats")
    box = page.locator("#format-list")
    expect(box.get_by_role("alert")).to_contain_text("Could not check how formats are chosen for new clips")
    expect(box.locator("li").filter(has_text="GTA VI")).to_be_visible()     # the list itself still loads
    expect(box.get_by_text("Active", exact=True)).to_have_count(0)          # not shown as if it were off
    expect(box.get_by_role("button", name="Make active")).to_have_count(0)
    expect(box.get_by_text("Automatic", exact=True)).to_have_count(0)
    page.unroute("**/api/formats/routing")
    box.get_by_role("button", name="Try again").click()
    expect(box.locator("li").filter(has_text="GTA VI").get_by_text("Automatic", exact=True)).to_be_visible()
    expect(box.get_by_role("alert")).to_have_count(0)
