"""Clean up now in Settings deletes only what the customer confirmed in the dialog.

Synthetic clips and the mock API exercise the same preview and confirmation contract as maintenance.py.
Between preview and confirmation the fixture can change a clip, add a hold, expire the plan or restart.
"""

from __future__ import annotations

import json
import re

import pytest
from playwright.sync_api import expect

from conftest import DONE, MockServer

pytestmark = pytest.mark.ui

MB = 1048576


@pytest.fixture
def server(tmp_path):
    (tmp_path / "state.json").write_text(json.dumps(DONE))
    srv = MockServer(tmp_path / "state.json", seed=False)
    srv.start()
    yield srv
    srv.stop()


def open_dialog(make_page, srv, **before):
    """Open the cleanup confirmation and capture its requests. Apply `before` before the preview."""
    page = make_page()
    posted = []
    page.on("request", lambda r: posted.append(json.loads(r.post_data or "{}"))
            if r.method == "POST" and r.url.endswith("/api/storage/cleanup") else None)
    page.goto(f"{srv.url}/#/settings")
    expect(page.locator("main h1")).to_be_visible()
    if before:
        mock(page, srv, **before)
    page.get_by_role("button", name="Clean up now").click()
    dialog = page.get_by_role("dialog")
    expect(dialog).to_contain_text("2 fully posted clips")
    expect(dialog).to_contain_text("Only these are deleted")
    return page, dialog, posted


def mock(page, srv, **change):
    return page.request.put(srv.url + "/api/_mock/cleanup", data=change).json()


def left(page, srv):
    return sorted(i["path"] for i in page.request.get(srv.url + "/api/_mock/cleanup").json()["items"])


def used(page):
    return page.locator("#settings-storage dl dd").nth(1)


def test_only_the_confirmed_items_are_deleted_and_the_figures_refresh(server, make_page):
    big = {"action": "delete_clip", "path": "clips/105", "clip_id": "105", "bytes": 3072 * MB,
           "reason": "you asked to clean up: rejected"}
    page, dialog, posted = open_dialog(make_page, server, add=[big])
    expect(dialog).to_contain_text("2 rejected clips")
    expect(used(page)).to_contain_text("38 GB of")
    mock(page, server, change=["clips/102"],                     # changed since the preview
         add=[{"action": "delete_clip", "path": "clips/104", "clip_id": "104", "bytes": 70 * MB,
               "reason": "you asked to clean up: posted"}])        # appeared since the preview
    dialog.get_by_role("button", name="Delete these files").click()
    said = page.locator("#settings-storage [role=status]").filter(has_text="Freed")
    expect(said).to_contain_text("Freed 3.3 GB: 1 fully posted clip (90 MB)")
    expect(said).to_contain_text("2 rejected clips")
    expect(said).to_contain_text("left in place: it changed since the preview")
    expect(said).to_contain_text("1 item that appeared after your preview was not part of what you confirmed")
    assert left(page, server) == ["clips/102", "clips/104"]
    expect(used(page)).to_contain_text("35 GB of")                # drawn again from GET /storage
    preview, confirm = posted
    assert preview == {"dry_run": True}
    assert confirm["dry_run"] is False and confirm["plan_id"]       # names the preview, never a bare run
    assert not page.js_errors


def test_the_preview_says_what_would_go_what_is_kept_for_now_and_why(server, make_page):
    page = make_page()
    page.goto(f"{server.url}/#/settings")
    card = page.locator("#settings-storage")
    expect(card.get_by_role("button", name="Preview cleanup")).to_be_visible()
    expect(card).not_to_contain_text("null")                      # healthy storage: no leftover placeholder
    mock(page, server, hold=["clips/102"],
         add=[{"action": "delete_clip", "path": "clips/104", "clip_id": "104", "bytes": 10 * MB,
               "reason": "never posted, made more than 24 hours"}])
    card.get_by_role("button", name="Preview cleanup").click()
    said = card.locator("[role=status]").filter(has_text="Would free")
    expect(said).to_contain_text("1 fully posted clip (90 MB)")
    expect(said).to_contain_text("1 clip that was never posted (10 MB)")
    expect(said).to_contain_text("1 clip is kept for now: an upload of this clip may still need its files.")
    listed = card.locator("details").filter(has_text="Show each item")     # which clips, one line each
    listed.locator("summary").click()
    expect(listed.locator("li")).to_have_text([
        "Clip 101: you asked to clean up: posted (90 MB)",
        "Clip 103: you asked to clean up: rejected (120 MB)",
        "tmp/seg-001.part.mp4: temporary render file (50 MB)",
        "Clip 104: never posted, made more than 24 hours (10 MB)",
        "Clip 102: kept for now, an upload of this clip may still need its files"])
    assert not page.js_errors


