"""The clip page's automatic framing panel: private previews, never posted. It says what posting still
uses, follows a running job, keeps its buttons off until the job ends, lists the decision's reasons, and fits
phone and desktop widths. Mock API, synthetic data."""

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.ui


@pytest.mark.parametrize("width", [1280, 390])
def test_the_framing_panel_is_private_follows_the_job_and_fits(seeded_server, make_page, width):
    page = make_page(width=width)
    page.goto(seeded_server.url + "/#/clips/2")
    panel = page.locator("#clip-framing")
    expect(panel).to_contain_text("never posted")  # the preview is a separate private file
    expect(panel).to_contain_text("No finished video yet")  # nothing promised before the first render
    expect(panel).to_contain_text("No framing preview yet.")
    expect(panel.get_by_role("link", name="Download the private full-size version")).to_be_hidden()
    make = panel.get_by_role("button", name="Make private preview")
    make.click()
    expect(panel.get_by_role("status")).to_contain_text("Making the framing preview")
    expect(make).to_be_disabled()  # off while the job runs
    expect(panel.get_by_role("button", name="Make private full-size version")).to_be_disabled()
    expect(panel.get_by_role("status")).to_contain_text("Preview made", timeout=10000)
    expect(panel).to_contain_text("Needs a person to look")
    expect(panel).to_contain_text("moved just right of the stream's camera")
    expect(panel).to_contain_text("a second border lies just outside the camera")
    expect(panel.get_by_role("button", name="Make the private preview again")).to_be_enabled()
    sizes = page.evaluate("""() => { const p = document.getElementById('clip-framing');
        const d = document.documentElement;
        return [p.clientWidth, p.scrollWidth, d.clientWidth, d.scrollWidth]; }""")
    assert sizes[1] <= sizes[0] + 1 and sizes[3] <= sizes[2] + 1, sizes  # nothing wider than the page
    assert not page.js_errors


def test_the_preset_offers_framing_previews_off_by_default(seeded_server, make_page):
    page = make_page()
    page.goto(seeded_server.url + "/#/presets/default")
    switch = page.get_by_label("Make private framing previews automatically")
    expect(page.get_by_label("Use automatic framing for gaming posts")).not_to_be_checked()
    expect(switch).to_be_visible()
    expect(switch).not_to_be_checked()
    note = "Previews are private: posting keeps using the clip's normal video."
    expect(page.get_by_text(note)).to_be_visible()
    assert not page.js_errors
