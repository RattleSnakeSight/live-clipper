"""A talking clip's finished video whose layout needs a person waits until someone checks exactly that video.
The check is bound to the video's version and the record of its parts: a new render opens it again. Only
warnings meant for a person can be cleared; a missing or invalid layout, an older talk version or an
incomplete analysis stays held whatever a person says. While the check waits, cleanup keeps the finished video
for a bounded time.

Synthetic clips; the store-backed parts use the real clip store and files."""
import os
import time

from publish_util import no_keyring, sb  # noqa: F401
from test_framing_review import REACTION, TALK, TALKED, clip, talk_snapshot
from test_publish_storage_reject import Rig

from live_clipper import framing_review as FR
from live_clipper import talk_layout
from live_clipper import talk_review as TR
from live_clipper.maintenance import REVIEW_KEEP_H, REVIEW_REASON

STAMP = {"format_id": "just-chatting"}
DAY = 86400.0


def reviewed(c, lang="en", token=None):
    """The clip as if a person had marked the video named by `token` (default: the current one) as checked."""
    tok = token or TR.token(c, lang)
    return {**c, "trigger": {**c["trigger"], "review": {"talk": {lang: {"token": tok, "at": 1.0}}}}}


def test_a_checked_video_may_go_and_a_new_render_waits_again():
    c = clip(REACTION, {"mode": "talk"}, STAMP)
    assert FR.reason(c).startswith(TALK) and TR.pending(c) == ["en"]
    assert [p["flags"] for p in TR.flags(c, "en")] == [[talk_layout.RIGHTS]]
    ok = reviewed(c)
    assert FR.reason(ok) is None and TR.pending(ok) == [] and TR.view(1, ok)["en"]["pending"] is False
    again = reviewed(c)
    again["files"]["final_version"]["en"] = 2                  # a new render of the same parts
    again["files"]["final_layout"]["en"]["2"] = REACTION
    assert FR.reason(again).startswith(TALK) and TR.pending(again) == ["en"]


def test_a_check_cannot_clear_what_is_not_for_a_person():
    bad = talk_snapshot(kind="shared", flags=[talk_layout.INVALID], panels=[], boxes=[], band=[.22, .44])
    old = {**REACTION, "talk_version": talk_layout.VERSION - 1}
    gap = {**REACTION, "parts": [{**REACTION["parts"][0], "start": 1.0}]}
    unread = talk_snapshot(kind="wide", flags=["no frames were read"])
    mixed = talk_snapshot(kind="reaction", flags=[talk_layout.RIGHTS, talk_layout.INVALID])
    for snap in (bad, old, gap, unread, mixed):
        c = clip(snap, {"mode": "talk"}, STAMP)
        assert TR.flags(c, "en") == [] and TR.view(1, c) == {}
        assert FR.reason(reviewed(c)).startswith(TALK)         # even a forged record changes nothing
    plain = clip(TALKED, {"mode": "talk"}, STAMP)               # nothing to check at all
    assert TR.flags(plain, "en") == [] and FR.reason(plain) is None


def test_a_record_for_another_video_or_language_does_not_count():
    c = clip(REACTION, {"mode": "talk"}, STAMP)
    assert FR.reason(reviewed(c, token="0" * 24)).startswith(TALK)
    c["files"]["final"]["es"] = "final_es.mp4"
    c["files"]["final_version"]["es"] = 1
    c["files"]["final_layout"]["es"] = {"1": REACTION}
    one = reviewed(c, "en")
    assert TR.pending(one) == ["es"] and FR.reason(one, "en") is None
    assert FR.reason(one, "es").startswith(TALK)


def talking_clip(r, snap=REACTION):
    cid = r.clip()
    f = r.clips.clip(cid)["files"]
    f.update(final_version={"en": 1}, final_layout={"en": {"1": snap}})
    r.clips.update("clips", cid, files=f, layout={"mode": "talk"})
    r.clips.merge_json("clips", cid, "trigger", STAMP)
    return cid


