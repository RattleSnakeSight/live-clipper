"""Reject deletes a clip's files, so it asks first; "Post anyway" says what it actually did."""

from playwright.sync_api import expect


def decision_of(page):
    return page.locator("section").filter(has=page.get_by_role("heading", name="Decision", exact=True))


def test_reject_asks_first_and_cancel_keeps_the_clip(seeded_server, make_page):
    page = make_page()
    rejected = []
    page.on("request", lambda r: rejected.append(r.url) if r.url.endswith("/review") else None)
    page.goto(seeded_server.url + "/#/clips/1")
    decision = decision_of(page)
    reject = decision.get_by_role("button", name="Reject", exact=True)
    reject.press("Enter")
    dialog = page.get_by_role("dialog")
    expect(dialog).to_contain_text("This cannot be undone")
    dialog.get_by_role("button", name="Cancel").click()
    expect(reject).to_be_focused()                     # focus comes back to Reject, which works again
    expect(decision.get_by_role("button", name="Post anyway")).to_be_visible()  # nothing was sent
    assert rejected == []
    page.keyboard.press("Enter")                       # the keyboard user's next press reopens it
    page.get_by_role("button", name="Reject and delete").click()
    expect(decision.locator("li").first).to_contain_text("rejected")
    assert len(rejected) == 1
    assert not page.js_errors


def test_post_anyway_on_a_clip_already_in_posting_says_nothing_new_was_sent(seeded_server, make_page):
    page = make_page()
    page.goto(seeded_server.url + "/#/clips/1")  # it already has a delivery waiting
    decision = decision_of(page)
    decision.get_by_role("button", name="Post anyway").click()
    status = decision.get_by_role("status")
    expect(status).to_contain_text("Nothing new was added: this clip is already in posting.")
    expect(status).to_contain_text("Waiting for you")                      # the click it still needs is named
    expect(status).not_to_contain_text("Sent to posting")
    assert not page.js_errors


def test_post_anyway_names_the_state_of_each_delivery_it_added(seeded_server, make_page):
    page = make_page()
    posted = []                                   # manual mode: the new delivery waits for the user's Post
    held = {"id": 99, "clip_id": 1, "destination_id": 4, "destination_label": "YouTube", "status": "held",
            "history": []}
    page.route("**/api/publish/deliveries?clip_id=1",
               lambda r: r.fulfill(json={"deliveries": [held] if posted else []}))
    page.route("**/api/clips/1/publish", lambda r: (posted.append(1), r.fulfill(json={"published": ["en"]})))
    page.goto(seeded_server.url + "/#/clips/1")
    decision_of(page).get_by_role("button", name="Post anyway").click()
    status = decision_of(page).get_by_role("status")
    expect(status).to_contain_text("Added to posting. YouTube: Waiting for you (Manual mode: press Post")
    assert not page.js_errors