def test_an_item_held_after_the_preview_is_kept_and_named(server, make_page):
    page, dialog, _ = open_dialog(make_page, server)
    mock(page, server, hold=["clips/103"])
    dialog.get_by_role("button", name="Delete these files").click()
    said = page.locator("#settings-storage [role=status]").filter(has_text="Freed")
    expect(said).to_contain_text("an upload of this clip may still need its files")
    assert left(page, server) == ["clips/103"]


@pytest.mark.parametrize("how, message", [("expire", "too old to confirm"), ("restart", "no longer known")])
def test_a_confirmation_that_can_no_longer_run_deletes_nothing_and_says_so(server, make_page, how, message):
    page, dialog, _ = open_dialog(make_page, server)
    before = left(page, server)
    if how == "expire":
        mock(page, server, expire=True)
    else:
        server.restart()                                           # previews are not kept across a restart
    with page.expect_response("**/api/storage/cleanup") as resp:
        dialog.get_by_role("button", name="Delete these files").click()
    assert resp.value.status == 409
    expect(page.get_by_role("status", name="Cleanup result")).to_contain_text(message)
    assert left(page, server) == before
    expect(used(page)).to_contain_text("38 GB of")


def test_cancel_deletes_nothing(server, make_page):
    page, dialog, posted = open_dialog(make_page, server)
    before = left(page, server)
    dialog.get_by_role("button", name="Cancel").click()
    expect(dialog).to_be_hidden()
    assert left(page, server) == before and [p.get("dry_run", True) for p in posted] == [True]


def test_the_figures_say_what_is_kept_until_when_and_what_the_automatic_cleanup_did(server, make_page):
    page = make_page()
    page.goto(f"{server.url}/#/settings")
    box = page.locator("#settings-storage")
    figures = box.locator("dl").first
    expect(figures).to_contain_text(re.compile(r"Kept \d+ days after their last post"))
    expect(figures).to_contain_text("(may be deleted sooner if the disk limit is reached)")   # both ticked
    expect(figures).to_contain_text("Clips not posted")
    expect(figures).not_to_contain_text("Kept because not posted yet")
    auto = box.locator("#cleanup-automatic")
    expect(auto).to_contain_text("Automatic cleanup looks every minute. Last look:")
    expect(auto).to_contain_text("Files last removed: never.")           # nothing was ever removed here
    expect(auto).to_contain_text("3 clips are waiting for their time")
    open_dialog(make_page, server)[1].get_by_role("button", name="Delete these files").click()
    page.reload()                                                       # after a cleanup it names the time
    expect(page.locator("#cleanup-automatic")).not_to_contain_text("Files last removed: never.")
    preview = page.get_by_role("button", name="Preview cleanup")
    preview.click()  # a preview with nothing in it says so
    result = page.get_by_role("status", name="Cleanup result")
    expect(result).to_contain_text("Kept:")
    expect(result).to_contain_text("of posted clips")
    for rules, says in ((["clean_when_full"], "Kept until you clean up or the disk limit is reached"),
                        (["expire_posted"], re.compile(r"^Kept \d+ days after their last post$")),
                        ([], re.compile("^Kept until you clean up$"))):
        saved = page.request.put(f"{server.url}/api/setup/answers",
                                 data={"answers": {"storage.cleanup_rules": rules}})
        assert saved.ok
        page.reload()
        figures = page.locator("#settings-storage dl").first
        expect(figures.locator("dt").nth(3)).to_have_text("Posted clips")
        expect(figures.locator("dd").nth(3).locator(".rule")).to_have_text(says)
    assert not page.js_errors



RULES = {"expire_posted": "Delete posted clips after the retention period",
         "clean_when_full": "Delete oldest posted clips when the disk cap is reached",
         "expire_unposted": "Delete clips that were never posted"}


@pytest.mark.parametrize("width", [1280, 768, 390, 320])
def test_the_storage_figures_stay_readable_rows_after_saving_a_rule(server, make_page, width):
    """With every rule ticked the policy wording is long; a label column sized to it squeezed the values into
    a column a few pixels wide after Save. Labels stay short, values keep their room, nothing overflows."""
    page = make_page(width=width)
    page.goto(f"{server.url}/#/settings")
    box = page.locator("#settings-storage")
    figures = box.locator("dl").first

    def readable():
        sizes = figures.evaluate(
            "dl => [...dl.querySelectorAll('dd')].map((d) => d.getBoundingClientRect().width)")
        assert min(sizes) >= 120, sizes                       # a value is a row, never a sliver
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), "page overflows"

    for ticked in (set(RULES), {"expire_posted"}, set(RULES)):    # repeated saves, both ways
        for rule, label in RULES.items():
            check = box.get_by_label(re.compile(label))
            if check.is_checked() != (rule in ticked):
                check.click()
        box.get_by_role("button", name="Save").click()
        expect(box.get_by_role("status").filter(has_text="Saved")).to_be_visible()
        expect(figures.locator("dt").nth(3)).to_have_text("Posted clips")
        readable()
    folder = box.get_by_label("Where should clips and recordings be stored?")
    folder.fill("/data/" + "/".join(f"a-rather-long-folder-name-{n}" for n in range(4)))
    box.get_by_role("button", name="Save").click()
    expect(box.get_by_role("status").filter(has_text="Restart Live Clipper")).to_be_visible()
    expect(figures.locator("dt").nth(1)).to_have_text("After restart")
    readable()
    page.reload()                                             # and after a refresh
    expect(figures).to_contain_text("may be deleted sooner if the disk limit is reached")
    expect(figures).to_contain_text("Kept 24 hours")
    expect(figures).to_contain_text("a-rather-long-folder-name-3")
    readable()
    assert not page.js_errors


