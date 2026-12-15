"""A clip a platform refused for its daily limit keeps its finished video until the outside sender's one retry,
inside a bounded reserve: the original may go, nothing else is kept longer than the retry needs, and a retry that
is spent, cancelled or posted keeps nothing. Every other hold stays as it was.

Real clip store, real publisher with the local sandbox as provider, real files; everything is synthetic."""
import json
import time

from publish_util import no_keyring, sb  # noqa: F401
from test_publish_storage_expiry import KEEP_DAYS, MAY_STILL_POST, at, posted, rig
from test_publish_storage_reject import qualify, receipt, with_outside_sender

import live_clipper.publish.social as social
from live_clipper.maintenance import RETRY_KEEP_H, RETRY_REASON

DAY = 86400.0
QUOTA = "This creator has made too many posts via OpenAPI in the last 24 hours (403)"
LATER = KEEP_DAYS * DAY + 60                                   # the week after posting is over


def iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(t))


def clips(sb, tmp_path, n=1):
    """n clips posted a week ago (YouTube by the app, Instagram by the sender), then the sender and its receipts.
    The clock is moved past their week first, so a receipt's cooldown is counted from that moment."""
    r = rig(sb, tmp_path)
    ids = [posted(r) for _ in range(n)]
    with_outside_sender(r)
    for cid in ids:
        receipt(r, cid, "instagram")
    at(r, LATER)
    return r, ids


def refused(r, cid, retry="waiting", cooldown_h=24.0, **kw):
    """The sender's receipt of a TikTok post the platform refused for its daily limit, in the sender's shape."""
    now = r.m.clock()
    body = {"plannerStatus": "ERROR", "plannerDetail": QUOTA, "publicUrl": None, "quotaRetry": retry,
            "quotaBlockedAt": iso(now), "cooldownUntil": iso(now + cooldown_h * 3600), **kw}
    receipt(r, cid, "tiktok", **body)


def kept(r, cid) -> bool:
    return r.m._external_hold(cid) == RETRY_REASON


def test_a_refused_post_keeps_only_the_finished_video_until_the_retry_then_the_clip_goes(sb, tmp_path):
    r, (cid,) = clips(sb, tmp_path)
    assert not r.m.external_holds(cid)                         # without the receipt its week is simply over
    refused(r, cid)
    assert kept(r, cid)
    r.m.cycle()
    d = r.folder(cid)
    assert (d / "final_en.mp4").exists() and not (d / "source.ts").exists()   # only the original went
    assert r.m.report()["retry_reserved_bytes"] == (d / "final_en.mp4").stat().st_size
    at(r, LATER + 24 * 3600 + RETRY_KEEP_H * 3600 + 60)        # a day after the cooldown: nothing waits now
    assert not r.m.external_holds(cid)
    r.m.cycle()
    assert not r.folder(cid).exists()


def test_a_retry_that_is_spent_cancelled_or_posted_keeps_nothing(sb, tmp_path):
    r, ids = clips(sb, tmp_path, 5)
    for cid, kw in zip(ids, ({"retry": "spent"}, {"retry": "cancelled"},
                             {"plannerStatus": "PUBLISHED", "publicUrl": "https://www.tiktok.com/@a/video/1"},
                             {"retry": "ready", "publicUrl": "https://www.tiktok.com/@a/video/2"}), strict=False):
        refused(r, cid, **kw)
        assert not r.m.external_holds(cid), kw
    refused(r, ids[4], retry="ready")                          # re-checked and about to be uploaded again
    assert kept(r, ids[4])


def test_a_damaged_or_unbelievable_receipt_keeps_nothing(sb, tmp_path):
    r, ids = clips(sb, tmp_path, 7)
    cases = [
        lambda cid: refused(r, cid, cooldown_h=24 * 365),                  # a date a year away
        lambda cid: refused(r, cid, cooldownUntil="soon"),
        lambda cid: refused(r, cid, state="uncertain"),
        lambda cid: refused(r, cid, plannerStatus="PENDING"),
        lambda cid: (r.receipts / f"clip-{cid}.tiktok.json").write_text(json.dumps(   # not a network name at all
            {"state": "accepted", "clipId": str(cid), "network": ["tiktok"], "plannerStatus": "ERROR",
             "quotaRetry": "waiting", "cooldownUntil": iso(r.m.clock() + 3600)}), encoding="utf-8"),
        lambda cid: refused(r, cid, clipId=str(cid + 1000)),               # names another clip
        lambda cid: (r.receipts / f"clip-{cid}.tiktok.json").write_text("{", encoding="utf-8"),
    ]
    for cid, make in zip(ids, cases, strict=True):
        make(cid)
        assert not r.m.external_holds(cid)


def test_the_reserve_keeps_the_latest_retries_and_a_clip_without_its_video_counts_nothing(sb, tmp_path):
    r, (first, second, third) = clips(sb, tmp_path, 3)
    size = (r.folder(first) / "final_en.mp4").stat().st_size
    r.w.ctx.settings.set("storage.retry_reserve_gb", (size + size // 2) / 1024 ** 3)   # room for one video
    refused(r, first, cooldown_h=10)
    refused(r, second, cooldown_h=20)                          # the cooldown that ends latest wins the room
    refused(r, third, cooldown_h=30)
    (r.folder(third) / "final_en.mp4").unlink()                # no finished video: nothing to keep, no room used
    assert [kept(r, c) for c in (first, second, third)] == [False, True, False]
    assert r.m.report()["retry_reserved_bytes"] == size
    refused(r, second, retry="spent")                          # released: its room goes to the next one at once
    assert not kept(r, second) and kept(r, first)
    assert r.m.report()["retry_reserved_bytes"] == size


def test_a_new_retry_is_seen_at_once_and_a_kept_one_costs_no_new_read(sb, tmp_path):
    r, (one, two) = clips(sb, tmp_path, 2)
    refused(r, one)
    assert kept(r, one) and not kept(r, two)
    refused(r, two)                                            # the same moment, a new receipt
    assert kept(r, two)
    reads, real = [], social.retries
    social.retries = lambda *a: reads.append(1) or real(*a)
    try:
        for _ in range(50):                                    # many questions about kept clips: no folder read
            assert r.m._retry_kept(one) and r.m._retry_kept(two)
    finally:
        social.retries = real
    assert reads == []


def test_every_other_hold_still_wins_and_clean_up_now_keeps_the_retry(sb, tmp_path):
    r, (done, waiting) = clips(sb, tmp_path, 2)
    qualify(r, waiting)
    r.db.execute("DELETE FROM local_english_claims WHERE clip_id=?", (waiting,))   # never claimed by the sender
    (r.receipts / f"clip-{waiting}.instagram.json").unlink()
    at(r, 3600)                                                # an hour after it was posted: it may still go out
    refused(r, waiting)
    assert r.m._external_hold(waiting) == MAY_STILL_POST       # the existing reason is not hidden by the retry
    at(r, LATER)
    refused(r, done)
    r.confirm()                                                # the button runs the rules now
    assert (r.folder(done) / "final_en.mp4").exists()
