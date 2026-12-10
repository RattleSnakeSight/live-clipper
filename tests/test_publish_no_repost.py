"""The owner's no-repost list: a protected clip is never sent again by any path."""
import pytest
from publish_util import make_clip, no_keyring, sb, world  # noqa: F401 - fixtures

from live_clipper.publish.worker import NO_REPOST, PublishConflict


def protect(world, clip):  # noqa: F811
    world.ctx.settings.set("publish.no_repost_clips", [clip["clip_id"]])


def test_a_protected_clip_gets_no_new_delivery_on_any_destination(world):  # noqa: F811
    world.dest()
    clip = make_clip(world.ctx)
    protect(world, clip)
    assert world.pub.enqueue_clip(clip) == []                       # automatic: nothing queued
    assert not world.store.q("SELECT id FROM publish_deliveries WHERE clip_id=?", clip["clip_id"])
    world.pub.store.save_clip(clip)
    with pytest.raises(PublishConflict, match="protected"):
        world.pub.enqueue(clip["clip_id"], world.dest(), "en")      # a newly connected destination, by hand


def test_held_and_failed_deliveries_of_a_protected_clip_cannot_be_released(world):  # noqa: F811
    world.pub.settings.set("publish.mode", "manual")
    dest = world.dest()
    clip = make_clip(world.ctx)
    did = world.pub.enqueue_clip(clip)[0]
    assert world.row(did)["status"] == "held"
    protect(world, clip)
    with pytest.raises(ValueError, match="protected"):
        world.pub.post(did)
    world.pub._set(did, "failed", "synthetic failure")
    with pytest.raises(ValueError, match="protected"):
        world.pub.retry(did)
    assert world.row(did)["status"] == "failed" and dest


def test_other_clips_are_unaffected(world):  # noqa: F811
    world.dest()
    a, b = make_clip(world.ctx), make_clip(world.ctx)
    protect(world, a)
    assert len(world.pub.enqueue_clip(b)) == 1
    assert NO_REPOST.startswith("this clip is protected")


def test_a_delivery_queued_before_protection_never_reaches_the_provider(world, sb):  # noqa: F811
    """Queued -> protected -> the worker wakes (and after a restart): zero provider submissions, read-only only."""
    from publish_util import videos

    world.dest()
    clip = make_clip(world.ctx)
    did = world.pub.enqueue_clip(clip)[0]
    assert world.row(did)["status"] == "queued"
    protect(world, clip)
    world.drain()
    assert world.row(did)["status"] == "cancelled" and "protected" in str(world.row(did)["history"])
    assert videos(sb) == []                                          # nothing was submitted
    from live_clipper.publish.worker import Publisher
    again = Publisher(world.store, world.ctx.settings, world.secrets)  # a restart
    again.factories["test"] = world.pub.factories["test"]
    world.run(again.drain())
    assert world.row(did)["status"] == "cancelled" and videos(sb) == []


@pytest.mark.parametrize("damaged", ["3376", None, {"3376": True}, [True], [[3376]]])
def test_a_damaged_list_holds_every_new_send(world, sb, damaged):  # noqa: F811
    from publish_util import videos

    world.dest()
    clip = make_clip(world.ctx)
    did = world.pub.enqueue_clip(clip)[0]                            # queued while the list was fine
    world.ctx.settings.set("publish.no_repost_clips", damaged)
    world.drain(timeout=2.0)
    assert world.row(did)["status"] == "queued" and videos(sb) == []  # held, not cancelled, nothing sent
    assert world.pub.enqueue_clip(make_clip(world.ctx)) == []        # and nothing new is queued
    world.ctx.settings.set("publish.no_repost_clips", [])             # fixed: it goes out
    world.store.update("deliveries", did, next_attempt_at=0)
    world.drain()
    assert world.row(did)["status"] == "published"


def test_an_unset_or_empty_list_protects_nothing(world):  # noqa: F811
    world.dest()
    assert len(world.pub.enqueue_clip(make_clip(world.ctx))) == 1    # unset (fresh install)
    world.ctx.settings.set("publish.no_repost_clips", [])
    assert len(world.pub.enqueue_clip(make_clip(world.ctx))) == 1