def test_open_settings_follows_the_disk_and_never_touches_what_the_user_is_typing(server, make_page):
    page = make_page()
    page.clock.install()
    asked = []
    page.on("request",
            lambda r: asked.append(r.url) if r.method == "GET" and r.url.endswith("/api/storage") else None)
    page.goto(f"{server.url}/#/settings")
    expect(used(page)).to_contain_text("38 GB of")
    cap = page.get_by_label("How much disk space may Live Clipper use (GB)?")
    cap.fill("77")                                              # an unsaved change, the keyboard in the field
    first = len(asked)
    mock(page, server, freed=3 * 1024 * MB)                     # the automatic cleanup removed 3 GB meanwhile
    page.clock.run_for(31000)
    expect(used(page)).to_contain_text("35 GB of")              # redrawn without a reload
    assert len(asked) > first
    expect(cap).to_have_value("77")
    expect(cap).to_be_focused()
    page.route("**/api/storage", lambda route: route.abort())   # the app does not answer for a while
    page.clock.run_for(31000)
    expect(used(page)).to_contain_text("35 GB of")              # the last known figures stay, nothing breaks
    expect(cap).to_have_value("77")
    assert not page.js_errors


def test_a_page_that_finishes_loading_late_leaves_the_focus_in_the_field_already_in_use(server, make_page):
    page = make_page()
    held = []
    page.route("**/api/agent", lambda route: held.append(route))    # the last answer Settings waits for
    page.goto(f"{server.url}/#/settings")
    page.evaluate("() => { window.loaded = 0; "
                  "document.addEventListener('view:rendered', () => { loaded += 1; }); }")
    cap = page.get_by_label("How much disk space may Live Clipper use (GB)?")
    cap.fill("77")                                              # the user is typing in a page still loading
    assert held and page.evaluate("loaded") == 0
    for route in held:
        route.continue_()
    page.wait_for_function("loaded > 0")                        # now the page has finished loading
    expect(cap).to_be_focused()
    expect(cap).to_have_value("77")
    page.once("dialog", lambda dialog: dialog.accept())         # leave Settings, discarding the unsaved 77
    page.goto(f"{server.url}/#/clips")                          # an ordinary page change still moves focus
    expect(page.locator("#clip-library")).to_be_visible()
    expect(page.locator("main")).to_be_focused()
    assert not page.js_errors


def test_clean_up_now_with_nothing_to_delete_says_so_and_still_shows_the_disk_as_it_is(server, make_page):
    page = make_page()
    page.goto(f"{server.url}/#/settings")
    expect(used(page)).to_contain_text("38 GB of")
    mock(page, server, drop=["clips/101", "clips/102", "clips/103", "tmp/seg-001.part.mp4"],
         freed=2 * 1024 * MB)
    page.get_by_role("button", name="Clean up now").click()
    result = page.get_by_role("status", name="Cleanup result")
    expect(result).to_contain_text("Would free 0 B (nothing to clean up).")
    expect(page.get_by_role("dialog")).to_have_count(0)         # nothing to confirm, so no question
    expect(used(page)).to_contain_text("36 GB of")
    assert not page.js_errors


@pytest.mark.parametrize("reserved", [0, 300 * MB])
def test_retry_videos_are_shown_with_their_limit_only_while_any(tmp_path, make_page, reserved):
    (tmp_path / "state.json").write_text(json.dumps({**DONE, "retry_reserved": reserved}))
    srv = MockServer(tmp_path / "state.json", seed=False)
    srv.start()
    try:
        page = make_page()
        page.goto(srv.url + "/#/settings")
        box = page.locator("#settings-storage")
        expect(box).to_contain_text("Clips not posted")
        row = box.get_by_text("Waiting for a retry")
        if reserved:
            expect(row).to_be_visible()
            expect(box).to_contain_text("300 MB of up to 2.0 GB")
            expect(box).to_contain_text("kept until 24 hours after its waiting time ends")
        else:
            expect(row).to_have_count(0)
        assert not page.js_errors
    finally:
        srv.stop()
