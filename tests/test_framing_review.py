"""A gaming clip whose finished video was rendered with the whole frame because no camera split was found
waits for a person on every posting path, until a video with a chosen layout has been rendered."""
import publish_util
import pytest
from test_edit_service import api  # noqa: F401
from test_pipeline import clip as gate_clip
from test_pipeline import setup
from test_publish_storage_reject import Rig, qualify

from live_clipper import editorial, framing, render, talk_layout
from live_clipper import framing_review as FR
from live_clipper.publish.worker import FRAMING
from tests.edit_util import make_engine

sb, no_keyring = publish_util.sb, publish_util.no_keyring

SKIPPED = "framing not used (no steady streamer face found)"
FIT = {"requested": "auto", "mode": "fit", "framing_skipped": SKIPPED}  # render.snapshot of a fallback video
SPLIT = {"requested": "split", "mode": "split"}  # a video rendered after a person chose the split
AUTO = {"mode": "auto", "framing_posting": True}
TALK = "held for review: the talking-on-camera layout"


def rendered(store, cid, snap=FIT, layout=AUTO):
    """A new finished English video made with `snap`, as postprocess records it."""
    f = store.clip(cid).get("files") or {}
    v = int((f.get("final_version") or {}).get("en", 0)) + 1
    f.setdefault("final", {})["en"] = "final_en.mp4"
    f.setdefault("final_version", {})["en"] = v
    f.setdefault("final_layout", {}).setdefault("en", {})[str(v)] = snap
    store.update("clips", cid, files=f, layout=layout)


def clip(snap=FIT, layout=AUTO, trigger=None):
    return {"layout": layout, "trigger": trigger or {}, "files": {
        "final": {"en": "final_en.mp4"}, "final_version": {"en": 1}, "final_layout": {"en": {"1": snap}}}}


def test_the_rule_reads_the_finished_video():
    assert SKIPPED in FR.reason(clip())
    assert FR.reason(clip({"requested": "auto", "mode": "fill"})) is None  # the split was made
    assert FR.reason(clip({"requested": "auto", "mode": "split"})) is None  # the older camera split
    guessed = {"requested": "auto", "mode": "split", "framing_skipped": SKIPPED,  # detector fallback split
               "facecam": [0.534, 0.647, 0.114, 0.278]}                       # floating inside the picture
    assert SKIPPED in FR.reason(clip(guessed))  # e.g. a game portrait taken for the camera: held
    assert SKIPPED in FR.reason(clip({**guessed, "facecam": None}))  # no box recorded proves nothing
    for cam in ([0.0, 0.444, 0.322, 0.556], [0.709, 0.767, 0.094, 0.233], [0.0, 0.0, 0.191, 0.465]):
        assert FR.reason(clip({**guessed, "facecam": cam})) is None  # a stream camera against an edge posts
    assert FR.reason(clip({**guessed, "requested": "split"}, {"mode": "split"})) is None  # a person's choice
    assert FR.reason(clip({"requested": "fit", "mode": "fit"}, {"mode": "fit"})) is None  # chosen on purpose
    assert FR.reason(clip(layout={"mode": "split", "framing_posting": True})) is not None  # old video still
    assert FR.reason(clip(layout={"mode": "auto"})) is None  # not gaming: other formats are not held here
    played = {"editorial": {"version": editorial.VERSION, "kind": "gameplay"}}
    assert FR.reason(clip(layout={"mode": "auto"}, trigger=played)) is not None  # gaming without the flag
    no_record = {"layout": {**AUTO, "resolved": {"mode": "split"}}, "files": {"final": {"en": "f.mp4"}}}
    assert FR.MISSING in FR.reason(no_record)  # nothing proves the split, whatever the layout says now
    stale = clip(SPLIT, {"mode": "split", "framing_posting": True})
    stale["files"]["final_version"]["en"] = 2  # the record names an older video
    assert FR.MISSING in FR.reason(stale)
    malformed = clip(layout={"mode": "auto"}, trigger=played)
    malformed["files"]["final_layout"] = {"en": "not a record"}
    assert FR.MISSING in FR.reason(malformed)
    assert FR.reason({"layout": AUTO}) is None and FR.reason(None) is None  # no video yet: nothing to send


