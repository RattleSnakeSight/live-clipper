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
    saved = dict(drain._busy)                     # counters of engines other tests built
    drain.stop()
    drain._busy.clear()
    yield
    drain.stop()
    drain._busy.clear()
    drain._busy.update(saved)


def idle(*names):
    for name in names:
        drain.track(name, lambda: 0)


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
    idle("renders", "uploads")
    drain.track("cuts", lambda: running["n"])
    drain.start(60)
    v = drain.view()
    assert v["draining"] and not v["drained"] and v["busy"]["cuts"] == 1
    running["n"] = 0
    assert drain.view()["drained"]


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


def test_a_counter_that_is_missing_or_unreadable_is_never_ready():
    drain.start(60)
    assert drain.view()["busy"] == {"cuts": None, "renders": None, "uploads": None}
    assert not drain.view()["drained"]           # nothing counted is not the same as nothing running
    idle("cuts", "renders")
    drain.track("uploads", lambda: 1 // 0)
    assert drain.view()["busy"]["uploads"] is None and not drain.view()["drained"]
    idle("uploads")
    assert drain.view()["drained"]


def test_a_trigger_right_after_the_drain_reads_ready_starts_no_cut(tmp_path, monkeypatch):
    """#3837: the old installer's last look found nothing running, a cut began a second later, the restart
    lost it. With the drain, the ready reading and every later trigger sit behind one closed gate."""
    from live_clipper.capture import Capture
    from live_clipper.events import Trigger

    monkeypatch.setattr(Capture, "start", lambda self: None)
    s, store, sec = env(tmp_path, topic_observe_seconds=0)
    cid = store.add_channel("custom", "feed", "srt://example.invalid:9000", {"chat_adapter": "none"})
    eng = Engine(s, store, sec)
    idle("renders", "uploads")

    async def go():
        eng.arm(cid)
        m = eng.monitors[cid]
        m.gate_open = True
        drain.start(60)
        assert drain.view()["drained"]             # the installer's reading: it may stop the app now
        now = time.time()
        trig = Trigger(channel_id=cid, reason="chat spike", kind="chat_spike", burst_start=now,
                       action_time=now - 1, delay=3.0, detected_at=now)
        assert eng.on_trigger(m, trig) is None
        assert not eng.clip_tasks and drain.view()["drained"]
        await eng.stop()

    asyncio.run(go())
    assert not store.q("SELECT id FROM clips")
    assert store.q1("SELECT message FROM log WHERE message LIKE 'backpressure%update%'")


def test_a_repair_already_queued_on_the_slot_gives_it_back_while_draining():
    """The second of two queued repairs gets the slot after the drain began: it hands it back at once (and the
    clip's render lock) and waits; it renders only after the drain ends."""
    import contextlib

    from live_clipper import layout_repair

    class Eng:
        repair_slot = None
        locks: dict = {}

        def render_lock(self, cid):
            return self.locks.setdefault(cid, asyncio.Lock())

    eng = Eng()

    async def go():
        eng.repair_slot = asyncio.Semaphore(1)
        drain.opened.__defaults__ = (0.01,)
        first = await layout_repair._admitted(eng, 1)         # the first repair is rendering
        second = asyncio.create_task(layout_repair._admitted(eng, 2))
        await asyncio.sleep(0.02)
        assert not second.done()                              # queued on the slot
        drain.start(60)
        await first.aclose()                                  # the first finishes during the drain
        await asyncio.sleep(0.05)
        assert not second.done() and not eng.repair_slot.locked() and not eng.locks[2].locked()
        drain.stop()
        held = await asyncio.wait_for(second, 1)
        assert eng.repair_slot.locked() and eng.locks[2].locked()
        await held.aclose()
        assert isinstance(held, contextlib.AsyncExitStack)

    saved = drain.opened.__defaults__
    try:
        asyncio.run(go())
    finally:
        drain.opened.__defaults__ = saved


def test_a_manual_rerender_waits_for_the_drain():
    from live_clipper.edit_service import EditService
    from tests.edit_util import make_clip as make_edit_clip

    ctx = make_ctx()
    svc = EditService()
    with client(ctx, svc) as c:
        cid = make_edit_clip(svc.engine)
        drain.start(60)
        r = c.post(f"/api/clips/{cid}/render", json={"preset_id": "default"})
        assert r.status_code == 409 and "update" in r.json()["detail"]
        assert not svc.engine.busy(cid)
