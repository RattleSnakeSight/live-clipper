"""Pages on Destinations: add, check, turn on, edit, remove, with the real page routes behind the mock API."""

import pytest
from playwright.sync_api import expect
from test_help_coverage import check

pytestmark = pytest.mark.ui

MAIN = {"id": "b0", "name": "Main Clips", "main": True, "accounts": {"instagram": "main_clips"}}
ALPHA = {"id": "b1", "name": "Streamer Alpha Clips", "main": False,
         "accounts": {"instagram": "alpha_clips", "tiktok": "alpha_clips", "youtube": "UCexample"}}
OTHER = {"id": "b2", "name": "Example Games", "main": False, "accounts": {"tiktok": "example_games"}}


def sender(page, base, **kw):
    body = {"networks": ["instagram", "tiktok"], "brands": [MAIN, ALPHA, OTHER], **kw}
    page.request.put(base + "/api/_mock/social", data={"sender": body})


def look_again(page):
    expect(page.locator("#posting-mode input")).to_have_count(2)      # it listens once all of it is drawn
    expect(page.locator("#dest-test")).to_be_visible()
    page.evaluate("() => window.dispatchEvent(new Event('focus'))")


def test_a_page_goes_from_brand_to_posting(seeded_server, make_page):
    page, base = make_page(), seeded_server.url
    sender(page, base)
    names = {c["login"]: c["id"] for c in page.request.get(base + "/api/channels").json()}
    page.goto(base + "/#/destinations")
    box = page.locator("#pages")
    expect(box).to_contain_text("Gets every clip.")
    box.get_by_role("button", name="Add a page").click()
    expect(page.locator("#pages-title")).to_be_focused()
    expect(page.get_by_label("Page name")).to_have_value("Streamer Alpha Clips")
    expect(page.locator("#page-accounts")).to_contain_text("@alpha_clips")
    channel = page.locator("#page-accounts a")
    expect(channel).to_have_attribute(
        "href", "https://www.youtube.com/channel/UCexample")
    ticked = box.locator("fieldset", has_text="Creators").locator("input:checked")
    assert {int(v) for v in ticked.evaluate_all("els => els.map(e => e.value)")} == {
        i for n, i in names.items() if n == "streamer_alpha"}
    expect(page.locator("#page-preview")).to_contain_text("In the last 14 days this page would have got")
    on = box.get_by_role("button", name="Save and turn on")
    expect(on).to_be_disabled()
    check(page, "page form")
    box.get_by_label("These are my accounts").check()
    on.click()
    row = box.locator("[data-page]")
    expect(row).to_contain_text("The Metricool sender has not picked up this page yet.")
    expect(page.locator("#pages-title")).to_be_focused()
    pid = row.get_attribute("data-page")
    sender(page, base, pages={pid: {"issue": None, "networks": ["instagram", "tiktok"]}})
    look_again(page)
    expect(row.locator(".pill")).to_have_text("Posting")
    expect(row).to_contain_text("Not posting to YouTube Shorts now.")
    expect(box).to_contain_text("Gets everything else.")
    check(page, "pages list")
    assert not page.js_errors


def test_another_brand_changes_the_suggestion_and_a_clash_is_explained(seeded_server, make_page):
    page, base = make_page(), seeded_server.url
    sender(page, base)
    page.goto(base + "/#/destinations")
    box = page.locator("#pages")
    box.get_by_role("button", name="Add a page").click()
    box.get_by_role("button", name="Save, leave off").click()
    expect(box.locator("[data-page] .pill")).to_have_text("Off")
    box.get_by_role("button", name="Add a page").click()
    expect(page.get_by_label("Page name")).to_have_value("Example Games")
    expect(box.locator("fieldset", has_text="Creators").locator("input:checked")).to_have_count(0)
    expect(page.locator("#page-preview")).to_contain_text("Tick at least one creator or content type.")
    box.get_by_label("streamer_alpha").first.check()
    box.get_by_role("button", name="Save, leave off").click()
    expect(box.locator(".error", has_text="already gets some of these clips")).to_be_visible()
    sender(page, base, brands=[MAIN, OTHER])                       # news arrives while the form is open
    with page.expect_response("**/api/destinations"):
        look_again(page)                                           # an open form keeps what was typed
    page.wait_for_timeout(300)
    expect(page.get_by_label("Page name")).to_have_value("Example Games")
    box.get_by_label("streamer_alpha").first.uncheck()
    box.locator("fieldset", has_text="Content types").locator("input").first.check()
    box.get_by_role("button", name="Save, leave off").click()
    expect(box.locator("[data-page]")).to_have_count(2)


