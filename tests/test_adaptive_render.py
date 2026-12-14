"""Synthetic CPU counters, clip tasks and local media. No capture process is started."""

import asyncio
import ctypes
from io import StringIO
from types import SimpleNamespace

import pytest

from live_clipper import postprocess, render, render_budget
from live_clipper.config import Settings
from live_clipper.engine import Engine
from tests.edit_util import ff, make_clip, make_engine, needs_ffmpeg


def test_windows_counts_idle_once_and_handles_unavailable_counters(monkeypatch):
    def read(idle, kernel, user):
        for pointer, ticks in zip((idle, kernel, user), (75, 82, 18), strict=True):
            ctypes.cast(pointer, ctypes.POINTER(ctypes.c_uint64))[0] = ticks
        return 1

    monkeypatch.setattr(render_budget, "sys", SimpleNamespace(platform="win32"))
    kernel = SimpleNamespace(GetSystemTimes=read)
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(kernel32=kernel), raising=False)
    assert render_budget._cpu_ticks() == (100, 75)
    kernel.GetSystemTimes = lambda *args: 0
    assert render_budget._cpu_ticks() is None


def test_linux_uses_only_aggregate_ticks_without_double_counting_guests(monkeypatch):
    monkeypatch.setattr(render_budget, "sys", SimpleNamespace(platform="linux"))
    counters = StringIO("cpu  12 1 3 75 4 2 2 1 2 1\ncpu0 4 0 3 32 1 1 1 1 0 0\n")
    monkeypatch.setattr(render_budget, "open", lambda *a, **kw: counters, raising=False)
    assert render_budget._cpu_ticks() == (100, 75)


@pytest.fixture
def cpu(monkeypatch):
    state = SimpleNamespace(now=1.0, ticks=(100, 80), cores=16)
    monkeypatch.setattr(render_budget, "time", SimpleNamespace(monotonic=lambda: state.now))
    monkeypatch.setattr(render_budget, "_cpu_ticks", lambda: state.ticks)
    monkeypatch.setattr(render.os, "cpu_count", lambda: 16)
    monkeypatch.setattr(render_budget.os, "process_cpu_count", lambda: state.cores, raising=False)
    return state


async def quiet(budget, cpu):
    await budget.sample()
    cpu.ticks = (200, 155)  # exactly 25% busy
    cpu.now += 0.5
    await budget.sample()


async def choice(budget):
    async with budget.render() as boost:
        return boost


@pytest.mark.parametrize("case", ["startup", "busy", "reset", "small", "unknown", "stale", "gap", "failed"])
def test_boost_requires_recent_valid_headroom(cpu, monkeypatch, case):
    budget = render_budget.RenderBudget(lambda: True)

    def failed():
        raise OSError("no CPU counters")

    async def run():
        await quiet(budget, cpu)
        assert await choice(budget)
        cpu.now += 0.5
        cpu.ticks = (300, 250)
        if case == "startup":
            return await choice(render_budget.RenderBudget(lambda: True))
        if case == "stale":
            cpu.now += 5
            return await choice(budget)
        if case == "gap":
            cpu.now += 5
        elif case == "small":
            cpu.cores = 8
        elif case == "busy":
            cpu.ticks = (300, 229)  # 26% busy
        elif case == "reset":
            cpu.ticks = (10, 10)
        elif case == "unknown":
            cpu.ticks = None
        elif case == "failed":
            monkeypatch.setattr(render_budget, "_cpu_ticks", failed)
        await budget.sample()
        return await choice(budget)

    assert asyncio.run(run()) is False