def test_marking_is_bound_to_the_version_the_person_saw(sb, tmp_path):  # noqa: F811
    r = Rig(sb, tmp_path)
    cid = talking_clip(r)
    seen = TR.challenge(cid, r.clips.clip(cid), "en")
    assert TR.mark_checked(r.clips, cid, "en", TR.token(r.clips.clip(cid), "en")) == TR.CHANGED   # not bound
    assert TR.mark_checked(r.clips, cid, "en", "0" * 24) == TR.CHANGED     # an older page
    assert TR.mark_checked(r.clips, cid, "es", seen)                         # no video in that language
    assert TR.mark_checked(r.clips, cid, "en", seen) is None
    assert FR.reason(r.clips.clip(cid)) is None
    assert TR.mark_checked(r.clips, cid, "en", seen) == "This video is already marked as checked."
    plain = talking_clip(r, TALKED)
    assert TR.mark_checked(r.clips, plain, "en", TR.challenge(plain, r.clips.clip(plain), "en"))  # nothing
    edited = talking_clip(r)
    r.clips.merge_json("clips", edited, "files", {"edit_incomplete": True})
    assert TR.mark_checked(r.clips, edited, "en", TR.challenge(edited, r.clips.clip(edited), "en"))
    rejected = talking_clip(r)
    r.clips.merge_json("clips", rejected, "trigger", {"review": {"gameplay": {"state": "rejected"}}})
    assert TR.mark_checked(r.clips, rejected, "en", TR.challenge(rejected, r.clips.clip(rejected), "en"))


def test_cleanup_keeps_a_re_rendered_video_that_waits_for_a_check_only_for_a_while(sb, tmp_path):  # noqa: F811
    r = Rig(sb, tmp_path)
    first = talking_clip(r)
    assert r.m._external_hold(first) == ""                     # a first automatic render: no grace
    cid = talking_clip(r)
    f = r.clips.clip(cid)["files"]
    f.update(final_version={"en": 2}, final_layout={"en": {"2": REACTION}})   # rendered again
    r.clips.update("clips", cid, files=f)
    assert r.m._external_hold(cid) == REVIEW_REASON            # YouTube (enabled) has not got it
    final = r.folder(cid) / "final_en.mp4"
    old = time.time() - REVIEW_KEEP_H * 3600 - 60
    os.utime(final, (old, old))                                # made longer ago than the grace
    r.m._review_cache = None
    assert r.m._external_hold(cid) == ""
    os.utime(final, None)
    r.m._review_cache = None
    r.w.ctx.settings.set("storage.retry_reserve_gb", 0)        # no room left in the shared reserve
    assert r.m._external_hold(cid) == ""
    r.w.ctx.settings.set("storage.retry_reserve_gb", 2)
    r.m._review_cache = None
    r.w.ctx.settings.set("publish.no_repost_clips", [cid])     # the owner's list wins: its own reason
    assert r.m._external_hold(cid) != REVIEW_REASON
    r.w.ctx.settings.set("publish.no_repost_clips", [])
    r.m._review_cache = None
    seen = TR.challenge(cid, r.clips.clip(cid), "en")
    assert TR.mark_checked(r.clips, cid, "en", seen) is None   # checked: the usual rules apply again
    assert r.m._external_hold(cid) == ""
def test_the_stored_and_the_sent_names_differ_per_clip_and_language():
    c = clip(REACTION, {"mode": "talk"}, STAMP)
    c["files"]["final"]["es"] = "final_es.mp4"
    c["files"]["final_version"]["es"] = 1
    c["files"]["final_layout"]["es"] = {"1": REACTION}
    assert TR.token(c, "en") != TR.token(c, "es")              # same parts and version, other language
    assert TR.challenge(1, c, "en") != TR.challenge(2, c, "en")   # same video record, another clip
    copied = reviewed(c, "en", token=TR.token(c, "es"))         # a record copied from the other language
    assert FR.reason(copied, "en").startswith(TALK)