def test_confirmed_gameplay_posts_the_whole_picture_when_the_stream_cuts_its_camera_off():
    """No camera split can show a face the stream itself cuts off, so there is nothing to wait for."""
    cut = {**FIT, "framing_skipped": f"framing not used (no usable camera box ({framing.CUT_OFF} (only 1.14x "
                                     "as tall as wide); a person can choose the layout), so ...)"}

    def held(snap=cut, layout=AUTO, **verdict):
        ed = {"version": editorial.VERSION, "state": "qualified", "kind": "gameplay", **verdict}
        return FR.reason(clip(snap, layout, {"editorial": ed}))

    assert held() is None and held(kind="reaction") is None
    assert held(layout={"mode": "auto"}) is None                    # gaming without the flag: the same
    assert held(FIT) is not None                                    # every other layout doubt still waits
    before = "the face looks cut off by the edge of the stream's camera (only 1.14x as tall as wide)"
    assert held({**FIT, "framing_skipped": before}) is not None     # 0.5.9 said it with fewer checks
    assert held({**cut, "mode": "split", "facecam": [0.5, 0.6, 0.1, 0.2]}) is not None  # a guessed camera
    assert held(state="unknown", kind="") is not None               # the game was not confirmed on screen
    assert held(kind="opinion") is not None
    assert held(state="rejected") is not None
    assert held(version=-1) is not None                             # a verdict of an older check
    assert FR.reason(clip(cut)) is not None                         # no verdict at all
    played = {"version": editorial.VERSION, "state": "qualified", "kind": "gameplay"}
    asked = clip(cut, trigger={"editorial": played})
    asked["files"]["avatar"] = {"version": 1, "box": [0.1, 0.6, 0.2, 0.3]}  # "is this the streamer?" is open
    assert FR.reason(asked) is not None and FR.repairable(asked, "en")


def test_a_camera_the_detector_cannot_find_is_pinned_in_a_preset():
    """A VTuber avatar (an animated drawing at a frame edge, no face the model trusts in most frames) is not
    detected automatically. A preset that pins the split on its area is the reliable path: every new clip
    starts with that split, it is never re-detected and it is not held. "auto" with the same area is checked
    per clip for a real face, which an avatar fails: whole frame, held."""
    box = [0.135, 0.68, 0.17, 0.32]
    eng = make_engine()
    eng.presets.create({"id": "avatar", "name": "Avatar camera", "layout": {"mode": "split", "facecam": box}})
    lay = eng.store.clip(eng.create_clip(1, 0.0, 30.0, 15.0, preset_id="avatar"))["layout"]
    assert lay["mode"] == "split" and lay["facecam"] == box
    assert not render.needs_detection(lay, {"source": "x"})  # never re-detected
    snap = render.snapshot(lay)
    assert (snap["requested"], snap["mode"], snap["facecam"]) == ("split", "split", box)
    assert FR.reason(clip(snap, {**lay, "framing_posting": True})) is None
    no_face = {"facecam": None, "reason": "no face inside the webcam area"}  # faces.validate on an avatar
    auto = render.resolve({**AUTO, "facecam": box}, no_face)
    assert render.snapshot(auto)["mode"] == "fit" and FR.reason(clip(render.snapshot(auto), auto)) is not None


def test_a_talking_clip_always_waits_whatever_its_video_or_verdict_says():
    stamped = {"format_id": "just-chatting"}
    for trig in (stamped, {"editorial": {"version": editorial.VERSION, "kind": "talk"}},
                 {"editorial": {"version": -1, "kind": "talk"}},  # an outdated verdict still marks it
                 {"editorial": {"version": -1, "kind": "", "signals": {"scene": None}}},
                 {**stamped, "editorial": {"version": editorial.VERSION, "kind": "gameplay"}}):
        bogus, chosen_fit = {"requested": "bogus", "mode": "bogus"}, {"requested": "fit", "mode": "fit"}
        for snap in (FIT, SPLIT, bogus, chosen_fit):
            assert FR.reason(clip(snap, {"mode": "fit"}, trig)).startswith(TALK), (trig, snap)
        bare = clip(trigger=trig)
        bare["files"]["final_layout"] = {}
        assert FR.reason(bare).startswith(TALK)
    game = clip(layout={"mode": "auto"}, trigger={"format_id": "gta-vi"})
    assert FR.reason(game) is None  # games unchanged


def talk_snapshot(**part):
    decision = {"mode": "talk", "talk_version": talk_layout.VERSION, "source": [1280, 720],
                "parts": [{"start": 0.0, "end": 30.0, "flags": [], **part}]}
    return render.snapshot(render.resolve_talk({"mode": "talk"}, decision, window={"duration": 30.0}))


TALKED = talk_snapshot(kind="follow", crop=[400, 0, 404, 720], pan=[[0.125, 400], [29.875, 400]])
REACTION = talk_snapshot(kind="reaction", cam=[0.0, 0.0, 0.25, 0.25], content=[400, 0, 594, 720],
                         flags=[talk_layout.RIGHTS])


