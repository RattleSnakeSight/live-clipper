"""Routing a new capture to the game its official live category names: opt-in, capture-time only, a channel's
own format first, and anything unclear held for a person with its reason, never judged by the default
format. Synthetic data."""

from test_pipeline import QUALIFIED, clip, setup

from live_clipper import formats, routing

DOCS = {
    "gta-vi": {
        "name": "GTA VI",
        "match": {
            "category_regex": r"(?i)\bgta\s*(?:6|vi)\b|grand theft auto",
            "title_regex": r"(?i)\bgta\s*(?:6|vi)\b",
        },
    },
    "fortnite": {
        "name": "Fortnite",
        "match": {"category_regex": r"(?i)\bfortnite\b", "title_regex": r"(?i)\bfortnite\b"},
    },
    "marvel-rivals": {
        "name": "Marvel Rivals",
        "match": {"category_regex": r"(?i)marvel\s*rivals", "title_regex": r"(?i)marvel\s*rivals"},
    },
}
LIVE = {"state": "live_off_topic", "category": "Fortnite", "title": "late night wins", "observed_at": 1.0}
ALL = ["gta-vi", "fortnite", "marvel-rivals"]


def decide(topic=LIVE, chosen=ALL, channel=None, on=True, docs=DOCS):
    return routing.decide(on, chosen, channel, topic, "live_unverified", docs)


def test_off_changes_nothing_and_a_channels_own_format_wins():
    assert decide(on=False) is None
    assert decide(channel="gta-vi") == {"by": "channel", "format_id": "gta-vi"}


def test_exactly_one_chosen_format_matching_the_live_category_routes_the_capture():
    assert decide() == {"by": "category", "format_id": "fortnite", "category": "Fortnite"}
    assert decide({**LIVE, "category": "Marvel Rivals"})["format_id"] == "marvel-rivals"


def test_anything_unclear_is_held_with_its_reason_never_sent_to_the_default():
    cases = {
        "could not be checked": decide(
            {**LIVE, "state": "live_unverified", "observed_at": None, "why": "the status lookup failed"}
        ),
        "no live category": decide({**LIVE, "category": ""}),
        "no game format is chosen": decide(chosen=[]),
        "is Fortnite, which is not chosen": decide(chosen=["gta-vi"]),
        "no chosen format matches the live category 'Just Chatting'": decide(
            {**LIVE, "category": "Just Chatting"}
        ),
        "point to different games": decide({**LIVE, "title": "playing GTA 6 later"}),
    }
    for why, got in cases.items():
        assert got["held"] and why in got["held"] and got["format_id"] is None, (why, got)
    both = {**DOCS, "marvel-rivals": {"name": "M", "match": {"category_regex": r"(?i)fortnite"}}}
    assert "several chosen formats match" in decide(docs=both)["held"]


def test_a_held_or_orphaned_routing_holds_the_clip_at_the_gate_even_if_the_game_check_would_reject(tmp_path):
    _s, store, sel, _ = setup(tmp_path)
    ch = store.add_channel("custom", "rtmp://x/a", "rtmp://x/a", display_name="streamer_alpha")
    rej = dict(QUALIFIED, state="rejected", kind="", reason="camera view")
    held = clip(
        store,
        ch,
        editorial=rej,
        routing={
            "by": "category",
            "held": "the stream has no live category",
            "format_id": None,
            "category": "",
        },
    )
    g = sel.gate(held, "en")
    assert g["decision"] == "held" and g["reasons"][0] == "held for review: the stream has no live category"
    gone = clip(
        store,
        ch,
        routing={"by": "category", "format_id": "deleted-format", "category": "X"},
        format_id="deleted-format",
    )
    g = sel.gate(gone, "en")
    assert g["decision"] == "held" and "no longer exists" in g["reasons"][0]
    plain = sel.gate(clip(store, ch), "en")  # no routing stamp (routing off, or older clips): as before
    assert plain["decision"] == "qualified"


def test_the_routed_format_stays_the_clips_whatever_the_channel_chooses_later(tmp_path):
    _s, store, sel, _ = setup(tmp_path)
    ch = store.add_channel("custom", "rtmp://x/a", "rtmp://x/a", display_name="streamer_alpha")
    cid = clip(
        store,
        ch,
        format_id="fortnite",
        routing={"by": "category", "format_id": "fortnite", "category": "Fortnite"},
    )
    store.update("channels", ch, format_id="gta-vi")
    assert sel.resolve(ch, store.clip(cid))["format_id"] == "fortnite"  # stamped at capture, never re-read
    assert formats.effective_format(sel.resolve(ch, store.clip(cid))).labels.game == "Fortnite"


def test_the_engine_routes_only_when_the_user_turned_it_on_and_chose_the_game(tmp_path):
    import json
    import types

    from live_clipper.engine import Engine

    _s, store, sel, _ = setup(tmp_path)
    eng = types.SimpleNamespace(selection=sel)
    m = types.SimpleNamespace(ch={"format_id": None}, fmt=formats.active())
    assert Engine.route(eng, m, LIVE) is None  # off by default: nothing changes
    db = store.db
    db.execute("INSERT OR REPLACE INTO settings_kv VALUES (?, ?, 0)", (routing.ROUTE_ON, json.dumps(True)))
    assert "no game format is chosen" in Engine.route(eng, m, LIVE)["held"]
    db.execute(
        "INSERT OR REPLACE INTO settings_kv VALUES (?, ?, 0)", (routing.ROUTE_IDS, json.dumps(["fortnite"]))
    )
    assert Engine.route(eng, m, LIVE) == {"by": "category", "format_id": "fortnite", "category": "Fortnite"}
