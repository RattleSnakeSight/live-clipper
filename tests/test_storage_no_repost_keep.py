"""Clips on the owner's no-repost list keep their files: no age rule, full-disk pass or Clean up now removes
them, while an unlisted clip in the same state is still removed. A damaged list keeps everything."""
from publish_util import no_keyring, sb  # noqa: F401
from test_publish_storage_expiry import DAY, KEEP_DAYS, at, posted, rig

from live_clipper.maintenance import UNPOSTED_KEEP_H


def test_a_protected_posted_clip_outlives_its_keep_time_and_a_cleanup_press(sb, tmp_path):  # noqa: F811
    r = rig(sb, tmp_path)
    keep, other = posted(r), posted(r)
    r.w.ctx.settings.set("publish.no_repost_clips", [keep])
    at(r, KEEP_DAYS * DAY + 60)
    pre = r.m.cleanup(dry_run=True, manual=True)
    assert [a["clip_id"] for a in pre["actions"]] == [str(other)]   # the press lists only the unlisted clip
    out = r.m.cycle()
    assert out["done"] == 1 and r.folder(keep).exists() and not r.folder(other).exists()
    assert r.confirm()["done"] == 0 and r.folder(keep).exists()


def test_a_protected_never_posted_clip_stays_past_the_day(sb, tmp_path):  # noqa: F811
    r = rig(sb, tmp_path, "expire_unposted")
    keep, other = r.clip(), r.clip()
    r.w.ctx.settings.set("publish.no_repost_clips", [str(keep)])
    at(r, UNPOSTED_KEEP_H * 3600 + 60)
    assert r.m.cycle()["done"] == 1 and r.folder(keep).exists() and not r.folder(other).exists()


def test_a_damaged_list_keeps_every_clip(sb, tmp_path):  # noqa: F811
    r = rig(sb, tmp_path, "expire_unposted")
    a, b = posted(r), r.clip()
    r.w.ctx.settings.set("publish.no_repost_clips", "3376")
    at(r, KEEP_DAYS * DAY + 60)
    assert r.m.cycle()["done"] == 0 and r.folder(a).exists() and r.folder(b).exists()
