"""A clip whose files a cleanup removed: out of the working lists, truthful on its own page, and with nothing
left to press that would need the files. Synthetic clips on the mock API; the page clock is simulated."""

from __future__ import annotations

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.ui

REFUSED = "removed from this computer"


def remove(page, srv, cid, **body):
    """What a cleanup pass does to a clip, done behind the page's back."""
    return page.request.put(f"{srv.url}/api/_mock/clips/{cid}/removed", data=body).json()


def test_a_removed_clip_leaves_the_library_and_the_dashboard_and_is_found_under_its_own_state(seeded_server,
                                                                                               make_page):
    page = make_page()
    page.goto(seeded_server.url + "/#/clips")
    lib = page.locator("#clip-library")
    expect(lib.locator('a[href="#/clips/2"]')).to_be_visible()
    remove(page, seeded_server, 2)
    page.reload()
    expect(lib.locator('a[href="#/clips/3"]')).to_be_visible()
    expect(lib.locator('a[href="#/clips/2"]')).to_have_count(0)
    lib.get_by_label("Status").select_option(label="Files removed")
    expect(lib.locator("tbody tr")).to_have_count(1)
    expect(lib.locator("tbody tr")).to_contain_text("Files removed")
    expect(lib.locator('a[href="#/clips/2"]')).to_be_visible()
    lib.get_by_label("Status").select_option(label="Any status")
    expect(lib.locator('a[href="#/clips/2"]')).to_have_count(0)
    page.goto(seeded_server.url + "/#/")
    recent = page.locator("section").filter(has=page.get_by_role("heading", name="Recent clips"))
    expect(recent.locator('a[href="#/clips/3"]')).to_be_visible()
    expect(recent.locator('a[href="#/clips/2"]')).to_have_count(0)
    assert not page.js_errors


def test_the_page_of_a_removed_clip_says_what_happened_and_keeps_only_its_history(seeded_server, make_page):
    page = make_page()
    page.goto(seeded_server.url + "/#/clips")
    remove(page, seeded_server, 2, why="posted more than 7 days ago")
    page.goto(seeded_server.url + "/#/clips/2")               # an old link, a bookmark, a row in a stale list
    expect(page.locator(".title-row")).to_contain_text("Files removed")
    stage = page.locator("#clip-editor .stage")
    expect(stage).to_contain_text(REFUSED)
    expect(stage).to_contain_text("posted more than 7 days ago")
    expect(page.locator("#clip-editor video")).to_be_hidden()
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