def test_editing_turning_off_and_removing(seeded_server, make_page):
    page, base = make_page(), seeded_server.url
    sender(page, base)
    page.goto(base + "/#/destinations")
    box = page.locator("#pages")
    box.get_by_role("button", name="Add a page").click()
    box.get_by_label("These are my accounts").check()
    box.get_by_role("button", name="Save and turn on").click()
    box.get_by_role("button", name="Edit", exact=True).click()
    page.get_by_label("Page name").fill("Renamed")
    box.get_by_role("button", name="Save", exact=True).click()
    expect(box.locator("[data-page]")).to_contain_text("Renamed")
    box.get_by_role("button", name="Turn off").click()
    expect(box.locator("[data-page] .pill")).to_have_text("Off")
    box.get_by_role("button", name="Remove").click()
    page.get_by_role("dialog").get_by_role("button", name="Cancel").click()
    expect(box.locator("[data-page]")).to_have_count(1)
    box.get_by_role("button", name="Remove").click()
    page.get_by_role("dialog").get_by_role("button", name="Remove").click()
    expect(box.locator("[data-page]")).to_have_count(0)


def test_without_a_free_brand_it_says_how_to_add_one(seeded_server, make_page):
    page, base = make_page(), seeded_server.url
    page.goto(base + "/#/destinations")
    expect(page.locator("#pages-how")).to_contain_text("Choose Metricool above and start its sender first.")
    sender(page, base, brands=[MAIN])
    look_again(page)
    expect(page.locator("#pages-how")).to_contain_text("In Metricool, add a brand for the new page")
    expect(page.locator("#pages").get_by_role("button", name="Add a page")).to_have_count(0)


@pytest.mark.parametrize("width", [375, 1280])
def test_the_form_works_by_keyboard_and_never_scrolls_sideways(seeded_server, make_page, width):
    page, base = make_page(width=width), seeded_server.url
    sender(page, base)
    page.goto(base + "/#/destinations")
    page.locator("#pages").get_by_role("button", name="Add a page").focus()
    page.keyboard.press("Enter")
    expect(page.locator("#pages-title")).to_have_text("Add a page")
    page.locator("#pages").get_by_label("These are my accounts").focus()
    page.keyboard.press("Space")
    expect(page.locator("#pages").get_by_role("button", name="Save and turn on")).to_be_enabled()
    assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth")
    page.locator("#pages").get_by_role("button", name="Save and turn on").focus()
    page.keyboard.press("Enter")
    expect(page.locator("#pages [data-page]")).to_have_count(1)
    assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth")


def test_a_clip_says_which_page_it_goes_to(seeded_server, make_page):
    page, base = make_page(), seeded_server.url
    clip = page.request.get(base + "/api/clips/2").json()
    page.goto(base + "/#/clips/2")
    youtube = page.get_by_text("Also post to:").locator("..").get_by_role("button", name="YouTube Shorts")
    expect(youtube).to_have_count(1)
    expect(page.locator("#clip-page")).to_have_count(0)            # no pages: nothing new to say
    given = {**clip, "page": {"name": "Alpha page", "by": ["creator"]}}
    page.route("**/api/clips/2", lambda r: r.fulfill(json=given))
    page.reload()
    expect(page.locator("#clip-page")).to_contain_text("Goes to Alpha page, because the creator is ")
    expect(page.get_by_text("Not posted anywhere yet.").or_(page.locator("table")).first).to_be_visible()
    expect(youtube).to_have_count(0)


def start_form(page, base, **kw):
    sender(page, base, **kw)
    page.goto(base + "/#/destinations")
    box = page.locator("#pages")
    box.get_by_role("button", name="Add a page").click()
    return box


