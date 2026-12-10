"""Every channel follows what the streamer shows now: a format saved on a channel decides only when the
channel locks it, a switch mid-stream gives the new moment its own route, and a moment that spans the
switch is held for a person. Synthetic data."""
import asyncio
import time
import types

from test_pipeline import setup
from test_routing import LIVE

from live_clipper import formats, routing
from live_clipper.engine import Engine
from live_clipper.events import Trigger


def _route(tmp_path, *, pin=None, locked=None, topic=LIVE):
    _s, store, sel, _ = setup(tmp_path)
    routing.write(store.db, True, ["fortnite", "just-chatting"], 0)
    ch = store.add_channel("custom", "rtmp://x/a", "rtmp://x/a", display_name="streamer_alpha")
    store.update("channels", ch, format_id=pin)
    if locked is not None:
        store.merge_json("channels", ch, "settings", {"format_locked": locked})
    eng = types.SimpleNamespace(selection=sel, store=store,
                                settings=types.SimpleNamespace(topic_category_evidence=True))
    m = types.SimpleNamespace(id=ch, ch={"format_id": pin}, fmt=formats.active(), gated=False)
    return Engine.route(eng, m, topic)


def test_a_saved_format_that_is_not_locked_follows_the_live_category(tmp_path):
    r = _route(tmp_path, pin="gta-vi")
    assert r == {"by": "category", "format_id": "fortnite", "category": "Fortnite",
                 "unlocked_format": "gta-vi"}


def test_a_locked_format_is_the_channels_exception(tmp_path):
    assert _route(tmp_path, pin="gta-vi", locked=True) == {"by": "channel", "format_id": "gta-vi"}


def test_unknown_or_stale_evidence_is_held_never_judged_by_the_unlocked_format(tmp_path):
    for topic in ({**LIVE, "observed_at": None}, {**LIVE, "source": "probe"}, {**LIVE, "category": ""}):
        r = _route(tmp_path / str(len(str(topic))), pin="gta-vi", topic=topic)
        assert r["format_id"] == routing.HELD and r["held"] and r["unlocked_format"] == "gta-vi"


def _captures(tmp_path, steps, chosen=("fortnite", "just-chatting"), between=None):
    """Arm a channel, then one chat spike per (seconds ago, category) with that category freshly reported."""
    s, store, _sel, _ = setup(tmp_path)
    routing.write(store.db, True, list(chosen), 0)
    eng = Engine(s, store, None)
    eng.edit.presets.seed()                                     # the shipped presets, as at app start
    ch = store.add_channel("custom", "rtmp://x/b", "rtmp://x/b", display_name="streamer_alpha")
    store.update("channels", ch, format_id="gta-vi")          # a legacy saved format, not locked
    ids = []

    async def go():
        eng.arm(ch)
        m = eng.monitors[ch]

        async def no_cut(*a):
            return None

        eng._process = no_cut
        now = time.time()
        for ago, category in steps:
            status = {"state": "live", "title": "late night", "category": category, "source": "official"}
            m.note_status(status, 60, 60)
            at = now - ago
            trig = Trigger(channel_id=ch, reason="r", kind="chat_spike", burst_start=at, action_time=at,
                           delay=4.0, detected_at=at + 4)
            ids.append(eng.on_trigger(m, trig))
            if between:
                between(store, ids)
        await asyncio.sleep(0)
        await eng.stop()

    asyncio.run(go())
    return store, ids, eng


def test_a_switch_mid_stream_gives_the_new_moment_its_own_route_and_holds_the_boundary(tmp_path):
    store, ids, _eng = _captures(tmp_path, [(30, "Fortnite"), (25, "Just Chatting")])
    first, second = ids
    assert first is not None and second is not None and first != second   # not merged across the switch
    a, b = store.clip(first)["trigger"]["routing"], store.clip(second)["trigger"]["routing"]
    assert a["format_id"] == "fortnite" and "runs into a switch" in a["held"]   # unsent: waits too
    assert b["format_id"] == "just-chatting" and "live content changed" in b["held"]
    why = routing.hold_reason(store.clip(second), {"fortnite", "just-chatting"})
    assert why.startswith("held for review")


