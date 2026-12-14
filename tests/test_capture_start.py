# ruff: noqa: E501
"""Starting a capture reader: Streamlink runs through the interpreter (never the unsigned launcher beside it),
a reader the system refuses to start is a visible error that is retried, and a retry gets a fresh folder."""
import asyncio
import os
import sys

from live_clipper import capture
from live_clipper.buffer import BufferManager
from live_clipper.capture import Capture, source_command


def test_streamlink_runs_as_a_module_of_this_interpreter():
    assert capture._streamlink_cmd() == [sys.executable, "-m", "streamlink"]
    prod, _ = source_command("kick", "streamer_beta", "")
    assert prod[:3] == [sys.executable, "-m", "streamlink"] and "https://kick.com/streamer_beta" in prod
    assert not any(part.endswith(("streamlink.exe", "/streamlink")) for part in prod)


def test_a_reader_the_system_refuses_is_reported_and_retried_in_a_fresh_folder(tmp_path, monkeypatch):
    said = []
    buffers = BufferManager(tmp_path, 90, 10**9)
    cap = Capture(7, "kick", "streamer_beta", "", buffers, log=lambda m, level="info": said.append((level, m)))
    stale = buffers.channel_dir(7) / "run0001"                # left by a worker that ran before this one
    stale.mkdir()
    (stale / "segments.csv").write_text("s000001.ts,0.0,2.0\n")
    tries = []

    async def refused(command, **kw):
        tries.append(command)
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(capture, "_spawn_reader", refused)

    async def run():
        assert await cap._run_once() is False                 # reported, not raised: the loop keeps retrying
        assert await cap._run_once() is False

    asyncio.run(run())
    assert cap.health.state == "error" and "could not start: Access is denied" in cap.health.detail
    assert "may run on this computer" in cap.health.action_needed
    assert said and said[-1][0] == "error" and len(tries) == 2
    runs = sorted(p.name for p in buffers.channel_dir(7).iterdir())
    assert runs == ["run0001", "run0002", "run0003"]          # each try got its own folder
    assert (stale / "segments.csv").read_text() == "s000001.ts,0.0,2.0\n"   # the old index was not touched
    buffers.sweep()
    assert list(buffers.channel_dir(7).iterdir()) == [stale]


def test_finished_run_sweep_keeps_pins_and_active_index(tmp_path):
    buffers = BufferManager(tmp_path, 90, 10**9)
    channel = buffers.channel_dir(7)
    ended, active = channel / "run0001", channel / "run0002"
    for folder in (ended, active):
        folder.mkdir()
        (folder / "segments.csv").write_text("s000001.ts,0.0,2.0\n")
    part = ended / "s000001.ts"
    part.write_bytes(b"x")
    idx = buffers.index(7)
    seg = idx.add(str(part), 0, 2, 100, size=1)
    buffers.pin(7, 1, [seg])
    buffers.retire_run(ended)
    buffers.sweep()
    assert not (ended / "segments.csv").exists()
    assert part.exists() and seg.pins == 1
    buffers.release(7, 1)
    idx.new_epoch(110, "restart")
    buffers.enforce(now=250)
    assert not ended.exists()
    assert (active / "segments.csv").exists()


def test_retirement_is_confined_and_never_removes_unrelated_files(tmp_path):
    buffers = BufferManager(tmp_path / "ring", 30, 10**9)
    run = buffers.channel_dir(1) / "run0001"
    outside = tmp_path / "other" / "1" / "run0002"
    for folder in (run, outside):
        folder.mkdir(parents=True)
        (folder / "segments.csv").write_bytes(b"index")
        for p in (folder / "notes.txt", folder / "other" / "s000001.ts"):
            p.parent.mkdir(exist_ok=True)
            p.write_bytes(b"keep")
            os.utime(p, (1, 1))
        buffers.retire_run(folder)
    try:
        link = run.parent / "run0002"
        link.symlink_to(outside, target_is_directory=True)
        buffers.retire_run(link)
    except OSError:
        pass  # Windows without symlink rights
    for _ in range(5):
        buffers.sweep()
    assert not (run / "segments.csv").exists()
    assert (outside / "segments.csv").read_bytes() == b"index"
    for folder in (run, outside):
        assert (folder / "notes.txt").read_bytes() == b"keep"
        assert (folder / "other" / "s000001.ts").read_bytes() == b"keep"
