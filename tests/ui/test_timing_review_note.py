"""The top-bar Notifications bell lists what needs a person (subtitle checks, posts not confirmed, clips
waiting for Post), each with what happened, why and a link to fix it; the clip page records the subtitle check
for the version shown. Opening either changes nothing. Mock API, synthetic data."""

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.ui
BEFORE, AFTER = "Notifications: 4 need attention", "Notifications: 3 need attention"  # the subtitle check


@pytest.mark.parametrize("width", [1280, 390])
def test_the_bell_counts_explains_and_links_and_only_the_check_clears_it(seeded_server, make_page, width):
    page = make_page(width=width)
    page.goto(seeded_server.url + "/#/dashboard")
    bell = page.locator("#review-bell")
    expect(bell).to_be_visible()
    expect(bell).to_have_attribute("aria-label", BEFORE)
    expect(bell.locator(".bell-count")).to_have_text("4")
    bell.click()
    panel = page.locator("#review-panel")
    expect(panel).to_be_visible()
    expect(bell).to_have_attribute("aria-expanded", "true")
    expect(panel.get_by_role("heading", name="Notifications")).to_be_visible()
    expect(panel).to_contain_text('Held before posting. At 12.3 s: "nice shot." heard 4 times.')
    expect(panel).to_contain_text("Posting not confirmed")
    expect(panel).to_contain_text("It is not known whether this clip reached YouTube Shorts.")
    expect(panel).to_contain_text("2 clips wait for you to press Post for YouTube Shorts.")
    expect(panel).not_to_contain_text("not posted")  # a post that could not be confirmed is not called that
    box, view = panel.bounding_box(), page.viewport_size
    assert box["x"] >= 0 and box["x"] + box["width"] <= view["width"] + 1  # fits the screen
    page.keyboard.press("Escape")
    expect(panel).to_be_hidden()
    expect(bell).to_be_focused()
    expect(bell).to_have_attribute("aria-label", BEFORE)  # opening changed nothing
    bell.click()
    panel.get_by_role("link", name="Check the subtitles").click()
    expect(page).to_have_url(seeded_server.url + "/#/clips/3")
    check = page.locator("#subtitle-check")
    expect(check).to_contain_text("These words may have been repeated by mistake")
    expect(check).to_contain_text("This clip is not posted, by any route, until you check it.")
    expect(check.get_by_role("button", name="Play from 11.3 s")).to_be_visible()
    # the decision recorded before the finding said qualified: the page shows the hold first
    expect(page.locator("#clip-editor")).to_contain_text("Held: the subtitles need a check before this clip")
    expect(check).to_contain_text("anything already waiting for you still needs Post")
    page.reload()
    expect(page.locator("#review-bell")).to_have_attribute("aria-label", BEFORE)
    page.get_by_role("button", name="Mark subtitles as checked").click()
    expect(page.locator("#review-bell")).to_have_attribute("aria-label", AFTER)  # only that one is resolved
    expect(page.locator("#review-bell .bell-count")).to_have_text("3")
    expect(page.locator("#clip-editor")).to_contain_text("Subtitles checked")
    page.reload()  # kept on the server
    expect(page.locator("#review-bell")).to_have_attribute("aria-label", AFTER)
    assert not page.js_errors


def test_a_check_for_a_version_that_changed_since_is_refused(seeded_server, make_page):
    page = make_page()
    page.goto(seeded_server.url + "/#/clips/3")
    expect(page.locator("#subtitle-check")).to_be_visible()
    # a token from a version that is no longer current (another tab, an edit, a new analysis)
    r = page.request.post(seeded_server.url + "/api/clips/3/subtitle-review/checked", data={"token": "stale"})
    assert r.status == 409 and "changed since you opened it" in r.text()
    page.reload()
    expect(page.locator("#review-bell")).to_have_attribute("aria-label", BEFORE)
    assert not page.js_errors


def test_a_list_that_fails_to_load_says_so_and_can_be_retried(seeded_server, make_page):
    page = make_page()
    page.route("**/api/attention", lambda route: route.fulfill(status=500, body="down"))
    page.goto(seeded_server.url + "/#/dashboard")
    page.locator("#review-bell").click()
    panel = page.locator("#review-panel")
    expect(panel.get_by_role("alert")).to_have_text("Could not load this list.")
    expect(panel).not_to_contain_text("Nothing needs")  # never claims nothing when it does not know
    page.unroute("**/api/attention")
    panel.get_by_role("button", name="Try again").click()
    expect(panel).to_contain_text('"nice shot." heard 4 times')
    expect(panel.get_by_role("alert")).to_have_count(0)


def test_an_unchanged_refresh_keeps_focus_on_the_link(seeded_server, make_page):
    page = make_page()
    page.goto(seeded_server.url + "/#/dashboard")
    page.locator("#review-bell").click()
    link = page.locator("#review-panel").get_by_role("link", name="Check the subtitles")
    link.focus()
    page.evaluate("() => window.dispatchEvent(new Event('lc:subtitle-review'))")  # same answer again
    page.wait_for_timeout(500)
    expect(link).to_be_focused()


