"""Cleanup by age, the way the settings describe it: a posted clip is deleted when its keep time since the last
successful publication is over, with no second waiting period and whatever an outside sender has left open, and,
when that rule is switched on, a clip that was never posted is deleted a day after it was made unless something
still needs it. The rows that show what was sent always stay.

Real clip store, real publisher with the local sandbox as provider, real files; everything is synthetic."""
import json
import os
import shutil
import time
from pathlib import Path

import pytest
from publish_util import no_keyring, sb  # noqa: F401
from test_publish_storage_reject import POST_LINK, Rig, outside_claim, qualify, receipt, with_outside_sender

from live_clipper import maintenance
from live_clipper.maintenance import FOREIGN, UNPOSTED_KEEP_H, UNREAD, own_name

DAY = 86400.0
KEEP_DAYS = 7
MAY_STILL_POST = "an outside sender may still post this clip to Instagram or TikTok"


def rig(sb, tmp_path, *rules) -> Rig:
    """The owner's choices: posted clips are deleted when their week ends, with no trash wait; plus `rules`."""
    r = Rig(sb, tmp_path)
    r.w.ctx.settings.set("storage.retention_days", KEEP_DAYS)
    r.w.ctx.settings.set("storage.cleanup_rules", ["expire_posted", "skip_trash", *rules])
    return r


def posted(r) -> int:
    cid = r.clip()
    r.deliver(cid)
    r.w.drain(horizon=0)
    assert r.m.posted_at(str(cid)) is not None
    return cid


def at(r, seconds: float) -> None:
    """The cleanup looks again this long after now."""
    t = time.time() + seconds
    r.m.clock = lambda: t


def test_a_posted_clip_is_deleted_when_its_keep_time_ends_with_no_trash_wait(sb, tmp_path):
    r = rig(sb, tmp_path)
    cid = posted(r)
    at(r, KEEP_DAYS * DAY - 60)
    assert r.m.cycle()["done"] == 0 and r.folder(cid).exists()
    at(r, KEEP_DAYS * DAY + 60)
    out = r.m.cycle()
    assert out["done"] == 1 and out["freed_bytes"] > 0 and not r.folder(cid).exists()
    assert not (r.root / "trash").exists()                     # deleted, not parked for another week
    assert r.audit(cid) == {"clip": True, "deliveries": 1, "tracked": [("deleted",)]}


def test_without_that_choice_a_posted_clip_still_goes_to_the_trash_first_for_a_week(sb, tmp_path):
    r = Rig(sb, tmp_path)                                      # the defaults every other installation keeps
    r.w.ctx.settings.set("storage.retention_days", KEEP_DAYS)
    cid = posted(r)
    at(r, KEEP_DAYS * DAY + 60)
    assert r.m.cycle()["freed_bytes"] == 0 and not r.folder(cid).exists()
    parked = list((r.root / "trash").iterdir())
    assert len(parked) == 1 and (parked[0] / "source.ts").exists()
    at(r, (KEEP_DAYS + 7) * DAY)                               # still inside the week the trash promises
    assert r.m.cycle()["done"] == 0 and parked[0].exists()
    r.w.ctx.settings.set("storage.cleanup_rules", ["expire_posted", "skip_trash"])   # the user's own choice
    assert r.m.cycle()["done"] == 1 and not parked[0].exists()


def test_a_clip_only_an_outside_sender_posted_is_a_posted_clip_not_a_never_posted_one(sb, tmp_path):
    r = rig(sb, tmp_path, "expire_unposted")
    with_outside_sender(r)
    r.w.pub.set_mode("manual")
    cid = r.clip()
    qualify(r, cid)
    did = r.deliver(cid)
    r.w.pub.cancel(did)                                        # nothing went out from this app
    outside_claim(r, cid, "instagram", pending=0, at=time.time() + 3600)   # the sender posted it an hour later
    outside_claim(r, cid, "tiktok", pending=0, at=time.time() + 1800)
    assert abs(r.m.posted_at(str(cid)) - (time.time() + 3600)) < 5
    at(r, UNPOSTED_KEEP_H * 3600 + 3600 + 60)                  # a day on: it was posted, so it stays its week
    assert r.m.cycle()["done"] == 0 and r.folder(cid).exists()
    at(r, 3600 + KEEP_DAYS * DAY + 60)
    assert r.m.cycle()["done"] == 1 and not r.folder(cid).exists()


QUOTA = "This creator has made too many posts via OpenAPI in the last 24 hours"


def no_folder(r, cid):
    (r.w.ctx.paths.state / "social-sender.json").write_text(json.dumps({"name": "metricool"}), encoding="utf-8")


UNKNOWN = {   # how the sender's receipts can leave a settled claim's outcome unknown (both networks)
    "draft": lambda r, cid: [receipt(r, cid, n, plannerStatus="DRAFT", publicUrl=None) for n in POST_LINK],
    "failed": lambda r, cid: [receipt(r, cid, n, plannerStatus="ERROR", publicUrl=None) for n in POST_LINK],
    "quota": lambda r, cid: [receipt(r, cid, n, plannerStatus="ERROR", publicUrl=None, plannerDetail=QUOTA,
                                     cooldownUntil="2027-01-16T08:05:00+00:00") for n in POST_LINK],
    "uncertain": lambda r, cid: [receipt(r, cid, n, state="uncertain") for n in POST_LINK],
    "homepage link": lambda r, cid: [receipt(r, cid, n, publicUrl=f"https://www.{n}.com/") for n in POST_LINK],
    "missing receipt": lambda r, cid: None,
    "unreadable receipt": lambda r, cid: [(r.receipts / f"clip-{cid}.{n}.json").write_text("{", encoding="utf-8")
                                          for n in POST_LINK],
    "no receipts folder": no_folder,
}


def handed_over(r, how: str) -> tuple[int, float]:
    """A clip nothing in this app sent, settled by the outside sender on both networks an hour from now, with its
    receipts as `how` leaves them. The disk is over its cap, so the disk-cap rule looks for posted clips too."""
    with_outside_sender(r)
    r.w.ctx.settings.set("storage.cap_gb", 1e-6)
    r.w.pub.set_mode("manual")
    cid = r.clip()
    qualify(r, cid)
    r.w.pub.cancel(r.deliver(cid))
    claimed = time.time() + 3600
    for net in POST_LINK:
        outside_claim(r, cid, net, pending=0, at=claimed, published=False)
    UNKNOWN[how](r, cid)
    return cid, claimed


