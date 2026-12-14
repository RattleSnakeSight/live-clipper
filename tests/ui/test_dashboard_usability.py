"""Navigation, narrow layouts and partial failures on the disposable dashboard."""

import pytest
from playwright.sync_api import expect
from test_layout import CONTROLS, UNDER_44

pytestmark = pytest.mark.ui


def test_landscape_touch_controls_fit_even_with_the_desktop_sidebar(seeded_server, browser):
    context = browser.new_context(viewport={"width": 844, "height": 390}, has_touch=True)
    try:
        page = context.new_page()
        page.goto(seeded_server.url + "/#/formats")
        expect(page.locator("#rule-list-panel").get_by_role("button", name="Edit").first).to_be_visible()
        assert not page.evaluate(UNDER_44, CONTROLS)
    finally:
        context.close()


@pytest.mark.parametrize(("width", "theme"), [(360, "dark"), (640, "light")])
def test_phone_menu_and_skip_link_keep_the_current_page(seeded_server, make_page, width, theme):
    page = make_page(width=width, height=740)
    page.emulate_media(color_scheme=theme)
    url = seeded_server.url + "/#/settings"
    page.goto(url)
    expect(page.locator("#settings-appearance")).to_be_visible()
    menu = page.locator("#menu-btn")
    sidebar = page.locator("#sidebar")
    current = sidebar.get_by_role("link", name="Settings")
    menu.press("Enter")
    expect(current).to_be_focused()
    expect(current).to_be_in_viewport()
    expect(menu).to_have_attribute("aria-expanded", "true")
    page.keyboard.press("Escape")
    expect(sidebar).to_be_hidden()
    expect(menu).to_be_focused()
    menu.click()
    current.click()
    expect(sidebar).to_be_hidden()
    page.locator(".skip").press("Enter")
    expect(page.locator("main")).to_be_focused()
    expect(page).to_have_url(url)
    menu.click()
    page.set_viewport_size({"width": 1024, "height": 740})
    expect(menu).to_have_attribute("aria-expanded", "false")
    page.set_viewport_size({"width": width, "height": 740})
    expect(sidebar).to_be_hidden()
    assert not page.js_errors


def test_dashboard_counts_posts_and_explains_connection_failures(seeded_server, make_page):
    page = make_page(width=390)
    page.goto(seeded_server.url + "/#/dashboard")
    expect(page.locator("#attention")).to_contain_text("2 clips waiting for you to post")
    expect(page.locator("#rail")).to_contain_text("4 posts waiting")
    card = page.locator("#channel-cards article").first
    expect(card).to_contain_text("Kick rejected the connection")
    expect(card).to_contain_text("Kick · Direct stream checks")
    expect(card.get_by_text("Status from the stream probe", exact=False)).to_be_hidden()
    card.get_by_role("button", name="Details").click()
    expect(card.get_by_text("Status from the stream probe", exact=False)).to_be_visible()
    expect(card.get_by_text("credentials rejected", exact=False)).to_be_visible()
    card.get_by_role("link", name="Fix this").click()
    expect(page.locator("#src-kick")).to_be_focused()
    assert not page.js_errors


def test_failed_queue_does_not_claim_it_is_empty(seeded_server, make_page):
    page = make_page()
    page.route("**/api/publish/deliveries?status=held", lambda route: route.fulfill(status=503))
    page.goto(seeded_server.url + "/#/clips")
    queue = page.locator("#review-queue")
    expect(queue.get_by_role("alert")).to_contain_text("Could not load")
    expect(queue).not_to_contain_text("Nothing is waiting")
    expect(page.locator("#clip-library tbody")).to_be_visible()
    page.unroute("**/api/publish/deliveries?status=held")
    queue.get_by_role("button", name="Try again").click()
    expect(queue.get_by_role("alert")).to_have_count(0)
    row = queue.locator("li").first
    expect(row.get_by_role("button", name="Post to Test destination")).to_be_visible()
    expect(row).to_contain_text("Test destination does not publish")
    assert not page.js_errors


def test_library_retry_keeps_the_filter_and_recovers_existing_results(seeded_server, make_page):
    page = make_page()
    page.goto(seeded_server.url + "/#/clips")
    library = page.locator("#clip-library")
    query = library.get_by_label("Name or title contains")
    query.fill("streamer_beta")
    apply = library.get_by_role("button", name="Filter")
    apply.click()
    expect(library.locator("tbody")).not_to_contain_text("streamer_alpha")
    page.route("**/api/clips?*", lambda route: route.fulfill(status=503))
    apply.click()
    expect(library.get_by_role("alert")).to_contain_text("Could not load")
    expect(query).to_have_value("streamer_beta")
    page.unroute("**/api/clips?*")
    apply.click()
    expect(library.locator("tbody")).to_contain_text("streamer_beta")
    expect(library.locator("tbody")).not_to_contain_text("streamer_alpha")
    assert not page.js_errors