def test_editing_never_widens_a_page_whose_creator_or_type_is_gone(seeded_server, make_page):
    page, base = make_page(), seeded_server.url
    sender(page, base)
    channels = page.request.get(base + "/api/channels").json()
    alpha = next(c["id"] for c in channels if c["login"] == "streamer_alpha")
    kind = page.request.get(base + "/api/formats").json()
    kind = (kind if isinstance(kind, list) else kind["formats"])[0]["id"]
    both = {"name": "Both", "brand": "b1", "creators": [alpha], "formats": [kind]}
    page.request.post(base + "/api/publish/pages", data=both)
    page.route("**/api/channels", lambda r: r.fulfill(json=[c for c in r.fetch().json() if c["id"] != alpha]))
    page.route("**/api/formats", lambda r: r.fulfill(json={"formats": []}))
    page.goto(base + "/#/destinations")
    box = page.locator("#pages")
    box.get_by_role("button", name="Edit or turn on").click()
    expect(box.get_by_label("A channel you removed")).to_be_checked()
    expect(box.get_by_label(kind)).to_be_checked()
    with page.expect_request(lambda r: r.method == "PUT") as sent:
        box.get_by_role("button", name="Save, leave off").click()
    assert sent.value.post_data_json["creators"] == [alpha]
    assert sent.value.post_data_json["formats"] == [kind]


def test_another_brand_needs_its_own_permission_and_keeps_what_was_typed(seeded_server, make_page):
    page, base = make_page(), seeded_server.url
    box = start_form(page, base)
    name, rights = page.get_by_label("Page name"), box.get_by_label("These are my accounts")
    rights.check()
    box.get_by_label("Example Games").check()
    expect(rights).not_to_be_checked()
    expect(box.get_by_role("button", name="Save and turn on")).to_be_disabled()
    expect(name).to_have_value("Example Games")
    name.fill("My own name")
    box.get_by_label("streamer_beta").first.check()
    box.get_by_label("Streamer Alpha Clips").check()
    expect(name).to_have_value("My own name")
    expect(box.get_by_label("streamer_beta").first).to_be_checked()


def test_a_save_that_cannot_turn_on_says_it_was_saved(seeded_server, make_page):
    page, base = make_page(), seeded_server.url
    box = start_form(page, base)
    sender(page, base, brands=[MAIN, {**ALPHA, "accounts": {"instagram": "someone_else"}}])
    box.get_by_label("These are my accounts").check()
    box.get_by_role("button", name="Save and turn on").click()
    expect(box.locator(".error", has_text="Saved, but not turned on. ")).to_be_visible()


def test_one_save_at_a_time_and_the_form_closes_when_the_next_look_fails(seeded_server, make_page):
    page, base = make_page(), seeded_server.url
    box = start_form(page, base)
    held, posts = [], []

    def hold(route):
        if route.request.method != "POST":
            return route.abort()                                   # the look after the save fails
        posts.append(1)
        held.append(route)

    page.route("**/api/publish/pages", hold)
    box.get_by_role("button", name="Save, leave off").click()
    box.get_by_label("These are my accounts").check()
    box.get_by_role("button", name="Save and turn on").click()
    box.get_by_role("button", name="Cancel").click()
    expect(page.locator("#pages-title")).to_have_text("Add a page")
    page.wait_for_timeout(100)
    assert len(posts) == 1
    held[0].continue_()
    expect(page.locator("#pages-title")).to_have_text("Pages")
    expect(page.locator("#pages-title")).to_be_focused()


def test_the_keyboard_keeps_its_place_after_turning_a_page_off(seeded_server, make_page):
    page, base = make_page(), seeded_server.url
    box = start_form(page, base)
    box.get_by_label("These are my accounts").check()
    box.get_by_role("button", name="Save and turn on").click()
    box.get_by_role("button", name="Turn off").focus()
    page.keyboard.press("Enter")
    expect(box.locator("[data-page] .pill")).to_have_text("Off")
    expect(page.locator("#pages-title")).to_be_focused()
