"""The clip page asks a person to check a talking video whose layout needs one: it lists the parts and why,
offers to play each, and one button records the check for the video shown. A check for a video that changed
since the page was opened is refused. Phone and desktop widths. Mock API, synthetic data."""

import pytest
from playwright.sync_api import expect

from conftest import DONE, _make_server

pytestmark = pytest.mark.ui

PARTS = [{"kind": "reaction", "start": 4.0, "end": 12.5,
          "flags": ["shows another person's video: posting it needs a person's OK"]}]


@pytest.fixture
def server(tmp_path):
    state = {**DONE, "talk_review": {"2": {"en": {"pending": True, "token": "t-1", "parts": PARTS}}}}
    srv = _make_server(tmp_path, seed=True, state=state)
    yield srv
    srv.stop()


@pytest.mark.parametrize("width", [1280, 390])
def test_the_parts_are_listed_and_the_check_is_recorded_for_the_video_shown(server, make_page, width):
    page = make_page(width=width)
    page.goto(server.url + "/#/clips/2")
    panel = page.locator("#talk-check")
    expect(panel).to_contain_text("Video to check before posting")
    expect(panel).to_contain_text("4.0–12.5 s: shows another person's video")
    expect(panel.get_by_role("button", name="Play from 4.0 s")).to_be_visible()
    sizes = page.evaluate("""() => { const p = document.getElementById('talk-check');
        const d = document.documentElement;
        return [p.clientWidth, p.scrollWidth, d.clientWidth, d.scrollWidth]; }""")
    assert sizes[1] <= sizes[0] + 1 and sizes[3] <= sizes[2] + 1, sizes
    panel.get_by_role("button", name="Mark as checked").click()
    expect(page.get_by_text("Video marked as checked. The usual posting rules apply.")).to_be_visible()
    assert not page.js_errors


def test_a_check_for_a_video_that_changed_since_is_refused(server, make_page):
    page = make_page()
    page.goto(server.url + "/#/clips/2")
    r = page.request.post(server.url + "/api/clips/2/talk-review/checked",
                          data={"lang": "en", "token": "stale"})
    assert r.status == 409 and "changed since you opened the page" in r.text()
    expect(page.locator("#talk-check").get_by_role("button", name="Mark as checked")).to_be_visible()
    assert not page.js_errors