def test_a_subtitle_that_does_not_fit_alone_holds_the_clip_and_says_why(tmp_path, monkeypatch, make_page):
    import mock_api

    import conftest

    seed = mock_api._seed_clips

    def fit_only():  # clip 3 held only because a subtitle does not fit inside the area platforms leave free
        clips, deliveries = seed()
        caps = clips[3]["captions"]
        caps.pop("asr", None)
        caps["en"]["fit"] = {"unfit": [{"start": 7.5, "phrase": "Wooooooooow"}], "at": 1.0}
        return clips, deliveries

    monkeypatch.setattr(mock_api, "_seed_clips", fit_only)
    srv = conftest._make_server(tmp_path, seed=True, state=conftest.DONE)
    try:
        page = make_page()
        page.goto(srv.url + "/#/dashboard")
        bell = page.locator("#review-bell")
        expect(bell).to_have_attribute("aria-label", BEFORE)
        bell.click()
        panel = page.locator("#review-panel")
        why = 'At 7.5 s: "Wooooooooow" does not fit inside the area platforms leave free.'
        expect(panel).to_contain_text(why)
        expect(panel).to_contain_text("A subtitle would sit under the buttons or caption a platform adds.")
        panel.get_by_role("link", name="Check the subtitles").click()
        check = page.locator("#subtitle-check")
        expect(check).to_contain_text("does not fit inside the area platforms leave free (shorten it)")
        expect(check.get_by_role("button", name="Play from 6.5 s")).to_be_visible()
        page.get_by_role("button", name="Mark subtitles as checked").click()
        expect(page.locator("#review-bell")).to_have_attribute("aria-label", AFTER)
        assert not page.js_errors
    finally:
        srv.stop()


def test_the_panel_closes_when_the_pointer_leaves_both_but_not_under_the_keyboard(seeded_server, make_page):
    page = make_page(reduced_motion=False)
    page.goto(seeded_server.url + "/#/dashboard")
    bell, panel = page.locator("#review-bell"), page.locator("#review-panel")
    expect(bell).to_have_attribute("aria-label", BEFORE)
    bell.click()
    expect(panel).to_be_visible()
    expect(bell).to_have_attribute("aria-expanded", "true")
    box = panel.bounding_box()
    page.mouse.move(box["x"] + 20, box["y"] + 20)  # across the gap into the panel: stays open
    page.wait_for_timeout(600)
    expect(panel).to_be_visible()
    page.mouse.move(5, 400)  # away from both: closes after a short moment
    expect(panel).to_be_hidden()
    expect(bell).to_have_attribute("aria-expanded", "false")
    expect(bell).to_be_focused()  # focus never vanishes with the panel
    bell.focus()
    page.keyboard.press("Enter")  # keyboard user
    expect(panel).to_be_visible()
    page.keyboard.press("Tab")
    page.mouse.move(5, 600)  # the pointer wandering off does not close it under the keyboard
    page.wait_for_timeout(800)
    expect(panel).to_be_visible()
    page.keyboard.press("Escape")
    expect(panel).to_be_hidden()
    expect(bell).to_be_focused()
    assert not page.js_errors


def test_focus_leaving_the_bell_and_panel_closes_it(seeded_server, make_page):
    page = make_page()
    page.goto(seeded_server.url + "/#/dashboard")
    bell, panel = page.locator("#review-bell"), page.locator("#review-panel")
    bell.click()
    expect(panel).to_be_visible()
    links = panel.get_by_role("link")
    links.last.focus()
    page.keyboard.press("Tab")  # out of the panel
    expect(panel).to_be_hidden()
    assert not page.js_errors


def test_the_bell_answers_a_click_while_the_first_page_is_still_loading(seeded_server, make_page):
    page = make_page()
    held = []
    page.route("**/api/channels", lambda route: held.append(route))  # the dashboard's data: not answered yet
    with page.expect_request("**/api/channels"):  # the bell may be ready before the page has asked
        page.goto(seeded_server.url + "/#/dashboard", wait_until="domcontentloaded")
    bell, panel = page.locator("#review-bell"), page.locator("#review-panel")
    page.wait_for_function("document.querySelector('#review-bell .bell-count').hidden === false")
    assert held  # the first page is still waiting for its data
    bell.click()
    expect(panel).to_be_visible()
    expect(bell).to_have_attribute("aria-expanded", "true")
    for route in held:
        route.continue_()  # the page finishes rendering: the open panel stays
    page.unroute("**/api/channels")
    page.wait_for_timeout(500)
    expect(panel).to_be_visible()
    assert not page.js_errors


def test_the_bell_is_disabled_until_it_can_answer_and_never_claims_nothing_when_it_could_not_load(
    seeded_server, make_page
):
    page = make_page()
    held = []
    page.route("**/api/update/check", lambda route: held.append(route))  # the startup update check waits
    page.goto(seeded_server.url + "/#/dashboard", wait_until="domcontentloaded")
    bell = page.locator("#review-bell")
    expect(bell).to_be_disabled()
    expect(bell).to_have_attribute("aria-label", "Notifications: loading")
    page.wait_for_timeout(300)
    assert held  # no other request before the update check: the bell waits for it
    for route in held:
        route.continue_()
    page.unroute("**/api/update/check")
    expect(bell).to_be_enabled()

    other = make_page()
    later = []
    other.route("**/api/app-state/setup.completed", lambda route: later.append(route))  # a slow answer
    other.goto(seeded_server.url + "/#/dashboard", wait_until="domcontentloaded")
    obell, opanel = other.locator("#review-bell"), other.locator("#review-panel")
    expect(obell).to_be_enabled()
    obell.click()  # while setup state is still unanswered
    expect(opanel).to_be_visible()
    for route in later:
        route.continue_()

    failing = make_page()
    failing.route("**/api/attention", lambda route: route.fulfill(status=500, body="down"))
    failing.goto(seeded_server.url + "/#/dashboard")
    expect(failing.locator("#review-bell")).to_have_attribute("aria-label", "Notifications: could not load")
    assert not page.js_errors and not other.js_errors and not failing.js_errors
