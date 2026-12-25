"""With the disk-cap rule on, clips that only the selection rules rejected go first, oldest first,
before the cap is reached, so live work keeps its room. A clip a person decided about, one with a mixed
decision, one that was handed to a destination, one on the no-repost list and every other clip stay as before.

Real clip store and files; everything is synthetic."""
from publish_util import no_keyring, sb  # noqa: F401
from test_publish_storage_reject import Rig, outside_claim, with_outside_sender

from live_clipper.maintenance import AUTO_REJECTED_REASON, BELOW_THRESHOLD_REASON, MB, ROOM_BEFORE_CAP

SIZE = 3                                                       # MB of each synthetic clip
UNFINISHED = ("preview.mp4", "source.ts")                      # no finished video was made for it


def new(r, n):
    return [r.clip(mb=SIZE, files=UNFINISHED) for _ in range(n)]


def rig(sb, tmp_path, rules=("clean_when_full",), cap_mb=40):  # noqa: F811
    r = Rig(sb, tmp_path)
    r.w.ctx.settings.set("storage.cleanup_rules", list(rules))
    r.w.ctx.settings.set("storage.cap_gb", cap_mb / 1024)       # the room kept is a tenth of so small a cap
    return r


def decided(r, cid, **by_lang):
    r.clips.merge_json("clips", cid, "trigger", {"selection": {
        lg: {"decision": d, "reasons": ["synthetic"]} for lg, d in by_lang.items()}})


def plan(r):
    return [(a.clip_id, a.reason) for a in r.m.plan() if a.action == "delete_clip"]


def test_rejected_clips_go_oldest_first_until_there_is_room_again(sb, tmp_path):  # noqa: F811
    r = rig(sb, tmp_path)
    ids = new(r, 12)                 # 36 MB of 40: inside the cap, not the room
    for cid in ids[:6]:
        decided(r, cid, en="rejected")
    for cid in ids[6:]:
        decided(r, cid, en="held")
    gone = plan(r)
    assert gone and all(why == AUTO_REJECTED_REASON for _cid, why in gone)
    assert [int(cid) for cid, _ in gone] == ids[:len(gone)]   # oldest first, only as many as needed
    assert len(gone) < 6
    r.m.cycle()
    assert all(not r.folder(int(c)).exists() for c, _ in gone) and all(r.folder(c).exists() for c in ids[6:])


def test_any_decision_of_a_person_or_any_trace_of_posting_keeps_a_rejected_clip(sb, tmp_path):  # noqa: F811
    r = rig(sb, tmp_path)
    ids = new(r, 13) + [r.clip(mb=SIZE)]                       # the last one has a finished video
    for cid in ids:
        decided(r, cid, en="rejected")
    r.clips.merge_json("clips", ids[0], "trigger", {"review": {"gameplay": {"state": "approved"}}})
    decided(r, ids[1], en="rejected", es="held")               # one language still waits
    r.clips.merge_json("clips", ids[2], "files", {"layout_chosen": True})
    r.db.execute("INSERT INTO publish_clips VALUES(?,?,?,?,?)", (ids[3], "en", None, "{}", 1.0))  # handed
    r.w.ctx.settings.set("publish.no_repost_clips", [ids[4]])
    r.clips.merge_json("clips", ids[5], "trigger", {"review": {"subtitles": {"token": "t"}}})
    r.clips.merge_json("clips", ids[6], "files", {"edit_incomplete": True})
    with_outside_sender(r)
    outside_claim(r, ids[7], "tiktok", pending=0, published=False)   # an old, settled claim of the sender
    r.db.execute("INSERT INTO maintenance_delivery VALUES(?,?,?,?,?)",
                 ("d", str(ids[8]), "youtube", "failed", 1))
    r.clips.update("clips", ids[9], status="rendering")
    r.clips.merge_json("clips", ids[10], "trigger", {"selection": ["rejected"]})   # no decision per language
    r.clips.merge_json("clips", ids[11], "files", {"edit_count": 1})                # edited, no video left
    r.clips.merge_json("clips", ids[12], "files", {"final_version": {"en": 1}})     # a version left behind
    gone = {int(c) for c, _ in plan(r)}
    assert not gone & set(ids)                                 # every one of them stays


