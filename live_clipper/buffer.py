"""Bounded rolling buffer: retention by time, pin leases for active cuts, global disk ceiling.

Ground truth for disk usage is a directory scan, so files left by a crashed capture or a
segment still being written are counted too. Only recognized capture runs are cleaned:
a buffer from a previous process has no valid time mapping.

Two paths (production stall fix): enforce() runs on the event loop every tick and only touches memory (time
retention + ceiling from indexed segment sizes plus the orphan bytes of the last scan). The directory walk, orphan
deletion and the ceiling for unindexed files run in sweep(), on a dedicated thread (start_sweeper), so retention
keeps working even if the event loop is slow, and the loop never walks the tree. Capture processes keep writing
while the loop is busy; their not-yet-indexed segments are exactly what the sweeper bounds.
"""
from __future__ import annotations

import os
import re
import stat
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .config import RING_MARKER  # ownership marker inside an operator-placed transient ring (never swept)
from .timeline import Segment, SegmentIndex

_FINISHED = ".capture-finished"
_RUN = ".live-clipper-run"
_SEGMENT = re.compile(r"s[0-9]{6,}\.ts")


def _plain(path: Path, *, directory: bool = False, allow_mount: bool = False) -> bool:
    """Reject links, including junctions on Windows versions without Path.is_junction()."""
    try:
        st = path.lstat()
        if getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return False
        if directory:
            # Windows: a volume mounted on a folder is a reparse point (refused above), so only a drive or share
            # root is left; os.path.ismount costs ~8 ms there, dozens of times in every sweep
            return stat.S_ISDIR(st.st_mode) and (allow_mount or not (
                path == path.parent if os.name == "nt" else os.path.ismount(path)))
        return stat.S_ISREG(st.st_mode)
    except OSError:
        return False


def _run_marker(path: Path) -> bool:
    try:
        return _plain(path) and path.lstat().st_size == 0
    except OSError:
        return False


@dataclass
class Lease:
    clip_id: int
    segments: list[Segment]
    expires_at: float


