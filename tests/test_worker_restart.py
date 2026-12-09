"""A release that appears while clips are being cut waits for those cuts (a restart would fail them), at most
CUT_WAIT_S, then restarts into the update gate."""

import asyncio
import types

from live_clipper import worker


def run(services, clock, monkeypatch, until):
    monkeypatch.setattr(worker, "CUT_POLL_S", 0.01)
    stopped = []

    async def go():
        worker.restart_after_cuts(services, lambda: stopped.append(clock()), clock=clock)
        for _ in range(200):
            await asyncio.sleep(0.01)
            until()
            if stopped:
                break

    asyncio.run(go())
    return stopped


def test_the_restart_waits_until_no_clip_is_being_cut(monkeypatch):
    engine = types.SimpleNamespace(clip_tasks={7: object()})
    services = [types.SimpleNamespace(name="heartbeat"), types.SimpleNamespace(engine=engine)]
    polls = []

    def until():
        polls.append(1)
        if len(polls) == 5:
            engine.clip_tasks.clear()                  # the cut finished

    assert run(services, lambda: 0.0, monkeypatch, until)
    assert len(polls) >= 5                              # it did not restart while the cut ran


def test_the_restart_happens_anyway_after_the_longest_wait(monkeypatch):
    engine = types.SimpleNamespace(clip_tasks={7: object()})   # clips keep being cut
    now = [0.0]

    def until():
        now[0] += 200.0

    stopped = run([types.SimpleNamespace(engine=engine)], lambda: now[0], monkeypatch, until)
    assert stopped and stopped[0] >= worker.CUT_WAIT_S


def test_with_no_engine_or_no_cut_it_restarts_at_once(monkeypatch):
    idle = types.SimpleNamespace(clip_tasks={})
    services = [types.SimpleNamespace(engine=None), types.SimpleNamespace(engine=idle)]
    assert run(services, lambda: 0.0, monkeypatch, lambda: None) == [0.0]
