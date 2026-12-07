"""A clip whose recognised speech needed a second listen says so on its page. Mock API, synthetic data."""

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.ui


def test_the_clip_page_shows_the_subtitle_timing_note(seeded_server, make_page):
    page = make_page()
    page.goto(seeded_server.url + "/#/clips/5")
    note = page.get_by_text("Subtitle timing to check at 12.3 s")
    expect(note).to_be_visible()
    expect(note).to_contain_text("removed 2 repeat(s) not heard on a second listen")
    page.goto(seeded_server.url + "/#/clips/2")
    expect(page.get_by_text("Subtitle timing to check")).to_have_count(0)
    assert not page.js_errors