@pytest.mark.parametrize("how", UNKNOWN)
def test_a_handover_no_receipt_shows_public_is_kept_its_keep_time_then_counts_as_never_posted(sb, tmp_path, how):
    r = rig(sb, tmp_path, "expire_unposted", "clean_when_full")
    cid, claimed = handed_over(r, how)
    assert r.m.posted_at(str(cid)) is None                     # not a posted clip ...
    at(r, UNPOSTED_KEEP_H * 3600 + 3600 + 60)                  # ... nor one under the never-posted day
    assert r.m.external_holds(cid) and r.m.cleanup(dry_run=True, manual=True)["actions"] == []
    assert r.m.cycle()["done"] == 0 and r.confirm()["done"] == 0 and r.folder(cid).exists()
    at(r, claimed - time.time() + KEEP_DAYS * DAY - 60)        # the disk cap does not take it inside the keep time
    assert r.m.cycle()["done"] == 0 and r.folder(cid).exists()
    at(r, claimed - time.time() + KEEP_DAYS * DAY + 60)        # then the never-posted rule applies
    out = r.m.cycle()
    assert out["done"] == 1 and not r.folder(cid).exists() and out["summary"]["unposted"]["items"] == 1


def test_a_handover_with_no_receipt_is_not_deleted_without_the_never_posted_rule(sb, tmp_path):
    r = rig(sb, tmp_path)
    cid, claimed = handed_over(r, "missing receipt")
    at(r, claimed - time.time() + 30 * DAY)
    assert r.m.cycle()["done"] == 0 and r.folder(cid).exists()  # not posted, and expire_unposted is off


def test_one_network_confirmed_and_the_other_unknown_keeps_the_clip_for_the_unknown_one(sb, tmp_path):
    r = rig(sb, tmp_path, "expire_unposted", "clean_when_full")
    cid, _ = handed_over(r, "missing receipt")
    receipt(r, cid, "instagram")                               # Instagram public an hour from now
    r.db.execute("UPDATE local_english_claims SET post_time=? WHERE clip_id=? AND network='tiktok'",
                 (time.time() + 2 * DAY, cid))                 # TikTok handed over two days from now, no receipt
    receipt(r, cid, "tiktok", plannerStatus="DRAFT", publicUrl=None)
    assert abs(r.m.posted_at(str(cid)) - (time.time() + 3600)) < 5
    at(r, 3600 + KEEP_DAYS * DAY + 60)                         # Instagram's week is over, TikTok's is not
    assert r.m.cycle()["done"] == 0 and r.confirm()["done"] == 0 and r.folder(cid).exists()
    at(r, 2 * DAY + KEEP_DAYS * DAY + 60)
    assert r.m.cycle()["done"] == 1 and not r.folder(cid).exists()


def test_a_confirmed_handover_is_a_posted_clip(sb, tmp_path):
    r = rig(sb, tmp_path, "clean_when_full")
    cid, claimed = handed_over(r, "missing receipt")
    for net in POST_LINK:
        receipt(r, cid, net)
    assert abs(r.m.posted_at(str(cid)) - claimed) < 1
    at(r, UNPOSTED_KEEP_H * 3600 + 3600 + 60)                  # posted and the disk is full: the cap rule takes it
    assert r.m.cycle()["done"] and not r.folder(cid).exists()


def fail(r, cid, reconcile=0):
    """The provider refused every delivery of the clip that had not gone out (reconcile 0), or their outcome is
    not known yet (1)."""
    r.db.execute("UPDATE publish_deliveries SET status='failed', reconcile=? WHERE clip_id=? AND status<>'published'",
                 (reconcile, cid))


def test_a_failed_delivery_beside_a_real_post_does_not_make_the_clip_a_never_posted_one(sb, tmp_path):
    r = rig(sb, tmp_path, "expire_unposted")
    both = posted(r)                                           # posted here ...
    r.w.pub.set_mode("manual")
    r.w.pub.post_clip(both, r.w.dest(provider="youtube"))
    fail(r, both)                                              # ... and refused for good on a second account
    with_outside_sender(r)
    outside_only = r.clip()
    r.deliver(outside_only)
    fail(r, outside_only)                                      # this app's uploads were refused for good
    outside_claim(r, outside_only, "instagram", pending=0, at=time.time() + 3600)
    outside_claim(r, outside_only, "tiktok", pending=0, at=time.time() + 3600)
    assert abs(r.m.posted_at(str(outside_only)) - (time.time() + 3600)) < 5 and r.m.posted_at(str(both)) is not None
    at(r, UNPOSTED_KEEP_H * 3600 + 3600 + 60)                  # a day on: both were posted, both stay their week
    button = r.m.cleanup(dry_run=True, manual=True)            # Clean up now sees two posted clips as well,
    assert (button["summary"]["posted"]["items"], button["summary"]["unposted"]["items"]) == (0, 0)
    assert button["actions"] == [] and sorted(button["held"], key=lambda h: int(h["clip_id"])) == [   # and keeps them
        {"clip_id": str(c), "why": f"posted less than {KEEP_DAYS} days ago"} for c in sorted((both, outside_only))]
    assert r.m.cycle()["done"] == 0 and r.folder(outside_only).exists() and r.folder(both).exists()
    at(r, 3600 + KEEP_DAYS * DAY + 60)
    assert r.m.cycle()["done"] == 2 and not r.folder(outside_only).exists() and not r.folder(both).exists()


def test_a_delivery_whose_outcome_is_not_known_keeps_the_clip_whatever_its_age(sb, tmp_path):
    r = rig(sb, tmp_path, "expire_unposted")
    cid = posted(r)
    r.w.pub.set_mode("manual")
    r.w.pub.post_clip(cid, r.w.dest(provider="youtube"))
    fail(r, cid, reconcile=1)                                  # the provider may have taken it
    at(r, 30 * DAY)
    assert r.m.posted_at(str(cid)) is None and r.m.cycle()["done"] == 0 and r.folder(cid).exists()
    assert r.m.cleanup(dry_run=True, manual=True)["actions"] == []


