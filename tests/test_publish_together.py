"""An outside sender that opts in (`coScheduleLeadMinutes` in its heartbeat) lets a new clip go out in one minute
everywhere: the app's own first automatic English YouTube upload starts in the whole UTC minute a lead after the
delivery was created. The wait is bounded by that creation time, and nothing else is ever held by it."""
import math
import time
from datetime import UTC, datetime, timedelta

import pytest
from publish_util import Clock, World, make_clip, no_keyring, sb, videos  # noqa: F401
from test_publish_cadence import GAP, Studio
from test_publish_social_route import app, heartbeat  # noqa: F401

from live_clipper.publish.worker import TOGETHER, Publisher

LEAD = 900.0
BOTH = {"instagram", "tiktok"}


def studio(sb, lead=LEAD, networks=BOTH):
    clock = Clock()
    clock.t = math.floor(clock.t / 60) * 60 + 20.0                 # 20 s into a minute
    w = World(sb, clock=clock, together=lambda: (lead, set(networks)))
    w.dest(provider="youtube")
    return w, clock


def minute(row, lead=LEAD):
    return math.ceil((row["created_at"] + lead) / 60) * 60


def test_a_new_upload_starts_in_the_whole_minute_a_lead_after_it_was_queued(sb):
    w, clock = studio(sb)
    did = w.pub.enqueue_clip(make_clip(w.ctx))[0]
    w.drain(horizon=0)
    row = w.row(did)
    assert (row["status"], row["attempts"]) == ("queued", 0) and videos(sb) == []
    assert row["next_attempt_at"] == minute(row) == clock.t - 20 + LEAD + 60     # up to the whole minute, never down
    assert row["history"][-1]["detail"] == TOGETHER
    # looking again and a restart change nothing: the minute comes from when the delivery was made
    clock.t += 300
    w.drain(horizon=0)
    again = Publisher(w.store, w.ctx.settings, w.secrets, clock=clock, together=lambda: (LEAD, set(BOTH)))
    again.factories["youtube"] = again.factories["test"]
    w.run(again.drain(horizon=0))
    assert w.row(did)["next_attempt_at"] == row["next_attempt_at"] and len(w.row(did)["history"]) == 2
    clock.t = row["next_attempt_at"]
    w.drain(horizon=0)
    assert w.row(did)["status"] == "published" and len(videos(sb)) == 1


def test_without_the_opt_in_and_for_a_delivery_older_than_the_lead_nothing_waits(sb):
    w, clock = studio(sb, lead=0.0)                                               # no sender asked: as before
    first = w.pub.enqueue_clip(make_clip(w.ctx))[0]
    w.drain(horizon=0)
    assert w.row(first)["status"] == "published"
    w.pub.together = lambda: (LEAD, set(BOTH))
    old = w.pub.enqueue_clip(make_clip(w.ctx))[0]
    clock.t += LEAD + 60                                                          # queued longer ago than the lead
    w.drain(horizon=0)
    assert w.row(old)["status"] == "published"
    assert all(h["detail"] != TOGETHER for h in w.row(old)["history"])


def test_the_sender_must_post_this_clip_on_a_live_network(sb):
    w, _clock = studio(sb, networks={"tiktok"})
    only_youtube = {**make_clip(w.ctx), "destinations": ["youtube"]}
    with_tiktok = {**make_clip(w.ctx), "destinations": ["youtube", "tiktok"]}
    a, b = w.pub.enqueue_clip(only_youtube)[0], w.pub.enqueue_clip(with_tiktok)[0]
    w.drain(horizon=0)
    assert w.row(a)["status"] == "published"                                      # the sender does not take it
    assert w.row(b)["status"] == "queued" and w.row(b)["history"][-1]["detail"] == TOGETHER
    w.ctx.settings.set("publish.channel_platforms", {"streamer_beta": ["youtube", "instagram"]})
    c = w.pub.enqueue_clip(make_clip(w.ctx, channel_id="streamer_beta"))[0]       # not TikTok for this channel
    w.drain(horizon=0)
    assert w.row(c)["status"] == "published"
    w.pub.together = lambda: (LEAD, set())                                         # every network cooling down
    d = w.pub.enqueue_clip(make_clip(w.ctx))[0]
    w.drain(horizon=0)
    assert w.row(d)["status"] == "published"


def test_only_a_first_automatic_english_youtube_upload_waits(sb):
    w, _clock = studio(sb)
    spanish = w.pub.enqueue_clip(make_clip(w.ctx, language="es"))[0]
    retry = w.pub.enqueue_clip(make_clip(w.ctx))[0]
    w.store.update("deliveries", retry, attempts=1)                               # an upload that is being retried
    by_hand_clip = make_clip(w.ctx)
    w.store.save_clip(by_hand_clip)
    youtube = w.store.q1("SELECT id FROM publish_destinations WHERE provider='youtube'")["id"]
    by_hand = w.pub.enqueue(by_hand_clip["clip_id"], youtube, "en", "manual")     # a person pressed Post
    w.drain(horizon=0)
    assert [w.row(i)["status"] for i in (spanish, retry, by_hand)] == ["published"] * 3
    w.ctx.settings.set("publish.mode", "manual")
    held = w.pub.enqueue_clip(make_clip(w.ctx))[0]
    w.drain(horizon=0)
    assert w.row(held)["status"] == "held"                                        # manual mode: its own hold only
    w.pub.post(held)
    w.drain(horizon=0)
    assert w.row(held)["status"] == "published"
    assert all(h["detail"] != TOGETHER for i in (spanish, retry, by_hand, held) for h in w.row(i)["history"])


