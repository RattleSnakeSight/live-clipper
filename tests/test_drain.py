"""Maintenance drain before an update: nothing new starts, running work finishes, the drain always reopens."""
import asyncio
import time

import pytest
from monitor_env import env
from ops_common import client, make_ctx, no_keyring  # noqa: F401 - autouse fixture
from publish_util import make_clip, sb, world  # noqa: F401 - fixtures

from live_clipper import drain
from live_clipper.engine import Engine


@pytest.fixture(autouse=True)
def reopened():
    drain.stop()
    yield
    drain.stop()


def test_new_clips_wait_but_a_running_clip_may_still_grow(tmp_path):
    s, store, sec = env(tmp_path)
    m = Engine(s, store, sec).maintenance
    assert m.admit_clip() == ""
    drain.start(60)
    assert "update" in m.admit_clip()
    assert m.admit_clip(grow=1) == ""            # a payoff tail of a clip already being cut
    drain.stop()
    assert m.admit_clip() == ""


def test_the_drain_closes_by_itself_at_its_deadline(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    drain.start(5)
    assert drain.active()
    now[0] += 5.1
    assert not drain.active() and drain.view()["draining"] is False
    drain.start(10**9)                            # clamped: an update can never close the app for long
    now[0] += drain.MAX_S + 1
    assert not drain.active()


def test_drained_only_once_running_work_is_done():
    running = {"n": 1}
    drain.track("cuts", lambda: running["n"])
    try:
        drain.start(60)
        v = drain.view()
        assert v["draining"] and not v["drained"] and v["busy"]["cuts"] == 1
        running["n"] = 0
        assert drain.view()["drained"]
    finally:
        drain._busy.pop("cuts", None)


def test_a_queued_repair_starts_after_the_drain():
    async def go():
        drain.start(60)
        waiter = asyncio.create_task(drain.opened(poll=0.01))
        await asyncio.sleep(0.05)
        assert not waiter.done()
        drain.stop()
        await asyncio.wait_for(waiter, 1)

    asyncio.run(go())


def test_no_upload_starts_while_draining_and_it_goes_out_after(world):  # noqa: F811
    dest = world.dest()
    did = world.pub.enqueue_clip(make_clip(world.ctx))[0]
    drain.start(60)

    async def held():
        return world.pub.spawn_due()

    assert world.run(held()) == [] and world.row(did)["status"] == "queued"
    assert drain.view()["busy"]["uploads"] == 0
    drain.stop()
    world.drain()
    assert world.row(did)["status"] == "published" and dest


def test_the_drain_endpoints_need_the_token_and_reopen():
    ctx = make_ctx()
    with client(ctx) as c:
        assert c.get("/api/maintenance/drain", headers={"Authorization": ""}).status_code == 401
        assert c.post("/api/maintenance/drain", json={"seconds": 1}).status_code == 422
        r = c.post("/api/maintenance/drain", json={"seconds": 120}).json()
        assert r["draining"] and 0 < r["closes_in_s"] <= 120
        assert c.get("/api/maintenance/drain").json()["draining"]
        assert c.delete("/api/maintenance/drain").json()["draining"] is False