def test_a_cross_post_that_lands_after_the_preview_keeps_the_clip(sb, tmp_path):
    r = rig(sb, tmp_path)
    with_outside_sender(r)
    cid = posted(r)
    at(r, KEEP_DAYS * DAY + 60)
    preview = r.m.cleanup(dry_run=True, manual=True)
    assert [a["clip_id"] for a in preview["actions"]] == [str(cid)]
    acts = r.m.plan()
    outside_claim(r, cid, "instagram", pending=0, at=r.m.clock() - 30)     # confirmed half a minute ago
    res = r.m.execute(acts)                                    # the pass that had already planned it
    assert res["done"] == 0 and "posted again" in res["results"][0]["why"] and r.folder(cid).exists()
    done = r.m.cleanup(dry_run=False, manual=True, plan_id=preview["plan_id"])
    assert done["done"] == 0 and r.folder(cid).exists()


def test_the_keep_time_counts_from_the_publication_not_from_a_later_change_of_the_row(sb, tmp_path):
    r = rig(sb, tmp_path)
    cid = posted(r)
    now = time.time()
    r.db.execute("UPDATE publish_deliveries SET public_at=?, updated_at=? WHERE clip_id=?", (now, now + 3 * DAY, cid))
    assert abs(r.m.posted_at(str(cid)) - now) < 1              # a re-check three days later does not restart it
    at(r, KEEP_DAYS * DAY + 60)
    assert r.m.cycle()["done"] == 1 and not r.folder(cid).exists()


def test_an_outside_post_counts_as_the_last_publication(sb, tmp_path):
    r = rig(sb, tmp_path)
    with_outside_sender(r)
    cid = posted(r)
    qualify(r, cid)
    outside_claim(r, cid, "instagram", pending=0, at=time.time() + 2 * DAY)   # cross-posted two days later
    outside_claim(r, cid, "tiktok", pending=0, at=time.time() + DAY)
    at(r, KEEP_DAYS * DAY + 60)                                # a week after YouTube, five days after Instagram
    assert r.m.cycle()["done"] == 0 and r.folder(cid).exists()
    at(r, (KEEP_DAYS + 2) * DAY + 60)
    assert r.m.cycle()["done"] == 1 and not r.folder(cid).exists()


def test_an_outside_sender_keeps_a_posted_clip_only_until_its_keep_time_ends(sb, tmp_path):
    r = rig(sb, tmp_path)
    with_outside_sender(r)
    cid = posted(r)
    qualify(r, cid)                                            # Instagram and TikTok never claimed it
    assert r.confirm()["done"] == 0 and r.folder(cid).exists()     # inside its week the sender may still need it
    at(r, KEEP_DAYS * DAY + 60)
    assert r.m.cycle()["done"] == 1 and not r.folder(cid).exists()


def test_a_claim_the_outside_sender_never_settled_holds_the_clip_for_the_keep_time_only(sb, tmp_path):
    r = rig(sb, tmp_path)
    with_outside_sender(r)
    cid = posted(r)
    claimed = time.time() + 2 * DAY
    outside_claim(r, cid, "tiktok", pending=1, at=claimed)     # submitted two days later, never confirmed
    at(r, KEEP_DAYS * DAY + 60)
    preview = r.m.cleanup(dry_run=True)
    assert preview["actions"] == [] and preview["would_free_bytes"] == 0   # the preview lists only what would go
    assert preview["held"] == [{"clip_id": str(cid), "why": "an outside sender has claimed this clip and has not "
                                                            "confirmed the post"}]
    assert r.m.cycle()["done"] == 0 and r.folder(cid).exists()
    at(r, 2 * DAY + KEEP_DAYS * DAY + 60)
    assert r.m.cycle()["done"] == 1 and not r.folder(cid).exists()
    assert r.db.execute("SELECT COUNT(*) FROM local_english_claims WHERE clip_id=?", (cid,)).fetchone()[0] == 2


def test_a_clip_that_was_never_posted_goes_a_day_after_it_was_made_only_when_that_rule_is_on(sb, tmp_path):
    r = rig(sb, tmp_path)
    cid = r.clip()                                             # finished, never handed to a destination
    at(r, 30 * DAY)
    assert r.m.cycle()["done"] == 0 and r.folder(cid).exists()     # the rule is off unless the user ticks it
    r.w.ctx.settings.set("storage.cleanup_rules", ["expire_posted", "skip_trash", "expire_unposted"])
    at(r, UNPOSTED_KEEP_H * 3600 - 60)
    assert r.m.cycle()["done"] == 0 and r.folder(cid).exists()
    at(r, UNPOSTED_KEEP_H * 3600 + 60)
    out = r.m.cycle()
    assert out["done"] == 1 and not r.folder(cid).exists() and r.audit(cid)["clip"] is True
    assert out["summary"]["unposted"]["items"] == 1 and out["summary"]["unposted"]["bytes"] == out["freed_bytes"]


def test_a_never_posted_clip_that_is_still_needed_stays_past_the_day(sb, tmp_path):
    r = rig(sb, tmp_path, "expire_unposted")
    with_outside_sender(r)
    r.w.pub.set_mode("manual")
    waiting = r.clip()
    r.deliver(waiting)                                         # held for the user's Post click
    wanted = r.clip()
    qualify(r, wanted)                                         # the outside sender may still pick it up today
    at(r, UNPOSTED_KEEP_H * 3600 - 60)
    preview = r.m.cleanup(dry_run=True)
    assert preview["actions"] == [] and r.m.cycle()["done"] == 0
    at(r, UNPOSTED_KEEP_H * 3600 + 60)
    out = r.m.cycle()                                          # a day on, only the delivery still waiting counts
    assert out["done"] == 1 and r.folder(waiting).exists() and not r.folder(wanted).exists()


def test_a_folder_the_app_never_tracked_is_aged_from_the_clip_not_from_when_it_was_found(sb, tmp_path):
    """Clips held or rejected by selection never reach posting, so nothing tracked their folder."""
    r = rig(sb, tmp_path, "expire_unposted")
    cid = r.clip(review="rejected")
    r.db.execute("DELETE FROM maintenance_clip")
    at(r, UNPOSTED_KEEP_H * 3600 + 60)
    assert r.m.cycle()["done"] == 1 and not r.folder(cid).exists()     # found and removed in the same pass


