"""A changed clip never goes out on an earlier qualification or approval: while an edit runs every language
is held and a failed edit restores the decisions; the worker holds a delivery whose clip is not qualified in
its language, and one whose file is no longer the one it was queued or approved for, at the claim and again
just before each write. Synthetic clips, local sandbox provider."""

import asyncio

import publish_util
import pytest
from test_publish_storage_reject import Rig, qualify

from live_clipper import postprocess
from live_clipper.postprocess import apply_edit, validate_edit
from live_clipper.publish.worker import EDITED, EDITING, FRAMING, UNQUALIFIED, UNVERIFIED
from tests.edit_util import needs_ffmpeg
from tests.test_edit_postprocess import edit_clip  # noqa: F401

sb, no_keyring = publish_util.sb, publish_util.no_keyring  # the sandbox provider fixtures


def held(r, cid):
    r.clips.merge_json(
        "clips", cid, "trigger", {"selection": {"en": {"decision": "held", "reasons": ["edited"]}}}
    )


def detail(r, did):
    return r.w.row(did)["history"][-1]["detail"]


def test_a_qualified_clip_goes_through_the_real_adapter_handoff(sb, tmp_path):
    r = Rig(sb, tmp_path)
    cid = r.clip()
    qualify(r, cid)
    did = r.deliver(cid)
    r.w.drain()
    assert r.w.row(did)["status"] == "published"  # the last check before the upload reads the language


def test_a_queued_delivery_of_a_clip_no_longer_qualified_waits_for_a_person(sb, tmp_path):
    r = Rig(sb, tmp_path)
    cid = r.clip()
    qualify(r, cid)
    did = r.deliver(cid)
    held(r, cid)
    r.w.drain()
    d = r.w.row(did)
    assert d["status"] == "held" and detail(r, did) == UNQUALIFIED
    r.w.pub.post(did)  # the owner looked at it and pressed Post
    r.w.drain()
    assert r.w.row(did)["status"] == "published"


