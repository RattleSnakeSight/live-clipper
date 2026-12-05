"""Cleanup by age, the way the settings describe it: a posted clip is deleted when its keep time since the last
successful publication is over, with no second waiting period and whatever an outside sender has left open, and,
when that rule is switched on, a clip that was never posted is deleted a day after it was made unless something
still needs it. The rows that show what was sent always stay.

Real clip store, real publisher with the local sandbox as provider, real files; everything is synthetic."""
import time

from publish_util import no_keyring, sb  # noqa: F401
from test_publish_storage_reject import Rig, outside_claim, qualify, with_outside_sender

from live_clipper.maintenance import UNPOSTED_KEEP_H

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
    button = r.m.cleanup(dry_run=True, manual=True)["summary"]     # Clean up now sees two posted clips as well
    assert (button["posted"]["items"], button["unposted"]["items"]) == (2, 0)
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