def test_the_preview_and_the_next_cleanup_list_only_what_would_really_go(sb, tmp_path):
    r = rig(sb, tmp_path)
    going, kept = posted(r), posted(r)
    with_outside_sender(r)
    outside_claim(r, kept, "tiktok", pending=1, at=time.time() + KEEP_DAYS * DAY)    # claimed a moment ago
    at(r, KEEP_DAYS * DAY + 60)
    preview = r.m.cleanup(dry_run=True, manual=True)
    assert [a["clip_id"] for a in preview["actions"]] == [str(going)]
    assert [h["clip_id"] for h in preview["held"]] == [str(kept)]
    assert preview["would_free_bytes"] == preview["actions"][0]["bytes"] > 0
    assert [a["clip_id"] for a in r.m.report()["next_cleanup"]] == [str(going)]
    done = r.m.cleanup(dry_run=False, manual=True, plan_id=preview["plan_id"])
    assert done["done"] == 1 and not r.folder(going).exists() and r.folder(kept).exists()


# ---- a clip whose files are gone says so, everywhere, and keeps its history

def test_a_clip_deleted_by_the_rules_is_marked_and_leaves_the_lists_with_its_history_kept(sb, tmp_path):
    r = rig(sb, tmp_path)
    cid, other = posted(r), posted(r)
    at(r, KEEP_DAYS * DAY + 60)
    r.db.execute("UPDATE publish_deliveries SET public_at=? WHERE clip_id=?", (time.time() + DAY, other))
    assert r.m.cycle()["done"] == 1 and not r.folder(cid).exists() and r.folder(other).exists()
    c = r.clips.clip(cid)
    note = c["trigger"]["media_removed"]
    assert c["status"] == "expired" and note["why"] == f"posted more than {KEEP_DAYS} days ago"
    assert note["bytes"] > 0 and note["at"] == r.m.clock() and "missing" not in note
    assert [x["id"] for x in r.clips.clips()] == [other]             # left out before the page is cut
    assert [x["id"] for x in r.clips.clips(limit=1)] == [other]
    assert [x["id"] for x in r.clips.clips(status="expired")] == [cid]
    assert r.audit(cid) == {"clip": True, "deliveries": 1, "tracked": [("deleted",)]}
    assert r.clips.clip(other)["status"] == "ready" and r.m.reconcile() == 0


def test_a_clip_moved_to_the_trash_is_marked_too_because_the_app_cannot_play_it_from_there(sb, tmp_path):
    r = Rig(sb, tmp_path)                                      # the defaults: a week in the trash first
    r.w.ctx.settings.set("storage.retention_days", KEEP_DAYS)
    cid = posted(r)
    at(r, KEEP_DAYS * DAY + 60)
    r.m.cycle()
    c = r.clips.clip(cid)
    assert c["status"] == "expired" and c["trigger"]["media_removed"]["why"].startswith("posted more than")
    assert r.audit(cid)["deliveries"] == 1


def test_removals_from_before_the_marker_are_brought_in_line_once(sb, tmp_path):
    r = rig(sb, tmp_path)
    old, live = posted(r), posted(r)
    shutil.rmtree(r.folder(old))                                # the way an earlier version left it:
    r.db.execute("UPDATE maintenance_clip SET state='deleted' WHERE clip_id=?", (str(old),))   # files gone, row says
    assert r.clips.clip(old)["status"] == "ready"               # so, and the clip still read as usable
    assert r.m.reconcile() == 1
    assert r.clips.clip(old)["status"] == "expired" and r.clips.clip(live)["status"] == "ready"
    note = r.clips.clip(old)["trigger"]["media_removed"]
    assert note["why"] == "a cleanup removed its files"
    assert "at" not in note and abs(note["found_at"] - time.time()) < 5   # found now; removed when, nobody knows
    assert r.m.report()["automatic"]["last_removed_at"] is None      # so the page reports no new removal
    assert r.m.reconcile() == 0 and r.audit(old)["deliveries"] == 1 and r.folder(live).exists()


def test_a_clip_with_a_kept_folder_is_never_marked_because_of_an_older_record(sb, tmp_path):
    r = rig(sb, tmp_path)
    cid = posted(r)
    r.db.execute("INSERT INTO maintenance_clip(clip_id, unit_path, created_at, state) VALUES(?,?,?,'deleted')",
                 (str(cid), str(r.root / "clips" / "an-older-place"), 1.0))
    assert r.m.reconcile() == 0
    c = r.clips.clip(cid)
    assert c["status"] == "ready" and "media_removed" not in c["trigger"] and r.folder(cid).exists()
    assert [x["id"] for x in r.clips.clips()] == [cid]


def test_a_folder_that_is_not_there_is_noted_as_missing_and_the_note_goes_when_it_is_back(sb, tmp_path):
    r = rig(sb, tmp_path)
    tracked = posted(r)
    cid, lost, fresh = r.clip(), r.clip(), r.clip()
    r.db.execute("DELETE FROM maintenance_clip WHERE clip_id IN (?,?,?)", (str(cid), str(lost), str(fresh)))
    shutil.rmtree(r.folder(fresh))                              # just made, its folder not written yet
    assert r.m.reconcile() == 0 and r.clips.clip(fresh)["status"] == "ready"
    r.clips.update("clips", fresh, created_at=time.time() + 2 * DAY)   # stays young in what follows
    at(r, UNPOSTED_KEEP_H * 3600 + 60)
    assert r.m.reconcile() == 0                                 # every folder is where it should be
    home, other = r.m.media_dir, tmp_path / "another-drive"
    r.m.media_dir = tmp_path / "unplugged"                      # the storage folder itself is away: say nothing
    assert r.m.reconcile() == 0
    (other / "clips").mkdir(parents=True)
    shutil.rmtree(r.folder(lost))                               # one really did disappear
    r.m.media_dir = other                                       # another media folder is active, with no clips
    assert r.m.reconcile() == 2
    for c in (r.clips.clip(cid), r.clips.clip(lost)):
        assert c["status"] == "expired" and c["trigger"]["media_removed"]["missing"] is True
        assert c["trigger"]["media_removed"]["why"] == "its files are not in the storage folder"
        assert "at" not in c["trigger"]["media_removed"]        # nothing was removed, so no removal time
    assert r.folder(cid).exists() and r.clips.clip(tracked)["status"] == "ready"    # nothing deleted, nothing else touched
    r.m.media_dir = home
    assert r.m.reconcile() == 1                                 # the folder is there again
    c = r.clips.clip(cid)
    assert c["status"] == "ready" and "media_removed" not in c["trigger"]
    assert r.clips.clip(lost)["status"] == "expired" and r.m.reconcile() == 0


