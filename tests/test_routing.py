"""Routing a new capture to the game its official live category names: opt-in, capture-time only, a channel's
own format first, and anything unclear held for a person with its reason, never judged by the default
format. Synthetic data."""

import pytest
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
LIVE = {
    "state": "live_off_topic",
    "category": "Fortnite",
    "title": "late night wins",
    "observed_at": 1.0,
    "source": "official",
}
ALL = ["gta-vi", "fortnite", "marvel-rivals"]


def decide(topic=LIVE, chosen=ALL, channel=None, on=True, docs=DOCS, **kw):
    return routing.decide(on, chosen, channel, topic, "live_unverified", docs, now=10.0, **kw)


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
        assert got["held"] and why in got["held"] and got["format_id"] == routing.HELD, (why, got)
    both = {**DOCS, "marvel-rivals": {"name": "M", "match": {"category_regex": r"(?i)fortnite"}}}
    assert "several formats match" in decide(docs=both)["held"]
    assert "point to different games" in decide({**LIVE, "title": "GTA 6 soon"}, chosen=["fortnite"])["held"]
    assert "time in the future" in decide({**LIVE, "observed_at": 1e12})["held"]
    assert "category evidence is turned off" in decide(category_trusted=False)["held"]
    assert "no longer exists" in decide(channel="deleted-format")["held"]
    assert "stream probe" in decide({**LIVE, "source": "probe"})["held"]  # only the official status
    stale = {
        k: v for k, v in LIVE.items() if k != "observed_at"
    }  # no fresh answer (a gate held after a failure)
    assert "could not be checked" in decide(stale)["held"]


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
    eng = types.SimpleNamespace(
        selection=sel, store=store, settings=types.SimpleNamespace(topic_category_evidence=True)
    )
    ch = store.add_channel("custom", "rtmp://x/a", "rtmp://x/a", display_name="streamer_alpha")
    m = types.SimpleNamespace(id=ch, ch={"format_id": None}, fmt=formats.active(), gated=False)
    # never saved (a fresh install): on with the built-in formats, so the capture follows its live content
    assert Engine.route(eng, m, LIVE) == {"by": "category", "format_id": "fortnite", "category": "Fortnite"}
    routing.write(store.db, False, [], 0)  # the user's own "off" is kept
    assert Engine.route(eng, m, LIVE) is None
    db = store.db
    half = json.dumps(
        {"on": True, "ids": []}
    )  # a malformed or half choice reads as off, never as "all games"
    db.execute("INSERT OR REPLACE INTO settings_kv VALUES (?, ?, 0)", (routing.KEY, half))
    assert Engine.route(eng, m, LIVE) is None
    with pytest.raises(ValueError):
        routing.write(db, True, [], 0)  # on with no game is refused, and nothing is saved
    assert routing.read(db) == (False, [])
    routing.write(db, True, ["fortnite"], 0)
    assert Engine.route(eng, m, LIVE) == {"by": "category", "format_id": "fortnite", "category": "Fortnite"}