def change_bytes(r, cid):
    (r.folder(cid) / "final_en.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"NEW" * 3000)


def test_an_approval_never_carries_over_to_changed_bytes(sb, tmp_path):
    r = Rig(sb, tmp_path)
    r.w.ctx.settings.set("publish.mode", "manual")
    cid = r.clip()
    qualify(r, cid)
    did = r.deliver(cid)
    r.w.pub.post(did)  # approved for the file as it is now
    change_bytes(r, cid)  # e.g. an edit, a preset re-render or a Post click before the edit's swap
    r.w.drain()
    d = r.w.row(did)
    assert d["status"] == "held" and d["post_approved"] == 0 and detail(r, did) == EDITED
    r.w.pub.post(did)  # the owner looks at the new video and posts it
    r.w.drain()
    assert r.w.row(did)["status"] == "published"


def test_a_queued_delivery_of_changed_bytes_waits_and_receipts_and_reconciliations_stay(sb, tmp_path):
    r = Rig(sb, tmp_path)
    sent, waiting, checking = r.clip(), r.clip(), r.clip()
    for c in (sent, waiting, checking):
        qualify(r, c)
    done = r.deliver(sent)
    r.w.drain()
    queued, rec = r.deliver(waiting), r.deliver(checking)
    r.db.execute("UPDATE publish_deliveries SET reconcile=1, status='held' WHERE id=?", (rec,))
    for c in (sent, waiting, checking):
        change_bytes(r, c)
    r.w.drain()
    assert r.w.row(queued)["status"] == "held" and detail(r, queued) == EDITED
    assert r.w.row(done)["status"] == "published"  # a receipt is never touched
    assert r.w.row(rec)["reconcile"] == 1 and r.w.row(rec)["status"] == "held"  # nor a reconciliation


def test_the_last_check_before_a_write_refuses_a_file_that_changed_after_the_claim(sb, tmp_path):
    r = Rig(sb, tmp_path)
    cid = r.clip()
    did = r.deliver(cid)
    d, clip = r.w.row(did), r.w.store.clip(cid, "en")
    r.w.pub.media_fp(clip)  # the state read before the claim
    assert d["approved_fp"] and not r.w.pub._changed(d, clip)
    change_bytes(r, cid)
    assert r.w.pub._changed(d, clip)  # never read under the lock: an unread state counts as changed
    assert not r.w.pub._changed({**d, "approved_fp": ""}, clip)  # rows from before this version: not checked


@pytest.mark.parametrize("lang", [None, "", "en'); DROP TABLE x; --", 7])
def test_a_missing_or_odd_language_holds_nothing_and_never_errors(sb, tmp_path, lang):
    r = Rig(sb, tmp_path)
    cid = r.clip()
    held(r, cid)
    d = {"clip_id": cid, "mode": "auto", "post_approved": 0, "language": lang}
    assert r.w.pub._posting_hold(d) is None


@needs_ffmpeg
def test_an_edit_holds_every_language_while_it_runs_and_a_failure_restores_them(edit_clip, monkeypatch):  # noqa: F811
    eng, cid = edit_clip
    sel = {"en": {"decision": "qualified", "reasons": []}, "es": {"decision": "qualified", "reasons": []}}
    eng.store.merge_json("clips", cid, "trigger", {"selection": sel})
    during = {}

    async def boom(*a, **k):
        during.update(eng.store.clip(cid)["trigger"]["selection"])
        return 1, "simulated encoder failure"

    monkeypatch.setattr(postprocess, "render_video", boom)
    view = eng.for_clip(cid)
    edit = validate_edit(view, eng.store.clip(cid), {"trim": [1, 7]})
    with pytest.raises(RuntimeError, match="simulated"):
        asyncio.run(apply_edit(view, cid, **edit))
    assert {lg: v["decision"] for lg, v in during.items()} == {"en": "held", "es": "held"}
    assert eng.store.clip(cid)["trigger"]["selection"] == sel  # nothing changed: the decisions stand again


@needs_ffmpeg
def test_a_new_title_leaves_the_decision_of_a_clip_without_a_finished_video(edit_clip):  # noqa: F811
    eng, cid = edit_clip
    sel = {"en": {"decision": "held", "reasons": ["below the threshold"]}}
    eng.store.merge_json("clips", cid, "trigger", {"selection": sel})
    view = eng.for_clip(cid)
    asyncio.run(apply_edit(view, cid, **validate_edit(view, eng.store.clip(cid), {"title": {"en": "New"}})))
    c = eng.store.clip(cid)
    assert c["captions"]["en"]["title"] == "New" and c["trigger"]["selection"] == sel


@needs_ffmpeg
def test_a_trim_without_captions_re_renders_the_finished_video_and_names_no_caption_files(edit_clip):  # noqa: F811
    eng, cid = edit_clip
    d = eng.clip_dir(cid)
    (d / "final_en.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"OLD" * 2000)
    eng.store.update(
        "clips",
        cid,
        files={**eng.store.clip(cid)["files"], "final": {"en": "final_en.mp4"}, "final_version": {"en": 1}},
        captions={"en": {"final_status": "ready", "title": "A title"}},
    )
    view = eng.for_clip(cid)
    asyncio.run(apply_edit(view, cid, **validate_edit(view, eng.store.clip(cid), {"trim": [1, 7]})))
    c = eng.store.clip(cid)
    assert c["files"]["final_version"]["en"] == 2 and c["files"]["duration"] == 6
    assert b"OLD" * 10 not in (d / "final_en.mp4").read_bytes()  # the finished video follows the cut
    assert not {"srt", "vtt", "ass"} & set(c["captions"]["en"])  # no caption file was invented


def test_an_unsent_row_from_an_earlier_version_waits_and_a_reconciliation_does_not(sb, tmp_path):
    r = Rig(sb, tmp_path)
    old, checking = r.clip(), r.clip()
    for c in (old, checking):
        qualify(r, c)
    queued, rec = r.deliver(old), r.deliver(checking)
    r.db.execute("UPDATE publish_deliveries SET approved_fp='' WHERE id IN (?, ?)", (queued, rec))
    r.db.execute("UPDATE publish_deliveries SET reconcile=1, status='held' WHERE id=?", (rec,))
    r.w.drain()
    q = r.w.row(queued)
    assert q["status"] == "held" and q["mode"] == "manual" and detail(r, queued) == UNVERIFIED
    assert detail(r, rec) != UNVERIFIED  # the reconciliation went its own way (here: ask the owner)
    r.w.pub.post(queued)  # reviewed: the approval now names the file
    r.w.drain()
    assert r.w.row(queued)["status"] == "published"


@pytest.mark.parametrize("state", [{"editing": True}, {"edit_incomplete": "the swap failed"}])
def test_a_post_click_does_not_bypass_an_edit_or_a_failed_swap(sb, tmp_path, state):
    r = Rig(sb, tmp_path)
    r.w.ctx.settings.set("publish.mode", "manual")
    cid = r.clip()
    qualify(r, cid)
    did = r.deliver(cid)
    r.clips.merge_json("clips", cid, "files", state)
    r.w.pub.post(did)
    r.w.drain()
    assert r.w.row(did)["status"] == "held" and detail(r, did) == EDITING
    r.clips.merge_json("clips", cid, "files", {"editing": False, "edit_incomplete": None})
    r.w.pub.post(did)
    r.w.drain()
    assert r.w.row(did)["status"] == "published"


def test_a_refused_write_shows_as_a_review_hold_not_an_uncertain_post(sb, tmp_path):
    r = Rig(sb, tmp_path)
    cid = r.clip()
    qualify(r, cid)
    did = r.deliver(cid)
    real = r.w.pub._claim_upload

    def swapped_after_the_claim(d_id):
        out = real(d_id)
        change_bytes(r, cid)
        return out

    r.w.pub._claim_upload = swapped_after_the_claim
    r.w.drain(horizon=0)
    d = r.w.row(did)
    assert d["status"] == "held" and detail(r, did) == EDITED
    assert d["post_approved"] == 0 and d["reconcile"] == 0 and d["provider_post_id"] == ""


def test_a_framing_hold_found_at_the_write_waits_for_a_person_not_cancelled(sb, tmp_path):
    r = Rig(sb, tmp_path)
    cid = r.clip()
    qualify(r, cid)
    did = r.deliver(cid)
    real = r.w.pub._claim_upload

    def layout_lost_after_the_claim(d_id):
        out = real(d_id)
        r.w.pub._framing_unconfirmed = lambda *a: True  # e.g. re-rendered with the whole frame mid-upload
        return out

    r.w.pub._claim_upload = layout_lost_after_the_claim
    r.w.drain(horizon=0)
    assert r.w.row(did)["status"] == "held" and detail(r, did) == FRAMING