def test_a_press_of_clean_up_runs_the_rules_now_and_never_cuts_the_keep_time_short(sb, tmp_path):
    r = rig(sb, tmp_path)
    recent = posted(r)
    pre = r.m.cleanup(dry_run=True, manual=True)
    assert pre["actions"] == [] and pre["would_free_bytes"] == 0
    assert pre["held"] == [{"clip_id": str(recent), "why": f"posted less than {KEEP_DAYS} days ago"}]
    assert r.confirm()["done"] == 0 and r.folder(recent).exists() and r.clips.clip(recent)["status"] == "ready"
    at(r, KEEP_DAYS * DAY + 60)
    due = r.m.cleanup(dry_run=True, manual=True)
    assert [(a["clip_id"], a["reason"]) for a in due["actions"]] == [
        (str(recent), f"posted more than {KEEP_DAYS} days ago")] and due["held"] == []


def test_the_storage_report_says_when_the_timer_looked_what_was_removed_last_and_what_is_due_next(sb, tmp_path):
    r = rig(sb, tmp_path, "expire_unposted")
    first = posted(r)
    never = r.clip()
    start = time.time()
    rep = r.m.report()
    a = rep["automatic"]
    assert a["checked_at"] is None and a["last_removed_at"] is None and a["waiting"] == 2 and a["every_s"] == 60
    assert abs(a["next_due_at"] - (start + UNPOSTED_KEEP_H * 3600)) < 60      # the never-posted clip goes first
    assert rep["kept_posted_bytes"] > 0 and rep["protected_bytes"] > 0
    at(r, UNPOSTED_KEEP_H * 3600 + 60)
    assert r.m.cycle()["done"] == 1 and not r.folder(never).exists() and r.folder(first).exists()
    a = r.m.report()["automatic"]
    assert a["checked_at"] == r.m.clock() and a["last_removed_at"] == r.m.clock() and a["waiting"] == 1
    assert abs(a["next_due_at"] - (start + KEEP_DAYS * DAY)) < 60


# ---- a tracked folder that is only away: nothing here deleted it, so it comes back as it was

def test_a_tracked_folder_that_is_away_for_a_while_comes_back_as_it_was(sb, tmp_path):
    r = rig(sb, tmp_path)
    cid, other = posted(r), posted(r)
    away = tmp_path / "moved-away"
    shutil.move(r.folder(cid), away)                           # a drive away, a sync tool, a restore in progress
    r.m.cycle()
    r.m.cycle()                                                # the timer looked twice meanwhile
    note = r.clips.clip(cid)["trigger"]["media_removed"]
    assert r.clips.clip(cid)["status"] == "expired" and note["missing"] is True and "at" not in note
    assert note["why"] == "its files are not in the storage folder" and note["was"] == "ready"
    assert r.audit(cid) == {"clip": True, "deliveries": 1, "tracked": [("missing",)]}
    assert [x["id"] for x in r.clips.clips()] == [other] and r.clips.clip(other)["status"] == "ready"
    assert r.m.report()["automatic"]["last_removed_at"] is None   # nothing was removed, and nothing says so
    shutil.move(away, r.folder(cid))
    r.m.cycle()
    c = r.clips.clip(cid)
    assert c["status"] == "ready" and "media_removed" not in c["trigger"]
    assert r.audit(cid)["tracked"] == [("kept",)] and sorted(x["id"] for x in r.clips.clips()) == [cid, other]
    at(r, KEEP_DAYS * DAY + 60)                                # and its keep time counts again
    assert r.m.cycle()["done"] == 2 and not r.folder(cid).exists()
    assert r.clips.clip(cid)["trigger"]["media_removed"]["at"] == r.m.clock()    # this time the app deleted it


def test_with_the_whole_storage_folder_away_no_record_and_no_clip_is_changed(sb, tmp_path):
    r = rig(sb, tmp_path)
    cid = posted(r)
    away = tmp_path / "unplugged"
    shutil.move(r.root, away)                                  # the drive is gone; the app makes an empty folder
    r.m.cycle()
    r.m.cycle()
    assert r.clips.clip(cid)["status"] == "ready" and "media_removed" not in r.clips.clip(cid)["trigger"]
    assert r.audit(cid)["tracked"] == [("kept",)]
    shutil.rmtree(r.root)
    shutil.move(away, r.root)
    assert r.m.cycle()["done"] == 0 and r.clips.clip(cid)["status"] == "ready" and r.folder(cid).exists()


def test_a_record_that_wrongly_says_deleted_is_put_right_when_the_folder_is_there(sb, tmp_path):
    r = rig(sb, tmp_path)
    cid, gone = posted(r), posted(r)
    for c in (cid, gone):                                      # what an earlier pass wrote while a folder was away
        r.db.execute("UPDATE maintenance_clip SET state='deleted' WHERE clip_id=?", (str(c),))
        r.clips.update("clips", c, status="expired")
        r.clips.merge_json("clips", c, "trigger", {"media_removed": {
            "found_at": 1.0, "why": "a cleanup removed its files", "bytes": 0}})
    shutil.rmtree(r.folder(gone))                              # this one really is gone
    r.m.cycle()
    c = r.clips.clip(cid)
    assert c["status"] == "ready" and "media_removed" not in c["trigger"] and r.audit(cid)["tracked"] == [("kept",)]
    assert r.clips.clip(gone)["status"] == "expired" and r.audit(gone)["tracked"] == [("deleted",)]
    assert r.folder(cid).exists() and r.audit(cid)["deliveries"] == 1


def test_a_clip_with_another_kept_folder_is_not_marked_when_one_of_its_folders_goes(sb, tmp_path):
    r = rig(sb, tmp_path)
    cid = posted(r)
    second = r.root / "clips" / f"{cid}-second"
    second.mkdir()
    (second / "final_en.mp4").write_bytes(b"x" * 2048)
    r.db.execute("INSERT INTO maintenance_clip(clip_id, unit_path, created_at) VALUES(?,?,?)",
                 (str(cid), str(second), time.time()))
    shutil.rmtree(second)                                      # one of its two folders disappears
    r.m.cycle()
    r.m.cycle()
    assert r.clips.clip(cid)["status"] == "ready" and "media_removed" not in r.clips.clip(cid)["trigger"]
    assert sorted(r.audit(cid)["tracked"]) == [("kept",), ("missing",)]
    r.m._expire(cid, "posted more than 7 days ago", 5)         # and a per-folder removal cannot mark it either
    assert r.clips.clip(cid)["status"] == "ready" and r.folder(cid).exists()


