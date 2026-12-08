"""A gaming clip that asked for the camera split but was finished with the whole frame waits for a person on
every posting path, until its layout is chosen on the clip page."""
import publish_util
import pytest
from test_edit_service import api  # noqa: F401
from test_pipeline import clip as gate_clip
from test_pipeline import setup
from test_publish_storage_reject import Rig, qualify

from live_clipper import framing_review as FR
from live_clipper.publish.worker import FRAMING

sb, no_keyring = publish_util.sb, publish_util.no_keyring

FIT = {"mode": "auto", "framing_posting": True,
       "resolved": {"mode": "fit", "framing_skipped": "framing not used (no steady streamer face found)"}}


def fell_back(store, cid, layout=FIT):
    store.update("clips", cid, layout=layout)


def test_the_rule():
    assert "no steady streamer face found" in FR.reason({"layout": FIT})
    assert FR.reason({"layout": {**FIT, "resolved": {"mode": "fill"}}}) is None  # the split was made
    assert FR.reason({"layout": {**FIT, "resolved": {"mode": "split"}}}) is None  # the older camera split
    assert FR.reason({"layout": {**FIT, "mode": "manual"}}) is None  # a person chose the layout
    assert FR.reason({"layout": {**FIT, "framing_posting": False}}) is None  # the preset never asked
    assert FR.reason({"layout": {}}) is None and FR.reason(None) is None


def test_the_selection_gate_holds_until_the_layout_is_chosen(tmp_path):
    _s, store, sel, _seen = setup(tmp_path)
    ch = store.add_channel("custom", "rtmp://x/a", "rtmp://x/a", display_name="streamer_alpha")
    cid = gate_clip(store, ch)
    assert sel.gate(cid, "en")["decision"] == "qualified"
    fell_back(store, cid)
    held = sel.gate(cid, "en")
    assert held["decision"] == "held"
    assert any("camera split could not be confirmed" in r for r in held["reasons"])
    fell_back(store, cid, {**FIT, "mode": "manual"})
    assert sel.gate(cid, "en")["decision"] == "qualified"


def test_a_queued_delivery_is_held_and_post_or_retry_cannot_bypass_it(sb, tmp_path):  # noqa: F811
    r = Rig(sb, tmp_path)
    cid = r.clip()
    qualify(r, cid)  # decided before the rule existed
    did = r.deliver(cid)
    fell_back(r.clips, cid)
    r.w.drain()
    d = r.w.row(did)
    assert d["status"] == "held" and d["history"][-1]["detail"] == FRAMING
    for press in (r.w.pub.post, r.w.pub.retry):
        with pytest.raises(ValueError, match="Pick this clip's layout first"):
            press(did)
        assert r.w.row(did)["post_approved"] == 0
    fell_back(r.clips, cid, {**FIT, "mode": "manual"})  # the layout chosen on the clip page
    r.w.pub.post(did)
    r.w.drain()
    assert r.w.row(did)["status"] == "published"


def test_the_bell_lists_the_hold_with_a_way_to_fix_it(api):  # noqa: F811
    from tests.edit_util import make_clip

    c, eng, topics = api
    ch = eng.store.add_channel("custom", "streamer_alpha", "rtmp://x/a")
    cid = make_clip(eng, channel_id=ch)
    eng.store.update("clips", cid, files={"final": {"en": "final_en.mp4"}, "final_version": {"en": 1}})
    (eng.clip_dir(cid) / "final_en.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"x" * 100)
    fell_back(eng.store, cid)
    got = c.get("/api/attention").json()
    item = next(i for i in got["items"] if i["type"] == "Layout check")
    assert item["action"] == {"label": "Pick the layout", "link": f"#/clips/{cid}"}
    assert "no steady streamer face found" in item["why"]
    assert eng.publisher.on_language_ready(cid, "en", force=True) is False  # a forced hand-off too
    r = c.post(f"/api/clips/{cid}/publish", json={"lang": "en"})
    assert r.status_code == 409 and "Pick this clip's layout first" in r.json()["detail"]
    assert not [t for t, _ in topics if t == "edit.clip_ready"]