def test_a_rejected_clip_whose_video_waits_to_be_asked_for_stays(sb, tmp_path):  # noqa: F811
    r = rig(sb, tmp_path)
    ids = new(r, 12)
    for cid in ids:
        decided(r, cid, en="rejected")
        r.clips.merge_json("clips", cid, "captions", {"es": {"final_status": "on_request"}})   # not judged
    for cid in ids[:3]:
        r.clips.merge_json("clips", cid, "captions", {"en": {"final_status": "on_request"}})   # not rendered
    gone = {int(c) for c, _ in plan(r)}
    assert gone and not gone & set(ids[:3])


def test_nothing_goes_early_without_the_disk_cap_rule(sb, tmp_path):  # noqa: F811
    r = rig(sb, tmp_path, rules=("expire_posted",))
    for cid in new(r, 12):
        decided(r, cid, en="rejected")
    assert plan(r) == []


def test_nothing_goes_early_while_there_is_room(sb, tmp_path):  # noqa: F811
    r = rig(sb, tmp_path, cap_mb=1024)
    for cid in new(r, 4):
        decided(r, cid, en="rejected")
    assert plan(r) == [] and ROOM_BEFORE_CAP == 2 * 1024 * MB


def test_a_clip_decided_about_after_the_plan_is_left_in_place(sb, tmp_path):  # noqa: F811
    r = rig(sb, tmp_path)
    ids = new(r, 12)
    for cid in ids:
        decided(r, cid, en="rejected")
    acts = [a for a in r.m.plan() if a.reason == AUTO_REJECTED_REASON]
    first = int(acts[0].clip_id)
    decided(r, first, en="qualified")                          # a new decision since the plan
    res = r.m.execute(acts)
    assert r.folder(first).exists() and res


LOW = "chat spike 1.9x is below this auto-post rule's threshold (3x)"


def low(r, cid, *extra, lang="en"):
    held = {"decision": "held", "reasons": [LOW, *extra]}
    r.clips.merge_json("clips", cid, "trigger", {"selection": {lang: held}})


def test_below_threshold_clips_go_after_rejected_ones_only_where_the_owner_ticked_it(sb, tmp_path):  # noqa: F811
    r = rig(sb, tmp_path, rules=("clean_when_full", "shed_below_threshold"))
    first = [r.clip(mb=SIZE) for _ in range(12)]               # their first automatic videos were made
    for cid in first:
        low(r, cid, "held for review: no coherent speech detected")   # another automated reason beside it
    rejected = new(r, 1)
    decided(r, rejected[0], en="rejected")
    gone = plan(r)
    assert gone[0] == (str(rejected[0]), AUTO_REJECTED_REASON)          # the rejected one goes first
    assert gone[1:] and all(why == BELOW_THRESHOLD_REASON for _c, why in gone[1:])
    assert [int(c) for c, _ in gone[1:]] == first[:len(gone) - 1]      # then the oldest below threshold
    r.w.ctx.settings.set("storage.cleanup_rules", ["clean_when_full"])
    assert [why for _c, why in plan(r)] == [AUTO_REJECTED_REASON]      # not ticked: none of them


def test_a_below_threshold_clip_anyone_or_anything_touched_stays(sb, tmp_path):  # noqa: F811
    r = rig(sb, tmp_path, rules=("clean_when_full", "shed_below_threshold"))
    ids = [r.clip(mb=SIZE) for _ in range(14)]
    for cid in ids:
        low(r, cid)
    r.clips.merge_json("clips", ids[0], "files", {"final_version": {"en": 2}})      # rendered again
    r.clips.merge_json("clips", ids[1], "files", {"edit_count": 1})                 # edited
    r.clips.merge_json("clips", ids[2], "trigger", {"override": {"output.preset_id": "x"}})
    r.clips.update("clips", ids[3], overrides={"captions": {"size_frac": 0.07}})
    r.clips.merge_json("clips", ids[4], "trigger", {"review": {"subtitles": {"token": "t"}}})
    r.clips.merge_json("clips", ids[5], "trigger", {"selection": {
        "en": {"decision": "held", "reasons": [LOW]}, "es": {"decision": "qualified", "reasons": []}}})
    r.clips.merge_json("clips", ids[6], "trigger", {"selection": {"en": {"decision": "held",
                                                                         "reasons": ["held for review: x"]}}})
    r.w.ctx.settings.set("publish.no_repost_clips", [ids[7]])
    r.db.execute("INSERT INTO publish_clips VALUES(?,?,?,?,?)", (ids[8], "en", None, "{}", 1.0))
    gone = {int(c) for c, _ in plan(r)}
    assert gone and not gone & set(ids[:9])