# ---- a folder at a clip's old path is that clip only with the clip's own media in it

def stranger(folder) -> None:
    """Someone put a folder with a file of their own where a clip's folder used to be."""
    folder.mkdir(parents=True)
    (folder / "unrelated-new-document.txt").write_text("not a clip")


def test_a_folder_put_where_a_deleted_clip_was_is_never_adopted_or_planned(sb, tmp_path):
    r = rig(sb, tmp_path)
    cid = posted(r)
    at(r, KEEP_DAYS * DAY + 60)
    assert r.m.cycle()["done"] == 1 and "at" in r.clips.clip(cid)["trigger"]["media_removed"]   # the app deleted it
    stranger(r.folder(cid))
    r.m.cycle()
    assert r.audit(cid)["tracked"] == [("deleted",)] and r.clips.clip(cid)["status"] == "expired"
    assert r.m.plan() == [] and r.m.cleanup(dry_run=True, manual=True)["actions"] == []
    shutil.rmtree(r.folder(cid))
    r.folder(cid).mkdir()
    for name in ("source.ts", "preview.mp4", "final_en.mp4"):  # not even its whole set of names undoes a deletion
        (r.folder(cid) / name).write_bytes(b"x" * 64)          # the app made itself
    r.m.cycle()
    assert r.audit(cid)["tracked"] == [("deleted",)] and r.clips.clip(cid)["status"] == "expired"
    assert r.m.plan() == [] and (r.folder(cid) / "final_en.mp4").exists()


def test_a_folder_put_where_a_missing_clip_was_is_not_the_clip_until_its_media_is_back(sb, tmp_path):
    r = rig(sb, tmp_path)
    cid = posted(r)
    away = tmp_path / "moved-away"
    shutil.move(r.folder(cid), away)
    r.m.cycle()
    r.m.cycle()
    stranger(r.folder(cid))
    at(r, KEEP_DAYS * DAY + 60)                                # long past the keep time of that post
    r.m.cycle()
    assert r.audit(cid)["tracked"] == [("missing",)] and r.clips.clip(cid)["status"] == "expired"
    assert r.m.plan() == [] and (r.folder(cid) / "unrelated-new-document.txt").exists()
    shutil.copy(away / "final_en.mp4", r.folder(cid) / "final_en.mp4")     # one of its files beside the stranger's
    assert r.m.reconcile() == 0 and r.clips.clip(cid)["status"] == "expired" and r.m.plan() == []
    shutil.rmtree(r.folder(cid))
    shutil.move(away, r.folder(cid))                           # the clip's own folder is back, whole,
    (r.folder(cid) / "unrelated-new-document.txt").write_text("not a clip")    # but with a file of someone's in it
    assert r.m.reconcile() == 0 and r.clips.clip(cid)["status"] == "expired" and r.m.plan() == []
    (r.folder(cid) / "unrelated-new-document.txt").unlink()    # nothing but the clip's own files now
    assert r.m.reconcile() == 1
    assert r.audit(cid)["tracked"] == [("kept",)] and r.clips.clip(cid)["status"] == "ready"
    assert "media_removed" not in r.clips.clip(cid)["trigger"]


def test_an_old_deleted_record_or_an_untracked_clip_is_not_put_right_by_a_folder_of_other_content(sb, tmp_path):
    r = rig(sb, tmp_path)
    old, loose = posted(r), r.clip()
    shutil.rmtree(r.folder(old))                               # removed by an earlier version, no time on record
    r.db.execute("UPDATE maintenance_clip SET state='deleted' WHERE clip_id=?", (str(old),))
    r.db.execute("DELETE FROM maintenance_clip WHERE clip_id=?", (str(loose),))
    shutil.rmtree(r.folder(loose))                             # never tracked, and gone
    at(r, UNPOSTED_KEEP_H * 3600 + 60)
    assert r.m.reconcile() == 2
    stranger(r.folder(old))
    stranger(r.folder(loose))
    assert r.m.reconcile() == 0
    for c in (old, loose):
        assert r.clips.clip(c)["status"] == "expired" and "at" not in r.clips.clip(c)["trigger"]["media_removed"]
    assert r.audit(old)["tracked"] == [("deleted",)] and r.audit(loose)["tracked"] == []
    assert not any(a.clip_id in (str(old), str(loose)) for a in r.m.plan())


# ---- the real passes (they look for untracked folders first) never take a folder on its name

def test_no_pass_tracks_or_deletes_a_folder_that_only_carries_a_clips_name(sb, tmp_path):
    r = rig(sb, tmp_path, "expire_unposted")
    gone, never_there = r.clip(), r.clip()
    r.db.execute("DELETE FROM maintenance_clip WHERE clip_id IN (?,?)", (str(gone), str(never_there)))
    shutil.rmtree(r.folder(gone))                              # an old clip nothing tracked, and its folder went
    shutil.rmtree(r.folder(never_there))
    stranger(r.folder(never_there))                            # here a folder of other content was there all along
    at(r, UNPOSTED_KEEP_H * 3600 + 60)
    r.m.cycle()
    assert r.clips.clip(gone)["status"] == "expired"
    stranger(r.folder(gone))                                   # and here one appears afterwards
    for _ in range(2):
        assert r.m.cleanup(dry_run=True, manual=False)["actions"] == []    # the timer's own plan
        assert r.m.cleanup(dry_run=True, manual=True)["actions"] == []     # Clean up now
        assert r.m.cycle()["done"] == 0
    for c in (gone, never_there):
        assert r.audit(c)["tracked"] == [] and (r.folder(c) / "unrelated-new-document.txt").exists()
    kept = r.clip()                                            # a normal clip nothing tracked still goes after a day
    r.db.execute("DELETE FROM maintenance_clip WHERE clip_id=?", (str(kept),))
    r.clips.update("clips", kept, created_at=r.m.clock() - UNPOSTED_KEEP_H * 3600 - 60)
    assert r.m.cycle()["done"] == 1 and not r.folder(kept).exists()