def test_destination_boxes_may_share_an_edge_but_never_cover_each_other():
    left, right = [0, 0, .5, .22], [.5, 0, .5, .22]
    board = [0, .44, 1, .56]
    assert FR.valid_destinations([left, right, board])
    assert FR.valid_destinations([[0, .1, 1, .2], [0, .3, 1, .7]])
    for boxes in (
        [left, right, [0, 0, 1, .44]],  # board over both people
        [left, right, [.1, .05, .1, .05]],  # entirely inside the first, clear of the second
        [left, [.4999, 0, .5, .22], board],
        [left, left], [left, []], [left, [0, .44, 1, 0]], [left, [0, .44, 1, float("nan")]],
        [left, [0, .44, True, .56]], [left, [0, .44, 1, .6]], [left], None,
    ):
        assert not FR.valid_destinations(boxes), boxes


def test_only_the_current_render_of_each_language_is_checked_for_overlapping_boxes():
    panels = [[640, 0, 320, 300], [960, 0, 320, 300], [0, 0, 640, 640]]
    boxes = [[0, 0, .5, .22], [.5, 0, .5, .22], [0, .44, 1, .56]]
    good = talk_snapshot(kind="shared", panels=panels, boxes=boxes, band=[.22, .44])
    # The two speaker panels overlap above the caption band. All other geometry is valid.
    overlap = [boxes[0], [.49, 0, .5, .22], boxes[2]]
    bad = talk_snapshot(kind="shared", panels=panels, boxes=overlap, band=[.22, .44])
    assert bad["parts"][0]["flags"] == [talk_layout.INVALID]
    c = clip(good, {"mode": "fit"})
    c["files"]["final"]["es"] = "final_es.mp4"
    c["files"]["final_version"]["es"] = 1
    c["files"]["final_layout"]["es"] = {"1": bad, "2": good}
    assert FR.reason(c, "en") is None
    assert talk_layout.INVALID in FR.reason(c, "es")
    assert FR.reason(c).startswith(TALK)
    c["files"]["final_version"]["es"] = 2
    assert FR.reason(c) is None


def test_a_board_over_the_speakers_renders_wide_and_still_waits_after_a_layout_edit():
    part = {"kind": "shared", "start": 0, "end": 10, "flags": [], "band": [.22, .44],
            "panels": [[640, 0, 320, 300], [960, 0, 320, 300], [0, 0, 640, 640]],
            "boxes": [[0, 0, .5, .22], [.5, 0, .5, .22], [0, 0, 1, .44]]}
    decision = {"mode": "talk", "talk_version": talk_layout.VERSION, "source": [1280, 720],
                "parts": [part]}
    layout = render.resolve_talk({"mode": "talk"}, decision, window={"duration": 10})
    snap = render.snapshot(layout)
    wide = {"parts": [{"kind": "wide", "start": 0, "end": 10}]}
    assert talk_layout.graph(layout["resolved"], 1080, 1920) == talk_layout.graph(wide, 1080, 1920)
    assert talk_layout.INVALID in FR.reason(clip(snap, {"mode": "fit"}), "en")
    assert FR.reason(clip(TALKED, layout)) is None


def test_unstamped_talk_render_still_needs_verification_after_manual_approval():
    chosen = {"mode": "fit", "pin": True}
    c = clip(REACTION, chosen, {"review": {"gameplay": {"state": "approved"}}})
    c["files"]["layout_chosen"] = True
    assert talk_layout.RIGHTS in FR.reason(c, "en")
    assert not FR.repairable(c, "en")
    for snap in (talk_snapshot(kind="reaction"), {**TALKED, "talk_version": talk_layout.VERSION - 1},
                 {**TALKED, "parts": []}, {"requested": "talk", "mode": "fit"}):
        assert FR.reason(clip(snap, chosen)).startswith(TALK)
    assert FR.reason(clip(TALKED, chosen)) is None