def test_repeated_bursts_in_the_same_category_still_merge(tmp_path):
    store, ids, _eng = _captures(tmp_path, [(30, "Just Chatting"), (25, "Just Chatting")])
    assert ids[0] is not None and ids[1] is None                              # merged into the first clip
    t = store.clip(ids[0])["trigger"]
    assert t["routing"]["format_id"] == "just-chatting" and len(t["merged"]) == 1


def test_far_apart_moments_in_different_categories_are_each_routed_without_a_boundary_hold(tmp_path):
    store, ids, _eng = _captures(tmp_path, [(600, "Fortnite"), (30, "Just Chatting")])
    a, b = (store.clip(i)["trigger"]["routing"] for i in ids)
    assert (a["format_id"], b["format_id"]) == ("fortnite", "just-chatting")
    assert not a.get("held") and not b.get("held")


def test_a_third_burst_after_a_switch_merges_into_the_new_content_not_the_old(tmp_path):
    store, ids, _eng = _captures(tmp_path, [(30, "Fortnite"), (25, "Just Chatting"), (21, "Just Chatting")])
    first, second, third = ids
    assert first and second and first != second and third is None       # [1, 2, merged into 2]
    talk = store.clip(second)["trigger"]
    assert len(talk["merged"]) == 1 and "live content changed" in talk["routing"]["held"]  # still held


def test_a_fresh_install_routes_by_content_and_an_explicit_off_is_kept(tmp_path):
    _s, store, _sel, _ = setup(tmp_path)
    on, ids = routing.read(store.db)
    assert on and set(ids) == set(routing.GAMES)                     # League too: its own hold applies
    routing.write(store.db, False, ["fortnite"], 0)
    assert routing.read(store.db) == (False, ["fortnite"])


def test_league_routes_to_its_own_format_and_preset_but_waits_and_other_content_stays_neutral(tmp_path):
    store, ids, eng = _captures(tmp_path, [(900, "League of Legends"), (600, "Movie Night"), (300, "")],
                                chosen=routing.GAMES)
    lol, movie, unknown = (store.clip(i) for i in ids)
    r = lol["trigger"]["routing"]
    assert r["format_id"] == "league-of-legends" and not r.get("held")
    assert lol["preset_id"] == "league-of-legends"                   # its own layout preset
    assert eng.selection.gate(lol["id"], "en")["decision"] in ("held", "rejected")   # never posted on its own
    for c in (movie, unknown):
        assert c["trigger"]["routing"]["format_id"] == routing.HELD and c["trigger"]["routing"]["held"]


def test_a_return_to_the_first_content_is_its_own_held_clip_and_the_first_is_held_too(tmp_path):
    store, ids, _eng = _captures(tmp_path, [(30, "Fortnite"), (26, "Just Chatting"), (22, "Fortnite")])
    first, second, third = ids
    assert len({first, second, third}) == 3                     # A, B, A: never folded into the first A
    a, b, c = (store.clip(i)["trigger"]["routing"] for i in ids)
    assert (a["format_id"], b["format_id"], c["format_id"]) == ("fortnite", "just-chatting", "fortnite")
    assert "runs into a switch" in a["held"]                    # unsent footage across the switch waits
    assert "live content changed" in b["held"] and "live content changed" in c["held"]
    assert f"clip {second} was just-chatting, now fortnite" in c["held"]    # the switch it actually crossed


def test_a_clip_already_queued_for_posting_is_not_re_judged_by_a_later_switch(tmp_path):
    dest_sql = ("INSERT INTO publish_destinations (provider, label, account, settings, status, status_detail,"
                " enabled, created_at) VALUES ('test', 't', '', '{}', 'connected', '', 1, 0)")
    row_sql = ("INSERT INTO publish_deliveries (clip_id, destination_id, language, idempotency_key, status,"
               " mode, history, created_at, updated_at)"
               " VALUES (?, ?, 'en', 'k', 'queued', 'auto', '[]', 0, 0)")

    def queue_first(store, ids):
        if len(ids) == 1:                       # the first clip was handed to posting already
            store.db.execute(row_sql, (ids[0], store.db.execute(dest_sql).lastrowid))

    store, ids, _eng = _captures(tmp_path, [(30, "Fortnite"), (26, "Just Chatting")], between=queue_first)
    a, b = (store.clip(i)["trigger"]["routing"] for i in ids)
    assert not a.get("held") and "live content changed" in b["held"]
