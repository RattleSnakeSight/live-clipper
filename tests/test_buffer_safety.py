"""Only disposable synthetic folders. Links point at sibling fixtures, never at user storage."""

import os
import subprocess
from pathlib import Path

import pytest
from ops_common import client, make_ctx

from live_clipper.buffer import RING_MARKER, BufferManager, _plain
from live_clipper.maintenance import APP_MARKER
from live_clipper.monitor_service import MonitorService
from live_clipper.setup_service import _check_dir
from live_clipper.store import Store


def _old(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"retained")
    os.utime(path, (1, 1))
    return path


def _link(link: Path, target: Path):
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            raise
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)


def test_setup_never_claims_an_occupied_fallback_or_generic_subfolders(tmp_path):
    parent = tmp_path / "chosen"
    fallback = parent / "LiveClipper"
    note = _old(fallback / "buffer" / "notes.txt")
    assert _check_dir(str(parent))[1]
    assert not (fallback / APP_MARKER).exists()
    assert note.read_bytes() == b"retained"
    other = tmp_path / "other"
    _old(other / "clips" / "retained.mp4")
    assert _check_dir(str(other)) == (str(other / "LiveClipper"), None)
    assert not (other / APP_MARKER).exists()


def test_setup_rejects_a_linked_fallback_and_redirected_buffer(tmp_path):
    parent, target = tmp_path / "chosen", tmp_path / "target"
    target.mkdir()
    _link(parent / "LiveClipper", target)
    assert _check_dir(str(parent))[1]
    assert not list(target.iterdir())
    media = tmp_path / "media"
    _link(media / "buffer", target)
    assert _check_dir(str(media), str(media))[1]
    assert not (media / APP_MARKER).exists()


@pytest.mark.parametrize("marked", [False, True])
def test_custom_restart_preserves_unmarked_runs_and_existing_clips(tmp_path, marked):
    ctx = make_ctx()
    media = tmp_path / "custom"
    ctx.settings.set("storage.dir", str(media))
    cid = Store(ctx.db).add_channel("custom", "streamer_alpha", "https://example.com/stream")
    channel = media / "buffer" / str(cid)
    retained = [_old(channel / "run0001" / "s000001.ts"), _old(media / "clips" / "1" / "preview.mp4"),
                _old(channel / "notes.txt"), _old(media / "buffer" / "personal" / "recording.ts")]
    if marked:
        (media / APP_MARKER).touch()
    assert _check_dir(str(media), str(ctx.paths.media), str(media)) == (str(media), None)
    assert not (media / "LiveClipper").exists()
    monitor = MonitorService()
    with client(ctx, monitor):
        assert monitor.engine.settings.data_dir == media
        buffers = monitor.engine.buffers
        with pytest.raises(FileExistsError):
            buffers.new_run(cid, 1)
        owned = _old(buffers.new_run(cid, 2) / "s000001.ts")
        buffers.sweep()
        assert not owned.exists()
    assert all(p.read_bytes() == b"retained" for p in retained)


def test_a_drive_root_is_never_taken_for_a_plain_folder(tmp_path):
    root = Path(tmp_path.anchor)
    assert _plain(tmp_path, directory=True) and not _plain(root, directory=True)
    assert _plain(root, directory=True, allow_mount=True)


def test_startup_and_pressure_only_clean_identified_runs(tmp_path):
    root = tmp_path / "buffer"
    b = BufferManager(root, 30, 1)
    old = _old(root / "1" / "run0001" / "s000001.ts")
    active = b.new_run(1, 2)
    crashed = _old(active / "s000002.ts")
    retained = [_old(root / "misc.txt"), _old(root / "2" / "run0001" / "s000001.ts"),
                _old(root / "1" / "run0003" / "s000001.ts"), _old(root / "1" / "run0003" / "memo.txt"),
                _old(active / "notes.txt"), _old(active / "other" / "s000003.ts")]
    b.startup_sweep({1})
    assert not old.exists() and not crashed.exists()
    b.sweep()
    assert all(p.read_bytes() == b"retained" for p in retained)


@pytest.mark.parametrize("level", ["storage", "buffer", "channel", "run"])
def test_link_never_redirects_startup_or_retention(tmp_path, level):
    root = tmp_path / "media" / "buffer"
    run = root / "1" / "run0001"
    link = {"storage": root.parent, "buffer": root, "channel": run.parent, "run": run}[level]
    target = tmp_path / "outside"
    external_run = target / run.relative_to(link)
    survivor = _old(external_run / "s000001.ts")
    marker = external_run / ".capture-finished"
    marker.touch()
    _link(link, target)
    b = BufferManager(root, 30, 1)
    b.startup_sweep({1})
    b.sweep()
    with pytest.raises(OSError):
        b.new_run(1, 1)
    assert link.exists() and marker.exists() and survivor.read_bytes() == b"retained"


@pytest.mark.parametrize("expected", [None, "different owner"])
def test_foreign_ring_marker_blocks_cleanup_and_capture(tmp_path, expected):
    root = tmp_path / "ring"
    marker = _old(root / RING_MARKER)
    file = _old(root / "1" / "run0001" / "s000001.ts")
    (file.parent / ".capture-finished").touch()
    b = BufferManager(root, 30, 1)
    b.marker_text = expected
    b.startup_sweep({1})
    b.sweep()
    with pytest.raises(OSError):
        b.channel_dir(1)
    assert marker.read_bytes() == file.read_bytes() == b"retained"


def test_lost_run_ownership_between_scan_and_unlink_preserves_files(tmp_path):
    b = BufferManager(tmp_path / "buffer", 30, 1)
    run = b.new_run(1, 1)
    marker = run / ".live-clipper-run"
    survivor = _old(run / "s000001.ts")
    b._sweep_hook = lambda: marker.write_bytes(b"foreign")
    b.sweep()
    b.startup_sweep({1})
    assert marker.read_bytes() == b"foreign" and survivor.read_bytes() == b"retained"