def test_unstamped_talk_check_uses_only_the_finished_language_and_version():
    c = clip(TALKED, {"mode": "fit"})
    files = c["files"]
    files["final"]["es"] = "final_es.mp4"
    files["final_version"]["es"] = 2
    files["final_layout"]["es"] = {"1": TALKED, "2": REACTION}
    assert FR.reason(c, "en") is None
    assert talk_layout.RIGHTS in FR.reason(c, "es")
    assert talk_layout.RIGHTS in FR.reason(c)
    files["final_version"]["es"] = 3
    assert FR.reason(c, "es").startswith(TALK)  # neither old record verifies the replacement
    for bad in ("missing", {"mode": "unknown"}, {"requested": "talk"}):
        files["final_layout"]["es"]["3"] = bad
        assert FR.reason(c, "es").startswith(TALK)
    files["final_layout"]["es"]["3"] = {"requested": "fit", "mode": "fit"}
    assert FR.reason(c) is None  # an intentional non-talk rerender supersedes the old reaction
    c["layout"] = {"mode": "talk"}
    assert FR.reason(c, "es") is None  # a later layout choice has not changed the finished video
    files["final_layout"]["es"] = {}
    assert FR.reason(c, "es").startswith(TALK)
    del files["final"]["es"]
    assert FR.reason(c) is None and FR.reason(c, "es") is None


def test_a_verified_talk_language_does_not_clear_a_gaming_hold_in_another():
    c = clip(TALKED, AUTO)
    files = c["files"]
    files["final"]["es"] = "final_es.mp4"
    files["final_version"]["es"] = 1
    files["final_layout"]["es"] = {"1": FIT}
    assert FR.reason(c, "en") is None
    assert SKIPPED in FR.reason(c, "es") and FR.reason(c) == FR.reason(c, "es")
    assert FR.repairable(c, "es")


def test_unstamped_reaction_blocks_forced_handoff_and_explicit_publish(api):  # noqa: F811
    from tests.edit_util import make_clip

    client, eng, topics = api
    ch = eng.store.add_channel("custom", "streamer_alpha", "rtmp://x/a")
    cid = make_clip(eng, channel_id=ch)
    rendered(eng.store, cid, REACTION, {"mode": "fit"})
    (eng.clip_dir(cid) / "final_en.mp4").write_bytes(bytes(4) + b"ftypmp42" + b"x" * 100)
    assert eng.publisher.on_language_ready(cid, "en", force=True) is False
    response = client.post(f"/api/clips/{cid}/publish", json={"lang": "en"})
    assert response.status_code == 409 and talk_layout.RIGHTS in response.json()["detail"]
    assert not [t for t, _ in topics if t == "edit.clip_ready"]


def test_unstamped_reaction_blocks_selection_and_queued_delivery(sb, tmp_path):  # noqa: F811
    _s, store, sel, _seen = setup(tmp_path)
    ch = store.add_channel("custom", "rtmp://x/a", "rtmp://x/a", display_name="streamer_alpha")
    cid = gate_clip(store, ch)
    rendered(store, cid, REACTION, {"mode": "auto"})
    held = sel.gate(cid, "en")
    assert held["decision"] == "held" and any(talk_layout.RIGHTS in r for r in held["reasons"])
    (tmp_path / "w").mkdir()
    r = Rig(sb, tmp_path / "w")
    cid = r.clip(review="approved")
    qualify(r, cid)
    did = r.deliver(cid)
    rendered(r.clips, cid, REACTION, {"mode": "fit"})
    r.w.drain()
    assert r.w.row(did)["status"] == "held" and r.w.row(did)["attempts"] == 0
    for press in (r.w.pub.post, r.w.pub.retry):
        with pytest.raises(ValueError, match="Pick this clip's layout first"):
            press(did)
        assert r.w.row(did)["post_approved"] == 0


def test_a_talking_clip_waits_at_the_gate_and_in_the_worker_until_a_verified_talk_video_exists(sb, tmp_path):  # noqa: F811
    _s, store, sel, _seen = setup(tmp_path)
    ch = store.add_channel("custom", "rtmp://x/a", "rtmp://x/a", display_name="streamer_alpha")
    cid = gate_clip(store, ch)
    store.merge_json("clips", cid, "trigger", {"format_id": "just-chatting"})
    rendered(store, cid, SPLIT, {"mode": "split"})
    held = sel.gate(cid, "en")
    assert held["decision"] == "held" and any(r.startswith(TALK) for r in held["reasons"])
    rendered(store, cid, TALKED, {"mode": "talk"})
    assert not any(r.startswith(TALK) for r in sel.gate(cid, "en")["reasons"])
    (tmp_path / "w").mkdir()
    r = Rig(sb, tmp_path / "w")
    cid = r.clip()
    qualify(r, cid)
    did = r.deliver(cid)
    r.clips.merge_json("clips", cid, "trigger", {"format_id": "just-chatting"})
    rendered(r.clips, cid, SPLIT, {"mode": "split"})
    r.w.drain()
    assert r.w.row(did)["status"] == "held" and r.w.row(did)["history"][-1]["detail"] == FRAMING
    assert FR.pending(r.clips.clip(cid), "en")  # what the private sender reads at plan and claim
    rendered(r.clips, cid, TALKED, {"mode": "talk"})  # the verified talk video, rendered
    assert not FR.pending(r.clips.clip(cid), "en")
    r.w.pub.post(did)
    r.w.drain()
    assert r.w.row(did)["status"] == "published"  # the local test provider: nothing leaves this computer