def test_rejected_connection_is_not_counted_as_working(seeded_server, make_page):
    page = make_page(width=320)

    def rejected(route):
        rows = route.fetch().json()
        twitch = next(s for s in rows if s["platform"] == "twitch")
        twitch["live_status"].update(detail="Access denied", fix="Reconnect Twitch")
        route.fulfill(json=rows)

    page.route("**/api/sources", rejected)
    page.goto(seeded_server.url + "/#/sources")
    expect(page.locator("#source-twitch header")).to_contain_text("Needs attention")
    expect(page.locator("#source-twitch .rows li").first).to_contain_text("Needs attention")
    expect(page.locator(".intents a").first).to_contain_text("1 needs attention")
    expect(page.locator(".intents a").first).not_to_contain_text("1 of 3 connected")
    assert not page.js_errors


def test_small_phone_connection_options_fit_when_expanded(seeded_server, make_page):
    page = make_page(width=320, height=680)
    for route in ("destinations", "sources"):
        page.goto(f"{seeded_server.url}/#/{route}")
        expect(page.locator("main h1")).to_have_text(route.title(), timeout=15000)
        expect(page.locator("main .connect").first).to_be_visible(timeout=15000)
        page.evaluate("document.querySelectorAll('main details').forEach(d => { d.open = true; })")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        clipped = page.locator("main .choice, main .intent, main code").evaluate_all(
            "els => els.filter(e => e.clientWidth && e.scrollWidth > e.clientWidth + 1).length"
        )
        assert not clipped, route
    assert not page.js_errors


@pytest.mark.parametrize("route", ["formats/gta-vi", "presets/default"])
def test_editor_invalid_json_keeps_keyboard_on_selected_tab(seeded_server, make_page, route):
    page = make_page(width=390)
    page.goto(f"{seeded_server.url}/#/{route}")
    page.get_by_role("tab", name="Form").press("ArrowRight")
    raw = page.get_by_role("tab", name="JSON")
    expect(raw).to_be_focused()
    page.locator("#doc-json").fill("{")
    raw.press("ArrowLeft")
    expect(raw).to_be_focused()
    expect(raw).to_have_attribute("aria-selected", "true")
    expect(page.locator("#doc-json")).to_have_value("{")
    expect(page.locator("#doc-json")).to_have_attribute("aria-invalid", "true")
    assert not page.js_errors


def test_unknown_chat_health_does_not_hide_that_recording_continues(seeded_server, make_page):
    page = make_page(width=360)

    def no_chat(route):
        rows = route.fetch().json()
        rows[0]["chat"] = {"state": "unavailable", "detail": "Access denied",
                           "action_needed": "Reconnect Twitch on Sources"}
        route.fulfill(json=rows)

    page.route("**/api/channels", no_chat)
    page.goto(seeded_server.url + "/#/channels")
    channel = page.locator("#channel-list li").first
    expect(channel.locator("[data-chat]")).to_contain_text("Chat unavailable")
    expect(channel).to_contain_text("Reconnect Twitch on Sources")
    expect(channel.locator(".pill")).to_have_text("Recording")
    assert channel.bounding_box()["y"] < page.viewport_size["height"]
    assert not page.js_errors


def test_settings_jump_and_phone_help_go_to_the_selected_content(seeded_server, make_page):
    page = make_page(width=390, height=720)
    page.goto(seeded_server.url + "/#/settings")
    page.get_by_label("Go to section").select_option("settings-notify")
    heading = page.locator("#settings-notify h2")
    expect(heading).to_be_focused()
    assert 56 <= heading.bounding_box()["y"] < 180
    page.goto(seeded_server.url + "/#/guide")
    page.get_by_role("navigation", name="Help pages").get_by_role("link", name="Monitoring streams").click()
    article = page.locator("#guide-main article h2").first
    expect(article).to_be_focused()
    expect(article).to_be_in_viewport()
    assert not page.js_errors


def test_theme_selection_keeps_keyboard_focus_while_saving(seeded_server, make_page):
    page = make_page(width=390)
    page.goto(seeded_server.url + "/#/settings")
    expect(page.locator("#settings-help")).to_be_visible()
    panel = page.locator("#settings-appearance")
    panel.get_by_label("Automatic").press("ArrowRight")
    expect(page.locator("html")).to_have_attribute("data-theme", "dark")
    expect(panel.get_by_label("Dark")).to_be_focused()
    page.keyboard.press("ArrowRight")
    expect(page.locator("html")).to_have_attribute("data-theme", "light")
    expect(panel.get_by_label("Light")).to_be_focused()
    assert not page.js_errors


def test_status_refresh_recovers_without_pretending_old_data_is_current(seeded_server, make_page):
    page = make_page()
    page.goto(seeded_server.url + "/#/status")
    expect(page.locator("#st-health")).to_be_visible()
    page.route("**/api/diagnostics", lambda route: route.fulfill(status=503))
    refresh = page.get_by_role("button", name="Refresh")
    refresh.click()
    alert = page.locator("main").get_by_role("alert")
    expect(alert).to_contain_text("The last status")
    expect(page.locator("#st-health")).to_be_visible()
    page.unroute("**/api/diagnostics")
    refresh.click()
    expect(alert).to_be_hidden()
    assert not page.js_errors