@pytest.mark.parametrize("extra", [(), ("unrelated-new-document.txt",)])
def test_a_file_with_a_clips_file_name_does_not_make_a_folder_that_clip(sb, tmp_path, extra):
    r = rig(sb, tmp_path, "expire_unposted")
    old = posted(r)
    shutil.rmtree(r.folder(old))                               # removed by an earlier version, no time on record
    r.db.execute("UPDATE maintenance_clip SET state='deleted' WHERE clip_id=?", (str(old),))
    r.m.cycle()
    assert "found_at" in r.clips.clip(old)["trigger"]["media_removed"]
    r.folder(old).mkdir()
    (r.folder(old) / "preview.mp4").write_bytes(b"a different video")      # one name of the clip's, not its set
    for name in extra:
        (r.folder(old) / name).write_text("not a clip")
    at(r, KEEP_DAYS * DAY + 60)
    assert r.m.cleanup(dry_run=True, manual=True)["actions"] == [] and r.m.cycle()["done"] == 0
    assert r.clips.clip(old)["status"] == "expired" and r.audit(old)["tracked"] == [("deleted",)]
    assert (r.folder(old) / "preview.mp4").read_bytes() == b"a different video"


# ---- a tracked clip folder with a file of someone else's in it is never removed as a whole

DOC = "unrelated-new-document.txt"
THEIRS = {"why": f"{FOREIGN}: {DOC}"}


def test_a_tracked_folder_with_someone_elses_file_in_it_is_kept_by_every_pass_and_says_why(sb, tmp_path):
    r = rig(sb, tmp_path, "expire_unposted")
    was_posted, never_posted = posted(r), r.clip()
    at(r, KEEP_DAYS * DAY + 60)                                # both are long due
    for c in (was_posted, never_posted):
        (r.folder(c) / DOC).write_text("mine, not the app's")
    theirs = [{"clip_id": str(c), **THEIRS} for c in sorted((was_posted, never_posted))]
    for manual in (False, True):                               # the timer's plan and Clean up now
        pre = r.m.cleanup(dry_run=True, manual=manual)
        assert pre["actions"] == [] and sorted(pre["held"], key=lambda h: int(h["clip_id"])) == theirs
    assert r.m.cycle()["done"] == 0
    for c in (was_posted, never_posted):
        assert (r.folder(c) / DOC).exists() and r.clips.clip(c)["status"] == "ready"
        (r.folder(c) / DOC).unlink()                           # the file is moved out: the cleanup carries on
    assert r.m.cycle()["done"] == 2 and not r.folder(was_posted).exists() and not r.folder(never_posted).exists()


def test_a_file_that_arrives_after_the_preview_stops_the_confirmed_removal(sb, tmp_path):
    r = rig(sb, tmp_path)
    cid, other = posted(r), posted(r)
    at(r, KEEP_DAYS * DAY + 60)
    pre = r.m.cleanup(dry_run=True, manual=True)
    assert sorted(a["clip_id"] for a in pre["actions"]) == sorted((str(cid), str(other)))
    (r.folder(cid) / DOC).write_text("saved here a moment ago")
    out = r.m.cleanup(dry_run=False, manual=True, plan_id=pre["plan_id"])
    kept = [x for x in out["results"] if x["outcome"] == "kept"]
    assert out["done"] == 1 and [(x["clip_id"], x["why"]) for x in kept] == [(str(cid), THEIRS["why"])]
    assert r.m.cleanup(dry_run=True, manual=True)["held"] == [{"clip_id": str(cid), **THEIRS}]
    assert (r.folder(cid) / DOC).exists() and not r.folder(other).exists()
    assert r.clips.clip(cid)["status"] == "ready" and r.clips.clip(other)["status"] == "expired"


def test_reject_and_the_trash_leave_such_a_folder_alone_too(sb, tmp_path):
    r = Rig(sb, tmp_path)                                      # the defaults: a week in the trash first
    r.w.ctx.settings.set("storage.retention_days", KEEP_DAYS)
    asked, clean, mine = r.clip(), posted(r), posted(r)
    (r.folder(asked) / DOC).write_text("mine")
    out = r.m.reject_clip(asked)                               # the Reject button
    assert out["removed"] is False and out["kept_because"] == THEIRS["why"] and (r.folder(asked) / DOC).exists()
    (r.folder(mine) / DOC).write_text("mine")
    at(r, KEEP_DAYS * DAY + 60)
    r.m.cycle()                                                # only the clean one moves to the trash
    assert not r.folder(clean).exists() and (r.folder(mine) / DOC).exists()
    parked = list((r.root / "trash").iterdir())
    assert len(parked) == 1
    at(r, (KEEP_DAYS + 30) * DAY)                              # long past the trash's own week
    purge = [a for a in r.m.plan() if a.action == "purge_trash"]
    assert len(purge) == 1                                     # planned while that trash folder was clean
    (parked[0] / DOC).write_text("put into the trash folder by hand")
    res = r.m.execute(purge)                                   # the removal itself looks again
    assert res["done"] == 0 and [x["why"] for x in res["results"]] == [THEIRS["why"]]
    pre = r.m.cleanup(dry_run=True, manual=False)              # and no later plan lists it; it says why
    assert not [a for a in pre["actions"] if a["action"] == "purge_trash"]
    assert {"clip_id": str(clean), **THEIRS} in pre["held"]
    assert r.m.cycle()["done"] == 0 and (parked[0] / DOC).exists()
    (parked[0] / DOC).unlink()
    assert r.m.cycle()["done"] == 1 and not parked[0].exists()


def test_the_apps_own_files_never_count_as_someone_elses(sb, tmp_path):
    r = rig(sb, tmp_path)
    cid = posted(r)
    d = r.folder(cid)
    for name in ("audio.wav", "transcript.json", "thumbnail.jpg", "final_es.mp4", "captions/en.srt",
                 "captions/en.vtt", "captions/es.ass", "final_en.123.456.part.mp4", "hook_en_123_456.txt", "audio_pre.wav",
                 "audio_tail.wav", "source.ts.tail", "audio.tail.wav", "preview.tail.mp4", "audio.wav.old",
                 "preview.mp4.old", ".edit/COMMIT.json", ".edit/COMMIT.json.tmp", ".edit/en.in.srt",
                 ".edit/final_en.mp4", ".edit/preview.mp4", ".edit/captions/en.ass", ".edit/captions/en.srt"):
        assert own_name(name), name                            # an edit in progress stages copies in .edit
        (d / name).parent.mkdir(parents=True, exist_ok=True)
        (d / name).write_bytes(b"x")
    assert r.m._foreign(cid, d) == ""
    at(r, KEEP_DAYS * DAY + 60)
    assert r.m.cycle()["done"] >= 1 and not d.exists()