def test_recording_and_other_clip_tasks_block_boost_across_views(tmp_path, cpu):
    edit = make_engine()
    engine = Engine(Settings(tmp_path), edit.store, edit=edit)
    budget = edit.for_clip(None).render_budget
    assert budget is edit.for_clip(None).render_budget

    async def run():
        await quiet(budget, cpu)
        edit.clip_tasks[1] = asyncio.current_task()
        assert await choice(budget)
        health = SimpleNamespace(state="waiting_for_live")
        engine.monitors[1] = SimpleNamespace(media_on=True, capture=SimpleNamespace(health=health))
        assert await choice(budget)
        for state in ("starting", "live", "reconnecting"):
            health.state = state
            assert not await choice(budget)
        engine.monitors[1].media_on = False  # capture.stop() has not returned yet
        assert not await choice(budget)
        health.state = "stopped"
        assert await choice(budget)
        engine.monitors.clear()
        for tasks in (engine.clip_tasks, edit.clip_tasks, edit.framing_tasks, edit.repair_tasks):
            tasks[2] = asyncio.get_running_loop().create_future()
            assert not await choice(budget)
            tasks[2].cancel()
            assert await choice(budget)
        edit.clip_tasks.clear()

    asyncio.run(run())


def test_simultaneous_encodes_share_the_small_budget(cpu):
    budget = render_budget.RenderBudget(lambda: True)

    async def job():
        async with budget.render() as boost:
            await asyncio.sleep(0)
            return boost

    async def run():
        await quiet(budget, cpu)
        assert await asyncio.gather(job(), job()) == [False, False]
        assert await choice(budget)

    asyncio.run(run())


def test_late_render_waits_for_exclusive_encode_and_cancellation_releases_it(cpu):
    budget = render_budget.RenderBudget(lambda: True)

    async def run():
        await quiet(budget, cpu)
        started = asyncio.Event()

        async def first():
            async with budget.render() as boost:
                assert boost
                started.set()
                await asyncio.Event().wait()

        task = asyncio.create_task(first())
        await asyncio.wait_for(started.wait(), 2)
        late = asyncio.create_task(choice(budget))
        cancelled = asyncio.create_task(choice(budget))
        await asyncio.sleep(0)
        assert not late.done()
        cancelled.cancel()
        task.cancel()
        for t in (task, cancelled):
            with pytest.raises(asyncio.CancelledError):
                await t
        assert not await asyncio.wait_for(late, 2)
        assert await choice(budget)

    asyncio.run(run())


@needs_ffmpeg
def test_real_render_only_changes_thread_options(tmp_path, monkeypatch, cpu):
    edit = make_engine()
    engine = Engine(Settings(tmp_path), edit.store, edit=edit)
    cid = make_clip(edit, layout={"mode": "fit"})
    view = edit.for_clip(cid)
    folder = edit.clip_dir(cid)
    ff("-filter_threads", "1", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=12:d=1.5",
       "-f", "lavfi", "-i", "sine=f=440:d=1.5", "-c:v", "libx264", "-threads:v", "1",
       "-c:a", "aac", str(folder / "source.ts"))
    clip = edit.store.clip(cid)
    clip["files"] = {"source": "source.ts", "trim_in": 0.0, "duration": 1.0}
    commands = []
    spawn = asyncio.create_subprocess_exec

    async def record(*cmd, **kwargs):
        commands.append(list(cmd[:-1]))  # only the temporary output path differs
        return await spawn(*cmd, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", record)

    async def run():
        await quiet(view.render_budget, cpu)
        out = folder / "render.mp4"
        for recording in (False, True):
            if recording:
                health = SimpleNamespace(state="live")
                engine.monitors[1] = SimpleNamespace(media_on=True, capture=SimpleNamespace(health=health))
            rc, err = await postprocess.render_video(view, clip, out, height=480)
            assert rc == 0, err
            assert postprocess.av_gap(out) <= postprocess.SYNC_TOLERANCE_S

    asyncio.run(run())
    boosted, normal = commands
    for option, fast, safe in (("-threads", "2", "1"), ("-filter_complex_threads", "3", "2"),
                               ("-threads:v", "6", "3")):
        index = boosted.index(option) + 1
        assert (boosted[index], normal[index]) == (fast, safe)
        boosted[index] = safe
    assert boosted == normal
    audio = ["-i", "source.ts", "-vn", "audio.wav"]
    assert render.thread_limited_args(audio, boost=True) == render.thread_limited_args(audio)