def test_a_real_capture_is_routed_and_stamped_once_and_the_gate_reads_the_stamp(tmp_path):
    import asyncio
    import json
    import time

    from live_clipper.engine import Engine
    from live_clipper.events import Trigger

    s, store, _sel, _ = setup(tmp_path)
    db = store.db
    routing.write(db, True, ["fortnite"], 0)
    eng = Engine(s, store, None)
    ch = store.add_channel("custom", "rtmp://x/b", "rtmp://x/b", display_name="streamer_alpha")
    ids = []

    async def go():
        eng.arm(ch)
        m = eng.monitors[ch]

        async def no_cut(*a):
            return None

        eng._process = no_cut
        now = time.time()
        for at, category in ((now - 600, "Fortnite"), (now - 4, "Just Chatting")):
            m.note_status(
                {"state": "live", "title": "late night", "category": category, "source": "official"}, 60, 60
            )
            ids.append(
                eng.on_trigger(
                    m,
                    Trigger(
                        channel_id=ch,
                        reason="r",
                        kind="chat_spike",
                        burst_start=at,
                        action_time=at,
                        delay=4.0,
                        detected_at=at + 4,
                    ),
                )
            )
        await asyncio.sleep(0)
        await eng.stop()

    asyncio.run(go())
    routed, held = (store.clip(i) for i in ids)
    t = routed["trigger"]
    assert t["format_id"] == "fortnite" and t["routing"] == {
        "by": "category",
        "format_id": "fortnite",
        "category": "Fortnite",
    }
    assert t["topic"]["state"] == "live_fortnite_category" and t["topic"]["category"] == "Fortnite"
    g = eng.selection.gate(routed["id"], "en")
    assert not any("GTA" in r for r in g["reasons"]) and routing.hold_reason(routed, {"fortnite"}) is None
    assert any("category at trigger time was 'Fortnite'" in r for r in g["reasons"])  # judged as Fortnite
    h = held["trigger"]
    assert h["format_id"] == routing.HELD and "Just Chatting" in h["routing"]["held"]
    g = eng.selection.gate(held["id"], "en")
    assert g["decision"] == "held" and g["reasons"][0].startswith(  # Just Chatting exists but is not ticked
        "held for review: the live category 'Just Chatting' is Just Chatting, which is not chosen")
    assert not any("gameplay moment" in r for r in g["reasons"])  # not the default format's verdict
    assert h["topic"]["state"] == "unverified" and h["topic"]["state_before_routing"]
    fields = eng.selection.publish_fields(store.clip(held["id"]), "en")
    assert "GTA" not in json.dumps(fields) and not fields.get(
        "hashtags"
    )  # never labelled as the default game


def test_a_stream_that_loses_its_evidence_is_held_and_a_gated_watch_must_be_fresh_and_live(tmp_path):
    import time

    from live_clipper.engine import Engine

    s, store, _sel, _ = setup(tmp_path)
    routing.write(store.db, True, ["fortnite"], 0)
    eng = Engine(s, store, None)
    eng.edit.presets.seed()  # as at every start: the shipped presets, the talk one included
    ch = store.add_channel("custom", "rtmp://x/c", "rtmp://x/c", display_name="streamer_alpha")
    m = types_ns(id=ch, ch={"format_id": None}, fmt=formats.active(), gated=False)
    ev = {**LIVE}
    assert eng.route(m, ev)["format_id"] == "fortnite"
    lost = {"state": "unverified", "title": "", "category": "", "why": "the status lookup failed (timeout)"}
    assert "could not be checked (the status lookup failed" in eng.route(m, lost)["held"]
    from live_clipper.engine import Monitor

    gm = types_ns(
        gated=True,
        fmt=formats.active(),
        watch={
            "state": "live_gta",
            "title": "GTA 6",
            "category": "Fortnite",
            "source": "official",
            "live": True,
            "poll_seconds": 60,
            "checked_at": time.time(),
        },
    )
    assert "observed_at" in Monitor.topic_evidence(gm)  # fresh and live: usable
    gm.watch.update(checked_at=time.time() - 600)
    assert "observed_at" not in Monitor.topic_evidence(gm)  # stale: held by routing
    gm.watch.update(checked_at=time.time(), live=False)  # the gate held open through a failed lookup
    assert "observed_at" not in Monitor.topic_evidence(gm)


def types_ns(**kw):
    import types

    return types.SimpleNamespace(**kw)


def test_a_routing_hold_stays_visible_when_the_editorial_check_rejects_early(tmp_path):
    _s, store, sel, _ = setup(tmp_path)
    ch = store.add_channel("custom", "rtmp://x/a", "rtmp://x/a", display_name="streamer_alpha")
    cid = clip(
        store,
        ch,
        routing={
            "by": "category",
            "held": "the stream has no live category",
            "format_id": "unrouted",
            "category": "",
        },
        format_id="unrouted",
    )
    sel.rejected(cid, {"state": "rejected", "reason": "camera view only"})
    d = store.clip(cid)["trigger"]["selection"]["any"]
    assert d["decision"] == "held" and d["reasons"] == [
        "held for review: the stream has no live category",
        "camera view only",
    ]


