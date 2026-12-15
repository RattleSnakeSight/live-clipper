"""The clip page's avatar panel: a suggestion is shown with its picture and answered once for the channel;
the answer can be taken back from any clip of that channel; a person can ask for a look or give the area by
hand; an answer from a page that is out of date changes nothing. Phone and desktop widths. Mock API,
synthetic data."""

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.ui


@pytest.mark.parametrize("width", [1280, 390])
def test_a_suggestion_is_confirmed_once_and_undone_from_another_clip(seeded_server, make_page, width):
    page = make_page(width=width)
    page.goto(seeded_server.url + "/#/clips/6")
    panel = page.locator("#clip-avatar")
    expect(panel).to_contain_text("like a drawn avatar (seen in 28 of 30 looks at this clip)")
    expect(panel).to_contain_text("only a suggestion")
    picture = panel.get_by_role("img", name="This clip framed with the avatar area on top")
    expect(picture).to_be_visible()
    assert picture.evaluate("i => i.complete && i.naturalWidth > 0")       # the preview was loaded
    sizes = page.evaluate("""() => { const p = document.getElementById('clip-avatar');
        const d = document.documentElement;
        return [p.clientWidth, p.scrollWidth, d.clientWidth, d.scrollWidth]; }""")
    assert sizes[1] <= sizes[0] + 1 and sizes[3] <= sizes[2] + 1, sizes     # nothing wider than the page
    panel.get_by_role("button", name="Yes, this is the streamer").click()
    expect(panel).to_contain_text("was confirmed on clip 6")
    expect(panel.get_by_role("status")).to_contain_text("being made again with the avatar on top")
    expect(panel.get_by_role("button", name="Yes, this is the streamer")).to_have_count(0)

    page.goto(seeded_server.url + "/#/clips/3")                             # another clip of that channel
    expect(panel).to_contain_text("was confirmed on clip 6")
    expect(panel.get_by_role("link", name="clip 6")).to_have_attribute("href", "#/clips/6")
    panel.get_by_role("button", name="Undo for this channel").click()
    expect(panel.get_by_role("button", name="Look for an avatar")).to_be_visible()

    page.goto(seeded_server.url + "/#/clips/6")                             # the suggestion is open again
    panel.get_by_role("button", name="No, not the streamer").click()
    expect(panel).to_contain_text("Avatar suggestions are off")
    panel.get_by_role("button", name="Suggest again").click()
    expect(panel.get_by_role("button", name="Yes, this is the streamer")).to_be_visible()
    assert not page.js_errors


def test_a_look_that_finds_nothing_leaves_the_area_to_the_person(seeded_server, make_page):
    page = make_page()
    page.goto(seeded_server.url + "/#/clips/2")                             # nothing suggested for this one
    panel = page.locator("#clip-avatar")
    expect(panel).to_contain_text("Nothing changes until you confirm")
    expect(panel.get_by_role("img")).to_have_count(0)
    panel.get_by_role("button", name="Look for an avatar").click()
    expect(panel.get_by_role("status")).to_contain_text("No avatar was found in this clip")
    expect(panel.get_by_label("Left", exact=True)).to_be_visible()          # the fields open by themselves
    panel.get_by_role("button", name="Use this area").click()               # nothing entered yet
    expect(panel.get_by_role("alert")).to_contain_text("Enter left, top, width and height first")
    for label, value in (("Left", "0.1"), ("Top", "0.6"), ("Width", "0.2"), ("Height", "0.4")):
        panel.get_by_label(label, exact=True).fill(value)
    panel.get_by_role("button", name="Show this area").click()
    expect(panel.get_by_role("img", name="This clip framed with the avatar area on top")).to_be_visible()
    expect(panel.get_by_label("Width", exact=True)).to_have_value("0.2")    # what was entered stays
    panel.get_by_role("button", name="Use this area").click()
    expect(panel).to_contain_text("was confirmed on clip 2")
    expect(panel.get_by_role("status")).to_contain_text("This clip keeps its video")
    assert not page.js_errors


def test_an_answer_from_a_page_that_is_out_of_date_changes_nothing(seeded_server, make_page):
    page = make_page()
    page.goto(seeded_server.url + "/#/clips/6")
    panel = page.locator("#clip-avatar")
    yes = panel.get_by_role("button", name="Yes, this is the streamer")
    expect(yes).to_be_visible()
    token = page.request.get(seeded_server.url + "/api/clips/6").json()["avatar"]["token"]
    elsewhere = page.request.post(seeded_server.url + "/api/clips/6/avatar",     # answered in another window
                                  data={"answer": "reject", "token": token})
    assert elsewhere.ok
    yes.click()
    expect(panel).to_contain_text("Avatar suggestions are off")             # the page shows what is true now
    state = page.request.get(seeded_server.url + "/api/clips/6").json()["avatar"]["state"]
    assert state == "rejected" and not page.js_errors
