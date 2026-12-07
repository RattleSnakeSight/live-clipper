"""Where a clip stands on each platform comes only from recorded deliveries and the Metricool sender's claims:
a ready or qualified clip is never shown as posted. Synthetic rows."""

from live_clipper.posting_status import outcome

QUAL = {"en": {"decision": "qualified", "reasons": []}}


def test_nothing_sent_says_why_from_the_selection_and_never_claims_a_post():
    assert outcome([], [], QUAL)["summary"] == "Qualified, not sent yet"
    held = {"en": {"decision": "held", "reasons": ["below the 3x threshold"]}}
    assert outcome([], [], held)["summary"] == "Held: below the 3x threshold"
    assert outcome([], [], {"any": {"decision": "rejected", "reasons": ["camera view"]}})["summary"] == (
        "Not chosen for posting: camera view"
    )
    assert outcome([], [], None)["summary"] == "Not sent: no posting decision yet"


def test_each_platform_shows_its_recorded_state_direct_and_through_metricool():
    ds = [
        {"provider": "youtube", "status": "published", "url": "https://example.com/v"},
        {"provider": "test", "status": "published"},
    ]
    cl = [{"network": "tiktok", "pending": 1}, {"network": "instagram", "pending": 0}]
    got = outcome(ds, cl, QUAL)
    p = got["platforms"]
    assert p["youtube"]["state"] == "confirmed" and p["youtube"]["url"] == "https://example.com/v"
    assert p["tiktok"] == {
        "state": "accepted",
        "label": "sent, not confirmed yet",
        "via": "metricool",
        "url": None,
    }
    assert p["instagram"]["label"] == "posted by the Metricool sender"
    assert got["summary"] == (
        "Instagram posted by the Metricool sender · TikTok sent, not confirmed yet · YouTube posted"
    )
    for status, state in (
        ("needs_confirmation", "unknown"),
        ("held", "you"),
        ("paused", "blocked"),
        ("failed", "failed"),
        ("queued", "waiting"),
    ):
        assert (
            outcome([{"provider": "youtube", "status": status}], [], QUAL)["platforms"]["youtube"]["state"]
            == state
        )