def test_a_file_that_arrives_between_the_plan_and_the_removal_itself_stops_it_too(sb, tmp_path):
    r = rig(sb, tmp_path)
    cid = posted(r)
    at(r, KEEP_DAYS * DAY + 60)
    acts = r.m.plan()
    assert [a.clip_id for a in acts] == [str(cid)]
    (r.folder(cid) / DOC).write_text("saved here just now")    # after the pass planned, before it deletes
    res = r.m.execute(acts)
    assert res["done"] == 0 and [(x["outcome"], x["why"]) for x in res["results"]] == [("kept", THEIRS["why"])]
    assert (r.folder(cid) / DOC).exists() and r.clips.clip(cid)["status"] == "ready"


NESTED = ["final_family/holiday.mp4", "captions/backup/family.srt", "captions/notes.txt", ".edit/notes/mine.txt",
          ".edit/.edit/final_en.mp4", "sub/source.ts"]


@pytest.mark.parametrize("name", NESTED)
def test_a_file_in_a_folder_of_its_own_is_someone_elses_whatever_its_name_looks_like(sb, tmp_path, name):
    assert not own_name(name)
    r = rig(sb, tmp_path)
    before, after = posted(r), posted(r)
    at(r, KEEP_DAYS * DAY + 60)
    (r.folder(before) / name).parent.mkdir(parents=True)
    (r.folder(before) / name).write_text("a family video, kept here by hand")      # there before any plan
    pre = r.m.cleanup(dry_run=True, manual=False)
    assert [a["clip_id"] for a in pre["actions"]] == [str(after)]
    assert pre["held"] == [{"clip_id": str(before), "why": f"{FOREIGN}: {name}"}]
    acts = r.m.plan()
    (r.folder(after) / name).parent.mkdir(parents=True)
    (r.folder(after) / name).write_text("saved after the pass planned")            # and one that arrives after it
    res = r.m.execute(acts)
    assert res["done"] == 0 and [(x["outcome"], x["why"]) for x in res["results"]] == [("kept", f"{FOREIGN}: {name}")]
    assert r.m.cleanup(dry_run=True, manual=True)["actions"] == [] and r.m.cycle()["done"] == 0
    assert (r.folder(before) / name).exists() and (r.folder(after) / name).exists()


def test_a_folder_that_cannot_be_read_completely_is_left_alone(sb, tmp_path, monkeypatch):
    r = rig(sb, tmp_path)
    cid = posted(r)
    at(r, KEEP_DAYS * DAY + 60)
    real = maintenance.os.walk

    def walk(top, onerror=None, **kw):                         # one subfolder of it refuses to be listed
        if onerror is not None and Path(top) == r.folder(cid):
            onerror(PermissionError(13, "Access is denied", str(Path(top) / "locked")))
        return real(top, onerror=onerror, **kw)

    monkeypatch.setattr(maintenance.os, "walk", walk)
    pre = r.m.cleanup(dry_run=True, manual=True)
    assert pre["actions"] == [] and pre["held"] == [{"clip_id": str(cid), "why": UNREAD}]
    assert r.m.cycle()["done"] == 0 and r.folder(cid).exists()
    monkeypatch.setattr(maintenance.os, "walk", real)
    assert r.m.cycle()["done"] == 1


def test_a_temp_named_file_is_swept_only_in_the_folder_of_a_clip_that_still_has_its_files(sb, tmp_path):
    r = rig(sb, tmp_path)
    gone, live = posted(r), posted(r)
    at(r, KEEP_DAYS * DAY + 60)
    r.db.execute("UPDATE publish_deliveries SET public_at=? WHERE clip_id=?", (r.m.clock(), live))
    assert r.m.cycle()["done"] == 1 and not r.folder(gone).exists() and r.folder(live).exists()

    def leftover(folder):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "audio_pre.wav").write_bytes(b"x")
        os.utime(folder / "audio_pre.wav", (r.m.clock() - 7200, r.m.clock() - 7200))
        return folder / "audio_pre.wav"

    reused = leftover(r.folder(gone))                          # the path of a clip the app removed, made again
    nobody = leftover(r.root / "clips" / "999999")             # a number no clip has
    mine = leftover(r.folder(live))                            # a real leftover of an interrupted render
    assert [a.path for a in r.m.plan() if a.action == "delete_temp"] == [str(mine)]
    r.m.cycle()
    assert reused.exists() and nobody.exists() and not mine.exists() and r.folder(live).exists()


def page_clip(r, networks=("instagram", "youtube")) -> int:
    """A clip that belongs to a page with these accounts; the main accounts have YouTube enabled in the app."""
    from live_clipper.publish import pages

    cid = r.clip()
    r.w.ctx.settings.set(pages.KEY, [{"id": "p1", "name": "Page p1", "brand": "b1", "creators": ["c"], "formats": [],
                                      "enabled": True, "accounts": {n: "example_clips" for n in networks}}])
    r.w.store.save_clip({"clip_id": cid, "language": "en", "path": "x", "destinations": [],
                         "page": {"id": "p1", "name": "Page p1", "by": ["creator"], "only": None}})
    return cid


def test_a_short_the_sender_posted_for_a_page_makes_the_clip_a_posted_one(sb, tmp_path):
    r = rig(sb, tmp_path, "expire_unposted")
    with_outside_sender(r)
    cid = page_clip(r)
    outside_claim(r, cid, "youtube", pending=0, published=False)
    receipt(r, cid, "youtube", publicUrl="https://www.youtube.com/shorts/AbCdEfGhI_1")
    assert r.m.posted_at(str(cid)) is not None
    at(r, UNPOSTED_KEEP_H * 3600 + 60)
    assert r.m.cycle()["done"] == 0 and r.folder(cid).exists()
    at(r, KEEP_DAYS * DAY + 60)
    assert r.m.cycle()["done"] == 1


def test_a_page_clip_is_missing_only_on_its_page_accounts(sb, tmp_path):
    r = rig(sb, tmp_path)
    with_outside_sender(r)
    cid = page_clip(r)
    receipt(r, cid, "instagram")
    assert r.m._missing_destination(cid)
    receipt(r, cid, "youtube", publicUrl="https://www.youtube.com/shorts/AbCdEfGhI_1")
    assert not r.m._missing_destination(cid)                    # TikTok is not an account of this page
    other = page_clip(r)
    r.w.ctx.settings.set("publish.pages", [])
    assert not r.m._missing_destination(other)                  # the page is gone: nothing will send it