def test_the_selection_gate_holds_until_a_chosen_layout_is_rendered(tmp_path):
    _s, store, sel, _seen = setup(tmp_path)
    ch = store.add_channel("custom", "rtmp://x/a", "rtmp://x/a", display_name="streamer_alpha")
    cid = gate_clip(store, ch)
    assert sel.gate(cid, "en")["decision"] == "qualified"
    rendered(store, cid)
    held = sel.gate(cid, "en")
    assert held["decision"] == "held"
    assert any("camera split could not be confirmed" in r for r in held["reasons"])
    store.update("clips", cid, layout={"mode": "split", "framing_posting": True})  # chosen, not rendered yet
    assert sel.gate(cid, "en")["decision"] == "held"
    rendered(store, cid, SPLIT, {"mode": "split", "framing_posting": True})
    assert sel.gate(cid, "en")["decision"] == "qualified"


def test_a_queued_delivery_is_held_and_post_or_retry_cannot_bypass_it(sb, tmp_path):  # noqa: F811
    r = Rig(sb, tmp_path)
    cid = r.clip()
    qualify(r, cid)  # decided before the rule existed
    did = r.deliver(cid)
    rendered(r.clips, cid)
    r.w.drain()
    d = r.w.row(did)
    assert d["status"] == "held" and d["history"][-1]["detail"] == FRAMING
    for press in (r.w.pub.post, r.w.pub.retry):
        with pytest.raises(ValueError, match="Pick this clip's layout first"):
            press(did)
        assert r.w.row(did)["post_approved"] == 0
    rendered(r.clips, cid, SPLIT, {"mode": "split", "framing_posting": True})  # the chosen layout, rendered
    r.w.pub.post(did)
    r.w.drain()
    assert r.w.row(did)["status"] == "published"


def test_the_bell_lists_the_hold_and_every_manual_path_is_refused(api):  # noqa: F811
    from tests.edit_util import make_clip

    c, eng, topics = api
    ch = eng.store.add_channel("custom", "streamer_alpha", "rtmp://x/a")
    cid = make_clip(eng, channel_id=ch)
    rendered(eng.store, cid)
    (eng.clip_dir(cid) / "final_en.mp4").write_bytes(bytes(4) + b"ftypmp42" + b"x" * 100)
    got = c.get("/api/attention").json()
    item = next(i for i in got["items"] if i["type"] == "Layout check")
    assert item["action"] == {"label": "Pick the layout", "link": f"#/clips/{cid}"}
    assert SKIPPED in item["why"]
    assert eng.publisher.on_language_ready(cid, "en", force=True) is False  # a forced hand-off
    r = c.post(f"/api/clips/{cid}/publish", json={"lang": "en"})
    assert r.status_code == 409 and "Pick this clip's layout first" in r.json()["detail"]
    assert not [t for t, _ in topics if t == "edit.clip_ready"]


def test_the_bell_shows_a_layout_check_only_when_the_layout_is_what_stops_the_clip(api):  # noqa: F811
    from tests.edit_util import make_clip

    c, eng, _topics = api
    ch = eng.store.add_channel("custom", "streamer_alpha", "rtmp://x/a")
    cid = make_clip(eng, channel_id=ch)
    rendered(eng.store, cid)
    (eng.clip_dir(cid) / "final_en.mp4").write_bytes(bytes(4) + b"ftypmp42" + b"x" * 100)
    why = FR.reason(eng.store.clip(cid))

    def listed(selection):
        eng.store.merge_json("clips", cid, "trigger", {"selection": {"en": selection}})
        return any(i["type"] == "Layout check" for i in c.get("/api/attention").json()["items"])

    assert listed({"decision": "held", "reasons": [why]})  # only the layout: a person can act on it
    assert listed({"decision": "qualified", "reasons": []})
    assert not listed({"decision": "held", "reasons": ["chat spike 2.5x is below the threshold (2.6x)", why]})
    assert not listed({"decision": "rejected", "reasons": ["rejected by the user"]})
    from live_clipper import subtitle_review as SR
    assert listed({"decision": "held", "reasons": [SR.HOLD, why]})  # both are a person's to fix
