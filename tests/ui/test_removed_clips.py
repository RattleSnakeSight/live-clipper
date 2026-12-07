"""A clip whose files a cleanup removed: out of the library and the dashboard without a reload, truthful on
its own page, and with nothing left to press that would need the files. Synthetic clips on the mock API; the
page clock is simulated, so "the page looks again" costs no waiting."""

from __future__ import annotations

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.ui

REFUSED = "removed from this computer"


def remove(page, srv, cid, **body):
    """What a cleanup pass does to a clip, done behind the page's back."""
    return page.request.put(f"{srv.url}/api/_mock/clips/{cid}/removed", data=body).json()


def test_an_open_library_drops_a_removed_clip_by_itself_and_keeps_filter_and_focus(seeded_server, make_page):
    page = make_page()
    page.clock.install()
    page.goto(seeded_server.url + "/#/clips")
    lib = page.locator("#clip-library")
    lib.get_by_label("Channel").select_option("3")            # clips 2 and 5 are on this channel
    expect(lib.locator("tbody tr")).to_have_count(2)
    other = lib.locator('a[href="#/clips/5"]')
    other.focus()
    remove(page, seeded_server, 2)                             # the automatic cleanup, with the page open
    page.clock.run_for(9000)
    expect(lib.locator('a[href="#/clips/2"]')).to_have_count(0)
    expect(lib.locator("tbody tr")).to_have_count(1)
    expect(lib.get_by_label("Channel")).to_have_value("3")     # the filter the user chose is still set
    expect(other).to_be_focused()                              # and the keyboard is where it was
    expect(lib.get_by_label("Status").locator("option", has_text="Files removed")).to_have_count(0)
    lib.get_by_label("Channel").select_option("")
    expect(lib.locator('a[href="#/clips/3"]')).to_be_visible()
    expect(lib.locator('a[href="#/clips/2"]')).to_have_count(0)    # under no filter is a removed clip offered
    page.goto(seeded_server.url + "/#/")
    recent = page.locator("section").filter(has=page.get_by_role("heading", name="Recent clips"))
    expect(recent.locator('a[href="#/clips/3"]')).to_be_visible()
    expect(recent.locator('a[href="#/clips/2"]')).to_have_count(0)
    assert not page.js_errors


@pytest.mark.parametrize("how, says, never", [
    ("deleted", "removed from this computer on", "not found"),
    ("found", "are no longer on this computer", "computer on "),   # found gone later: no date is known
    ("missing", "were not found in the storage folder", "removed from this computer"),
])
def test_the_page_of_a_removed_clip_says_what_is_known_and_keeps_only_its_history(seeded_server, make_page,
                                                                                 how, says, never):
    page = make_page()
    page.goto(seeded_server.url + "/#/clips")
    remove(page, seeded_server, 2, how=how)
    page.goto(seeded_server.url + "/#/clips/2")               # an old link, a bookmark, a row in a stale list
    expect(page.locator(".title-row")).to_contain_text("Files removed")
    stage = page.locator("#clip-editor .stage")
    expect(stage).to_contain_text(says)
    expect(stage).not_to_contain_text(never)
    if how == "deleted":
        expect(stage).to_contain_text("posted more than 7 days ago")
    expect(page.locator("#clip-editor .stage video")).to_be_hidden()
    expect(page.locator("#clip-framing")).to_be_hidden()               # no private preview or download either
    for name in ("Render again", "Post anyway", "Approve", "Reject"):
        expect(page.get_by_role("button", name=name, exact=True)).to_be_hidden()
    expect(page.get_by_text("Also post to:")).to_have_count(0)
    history = page.locator("section").filter(has=page.get_by_role("heading", name="Where it was posted"))
    expect(history.locator("tbody tr")).to_have_count(1)        # the record of the post is still there
    expect(history).to_contain_text("Posted")
    expect(page.locator("#clip-editor [data-key^=retry-], #clip-editor [data-key^=cancel-]")).to_have_count(0)
    assert not page.js_errors


def test_a_clip_removed_while_its_page_is_open_refuses_a_press_then_loses_its_buttons(seeded_server,
                                                                                      make_page):
    page = make_page()
    page.clock.install()
    page.goto(seeded_server.url + "/#/clips/2")
    render = page.get_by_role("button", name="Render again")
    expect(render).to_be_visible()
    remove(page, seeded_server, 2)                            # its keep time ended while the page stood open
    page.get_by_role("button", name="Post anyway").click()      # pressed before the page looked again
    expect(page.locator("#toasts")).to_contain_text(REFUSED)
    page.clock.run_for(9000)                                    # the page looks again by itself
    expect(render).to_be_hidden()
    expect(page.get_by_role("button", name="Post anyway")).to_be_hidden()
    expect(page.locator(".title-row")).to_contain_text("Files removed")
    expect(page.locator("#clip-editor .stage")).to_contain_text(REFUSED)
    assert not page.js_errors


def test_an_older_answer_that_arrives_late_cannot_bring_a_removed_clip_back(seeded_server, make_page):
    page = make_page()
    page.clock.install()
    gets, held = [], []

    def clip_get(route):
        gets.append(route)
        if len(gets) == 3:                                     # the first regular look: answered now, while
            held.append((route, route.fetch()))  # the clip still has its files, delivered much later
        else:
            route.continue_()

    page.route("**/api/clips/2", clip_get)
    page.goto(seeded_server.url + "/#/clips/2")
    history = page.locator("section").filter(has=page.get_by_role("heading", name="Where it was posted"))
    expect(history.locator("tbody tr")).to_have_count(1)  # the page has loaded and looks again by itself
    page.clock.run_for(8500)
    for _ in range(50):                                         # that look's request is on its way
        if held:
            break
        page.wait_for_timeout(100)
    assert held
    expect(page.get_by_role("button", name="Render again")).to_be_visible()
    remove(page, seeded_server, 2)
    page.clock.run_for(8500)                                    # the next look finds the files removed
    expect(page.locator(".title-row")).to_contain_text("Files removed")
    held[0][0].fulfill(response=held[0][1])                     # and only now the older answer comes in
    page.wait_for_timeout(500)
    expect(page.locator(".title-row")).to_contain_text("Files removed")
    expect(page.get_by_role("button", name="Render again")).to_be_hidden()
    expect(page.get_by_role("button", name="Post anyway")).to_be_hidden()
    assert not page.js_errors
