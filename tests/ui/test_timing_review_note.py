"""The top-bar bell lists clips whose subtitles need a look before posting; the clip page explains what to do
and records the check for the version shown. Opening either changes nothing. Mock API, synthetic data."""

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.ui


@pytest.mark.parametrize("width", [1280, 390])
def test_the_bell_counts_explains_and_links_and_only_the_check_clears_it(seeded_server, make_page, width):
    page = make_page(width=width)
    page.goto(seeded_server.url + "/#/dashboard")
    bell = page.locator("#review-bell")
    expect(bell).to_be_visible()
    expect(bell).to_have_attribute("aria-label", "Subtitle checks: 1 to do")
    expect(bell.locator(".bell-count")).to_have_text("1")
    bell.click()
    panel = page.locator("#review-panel")
    expect(panel).to_be_visible()
    expect(bell).to_have_attribute("aria-expanded", "true")
    expect(panel).to_contain_text('At 12.3 s: "nice shot." heard 4 times.')
    expect(panel).to_contain_text("it is not posted until you do.")
    box, view = panel.bounding_box(), page.viewport_size
    assert box["x"] >= 0 and box["x"] + box["width"] <= view["width"] + 1  # fits the screen
    page.keyboard.press("Escape")
    expect(panel).to_be_hidden()
    expect(bell).to_be_focused()
    expect(bell).to_have_attribute("aria-label", "Subtitle checks: 1 to do")  # opening changed nothing
    bell.click()
    panel.get_by_role("link", name="Open clip").click()
    expect(page).to_have_url(seeded_server.url + "/#/clips/3")
    check = page.locator("#subtitle-check")
    expect(check).to_contain_text("These words may have been repeated by mistake")
    expect(check).to_contain_text("This clip is not posted, by any route, until you check it.")
    expect(check.get_by_role("button", name="Play from 11.3 s")).to_be_visible()
    # the decision recorded before the finding said qualified: the page shows the hold first
    expect(page.locator("#clip-editor")).to_contain_text("Held: the subtitles need a check before this clip")
    expect(check).to_contain_text("anything already waiting for you still needs Post")
    page.reload()
    expect(page.locator("#review-bell")).to_have_attribute("aria-label", "Subtitle checks: 1 to do")
    page.get_by_role("button", name="Mark subtitles as checked").click()
    expect(page.locator("#review-bell")).to_have_attribute("aria-label", "Subtitle checks: nothing to do")
    expect(page.locator("#review-bell .bell-count")).to_be_hidden()
    expect(page.locator("#clip-editor")).to_contain_text("Subtitles checked")
    page.reload()  # kept on the server
    expect(page.locator("#review-bell")).to_have_attribute("aria-label", "Subtitle checks: nothing to do")
    assert not page.js_errors


def test_a_check_for_a_version_that_changed_since_is_refused(seeded_server, make_page):
    page = make_page()
    page.goto(seeded_server.url + "/#/clips/3")
    expect(page.locator("#subtitle-check")).to_be_visible()
    # a token from a version that is no longer current (another tab, an edit, a new analysis)
    r = page.request.post(seeded_server.url + "/api/clips/3/subtitle-review/checked", data={"token": "stale"})
    assert r.status == 409 and "changed since you opened it" in r.text()
    page.reload()
    expect(page.locator("#review-bell")).to_have_attribute("aria-label", "Subtitle checks: 1 to do")
    assert not page.js_errors


def test_a_list_that_fails_to_load_says_so_and_can_be_retried(seeded_server, make_page):
    page = make_page()
    page.route("**/api/subtitle-review", lambda route: route.fulfill(status=500, body="down"))
    page.goto(seeded_server.url + "/#/dashboard")
    page.locator("#review-bell").click()
    panel = page.locator("#review-panel")
    expect(panel.get_by_role("alert")).to_have_text("Could not load this list.")
    expect(panel).not_to_contain_text("Nothing to check")  # never claims nothing when it does not know
    page.unroute("**/api/subtitle-review")
    panel.get_by_role("button", name="Try again").click()
    expect(panel).to_contain_text('"nice shot." heard 4 times')
    expect(panel.get_by_role("alert")).to_have_count(0)


def test_an_unchanged_refresh_keeps_focus_on_the_link(seeded_server, make_page):
    page = make_page()
    page.goto(seeded_server.url + "/#/dashboard")
    page.locator("#review-bell").click()
    link = page.locator("#review-panel").get_by_role("link", name="Open clip")
    link.focus()
    page.evaluate("() => window.dispatchEvent(new Event('lc:subtitle-review'))")  # same answer again
    page.wait_for_timeout(500)
    expect(link).to_be_focused()


def test_a_subtitle_that_does_not_fit_alone_holds_the_clip_and_says_why(tmp_path, monkeypatch, make_page):
    import conftest
    import mock_api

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
        expect(bell).to_have_attribute("aria-label", "Subtitle checks: 1 to do")
        bell.click()
        panel = page.locator("#review-panel")
        why = 'At 7.5 s: "Wooooooooow" does not fit inside the area platforms leave free.'
        expect(panel).to_contain_text(why)
        panel.get_by_role("link", name="Open clip").click()
        check = page.locator("#subtitle-check")
        expect(check).to_contain_text("does not fit inside the area platforms leave free (shorten it)")
        expect(check.get_by_role("button", name="Play from 6.5 s")).to_be_visible()
        page.get_by_role("button", name="Mark subtitles as checked").click()
        expect(page.locator("#review-bell")).to_have_attribute("aria-label", "Subtitle checks: nothing to do")
        assert not page.js_errors
    finally:
        srv.stop()