def test_the_test_destination_never_waits(sb):
    clock = Clock()
    w = World(sb, clock=clock, together=lambda: (LEAD, set(BOTH)))
    w.dest()
    did = w.pub.enqueue_clip(make_clip(w.ctx))[0]
    w.drain(horizon=0)
    assert w.row(did)["status"] == "published"


def test_the_streamer_rule_is_checked_at_the_minute_and_is_not_made_longer(sb):
    s = Studio(sb)
    s.w.dest(provider="youtube")
    alpha = s.streamer("streamer_alpha")
    first = s.send(s.clip(alpha))[0]
    assert first["status"] == "published"
    s.w.pub.together = lambda: (LEAD, set(BOTH))
    s.clock.t += 600
    second = s.send(s.clip(alpha, at=s.clock.t - 30))[0]                           # another moment, 10 min later
    together = minute(second)
    assert second["next_attempt_at"] == together and second["history"][-1]["detail"] == TOGETHER
    s.clock.t = together
    s.w.drain(horizon=0)
    waiting = s.w.row(second["id"])
    assert (waiting["status"], waiting["attempts"]) == ("queued", 0)
    assert "two hours" in waiting["history"][-1]["detail"]                         # the streamer's own rule, as it was
    posted = s.w.row(first["id"])["public_at"] or s.w.row(first["id"])["updated_at"]
    assert posted + GAP - 5 <= waiting["next_attempt_at"] <= posted + GAP + 65     # two hours from the post, no more
    s.clock.t = waiting["next_attempt_at"] + 1
    s.w.drain(horizon=0)
    assert s.w.row(second["id"])["status"] == "published"


def test_the_lead_comes_only_from_a_connected_sender_that_names_a_sane_one(app):  # noqa: F811
    ctx, svc, _c = app
    assert svc.social.together() == (0.0, set())                                   # no sender at all
    heartbeat(ctx)
    assert svc.social.together() == (0.0, set())                                   # connected, but it did not ask
    heartbeat(ctx, coScheduleLeadMinutes=15)
    assert svc.social.together() == svc.pub.together() == (900.0, BOTH)            # and the worker is wired to it
    soon = (datetime.now(UTC) + timedelta(hours=3)).isoformat()
    heartbeat(ctx, coScheduleLeadMinutes=15, cooldowns={"tiktok": {"until": soon}})
    assert svc.social.together() == (900.0, {"instagram"})                         # a cooling network does not count
    heartbeat(ctx, coScheduleLeadMinutes=15, cooldowns={n: {"until": soon} for n in BOTH})
    assert svc.social.together() == (0.0, set())
    heartbeat(ctx, coScheduleLeadMinutes=15, networks=["tiktok"])
    assert svc.social.together() == (900.0, {"tiktok"})                            # only what it posts now
    for bad in (True, "15", 15.0, 15.5, 4, 61, -15, 0, None, [15], {"minutes": 15}, 10**9):
        heartbeat(ctx, coScheduleLeadMinutes=bad)
        assert svc.social.together() == (0.0, set()), bad
    for lead in (5, 60):
        heartbeat(ctx, coScheduleLeadMinutes=lead)
        assert svc.social.together() == (lead * 60.0, BOTH)
    heartbeat(ctx, coScheduleLeadMinutes=15, verified=False)
    assert svc.social.together() == (0.0, set())
    heartbeat(ctx, coScheduleLeadMinutes=15, at=time.time() - 3600)                # stale: the sender is not running
    assert svc.social.together() == (0.0, set())
    heartbeat(ctx, coScheduleLeadMinutes=15, networks=[])
    assert svc.social.together() == (0.0, set())
    heartbeat(ctx, coScheduleLeadMinutes=15)
    svc.social.set_route("direct")                                                 # the user skipped the route
    assert svc.social.together() == (0.0, set())
    svc.social.set_route("metricool")
    (ctx.paths.state / "social-sender.json").write_text("{", encoding="utf-8")
    assert svc.social.together() == (0.0, set())


@pytest.mark.parametrize("lead", [300.0, 900.0, 3600.0])
def test_the_minute_is_the_same_whatever_second_the_delivery_was_made_in(sb, lead):
    w, clock = studio(sb, lead=lead)
    seen = set()
    for second in (0.0, 0.5, 1.0, 59.0, 59.999):
        clock.t = math.floor(clock.t / 60) * 60 + 60 + second
        row = w.row(w.pub.enqueue_clip(make_clip(w.ctx))[0])
        at = w.pub._together_at(row, {"provider": "youtube"}, None)
        assert at % 60 == 0 and lead <= at - row["created_at"] < lead + 60
        seen.add(at - math.floor(clock.t / 60) * 60)
    assert seen == {lead, lead + 60}                                               # only second 0 stays on its minute