def test_siege_routes_only_with_the_real_built_in_format_chosen_and_otherwise_waits():
    from live_clipper import formats

    docs = {f: formats.builtin_doc(f) for f in routing.GAMES}
    siege = {**LIVE, "category": "Tom Clancy's Rainbow Six Siege"}
    got = decide(siege, chosen=list(routing.GAMES), docs=docs)
    assert got == {"by": "category", "format_id": "rainbow-six-siege", "category": siege["category"]}
    held = decide(siege, chosen=["gta-vi", "fortnite", "marvel-rivals"], docs=docs)  # Siege not ticked
    assert held["format_id"] == routing.HELD and "not chosen" in held["held"]
    assert decide(siege, channel="gta-vi", docs=docs) == {"by": "channel", "format_id": "gta-vi"}  # pinned


def test_league_routes_only_when_ticked_and_other_games_route_as_before():
    from live_clipper import formats

    docs = {f: formats.builtin_doc(f) for f in routing.GAMES}
    lol = {**LIVE, "category": "League of Legends"}
    got = decide(lol, chosen=list(routing.GAMES), docs=docs)
    assert got == {"by": "category", "format_id": "league-of-legends", "category": "League of Legends"}
    held = decide(lol, chosen=[g for g in routing.GAMES if g != "league-of-legends"], docs=docs)  # not ticked
    assert held["format_id"] == routing.HELD and "League of Legends, which is not chosen" in held["held"]
    assert decide(lol, channel="gta-vi", docs=docs) == {"by": "channel", "format_id": "gta-vi"}  # pinned
    rift = decide({**lol, "category": "League of Legends: Wild Rift"}, chosen=list(routing.GAMES), docs=docs)
    assert rift["format_id"] == routing.HELD and "no chosen format matches" in rift["held"]
    for cat, fid in (("Fortnite", "fortnite"), ("Just Chatting", "just-chatting")):  # unchanged by League
        assert decide({**LIVE, "category": cat}, chosen=list(routing.GAMES), docs=docs)["format_id"] == fid
    titled = decide({**LIVE, "title": "league of legends later"}, chosen=list(routing.GAMES), docs=docs)
    assert "point to different games" in titled["held"]  # a title naming League holds a Fortnite capture


def test_a_routed_just_chatting_capture_starts_with_its_presets_talk_layout(tmp_path):
    import asyncio
    import time

    from live_clipper.engine import Engine
    from live_clipper.events import Trigger

    s, store, _sel, _ = setup(tmp_path)
    routing.write(store.db, True, ["just-chatting"], 0)
    eng = Engine(s, store, None)
    eng.edit.presets.seed()  # as at every start: the shipped presets, the talk one included
    ch = store.add_channel("custom", "rtmp://x/c", "rtmp://x/c", display_name="streamer_beta")  # no layout
    ids = []

    async def go():
        eng.arm(ch)
        m = eng.monitors[ch]

        async def no_cut(*a):
            return None

        eng._process = no_cut
        at = time.time() - 4
        live = {"state": "live", "title": "chill", "category": "Just Chatting", "source": "official"}
        m.note_status(live, 60, 60)
        ids.append(eng.on_trigger(m, Trigger(channel_id=ch, reason="r", kind="chat_spike", burst_start=at,
                                             action_time=at, delay=4.0, detected_at=at + 4)))
        await asyncio.sleep(0)
        await eng.stop()

    asyncio.run(go())
    clip = store.clip(ids[0])
    assert clip["trigger"]["format_id"] == "just-chatting" and clip["preset_id"] == "just-chatting"
    assert clip["layout"]["mode"] == "talk"  # the preset's layout, not the channel default "auto"