class BufferManager:
    def __init__(self, root: Path, buffer_seconds: float, ceiling_bytes: int,
                 log: Callable[[str, str], None] = lambda m, l="info": None):
        self.root = Path(root)
        self.buffer_seconds = buffer_seconds
        self.ceiling = ceiling_bytes
        self.log = log
        self.indexes: dict[int, SegmentIndex] = {}
        self.leases: dict[tuple[int, int], Lease] = {}     # (channel_id, clip_id)
        self._lock = threading.RLock()
        self.stats = {"bytes": 0, "files": 0, "deleted": 0, "forced_releases": 0, "peak_bytes": 0, "pinned_over_ceiling": 0}
        # whether pins of active cuts may be force-released to meet the ceiling; the engine allows it only when host
        # free space is critical (captures are stopped then), so active cuts are otherwise protected
        self.force_release_ok: Callable[[], bool] = lambda: True
        self._orphan_bytes = 0
        self.marker_text: str | None = None       # set for an operator-placed transient ring: its ownership marker
        self._sweeper: threading.Thread | None = None
        self._stop_sweeper = threading.Event()

    def startup_sweep(self, legacy_channels: set[int] | None = None) -> None:
        """Remove old writer files only. Never adopt arbitrary contents of a saved storage path."""
        if not self._ensure_root():
            self.log("The recording buffer is linked or its ownership marker is invalid. Check storage.", "error")
            return
        legacy = {str(cid) for cid in legacy_channels or ()}
        for run, names in self._runs(legacy):
            try:
                if not self._marked(run):
                    # Previous versions did not mark runs. Require an exact capture layout.
                    if run.parent.name not in legacy or not any(_SEGMENT.fullmatch(n) for n in names):
                        continue
                    if any(not _plain(run / n) or not (_SEGMENT.fullmatch(n) or n == "segments.csv")
                           for n in names):
                        continue
                for name in names:
                    if (_SEGMENT.fullmatch(name) or name == "segments.csv") and _plain(run / name):
                        (run / name).unlink()
                for marker in (run / _RUN, run / _FINISHED):
                    if _run_marker(marker):
                        marker.unlink()
                run.rmdir()
                run.parent.rmdir()
            except OSError:
                pass  # nonempty or still in use: never recursively remove leftovers

    def _safe_root(self) -> bool:
        return _plain(self.root.parent, directory=True, allow_mount=True) and _plain(self.root, directory=True)

    def _ensure_root(self) -> bool:
        if not os.path.lexists(self.root):
            self.root.parent.mkdir(parents=True, exist_ok=True)
            if not _plain(self.root.parent, directory=True, allow_mount=True):
                return False
            self.root.mkdir(mode=0o700, exist_ok=True)
        if not self._safe_root():
            return False
        marker = self.root / RING_MARKER
        if self.marker_text and not os.path.lexists(marker):
            if any(self.root.iterdir()):
                return False
            with marker.open("xb") as f:
                f.write(self.marker_text.encode())
        return self._marker_matches()

    def _marker_matches(self) -> bool:
        marker = self.root / RING_MARKER
        if not self.marker_text:
            return not os.path.lexists(marker)
        expected = self.marker_text.encode()
        return _plain(marker) and marker.stat().st_size == len(expected) and marker.read_bytes() == expected

    def channel_dir(self, channel_id: int) -> Path:
        d = self.root / str(channel_id)
        if not d.name.isdecimal() or d.parent != self.root or not self._ensure_root():
            raise OSError("Cannot use the recording buffer. Check the storage folder.")
        if not os.path.lexists(d):
            d.mkdir(exist_ok=True)
        if not _plain(d, directory=True):
            raise OSError("Cannot use a linked recording channel folder.")
        return d

    def new_run(self, channel_id: int, number: int) -> Path:
        try:
            run = self.channel_dir(channel_id) / f"run{number:04d}"
        except FileExistsError as exc:
            raise OSError("Cannot use the recording channel folder.") from exc
        run.mkdir()  # exclusive: never mark or write into a pre-existing run
        (run / _RUN).touch(exist_ok=False)
        return run

    @staticmethod
    def _marked(run: Path) -> bool:
        return _run_marker(run / _RUN) or _run_marker(run / _FINISHED)

    def index(self, channel_id: int) -> SegmentIndex:
        with self._lock:
            return self.indexes.setdefault(channel_id, SegmentIndex())

    # ---- pins ------------------------------------------------------------
    def pin(self, channel_id: int, clip_id: int, segments: list[Segment], ttl: float = 180.0) -> None:
        with self._lock:
            key = (channel_id, clip_id)
            old = self.leases.get(key)
            have = {id(s) for s in old.segments} if old else set()
            new = [s for s in segments if id(s) not in have]
            for s in new:
                s.pins += 1
            segs = (old.segments if old else []) + new
            self.leases[key] = Lease(clip_id, segs, time.time() + ttl)

    def release(self, channel_id: int, clip_id: int) -> None:
        with self._lock:
            lease = self.leases.pop((channel_id, clip_id), None)
            if lease:
                for s in lease.segments:
                    s.pins = max(0, s.pins - 1)

    def _expire_leases(self, now: float) -> None:
        for key, lease in list(self.leases.items()):
            if lease.expires_at < now:
                self.log(f"pin lease for clip {lease.clip_id} expired; releasing", "warn")
                self.release(*key)

    # ---- enforcement -----------------------------------------------------
    def _delete(self, idx: SegmentIndex, seg: Segment) -> None:
        idx.remove(seg)
        self._unlink_all([seg.path])

    def scan_bytes(self) -> tuple[int, int]:
        total = files = 0
        for dirpath, names in self._runs():
            for n in names:
                if not _plain(dirpath / n):
                    continue
                try:
                    total += (dirpath / n).lstat().st_size
                    files += 1
                except FileNotFoundError:
                    pass
        return total, files

    def _indexed(self) -> list[tuple[int, Segment]]:
        with self._lock:
            items = list(self.indexes.items())
        return [(cid, sg) for cid, idx in items for sg in idx.all_segments()]

    def enforce(self, now: float | None = None, scan: bool | None = None) -> None:
        """Time retention + disk ceiling. scan=None walks the directory only when no sweeper thread does it."""
        now = now or time.time()
        if scan is None:
            scan = not self.sweeper_running
        expired = []
        with self._lock:
            self._expire_leases(now)
            # 1. time retention per channel (relative to that channel's live edge)
            for cid, idx in list(self.indexes.items()):
                edge = idx.live_edge()
                for s in idx.all_segments():
                    stale_epoch = idx.current is not None and s.epoch != idx.current.id and s.received_at < now - self.buffer_seconds
                    too_old = edge is not None and s.t_end < edge - self.buffer_seconds
                    if (too_old or stale_epoch) and s.pins == 0:
                        idx.remove(s)
                        expired.append(s.path)
        self._unlink_all(expired)
        if scan:
            self.sweep(now)                       # walks the tree: orphans + ceiling for unindexed files
            return
        total = sum(sg.size or 0 for _, sg in self._indexed()) + self._orphan_bytes
        total = self._enforce_ceiling(total)
        self.stats.update(bytes=total, peak_bytes=max(self.stats["peak_bytes"], total))

    def _ceiling_victims(self, total: int) -> tuple[int, list[str]]:
        """Under self._lock: pick indexed segments to drop (oldest first; unpinned, then pinned only if allowed)
        and remove them from their index. Returns the new total and the files to unlink AFTER the lock is released,
        so bulk disk I/O never runs under the lock the event loop uses."""
        paths: list[str] = []
        if total <= self.ceiling:
            return total, paths
        segs = sorted(((sg.received_at, cid, sg) for cid, sg in self._indexed()), key=lambda t: t[0])
        passes = (False, True) if self.force_release_ok() else (False,)
        for forced in passes:
            for _, cid, sg in segs:
                if total <= self.ceiling:
                    break
                if sg.pins and not forced:
                    continue
                if sg.pins and forced:
                    self.stats["forced_releases"] += 1
                    for key, lease in list(self.leases.items()):
                        if sg in lease.segments:
                            self.log(f"disk ceiling: force-releasing pins of clip {lease.clip_id}", "error")
                            self.release(*key)
                idx = self.indexes.get(cid)
                if idx is not None and idx.has_path(sg.path):
                    idx.remove(sg)
                    total -= sg.size or 0
                    paths.append(sg.path)
        if total > self.ceiling:                  # only pinned segments of active cuts are left over the ceiling
            self.stats["pinned_over_ceiling"] += 1
        return total, paths

    def _unlink_all(self, paths: list[str]) -> None:
        for p in paths:
            if not self._segment_path(Path(p)):
                continue
            try:
                os.unlink(p)
                self.stats["deleted"] += 1
            except FileNotFoundError:
                pass

    def _enforce_ceiling(self, total: int) -> int:
        with self._lock:
            total, paths = self._ceiling_victims(total)
        self._unlink_all(paths)
        return total

    def _index_for(self, path: str):
        """The index that could adopt this file: buffer/<channel id>/..."""
        try:
            cid = int(os.path.relpath(path, self.root).split(os.sep, 1)[0])
        except (ValueError, IndexError):
            return None
        with self._lock:
            return self.indexes.get(cid)

    def _drop_orphan(self, path: str) -> bool:
        """Delete an unindexed file atomically against adoption (SegmentIndex.add(require_file=True) takes the same
        per-channel lock): a segment registered (and possibly pinned) after the walk is never deleted."""
        if not self._segment_path(Path(path)):
            return False
        idx = self._index_for(path)
        if idx is not None:
            ok = idx.unlink_if_unindexed(path)
        else:                                     # no index for that directory: nothing can adopt the file
            try:
                os.unlink(path)
                ok = True
            except FileNotFoundError:
                ok = False
        if ok:
            self.stats["deleted"] += 1
        return ok

    def _run_folder(self, folder: Path) -> bool:
        """An immediate channel/run directory, with no links or junctions below the ring."""
        try:
            channel, run = folder.relative_to(self.root).parts
            return (channel.isdecimal() and bool(re.fullmatch(r"run[0-9]{4,}", run))
                    and self._safe_root() and self._marker_matches()
                    and _plain(folder.parent, directory=True) and _plain(folder, directory=True))
        except (ValueError, RuntimeError, OSError):
            return False

    def _segment_path(self, p: Path) -> bool:
        return bool(_SEGMENT.fullmatch(p.name) and self._run_folder(p.parent)
                    and self._marked(p.parent) and _plain(p))

    def _runs(self, legacy: set[str] | None = None):
        """Only visit marked channel/run pairs. No recursive walk into adjacent folders."""
        if not self._safe_root():
            return
        for channel in self.root.iterdir():
            if not channel.name.isdecimal() or not _plain(channel, directory=True):
                continue
            try:
                for run in channel.iterdir():
                    if self._run_folder(run) and (self._marked(run) or (legacy and channel.name in legacy)):
                        yield run, {p.name for p in run.iterdir()}
            except OSError:
                continue  # unavailable channel, leave its files in place

    def retire_run(self, folder: Path) -> None:
        """A writer and its CSV reader have finished. No in-memory backlog for long-lived pins."""
        if self._run_folder(folder):
            try:
                (folder / _FINISHED).touch(exist_ok=False)
            except OSError:
                pass  # leave an unmarked run alone until startup

    def _prune_run(self, folder: Path) -> None:
        if not self._run_folder(folder):
            return
        marker, csv = folder / _FINISHED, folder / "segments.csv"
        try:
            if not _run_marker(marker):
                return
            if _plain(csv):
                csv.unlink()
            if _run_marker(folder / _RUN):
                (folder / _RUN).unlink()
            if all(p == marker for p in folder.iterdir()):
                marker.unlink()
                folder.rmdir()  # never recursively delete a run or remove any segment here
        except OSError:
            pass  # retry on the next walk if a file is still open on Windows

    def sweep(self, now: float | None = None) -> None:
        """Directory walk (off the event loop): delete orphan files (not indexed) older than the retention window,
        bound unindexed bytes by the ceiling (oldest first, never a file still being written), measure real usage.
        No lock is held during the walk; each deletion is a short per-file check-and-unlink."""
        now = now or time.time()
        min_age = max(30.0, self.buffer_seconds)
        entries: list[tuple[str, float, int]] = []
        for folder, names in self._runs():
            if _FINISHED in names and ("segments.csv" in names or _RUN in names or len(names) == 1):
                self._prune_run(folder)
            for n in names:
                if not _SEGMENT.fullmatch(n):
                    continue
                p = os.path.join(folder, n)
                try:
                    st = os.lstat(p)
                    if not stat.S_ISREG(st.st_mode) or getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                        continue
                except FileNotFoundError:
                    continue
                entries.append((p, st.st_mtime, st.st_size))
        hook = getattr(self, "_sweep_hook", None)
        if hook:
            hook()                                 # tests: pause between the walk and any deletion
        total = 0
        orphans: list[tuple[float, int, str]] = []
        for p, mtime, size in entries:
            idx = self._index_for(p)
            if idx is not None and idx.has_path(p):
                total += size
                continue
            if mtime < now - min_age and self._drop_orphan(p):
                continue
            if idx is not None and idx.has_path(p):    # adopted meanwhile
                total += size
                continue
            orphans.append((mtime, size, p))
            total += size
        total = self._enforce_ceiling(total)
        # still over: unindexed segments (e.g. written while the loop could not index them), oldest first;
        # files modified in the last 10 s may still be open for writing and are left alone
        kept = 0
        for mtime, size, p in sorted(orphans):
            if total > self.ceiling and mtime <= now - 10 and self._drop_orphan(p):
                total -= size
            else:
                kept += size
        self._orphan_bytes = kept
        self.stats.update(bytes=total, files=len(entries), peak_bytes=max(self.stats["peak_bytes"], total),
                          swept_at=now)

    # ---- sweeper thread ----------------------------------------------------
    @property
    def sweeper_running(self) -> bool:
        return self._sweeper is not None and self._sweeper.is_alive()

    def start_sweeper(self, interval: float = 5.0) -> None:
        if self.sweeper_running:
            return
        self._stop_sweeper.clear()

        def run():
            last_err = 0.0
            while not self._stop_sweeper.wait(interval):
                try:
                    self.sweep()
                except Exception as e:            # never let the sweeper die; log at most once a minute
                    if time.time() - last_err > 60:
                        last_err = time.time()
                        self.log(f"buffer sweep error: {type(e).__name__}: {e}", "error")
        self._sweeper = threading.Thread(target=run, name="live-clipper-buffer-sweeper", daemon=True)
        self._sweeper.start()

    def stop_sweeper(self) -> None:
        self._stop_sweeper.set()
        if self._sweeper:
            self._sweeper.join(timeout=5)
        self._sweeper = None
