"""Disk cap, backpressure and cleanup for local clip files. Driven by the wizard's storage settings.

Ported from the original maintenance logic (values and order kept), minus the Drive cold tier.

Rules that never bend: a clip with a delivery that is queued, held or uploading is never deleted, and a clip
that was simply not posted is only deleted where the user ticked that cleanup (expire_unposted: UNPOSTED_KEEP_H
after it was made, and only when nothing waits for it). Files this module does not know about are never deleted
either, except temporary render files.

A posted clip's keep time counts from its last successful publication on any platform (the provider's public
time, or an outside sender's post that its receipt shows public, also when nothing went out from this app). When
it ends the clip moves to the trash for trash_keep_h, or, where the user ticked skip_trash, is deleted at once
together with what is still in the trash. A sender that failed or skipped a network holds a clip for that keep
time at most. A claim the sender settled without such a receipt is an unknown outcome: the clip is kept for the
keep time from the claim's time (neither posted cleanup nor the shorter never-posted keep applies), then it is
treated like a clip that was never posted there.

What the user's own presses do (immediately, not on a schedule): Reject removes that clip's files, and Clean up
now also removes every fully posted clip and every clip the user rejected, found by its folder even when the
app never tracked it. A clip that is waiting, in flight, shared, approved or not decided keeps its files, and so
does a clip an outside sender (the shared claims table of a hand-patched installation) may still post or has
claimed and not confirmed. Posting to the test destination alone never makes a clip removable, for the button
and for the automatic passes alike. The rows that show what was sent (deliveries, claims, the clip row) always
stay.

Clean up now deletes only what the user confirmed: the preview (a dry run) remembers each item it listed, by what
it would do and by what is on the disk (the clip, the path, and the identity, sizes and times of its files). The
confirmation names that preview; it can be used once, for PLAN_TTL_S, and not after a restart. A manual deleting
run that names no preview is refused (PlanError "plan_required") and deletes nothing; only the timer's own pass
plans and runs at once. Each confirmed item runs only if a fresh plan still lists it the same way and its files
are unchanged, and only after the protections above are checked again; anything new is left for the next
preview, and the result says what was done, what was left and why.

A folder or file that another kept clip's tracked path shares (the same path, a path inside it, or a folder
holding it) is never moved or deleted as a clip, nor its original, by any pass: the clips that use it keep it.
A delivery whose destination is unknown (no provider recorded) never counts as a real post.

A clip being captured, cut or rendered right now (the edit engine's busy(clip_id), the monitor engine's clip
tasks) keeps its files whatever it is otherwise eligible for: no pass lists it, its folder or its original, nor a
temporary file in its folder, and the check is made again right before each removal (Reject included). It is
eligible again once that work finishes; a Reject deferred for it is completed by the next Clean up now.

Cleanup order when a pass runs (each step only while space is still needed, except steps 1 and 2, which
always run):
  1. temporary render files older than an hour
  2. trash entries past their keep time (with skip_trash: all of them)
  3. posted clips older than the retention period go to trash, restorable until step 2 purges them (with
     skip_trash: they are deleted)
  3a. with expire_unposted: never-posted clips older than UNPOSTED_KEEP_H that nothing waits for are deleted
  4. needed space = max(usage - cap, critical free - free); trash purged early, oldest first
  5. originals (source.ts) of posted clips, oldest first (when `clean_first` is "originals")
  6. whole posted clips, oldest first
"""

import asyncio
import contextlib
import fnmatch
import hashlib
import logging
import os
import re
import shutil
import sqlite3
import stat
import threading
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from .db import register_migrations
from .services import AppContext

log = logging.getLogger(__name__)
MB = 1024**2
GB = 1024**3

MIN_FREE_MB = 4096  # `lo`: below this no new clip starts
CRITICAL_FREE_MB = 1536  # `crit`: below this the worst state, trash purged early
MAX_ACTIVE_CLIPS = 6
# what a render or an early transcript leaves behind when it is interrupted, by the names postprocess.py gives:
# <output>.<pid>.<ns>.part.mp4, hook_<lang or x>_<pid>_<ns>.txt, audio_pre.wav, audio_tail.wav
HOOK_RE = re.compile(r"hook_[A-Za-z]{1,8}_\d+_\d+\.txt")


PART_RE = re.compile(r"(?:preview|final_[A-Za-z]{1,8})[.][0-9]+[.][0-9]+[.]part[.]mp4")


def temp_name(name: str) -> bool:
    """A file name the app gives one of its temporary files. A note called hook_ideas.txt or a video called
    holiday.part.mp4 is not one."""
    return bool(HOOK_RE.fullmatch(name) or PART_RE.fullmatch(name)) or name in ("audio_pre.wav", "audio_tail.wav")


def temp_place(below: tuple, sub: str) -> bool:
    """Does the app write temporary files here? `below` are the path parts under clips/ or tmp/: directly in tmp,
    in a clip's folder, or in that folder's .edit. A folder of any other name inside is somebody's own."""
    return len(below) == 1 if sub == "tmp" else len(below) == 2 or (len(below) == 3 and below[1] == ".edit")
TEMP_MIN_AGE_S = 3600
APP_MARKER = ".live-clipper-data"  # ownership marker written into the app's storage folder
APP_SUBDIRS = ("clips", "tmp", "trash")
TEMP_DIRS = ("clips", "tmp")  # the only places temp files are swept: the app's own subfolders of the storage dir
TRASH_KEEP_DEFAULT_H = 168
UNPOSTED_KEEP_H = 24      # rule expire_unposted: how long a clip that was never posted stays after it was made
RETRY_KEEP_H = 24         # a clip waiting for an outside sender's quota retry stays this long after the cooldown
RETRY_RESERVE_GB = 2      # default storage.retry_reserve_gb: the finished videos such clips may keep, inside the cap
REVIEW_KEEP_H = 72        # a talking clip's new video that waits for a person's check stays this long after it was made
REVIEW_REASON = "its finished video waits for a person's check (talk layout); its files are kept for now"
RETRY_CACHE_S = 30        # the receipts folder is read at most this often, not once per clip
RETRY_REASON = "an outside sender will post this clip again after a platform's daily limit; its files are kept"
FINAL_ONLY = (RETRY_REASON, REVIEW_REASON)   # holds that need only the finished video: the original may go
UNPOSTED_REASON = "never posted, made more than"
AUTO_REJECTED_REASON = "rejected by the selection rules, never posted; freeing room before the disk cap"
BELOW_THRESHOLD_REASON = ("held only because its chat spike was below the auto-post threshold, never posted; "
                          "freeing room before the disk cap")
BELOW_THRESHOLD = re.compile(r"chat spike [0-9.]+x is below this auto-post rule's threshold \([0-9.]+x\)")
ROOM_BEFORE_CAP = 2 * 1024**3   # with clean_when_full, keep this much (at most a tenth of the cap) free for live work
CYCLE_S = 60
TOTAL_STALE_S = 5 * CYCLE_S  # admission trusts a folder total this old at most; older: no new clip
ORIGINAL_NAME = "source.ts"
# every name this app writes into a clip's folder, by place; a folder holding anything else is not treated as a
# clip's own. Each pattern is for one path component, so none can reach into a folder of another name.
OWN_TOP = ("source.ts", "preview.mp4", "audio.wav", "final_*.mp4", "transcript.json", "thumbnail.jpg",
           # a payoff tail's staged copies and the swapped-out originals a crash can leave behind
           "source.ts.tail", "audio.tail.wav", "preview.tail.mp4", "audio.wav.old", "preview.mp4.old")
OWN_CAPTIONS = ("*.srt", "*.vtt", "*.ass", "*.words.json")   # in captions/
OWN_EDIT = ("COMMIT.json", "COMMIT.json.tmp", "*.in.srt")   # in .edit/, beside staged copies of the names above
OWN_FRAMING = ("decision.json", "decision.json.tmp", "preview.mp4", "full.mp4",   # in framing/ (live_clipper.framing)
               "preview.*.*.part.mp4", "full.*.*.part.mp4")
FOREIGN = "its folder holds a file that is not this clip's"   # such a folder is never removed as a whole
UNREAD = "a part of its folder could not be read, so it is left alone"


def own_name(rel: str, staged: bool = False) -> bool:
    """Is this path, relative to a clip's folder, one the app writes there itself?"""
    parts = rel.split("/")
    if len(parts) == 1:
        return temp_name(parts[0]) or any(fnmatch.fnmatch(parts[0], pat)
                                          for pat in OWN_TOP + (OWN_EDIT if staged else ()))
    if len(parts) == 2 and parts[0] == "captions":
        return any(fnmatch.fnmatch(parts[1], pat) for pat in OWN_CAPTIONS)
    if len(parts) == 2 and parts[0] == "framing":
        return any(fnmatch.fnmatch(parts[1], pat) for pat in OWN_FRAMING)
    return parts[0] == ".edit" and not staged and own_name("/".join(parts[1:]), staged=True)
TERMINAL = {"published", "failed", "cancelled", "canceled", "skipped"}
SENT = ("published", "private", "draft")             # a delivery that reached the platform and is settled
UNSENT = ("queued", "held", "paused", "blocked", "waiting_language")   # the provider was never asked
SETTLED = SENT + ("cancelled", "disallowed")
TEST_DEST = "test"                                    # the local test destination: posts nothing anywhere
PLAN_TTL_S = 600                                      # how long a previewed cleanup may be confirmed
PLAN_MAX = 8                                          # previews remembered at once (several open tabs)
FILE_ACTIONS = ("delete_temp", "delete_original")     # remove one file; the other actions remove a folder
TRASH_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}-\d{1,12}$")
SAFE_ID = re.compile(r"[^A-Za-z0-9_]")


def is_link(p: Path) -> bool:
    """Symlink or Windows junction (never followed by the sweep)."""
    try:
        if p.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(p)):
            return True
        return bool(getattr(os.lstat(p), "st_file_attributes", 0) & 0x400)  # reparse point (3.11 junctions)
    except OSError:
        return True

register_migrations("maintenance", ["""
CREATE TABLE maintenance_clip(
    clip_id TEXT NOT NULL, unit_path TEXT NOT NULL, created_at REAL NOT NULL,
    state TEXT NOT NULL DEFAULT 'kept', trash_path TEXT, trash_at REAL, purge_after REAL,
    PRIMARY KEY(clip_id, unit_path));
CREATE TABLE maintenance_delivery(
    delivery_id TEXT PRIMARY KEY, clip_id TEXT NOT NULL, destination TEXT, state TEXT NOT NULL, ts REAL NOT NULL);
CREATE INDEX maintenance_delivery_clip ON maintenance_delivery(clip_id);
"""])


@dataclass
class Action:
    action: str  # delete_temp | purge_trash | trash_clip | delete_original | delete_clip
    path: str
    clip_id: str | None
    bytes: int
    reason: str
    seen: str = ""  # delete_temp planned by a scan: the file's fingerprint then, so a replacement is not removed

    def public(self, root: Path) -> dict:
        d = asdict(self)
        del d["seen"]
        try:
            d["path"] = Path(self.path).relative_to(root).as_posix()
        except ValueError:
            d["path"] = Path(self.path).name
        return d


def _size(p: Path) -> int:
    try:
        if p.is_symlink():
            return 0
        if p.is_file():
            return p.stat().st_size
        total = 0
        for dirpath, _, names in os.walk(p):
            for n in names:
                f = Path(dirpath, n)
                if not f.is_symlink():
                    try:
                        total += f.stat().st_size
                    except OSError:
                        pass
        return total
    except OSError:
        return 0


def _norm(p) -> str:
    return os.path.normcase(os.path.normpath(str(p)))


def _ancestors(n: str):
    """The folders above a normalized path, nearest first."""
    while (up := os.path.dirname(n)) and up != n:
        yield up
        n = up


def _fingerprint(p: Path, skip: frozenset = frozenset()) -> str:
    """What is on the disk at `p`: its own identity and, for a folder, every name, file identity, size and
    modification time inside it (links are listed, never followed). A path that was emptied and reused, or a
    file replaced by another of the same name, gives a different value. `skip` leaves out files an earlier item
    of the same plan removes first."""
    try:
        st = os.lstat(p)
    except OSError:
        return "missing"
    h = hashlib.sha256(f"{st.st_dev}:{st.st_ino}:{stat.S_IFMT(st.st_mode)}".encode())
    if is_link(p):
        return h.hexdigest()
    if stat.S_ISDIR(st.st_mode):
        for dirpath, dirs, names in os.walk(p):
            dirs.sort()
            for d in dirs:
                h.update(f"d|{Path(dirpath, d).relative_to(p).as_posix()}\n".encode())
            dirs[:] = [d for d in dirs if not is_link(Path(dirpath, d))]
            for n in sorted(names):
                f = Path(dirpath, n)
                if _norm(f) in skip:
                    continue
                try:
                    fs = os.lstat(f)
                except OSError:
                    continue
                h.update(f"f|{f.relative_to(p).as_posix()}|{fs.st_ino}|{fs.st_size}|{fs.st_mtime_ns}\n".encode())
    else:
        h.update(f"|{st.st_size}|{st.st_mtime_ns}".encode())
    return h.hexdigest()


class PlanError(Exception):
    """A manual run that cannot go ahead: no preview named (plan_required), or a confirmation that is unknown (or
    from before a restart), expired, already used, or changed."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class Maintenance:
    def __init__(self, ctx: AppContext, clock=time.time, free_fn=None):
        self.ctx, self.clock = ctx, clock
        self.media_dir = Path(ctx.settings.get("storage.dir") or ctx.paths.media)
        self._free = free_fn or (lambda p: shutil.disk_usage(p).free)
        self.captures_paused = False
        self.last_total: int | None = None             # bytes under the media folder at the last scan
        self.last_scan_at = 0.0
        self._run_lock = threading.Lock()              # one deleting pass at a time (timer, button, old callers)
        self._plans_lock = threading.Lock()
        self._plans: dict[str, dict] = {}              # previews that may still be confirmed, in memory only
        self._used: dict[str, float] = {}              # confirmations already taken, to say so on a repeat
        self.checked_at: float | None = None           # the timer's last pass (since this start)
        self._retry_cache: tuple | None = None         # (read at, {clip: cooldown end}, clips kept, bytes kept)
        self._review_cache: tuple | None = None        # (read at, clips with a check grace, clips kept)

    # --- config ---
    def config(self) -> dict:
        s = self.ctx.settings
        rules = s.get("storage.cleanup_rules", ["expire_posted", "clean_when_full"])
        return {
            "dir": self.media_dir,
            "cap_bytes": int(float(s.get("storage.cap_gb", 20)) * GB),  # original default 20480 MB
            "retention_days": float(s.get("storage.retention_days", 14)),
            "clean_first": s.get("storage.clean_first", "originals"),
            "rules": set(rules),
            # rule skip_trash: a clip past its keep time is deleted at once, and what is in the trash goes too
            "trash_keep_h": 0 if "skip_trash" in rules else min(720, max(24, float(
                s.get("storage.trash_keep_hours", TRASH_KEEP_DEFAULT_H)))),
            "lo": MIN_FREE_MB * MB,
            "crit": min(MIN_FREE_MB, CRITICAL_FREE_MB) * MB,
            "max_active": int(s.get("storage.max_active_clips", MAX_ACTIVE_CLIPS)),
        }

    # --- bookkeeping from bus events ---
    def unit_for(self, clip_id: str, path: Path, root: Path) -> Path:
        """A clip dir if the file sits in a dir named after the clip, else the file itself."""
        parent = path.parent
        try:
            inside = parent.resolve() != root.resolve() and parent.resolve().is_relative_to(root.resolve())
        except OSError:
            inside = False
        return parent if inside and str(clip_id) in parent.name else path

    def record_clip(self, clip_id, path: str) -> None:
        cfg = self.config()
        p = Path(path)
        unit = self.unit_for(str(clip_id), p, cfg["dir"])
        self.ctx.db.execute("INSERT OR IGNORE INTO maintenance_clip(clip_id, unit_path, created_at) VALUES(?,?,?)",
                            (str(clip_id), str(unit), self.clock()))

    def record_delivery(self, p: dict) -> None:
        if p.get("clip_id") is None or p.get("state") is None:
            return
        dest = TEST_DEST if p.get("test") else str(p.get("destination", ""))
        self.ctx.db.execute("INSERT OR REPLACE INTO maintenance_delivery VALUES(?,?,?,?,?)",
                            (str(p.get("delivery_id")), str(p["clip_id"]), dest,
                             str(p["state"]).lower(), self.clock()))

    def posted_at(self, clip_id: str) -> float | None:
        """When the clip was last really posted, if it counts as posted, else None. Publishing's own table decides
        when it has rows for the clip: no delivery still open (a refusal the provider is done with is not open) and
        at least one real post, by this app or by an outside sender whose receipt shows it public.
        Otherwise the deliveries recorded from the bus: every one finished and at least one real one published.
        A delivery to the test destination posts nothing, so it never counts: a simulation must not make real
        media removable (by the button, the retention time or the disk cap). Nor does a delivery whose destination
        is unknown (removed, or no provider recorded): it must be settled like any other, but alone it is no post."""
        rows, outside = self._deliveries(clip_id), self._outside_posts(clip_id)
        if rows:
            if any(self._open(r) for r in rows):
                return None
            sent = [float(r["ts"] or 0) for r in rows if r["status"] in SENT and r["provider"] not in (TEST_DEST, "")]
            return max(sent + outside, default=None)
        rows = self.ctx.db.execute("SELECT state, ts, destination FROM maintenance_delivery WHERE clip_id=?",
                                   (str(clip_id),)).fetchall()
        if any(r[0] not in TERMINAL for r in rows):
            return None
        pub = [r[1] for r in rows if r[0] == "published" and r[2] not in (TEST_DEST, "", None)]
        return max(pub + outside, default=None)

    def publisher_holds(self, clip_id) -> bool:
        """Ask publishing (Publisher.holds_provider_bytes) whether an upload may still need this clip's file."""
        for svc in self.ctx.services:
            pub = getattr(svc, "pub", None) if getattr(svc, "name", "") == "publish" else None
            if pub is not None:
                cid = int(clip_id) if str(clip_id).isdigit() else clip_id
                try:
                    return bool(pub.holds_provider_bytes(cid))
                except Exception:
                    log.exception("could not ask publishing about clip %s; keeping it", clip_id)
                    return True
        return False

    def external_holds(self, clip_id) -> bool:
        return bool(self._external_hold(clip_id))

    # --- what a clip's deliveries say (publishing's own table, so it holds across restarts) ---
    def _deliveries(self, clip_id) -> list[dict]:
        try:
            rows = self.ctx.db.execute(   # ts: when the post went public where the provider said so, else the last change
                "SELECT d.id, d.status, d.reconcile, COALESCE(t.provider, ''), COALESCE(NULLIF(d.public_at, 0), "
                "d.updated_at) FROM publish_deliveries d "
                "LEFT JOIN publish_destinations t ON t.id=d.destination_id WHERE d.clip_id=?",
                (int(clip_id) if str(clip_id).isdigit() else clip_id,)).fetchall()
        except sqlite3.OperationalError:               # no publishing tables in this database
            return []
        return [{"id": r[0], "status": r[1], "reconcile": r[2], "provider": r[3], "ts": r[4]} for r in rows]

    def _posted(self, clip_id) -> bool:
        """Every delivery of the clip is settled and at least one real one reached its platform (see posted_at)."""
        return self.posted_at(str(clip_id)) is not None

    def _rejected(self, clip_id) -> bool:
        if not str(clip_id).isdigit():
            return False
        from .store import Store
        c = Store(self.ctx.db).clip(int(clip_id)) or {}
        return (((c.get("trigger") or {}).get("review") or {}).get("gameplay") or {}).get("state") == "rejected"

    def _auto_rejected(self, clip_id) -> bool:
        """Only the selection rules ever decided about this clip, and they rejected it in every language. Not one
        whose finished video waits for a person to ask (postprocess._worth_rendering): it can still be approved."""
        if not self._untouched(clip_id, lambda d: d.get("decision") == "rejected"):
            return False
        from .store import Store
        c = Store(self.ctx.db).clip(int(clip_id)) or {}
        caps = c.get("captions") or {}
        return not any((caps.get(lg) or {}).get("final_status") == "on_request"
                       for lg in (c.get("trigger") or {}).get("selection") or {})

    def _below_threshold_only(self, clip_id) -> bool:
        """Only the selection rules ever decided about this clip, and in every language they hold it, among
        their reasons that its chat spike was below the auto-post threshold (candidates.below_threshold). Its
        first automatic videos may exist (nothing else was ever made from it)."""
        return self._untouched(clip_id, lambda d: d.get("decision") == "held" and isinstance(d.get("reasons"), list)
                               and any(isinstance(r, str) and BELOW_THRESHOLD.fullmatch(r) for r in d["reasons"]),
                               first_videos=True)

    def _untouched(self, clip_id, decision_ok, first_videos: bool = False) -> bool:
        """A ready clip whose every language's selection decision passes decision_ok, with no finished video
        (first_videos: only the first automatic one of each language, never edited, re-rendered or overridden),
        no review or layout choice of a person, no edit under way or left unfinished, and no trace of posting
        anywhere (no delivery, no publishing record, no bus-recorded delivery, no outside sender's claim,
        settled or not, no sender receipt). Not on the no-repost list, nothing holding it. A table that is
        missing counts as no record; any other database error counts as a record (the clip stays)."""
        if not str(clip_id).isdigit() or self._protected(clip_id) or self._deliveries(clip_id):
            return False
        from .store import Store
        c = Store(self.ctx.db).clip(int(clip_id)) or {}
        trig, files = c.get("trigger") or {}, c.get("files") or {}
        sel = trig.get("selection")
        decided = (isinstance(sel, dict) and bool(sel)
                   and all(isinstance(d, dict) and decision_ok(d) for d in sel.values()))
        finals, versions = files.get("final") or {}, files.get("final_version") or {}
        ov = c.get("overrides") or {}
        window = ov.get("window") if isinstance(ov, dict) else None
        captured = (ov == {} or (set(ov) == {"window"} and isinstance(window, dict)   # what every capture saves
                                 and set(window) <= {"pre_roll_s", "post_roll_s"}
                                 and all(isinstance(v, (int, float)) and not isinstance(v, bool)
                                         for v in window.values())))
        # never touched by a person, with or without a video: no edit, no override beyond the capture window
        if files.get("edit_count") or not captured or trig.get("override"):
            return False
        first = (isinstance(finals, dict) and isinstance(versions, dict) and bool(finals)
                 and set(versions) <= set(finals) and all(versions.get(lg) == 1 for lg in finals))
        made = bool(finals) or bool(versions)              # a version left behind counts as a video made
        if (c.get("status") != "ready" or not decided or trig.get("review") or (made and not (first_videos and first))
                or files.get("layout_chosen") or files.get("editing") or files.get("edit_incomplete")):
            return False
        for sql in ("SELECT 1 FROM maintenance_delivery WHERE clip_id=?", "SELECT 1 FROM publish_clips WHERE clip_id=?",
                    "SELECT 1 FROM local_english_claims WHERE clip_id=?"):
            try:
                if self.ctx.db.execute(sql, (str(clip_id) if "maintenance" in sql else int(clip_id),)).fetchone():
                    return False
            except sqlite3.OperationalError as e:
                if "no such table" not in str(e):      # busy, locked or anything else: keep the clip
                    return False
        from .publish.social import Social, clip_receipts
        if clip_receipts(Social(self.ctx).read()[1], int(clip_id)):
            return False                                # the sender wrote something about it
        return not self._in_flight(clip_id)

    def _protected(self, clip_id) -> bool:
        """On the owner's no-repost list (publish.no_repost_clips): its media is kept as evidence and never removed
        by any cleanup. A damaged list (not a list of ids) keeps every clip until it is fixed."""
        ids = self.ctx.settings.get("publish.no_repost_clips", [])
        if not isinstance(ids, list) or any(isinstance(c, bool) or not isinstance(c, (int, str)) for c in ids):
            return True
        return str(clip_id) in {str(c) for c in ids}

    def _in_flight(self, clip_id) -> bool:
        """An upload of this clip may still need its file (or the publisher or an outside sender says so)."""
        if self._protected(clip_id):
            return True
        if any(self._open(r) for r in self._deliveries(clip_id)):
            return True
        return self.publisher_holds(clip_id) or bool(self._external_hold(clip_id))

    @staticmethod
    def _open(r: dict) -> bool:
        """A delivery the provider may still be asked for or may still answer: anything not settled, except a
        failure the provider is done with (a refusal with nothing to reconcile)."""
        return r["status"] not in SETTLED and (r["status"] != "failed" or bool(r["reconcile"]))

    def _removable(self, clip_id) -> bool:
        """May this clip's files be deleted now? Posted and settled, or rejected by the user with nothing waiting."""
        if self._protected(clip_id):
            return False
        if self._posted(clip_id):
            return not (self.publisher_holds(clip_id) or self._external_hold(clip_id))
        return self._rejected(clip_id) and not self._in_flight(clip_id) and not any(
            r["status"] in UNSENT for r in self._deliveries(clip_id))

    def _outside_claims(self, clip_id) -> list | None:
        """(network, pending, occupies, time, owner) of the clip in the claims table a hand-patched installation
        shares with its separate sender. None without that table: nothing outside sends from this database."""
        if not str(clip_id).isdigit():
            return None
        try:
            return self.ctx.db.execute("SELECT network, pending, occupies, post_time, owner FROM local_english_claims "
                                       "WHERE clip_id=?", (int(clip_id),)).fetchall()
        except sqlite3.OperationalError:
            return None

    def _outside_settled(self, clip_id, rows) -> tuple[list[float], list[float]]:
        """The times of the outside sender's settled claims of this clip (pending=0, occupies=1), as (confirmed,
        unknown). Confirmed needs the sender's receipt for that network showing the post public (PUBLISHED with a
        link to the post, publish.social.confirmed); a draft, an ERROR, a missing or unreadable receipt or an
        unknown receipts folder leaves the outcome unknown."""
        settled = [r for r in rows or [] if not r[1] and r[2] and not str(r[4]).startswith("native:")]
        if not settled:
            return [], []
        from .publish.social import Social, confirmed
        done = confirmed(Social(self.ctx).read()[1], int(clip_id))
        split: tuple[list[float], list[float]] = ([], [])
        for r in settled:
            split[r[0] not in done].append(float(r[3] or 0))
        return split

    def _outside_posts(self, clip_id) -> list[float]:
        """When the outside sender's confirmed posts of this clip went out."""
        return self._outside_settled(clip_id, self._outside_claims(clip_id))[0]

    def _external_hold(self, clip_id) -> str:
        """Why an outside sender may still need this clip ("" = no reason): a claim it has not confirmed, a claim it
        settled with no receipt showing the post public (the outcome is unknown, so the clip is neither posted nor
        never posted), or a clip it may still pick up (selection still qualifies it and a social network has no
        settled claim). None holds for ever: a claim counts for the keep time after its time, and a clip the sender
        has not picked up counts for the keep time after its last publication, or for UNPOSTED_KEEP_H after it was
        made if it was never posted. A sender that fails or skips a network must not keep the files on the disk
        without end."""
        rows = self._outside_claims(clip_id)
        if rows is None:
            return REVIEW_REASON if self._review_grace(clip_id) else ""
        now, keep = self.clock(), self.config()["retention_days"] * 86400
        if any(r[1] and float(r[3] or 0) > now - keep for r in rows):
            return "an outside sender has claimed this clip and has not confirmed the post"
        if any(t > now - keep for t in self._outside_settled(clip_id, rows)[1]):
            return "an outside sender took this clip and no receipt shows the post public"
        from .store import Store
        clip = Store(self.ctx.db).clip(int(clip_id)) or {}
        sel = (clip.get("trigger") or {}).get("selection") or {}
        if (sel.get("en") or {}).get("decision") == "qualified" and not {"instagram", "tiktok"} <= {r[0] for r in rows}:
            posted = self.posted_at(str(clip_id))
            since, span = (posted, keep) if posted is not None else (float(clip.get("created_at") or 0),
                                                                    UNPOSTED_KEEP_H * 3600)
            if since > now - span:
                return "an outside sender may still post this clip to Instagram or TikTok"
        if self._retry_kept(clip_id):                  # last: these never hide another hold
            return RETRY_REASON
        return REVIEW_REASON if self._review_grace(clip_id) else ""

    def _review_grace(self, clip_id) -> bool:
        """A talking clip that was rendered again (a version 2 or later) and whose new finished video waits for a
        person's check (talk_review.pending) keeps its files for REVIEW_KEEP_H after that video was made, while
        a destination meant for it has not got it, inside what is left of the reserve after quota retries
        (oldest first out). Then the usual rules apply again. Not for no-repost or removed/rejected clips."""
        if not str(clip_id).isdigit():
            return False
        until = self._review_until(int(clip_id))
        if until is None:
            return False
        c, now = self._review_cache, self.clock()
        if c is None or now - c[0] > RETRY_CACHE_S or int(clip_id) not in c[1]:
            c = self._review_reserve(now)
        return int(clip_id) in c[2]

    def _review_until(self, cid: int) -> float | None:
        """When the grace of this clip ends, or None when it has none now (see _review_grace)."""
        from . import talk_review
        from .store import Store
        from .subtitle_review import gone

        c = Store(self.ctx.db).clip(cid) or {}
        if not c or gone(c) or self._protected(cid) or not self._missing_destination(cid):
            return None
        files = c.get("files") or {}
        folder = self.media_dir / "clips" / str(cid)
        made = [(folder / str(n)).stat().st_mtime for lg, n in (files.get("final") or {}).items()
                if lg in talk_review.pending(c) and int((files.get("final_version") or {}).get(lg) or 0) >= 2
                and n and (folder / str(n)).is_file()]
        until = max(made) + REVIEW_KEEP_H * 3600 if made else None
        return until if until is not None and until > self.clock() else None

    def _missing_destination(self, cid: int) -> bool:
        """A destination meant for this clip has not got it: an enabled real destination of the app, or a
        network the outside sender owns, without a post of it. For a clip of a page (publish/pages.py), one of that
        page's accounts instead; none once the page is removed."""
        from .publish import pages
        from .publish.social import RECEIPT_NETWORKS, Social, confirmed

        hb = Social(self.ctx).read()[1]
        try:
            rows = self.ctx.db.execute("SELECT provider FROM publish_destinations WHERE enabled=1").fetchall()
        except sqlite3.OperationalError as e:
            if "no such table" not in str(e):
                return True                             # cannot tell: keep it
            rows = []
        owned = Social._named(hb)
        meant = {r[0] for r in rows if r[0] not in (TEST_DEST, "test", "sandbox", "")} | owned
        try:
            page = self.ctx.db.execute("SELECT json_extract(payload, '$.page.id') FROM publish_clips WHERE clip_id=? "
                                       "AND json_extract(payload, '$.page.id') IS NOT NULL", (cid,)).fetchone()
        except sqlite3.OperationalError as e:
            if "no such table" not in str(e):
                return True
            page = None
        if page:
            meant = {n for p in pages.load(self.ctx.settings) if p["id"] == page[0]
                     for n in p.get("accounts") or {} if n in RECEIPT_NETWORKS}
        posted = {r["provider"] for r in self._deliveries(cid) if r["status"] in SENT}
        posted |= set(confirmed(hb, cid))
        return bool(meant - posted)

    def _review_reserve(self, now: float) -> tuple:
        """(now, clips with a grace now, clips kept inside the reserve) from one pass over recent clips."""
        candidates = []
        for (cid,) in self.ctx.db.execute(
                "SELECT id FROM monitor_clips WHERE status='ready' AND updated_at > ?", (now - REVIEW_KEEP_H * 3600,)):
            until = self._review_until(int(cid))
            if until is not None:
                candidates.append((until, int(cid)))
        left = self.retry_budget() - self.retry_reserved()
        kept = set()
        for _until, cid in sorted(candidates, reverse=True):
            size = self._final_bytes(cid)
            if size and size <= left:
                kept.add(cid)
                left -= size
        self._review_cache = (now, {c for _u, c in candidates}, kept)
        return self._review_cache

    def _retry_kept(self, clip_id) -> bool:
        """The sender's receipt says a platform refused this clip for a time-limited quota and it will be tried once
        more (publish.social.retry_of, read now for this clip): its files stay until RETRY_KEEP_H after that cooldown
        ends, inside a reserve of storage.retry_reserve_gb for the finished videos of all such clips (the latest
        cooldowns first; a clip without its finished video counts nothing and is not kept). The reserve is worked
        out from one read of the receipts folder at most every RETRY_CACHE_S. Spent, cancelled or posted keeps
        nothing."""
        from .publish.social import Social, retry_of

        now = self.clock()
        hb = Social(self.ctx).read()[1]
        until = retry_of(hb, int(clip_id), now) if str(clip_id).isdigit() else None
        c = self._retry_cache
        if until is None or until + RETRY_KEEP_H * 3600 <= now:
            if c is not None and int(clip_id) in c[2]:
                self._retry_cache = None               # released: its room goes back to the others at once
            return False
        # Kept by a fresh index whose entry for this clip is still the same: no read. Anything else (no index, an
        # old one, a new or changed receipt, or a clip the index left over the reserve) is decided on a new read
        # of the folder; only retry clips ever get here, so that is a few reads per pass, not one per clip.
        if c is not None and now - c[0] <= RETRY_CACHE_S and c[1].get(int(clip_id)) == until and int(clip_id) in c[2]:
            return True
        return int(clip_id) in self._reserve(hb, now)[2]

    def _reserve(self, hb, now: float) -> tuple:
        """(now, {clip: cooldown end}, clips kept, bytes kept) from one read of the receipts folder, remembered."""
        from .publish.social import retries

        index = retries(hb, now)
        budget = self.retry_budget()
        kept, used = set(), 0
        for _end, cid in sorted(((u, c) for c, u in index.items() if u + RETRY_KEEP_H * 3600 > now), reverse=True):
            size = self._final_bytes(cid)
            if size and used + size <= budget:
                kept.add(cid)
                used += size
        self._retry_cache = (now, index, kept, used)
        return self._retry_cache

    def retry_budget(self) -> int:
        return int(float(self.ctx.settings.get("storage.retry_reserve_gb", RETRY_RESERVE_GB)) * GB)

    def retry_reserved(self) -> int:
        """Bytes of finished videos kept for quota retries now (read again when the last look is old)."""
        from .publish.social import Social

        c, now = self._retry_cache, self.clock()
        if c is None or now - c[0] > RETRY_CACHE_S:
            c = self._reserve(Social(self.ctx).read()[1], now)
        return c[3]

    def _final_bytes(self, clip_id: int) -> int:
        """Bytes of the clip's finished videos (final_*.mp4 in its recorded folder, or its recorded file); 0 when
        there is none."""
        row = self.ctx.db.execute("SELECT unit_path FROM maintenance_clip WHERE clip_id=? AND state='kept'",
                                  (str(clip_id),)).fetchone()
        unit = Path(row[0]) if row else None
        if unit is None or not unit.exists():
            return 0
        files = unit.glob("final_*.mp4") if unit.is_dir() else [unit]
        return sum(_size(f) for f in files if f.is_file())

    def _unposted_done(self, clip_id) -> bool:
        """A clip that was never posted and that nothing waits for: no delivery open or waiting, no hold."""
        return self.posted_at(str(clip_id)) is None and not self._in_flight(clip_id)

    # --- folders shared by several clips ---
    def _claims(self) -> tuple[dict, dict]:
        """Where every kept clip's tracked files are: `exact` maps a normalized path to the clips tracked there,
        `below` a folder to the clips tracked somewhere inside it. Read fresh each time it is asked."""
        exact: dict[str, set] = {}
        below: dict[str, set] = {}
        for cid, unit in self.ctx.db.execute("SELECT clip_id, unit_path FROM maintenance_clip "
                                             "WHERE state='kept'").fetchall():
            n = _norm(unit)
            exact.setdefault(n, set()).add(str(cid))
            for up in _ancestors(n):
                below.setdefault(up, set()).add(str(cid))
        return exact, below

    def _shared_with(self, path, clip_id, claims: tuple | None = None) -> set:
        """The other kept clips whose tracked files `path` would take with it: tracked at the same path, inside
        it, or in a folder that holds it. Empty when only this clip uses it. `claims` (from _claims) serves a
        whole scan; without it the tracking table is read now, as the check right before a removal needs."""
        n, me = _norm(path), str(clip_id)
        if claims is not None:
            exact, below = claims
            others = set(exact.get(n, ())) | set(below.get(n, ()))
            for up in _ancestors(n):
                others |= exact.get(up, set())
            return others - {me}
        inside, others = os.path.join(n, ""), set()
        for cid, unit in self.ctx.db.execute("SELECT clip_id, unit_path FROM maintenance_clip "
                                             "WHERE state='kept' AND clip_id<>?", (me,)).fetchall():
            u = _norm(unit)
            if u == n or u.startswith(inside) or n.startswith(os.path.join(u, "")):
                others.add(str(cid))
        return others

    # --- clips being captured, cut or rendered right now ---
    def _rendering(self) -> tuple[set, set] | None:
        """The clips in use now and the folders they use. In use: the edit engine's busy(clip_id) for each of its
        clip tasks, and every clip task of the monitor engine (capture, cut, render). Their folders: the edit
        engine's clip_dir, the store's clips/<id> and every tracked path of the clip, normalized. Either engine may
        be absent (not started, tests). None when an engine could not be asked: then nothing tied to a clip goes."""
        edit = mon = None
        for svc in self.ctx.services:
            name = getattr(svc, "name", "")
            if name == "edit":
                edit = getattr(svc, "engine", None)
            elif name == "monitor":
                mon = getattr(svc, "engine", None)
        if edit is None:                               # the monitor's own edit engine, when no edit service runs
            edit = getattr(mon, "edit", None)
        try:
            tasks = [*(getattr(edit, "clip_tasks", None) or {}), *(getattr(edit, "framing_tasks", None) or {})]
            ids = {k for k in tasks if edit.busy(k)}
            ids |= set(list(getattr(mon, "clip_tasks", None) or {}))
            dirs = set()
            for k in ids:
                dirs.add(_norm(self.media_dir / "clips" / str(k)))
                if hasattr(edit, "clip_dir"):
                    dirs.add(_norm(edit.clip_dir(k)))
                dirs |= {_norm(r[0]) for r in self.ctx.db.execute(
                    "SELECT unit_path FROM maintenance_clip WHERE clip_id=? AND state='kept'", (str(k),))}
        except Exception:
            log.exception("could not ask the edit or monitor engine which clips are in use; keeping them")
            return None
        return {str(k) for k in ids}, dirs

    @staticmethod
    def _in_use(path, clip_id, busy: tuple | None) -> bool:
        """Would removing `path` (of clip `clip_id`; None for a temporary file) take files a running clip task
        uses? The clip itself is busy, or the path is a busy folder, is inside one or holds one. `busy` comes from
        _rendering; None (the engines could not be asked) counts as in use."""
        if busy is None:
            return True
        ids, dirs = busy
        if clip_id is not None and str(clip_id) in ids:
            return True
        n = _norm(path)
        inside = os.path.join(n, "")
        return n in dirs or any(up in dirs for up in _ancestors(n)) or any(d.startswith(inside) for d in dirs)

    def _publisher(self):
        for svc in self.ctx.services:
            pub = getattr(svc, "pub", None) if getattr(svc, "name", "") == "publish" else None
            if pub is not None:
                return pub
        return None

    def adopt_folders(self) -> int:
        """Track every clip folder under the store that the app never tracked (clips held or rejected by selection
        never reached posting, so nothing recorded their folder). Only a folder named after an existing clip that
        holds that clip's own media and nothing else (see _returned): a name alone is not enough to delete by."""
        root = self.config()["dir"]
        n = 0
        try:
            ids = [r[0] for r in self.ctx.db.execute("SELECT id FROM monitor_clips").fetchall()]
        except sqlite3.OperationalError:
            return 0
        for cid in ids:
            d = root / "clips" / str(cid)
            if self._returned(cid, d):
                cur = self.ctx.db.execute(
                    "INSERT INTO maintenance_clip(clip_id, unit_path, created_at) SELECT ?,?,? "
                    "WHERE NOT EXISTS (SELECT 1 FROM maintenance_clip WHERE clip_id=?)",
                    (str(cid), str(d), self.clock(), str(cid)))
                n += cur.rowcount
        return n

    def release_clip(self, clip_id, why: str) -> dict:
        """Delete one clip's folder now. Refuses a folder outside the store or one another kept clip shares (the
        same folder, a file of it inside, or a folder holding it). Keeps every database row; the clip row gets a
        note of what was removed and why."""
        cid, root = str(clip_id), self.config()["dir"]
        row = self.ctx.db.execute("SELECT unit_path FROM maintenance_clip WHERE clip_id=? AND state='kept'",
                                  (cid,)).fetchone()
        p = Path(row[0]) if row else root / "clips" / cid
        if is_link(p) or p == root or not self._inside(p, root):
            return {"removed": False, "freed_bytes": 0, "kept_because": "its folder is not inside the storage folder"}
        if self._in_use(p, cid, self._rendering()):
            return {"removed": False, "freed_bytes": 0, "kept_because": "it is being rendered now"}
        if self._shared_with(p, cid):
            return {"removed": False, "freed_bytes": 0, "kept_because": "the folder is shared with another clip"}
        if theirs := self._foreign(cid, p):
            return {"removed": False, "freed_bytes": 0, "kept_because": theirs}
        before = _size(p) if p.exists() else 0
        self._rm(p)
        left = _size(p) if p.exists() else 0
        freed = before - left
        if p.exists():                                  # a file in use, or a refused delete: say so, keep the record
            return {"removed": False, "freed_bytes": freed,
                    "kept_because": "some files could not be deleted (they may be in use); the rest was removed"}
        if self.ctx.db.execute("UPDATE maintenance_clip SET state='deleted' WHERE clip_id=?", (cid,)).rowcount == 0:
            self.ctx.db.execute("INSERT OR IGNORE INTO maintenance_clip(clip_id, unit_path, created_at, state) "
                                "VALUES(?,?,?,'deleted')", (cid, str(p), self.clock()))
        self._expire(cid, why, freed)
        return {"removed": True, "freed_bytes": freed, "kept_because": ""}

    def _expire(self, clip_id, why: str, freed: int = 0, missing: bool = False, known: bool = True) -> None:
        """This clip's files are gone from this computer: note why on its row and give it the status `expired`, so
        no list, page or start-up pass treats it as a clip that can be played, rendered or posted. Deliveries,
        receipts, claims and the moment ledger are other rows and are not touched. The note carries `at` only for
        a removal this call's own pass performed (known); one that is merely found carries `found_at`, so no page
        shows a date nobody knows. missing: nothing here deleted them, the folder was simply not found;
        reconcile() takes the note back if it returns."""
        cid = str(clip_id)
        if not cid.isdigit():
            return
        from .store import Store
        clips = Store(self.ctx.db)
        c = clips.clip(int(cid))
        if not c or self.ctx.db.execute("SELECT 1 FROM maintenance_clip WHERE clip_id=? AND state='kept'",
                                        (cid,)).fetchone():
            return                                     # another folder of this clip is still kept: it has its files
        note = (c.get("trigger") or {}).get("media_removed")
        # A removal this app performed replaces a "not found" note: a scan that ran while the folder was being
        # deleted (release_clip, between the removal and its record) saw it gone and noted it as missing.
        if not note or (known and not missing and isinstance(note, dict) and note.get("missing")):
            clips.merge_json("clips", int(cid), "trigger", {"media_removed": None})
            clips.merge_json("clips", int(cid), "trigger", {"media_removed": {
                "at" if known else "found_at": self.clock(), "why": why, "bytes": freed,
                **({"missing": True, "was": c["status"]} if missing else {})}})
        if c["status"] in ("ready", "failed"):
            clips.update("clips", int(cid), status="expired")

    def _returned(self, clip_id, folder: Path) -> bool:
        """Is this folder the clip's own media, where it belongs? The one test before a folder is tracked, taken
        back or planned for deletion as a clip's, and it fails closed: never after a removal this app performed
        (the clip's note carries the time); every media file on the clip's record (source, preview, each final)
        must be there; and the folder may hold nothing but names this app writes into a clip folder. A folder
        someone put at the same path, or one with a file of theirs in it, is left alone for good.
        shortcut: no fingerprint of the media was ever stored, so a folder made only of such names with the full
        recorded set cannot be told from the original; store a hash per file if that must be closed."""
        cid = str(clip_id)
        if not cid.isdigit() or is_link(folder) or not folder.is_dir():
            return False
        from .store import Store
        c = Store(self.ctx.db).clip(int(cid)) or {}
        if ((c.get("trigger") or {}).get("media_removed") or {}).get("at"):
            return False
        f = c.get("files") or {}
        media = [n for n in (f.get("source"), f.get("preview"), *(f.get("final") or {}).values())
                 if isinstance(n, str) and n]
        return bool(media) and all((folder / n).is_file() for n in media) and not self._foreign(cid, folder)

    def _foreign(self, clip_id, folder: Path) -> str:
        """Why this clip's folder must not be removed as a whole ("" = it may): it holds a file this app did not
        put there (a name that is neither one the app writes into a clip folder, see own_name, nor on the clip's
        record), which may be the user's own, or a part of it could not be read, so nobody knows what is in it."""
        if is_link(folder) or not folder.is_dir():
            return ""
        known, cid = set(), str(clip_id)
        if cid.isdigit():
            from .store import Store
            f = (Store(self.ctx.db).clip(int(cid)) or {}).get("files") or {}
            known = {n for n in (f.get("source"), f.get("preview"), f.get("audio"), *(f.get("final") or {}).values())
                     if isinstance(n, str)}
        unread: list = []
        for dirpath, _, names in os.walk(folder, onerror=unread.append):
            for n in sorted(names):
                rel = Path(dirpath, n).relative_to(folder).as_posix()
                if rel not in known and not own_name(rel):
                    return f"{FOREIGN}: {rel}"
        return UNREAD if unread else ""

    def reconcile(self) -> int:
        """Bring the clip rows in line with the disk. Marks (see _expire) a clip whose files this app removed in a
        pass from before the marker existed, and one whose folder is not in the storage folder; takes that second
        mark back when the folder is there again (another media folder was active, a drive was away). A clip that
        still has a kept folder on record is never marked, whatever older records say. Returns how many changed."""
        root, now, db = self.config()["dir"], self.clock(), self.ctx.db
        # a record that says missing or deleted while the clip's own media is in its folder is put right first
        for cid, unit in db.execute("SELECT clip_id, unit_path FROM maintenance_clip WHERE state IN "
                                    "('missing','deleted')").fetchall():
            if not os.path.isdir(unit):                # nearly all of them: resolving thousands of paths is slow
                continue
            p = Path(unit)
            if self._inside(p, root) and self._returned(cid, p):
                db.execute("UPDATE maintenance_clip SET state='kept' WHERE clip_id=? AND unit_path=?", (cid, unit))
        has = "EXISTS (SELECT 1 FROM maintenance_clip m WHERE m.clip_id = CAST(c.id AS TEXT) AND m.state"
        try:
            live = db.execute(                         # (id, a record says missing, a record says removed)
                f"SELECT c.id, {has}='missing'), {has} IN ('deleted','trash')) FROM monitor_clips c WHERE c.status "
                f"IN ('ready','failed') AND NOT {has}='kept')").fetchall()
            loose = [r[0] for r in db.execute(
                "SELECT c.id FROM monitor_clips c WHERE c.status IN ('ready','failed') AND c.created_at < ? AND "
                "NOT EXISTS (SELECT 1 FROM maintenance_clip m WHERE m.clip_id = CAST(c.id AS TEXT))",
                (now - UNPOSTED_KEEP_H * 3600,))]
            back = db.execute(                         # marked without a removal time: (id, status before, kept, any)
                f"SELECT c.id, json_extract(c.trigger, '$.media_removed.was'), {has}='kept'), {has} IS NOT NULL) "
                "FROM monitor_clips c WHERE c.status='expired' AND json_extract(c.trigger, '$.media_removed') IS "
                "NOT NULL AND json_extract(c.trigger, '$.media_removed.at') IS NULL").fetchall()
        except sqlite3.OperationalError:               # no clip table in this database
            return 0
        there = (root / "clips").is_dir()              # false: the storage folder itself is away, say nothing of it
        n = 0
        for cid, missing, removed in live:
            if missing and there:
                self._expire(cid, "its files are not in the storage folder", missing=True, known=False)
            elif removed and not missing:
                self._expire(cid, "a cleanup removed its files", known=False)
            else:
                continue
            n += 1
        if not there:
            return n
        for cid in loose:
            if not (root / "clips" / str(cid)).exists():
                self._expire(cid, "its files are not in the storage folder", missing=True, known=False)
                n += 1
        from .store import Store
        clips = Store(db)
        for cid, was, kept, tracked in back:
            if kept or (not tracked and self._returned(cid, root / "clips" / str(cid))):
                c = clips.clip(int(cid))
                trig = {k: v for k, v in (c["trigger"] or {}).items() if k != "media_removed"}
                clips.update("clips", int(cid), status=was if was in ("ready", "failed") else "ready", trigger=trig)
                n += 1
        return n

    def reject_clip(self, clip_id, *, rendering: bool = False) -> dict:
        """The user pressed Reject: what was only waiting is cancelled, then the clip's files are removed unless an
        upload may still need them. Returns {"removed", "freed_bytes", "kept_because"}."""
        cid, pub = str(clip_id), self._publisher()
        if cid.isdigit() and not self._rejected(cid):
            from . import gameplay
            from .store import Store
            clips = Store(self.ctx.db)
            if clips.clip(int(cid)):
                gameplay.review(clips, int(cid), False)
        if pub is not None:
            pub.cancel_waiting(clip_id)
        if rendering:
            return {"removed": False, "freed_bytes": 0, "kept_because": "it is being rendered now"}
        if self._in_flight(cid) or any(r["status"] in UNSENT for r in self._deliveries(cid)):
            return {"removed": False, "freed_bytes": 0, "kept_because": self._external_hold(cid) or (
                "an upload of this clip is still waiting or may have reached a platform; its files stay until that "
                "is settled")}
        return self.release_clip(cid, "rejected")

    # --- scan and plan ---
    def scan(self) -> dict:
        cfg = self.config()
        root = cfg["dir"]
        root.mkdir(parents=True, exist_ok=True)
        now = self.clock()
        units, trash, temp, seen = [], [], [], set()
        rows = self.ctx.db.execute("SELECT clip_id, unit_path, created_at, state, trash_path, purge_after "
                                   "FROM maintenance_clip WHERE state IN ('kept','trash')").fetchall()
        present = (root / "clips").is_dir()            # false: the storage folder itself is away or empty
        claims = self._claims()
        busy = self._rendering()
        try:
            made = {str(r[0]): r[1] for r in self.ctx.db.execute("SELECT id, created_at FROM monitor_clips")}
        except sqlite3.OperationalError:               # no clip table in this database
            made = {}
        for cid, unit, created, state, tpath, purge_after in rows:
            p = Path(tpath if state == "trash" else unit)
            if not self._inside(p, root):
                continue  # Keep other media folders' records when switching drives, including offline drives.
            if not (p.exists() or p.is_symlink()):
                # a kept folder that is not found was not deleted by anyone here: it may come back (a drive, a
                # restore), so it is recorded as missing and reconcile() puts it back. Purged trash is gone.
                if state == "trash" or present:
                    self.ctx.db.execute("UPDATE maintenance_clip SET state=? WHERE clip_id=? AND unit_path=?",
                                        ("deleted" if state == "trash" else "missing", cid, unit))
                continue
            seen.add(p)
            entry = {"clip_id": cid, "path": p, "bytes": _size(p), "created": created}
            if state == "trash":
                trash.append({**entry, "purge_after": purge_after or now})
            else:
                entry["posted_at"] = self.posted_at(cid)
                entry["made"] = float(made.get(str(cid)) or created)
                entry["shared"] = bool(self._shared_with(p, cid, claims))   # never a candidate, by any pass
                entry["busy"] = self._in_use(p, cid, busy)                   # nor while it is being rendered
                orig = p / ORIGINAL_NAME
                entry["original"] = (orig, _size(orig)) if p.is_dir() and orig.is_file() else None
                units.append(entry)
        total = 0
        for dirpath, _, names in os.walk(root):
            for n in names:
                f = Path(dirpath, n)
                if f.is_symlink():
                    continue
                try:
                    total += f.stat().st_size
                except OSError:
                    continue
        owned = self._clip_folders(root)
        for sub in TEMP_DIRS:
            top = root / sub
            if is_link(top) or not top.is_dir():
                continue
            for dirpath, dirs, names in os.walk(top):
                dirs[:] = [d for d in dirs if not is_link(Path(dirpath, d))]
                for n in names:
                    f = Path(dirpath, n)
                    below = f.relative_to(top).parts
                    if is_link(f) or not temp_name(n) or not temp_place(below, sub):
                        continue                               # only the app's own names, where it writes them
                    if sub == "clips" and _norm(top / below[0]) not in owned:
                        continue                               # and under clips only in a folder that is a clip's
                    if self._in_use(f, None, busy):                # a running render's own temporary file
                        continue
                    try:
                        st = f.stat()
                    except OSError:
                        continue
                    if now - st.st_mtime >= TEMP_MIN_AGE_S:
                        temp.append({"path": f, "bytes": st.st_size, "seen": _fingerprint(f)})
        kept = sum(u["bytes"] for u in units)
        trash_b = sum(t["bytes"] for t in trash)
        try:
            free = self._free(root)
        except OSError:
            free = 0
        protected = {_norm(u["path"]): u["bytes"] for u in units
                     if u["posted_at"] is None or u["shared"] or u["busy"]}
        self.last_total, self.last_scan_at = total, now
        return {"cfg": cfg, "units": units, "trash": trash, "temp": temp, "total": total, "free": free,
                "kept_bytes": kept, "trash_bytes": trash_b, "temp_bytes": sum(t["bytes"] for t in temp),
                "protected_bytes": sum(protected.values())}

    def plan(self, scan: dict | None = None, manual: bool = False) -> list[Action]:
        return self._plan(scan, manual)[0]

    def _plan(self, scan: dict | None = None, manual: bool = False) -> tuple[list[Action], list[dict]]:
        """(what a pass would do, the clips it leaves because an upload or an outside sender still needs them).
        manual: the user pressed Clean up, so what is posted or rejected goes now, not after the retention time.
        A clip whose folder another kept clip shares, or that is being rendered now, is never listed (neither the
        folder nor its original)."""
        sc = scan or self.scan()
        cfg, now = sc["cfg"], self.clock()
        acts: list[Action] = []
        freed = 0
        held: list[dict] = []                          # clips whose turn came but that stay for now, with why
        holds: dict = {}

        def alien(clip_id, path) -> bool:
            """Is there a file in this folder that the app did not put there? Then the folder is not removed as a
            whole. Asked when its turn comes and before its bytes count as freed, and again at the removal."""
            key = ("folder", str(path))
            if key not in holds:
                holds[key] = self._foreign(clip_id, Path(path))
                if holds[key] and clip_id is not None:
                    held.append({"clip_id": clip_id, "why": holds[key]})
            return bool(holds[key])

        for t in sorted(sc["temp"], key=lambda t: str(t["path"])):
            acts.append(Action("delete_temp", str(t["path"]), None, t["bytes"], "temporary render file",
                               t.get("seen", "")))
            freed += t["bytes"]
        planned_trash = set()
        for t in sorted(sc["trash"], key=lambda t: t["purge_after"]):
            if (t["purge_after"] <= now or not cfg["trash_keep_h"]) and not alien(t["clip_id"], t["path"]):
                acts.append(Action("purge_trash", str(t["path"]), t["clip_id"], t["bytes"], "trash keep time passed"))
                planned_trash.add(t["path"])
                freed += t["bytes"]
        posted = sorted((u for u in sc["units"] if u["posted_at"] is not None and not u.get("shared", True)
                         and not u.get("busy", True)), key=lambda u: u["posted_at"])
        def hold(u: dict) -> str:
            """Why an upload or an outside sender still needs this clip ("" = nothing does). Asked when its turn
            comes and before its bytes are counted as freed, so the pass takes the next clip instead; asked again
            at each removal."""
            cid = u["clip_id"]
            if cid not in holds:
                holds[cid] = ("it is on the owner's no-repost list; its files are kept" if self._protected(cid)
                              else "an upload of this clip may still need its files" if self.publisher_holds(cid)
                              else self._external_hold(cid))
                if holds[cid]:
                    held.append({"clip_id": cid, "why": holds[cid]})
            return holds[cid]

        gone = set()                                   # folders an age rule already deletes in this pass
        if "expire_posted" in cfg["rules"]:
            for u in posted:
                if (u["posted_at"] + cfg["retention_days"] * 86400 <= now and hold(u) in FINAL_ONLY
                        and u["original"]):              # kept for a retry or a check: only its finished video
                    acts.append(Action("delete_original", str(u["original"][0]), u["clip_id"], u["original"][1],
                                       f"posted more than {cfg['retention_days']:g} days ago; kept for a retry"))
                    freed += u["original"][1]
                if (u["posted_at"] + cfg["retention_days"] * 86400 <= now and not hold(u)
                        and not alien(u["clip_id"], u["path"])):
                    why = f"posted more than {cfg['retention_days']:g} days ago"
                    if cfg["trash_keep_h"]:
                        acts.append(Action("trash_clip", str(u["path"]), u["clip_id"], 0, why))
                    else:
                        acts.append(Action("delete_clip", str(u["path"]), u["clip_id"], u["bytes"], why))
                        gone.add(u["path"])
        if "expire_unposted" in cfg["rules"]:
            for u in sc["units"]:
                if (u["posted_at"] is None and not u.get("shared", True) and not u.get("busy", True)
                        and u["made"] + UNPOSTED_KEEP_H * 3600 <= now and self._unposted_done(u["clip_id"])
                        and not alien(u["clip_id"], u["path"])):
                    acts.append(Action("delete_clip", str(u["path"]), u["clip_id"], u["bytes"],
                                       f"{UNPOSTED_REASON} {UNPOSTED_KEEP_H} hours"))
                    gone.add(u["path"])
        # Before the disk cap (only with the disk-cap rule), some never-posted clips nobody decided about go
        # first, oldest first, until usage is ROOM_BEFORE_CAP (at most a tenth of the cap) under the cap, so
        # live work keeps its room: those the selection rules rejected, then, where the owner ticked it
        # (shed_below_threshold), those held only because their chat spike was below the auto-post threshold.
        # The cap steps below (trash, originals, posted clips) still start at the cap itself.
        if "clean_when_full" in cfg["rules"]:
            room = cfg["cap_bytes"] - min(ROOM_BEFORE_CAP, cfg["cap_bytes"] // 10)
            over = sc["total"] - freed - sum(a.bytes for a in acts if a.action == "delete_clip") - room
            tiers = [(self._auto_rejected, AUTO_REJECTED_REASON)]
            if "shed_below_threshold" in cfg["rules"]:
                tiers.append((self._below_threshold_only, BELOW_THRESHOLD_REASON))
            for eligible, why in tiers:
                for u in sorted(sc["units"], key=lambda u: u["made"]):
                    if over <= 0:
                        break
                    if (u["posted_at"] is None and u["path"] not in gone and not u.get("shared", True)
                            and not u.get("busy", True) and eligible(u["clip_id"])
                            and not alien(u["clip_id"], u["path"])):
                        acts.append(Action("delete_clip", str(u["path"]), u["clip_id"], u["bytes"], why))
                        gone.add(u["path"])
                        over -= u["bytes"]
        posted = [u for u in posted if u["path"] not in gone]
        freed += sum(a.bytes for a in acts if a.action == "delete_clip")
        need = max(sc["total"] - freed - cfg["cap_bytes"], cfg["crit"] - sc["free"])

        def short() -> bool:
            return need - freed_extra[0] > 0

        freed_extra = [0]
        if need > 0:
            for t in sorted(sc["trash"], key=lambda t: t["created"]):
                if short() and t["path"] not in planned_trash and not alien(t["clip_id"], t["path"]):
                    acts.append(Action("purge_trash", str(t["path"]), t["clip_id"], t["bytes"], "disk cap reached"))
                    freed_extra[0] += t["bytes"]
            if "clean_when_full" in cfg["rules"]:
                remaining = {u["path"]: u["bytes"] for u in posted}
                if cfg["clean_first"] == "originals":
                    for u in posted:
                        # a quota retry needs only the finished video: its original may go when space is short
                        if (short() and u["original"] and hold(u) in ("", *FINAL_ONLY)
                                and not any(x.action == "delete_original" and x.path == str(u["original"][0])
                                            for x in acts)):
                            acts.append(Action("delete_original", str(u["original"][0]), u["clip_id"],
                                               u["original"][1], "disk cap reached"))
                            freed_extra[0] += u["original"][1]
                            remaining[u["path"]] -= u["original"][1]
                for u in posted:
                    if not short():
                        break
                    if hold(u) or alien(u["clip_id"], u["path"]):
                        continue
                    acts = [x for x in acts if not (x.action == "trash_clip" and x.path == str(u["path"]))]
                    acts.append(Action("delete_clip", str(u["path"]), u["clip_id"], remaining[u["path"]],
                                       "disk cap reached"))
                    freed_extra[0] += remaining[u["path"]]
        if manual:
            for u in sc["units"]:
                if u.get("shared", True) or u.get("busy", True) or any(
                        x.action == "delete_clip" and x.path == str(u["path"]) for x in acts):
                    continue
                if self._removable(u["clip_id"]):
                    if (u["posted_at"] is not None and "expire_posted" in cfg["rules"]
                            and u["posted_at"] + cfg["retention_days"] * 86400 > now):
                        # the keep time is the user's own setting: a press runs the rules now, it does not cut it
                        held.append({"clip_id": u["clip_id"],
                                     "why": f"posted less than {cfg['retention_days']:g} days ago"})
                        continue
                    if alien(u["clip_id"], u["path"]):
                        continue
                    orig = str(u["original"][0]) if u["original"] else None
                    acts = [x for x in acts if not (x.action in ("trash_clip", "delete_original")
                                                    and x.path in (str(u["path"]), orig))]
                    why = "posted" if self._posted(u["clip_id"]) else "rejected"
                    acts.append(Action("delete_clip", str(u["path"]), u["clip_id"], u["bytes"],
                                       "you asked to clean up: " + why))
        return acts, held

    # --- execution ---
    def _inside(self, p: Path, root: Path) -> bool:
        try:
            return p.parent.resolve().is_relative_to(root.resolve())
        except OSError:
            return False

    def _clip_folders(self, root: Path) -> set:
        """The folders under clips/ that are a clip's own now: the folder of a kept record, and the folder named
        after a clip whose files were not removed. A folder of any other name, or of a clip that is gone, is not."""
        own = {_norm(r[0]) for r in self.ctx.db.execute("SELECT unit_path FROM maintenance_clip WHERE state='kept'")}
        try:
            own |= {_norm(root / "clips" / str(r[0]))
                    for r in self.ctx.db.execute("SELECT id FROM monitor_clips WHERE status<>'expired'")}
        except sqlite3.OperationalError:               # no clip table in this database
            pass
        return own

    def _temp_ok(self, p: Path, root: Path) -> bool:
        """A temp file to delete must be a plain file with a temp name inside one of the app's own subfolders."""
        if not temp_name(p.name) or is_link(p):
            return False
        try:
            for sub in TEMP_DIRS:
                top = root / sub
                if is_link(top) or not top.is_dir() or not self._inside(p, top):
                    continue
                q = p.parent
                while q != top and q != q.parent:
                    if is_link(q):
                        return False
                    q = q.parent
                if q != top:
                    return False
                below = p.relative_to(top).parts           # the place, the clip's folder and the age, all again:
                return (temp_place(below, sub) and p.is_file()             # the file may not be the planned one
                        and (sub != "clips" or _norm(top / below[0]) in self._clip_folders(root))
                        and self.clock() - p.stat().st_mtime >= TEMP_MIN_AGE_S)
        except OSError:
            return False
        return False

    def _rm(self, p: Path) -> None:
        if p.is_symlink() or p.is_file():
            p.unlink(missing_ok=True)
        else:
            shutil.rmtree(p, ignore_errors=True)

    @staticmethod
    def _key(a: Action) -> tuple:
        """Which candidate an action is: what it does, to which clip and path, and why (the confirmation's words)."""
        return (a.action, _norm(a.path), a.clip_id, a.reason)

    def _identity(self, a: Action, skip: frozenset = frozenset()) -> str:
        """The candidate as it is now: its key, the tracking record of its clip, and what is on the disk."""
        row = None
        if a.clip_id is not None:
            p = Path(a.path)
            row = self.ctx.db.execute(
                "SELECT created_at, state, trash_at FROM maintenance_clip WHERE clip_id=? AND state IN ('kept','trash') "
                "AND (unit_path IN (?,?) OR trash_path=?) ORDER BY created_at, unit_path",
                (a.clip_id, str(p), str(p.parent), str(p))).fetchone()
        return hashlib.sha256(repr((self._key(a), tuple(row) if row else None,
                                    _fingerprint(Path(a.path), skip))).encode()).hexdigest()

    def _kept_reason(self, a: Action) -> str:
        """Why a clip action may not run now ("" = it may). Checked again right before each removal."""
        if a.clip_id is None:
            return ""
        if self._protected(a.clip_id):
            return "it is on the owner's no-repost list; its files are kept"
        asked = a.action == "delete_clip" and a.reason.startswith("you asked to clean up")
        if a.action == "delete_clip" and a.reason.startswith(UNPOSTED_REASON):
            if not self._unposted_done(a.clip_id):
                return "it was posted since, or a delivery or a sender still needs it"
        elif a.action == "delete_clip" and a.reason == AUTO_REJECTED_REASON:
            if not self._auto_rejected(a.clip_id):
                return "it is no longer a clip only the selection rules rejected"
        elif a.action == "delete_clip" and a.reason == BELOW_THRESHOLD_REASON:
            if "shed_below_threshold" not in self.config()["rules"] or not self._below_threshold_only(a.clip_id):
                return "it is no longer a clip held only below the auto-post threshold"
        elif self.posted_at(a.clip_id) is None and not (asked and self._removable(a.clip_id)):
            return "it is not (or no longer) fully posted or rejected"
        p = Path(a.path)                               # an original is judged by the folder that holds it
        if self._shared_with(p.parent if a.action == "delete_original" else p, a.clip_id):
            return "the folder is shared with another clip"
        if self._in_use(p, a.clip_id, self._rendering()):
            return "it is being rendered now"
        if self.publisher_holds(a.clip_id):
            return "an upload of this clip may still need its files"
        if (why := self._external_hold(a.clip_id)) and not (a.action == "delete_original" and why in FINAL_ONLY):
            return why                                 # a retry or a check needs only the finished video
        if a.reason.startswith("posted more than") and (      # a cross-post since the plan restarts the keep time
                self.posted_at(a.clip_id) or 0) + self.config()["retention_days"] * 86400 > self.clock():
            return "it was posted again since this cleanup was planned"
        if a.action != "delete_original" and (why := self._foreign(a.clip_id, p)):
            return why                                 # put there since the plan, or before this check existed
        return ""

    def execute(self, acts: list[Action], expect: dict | None = None) -> dict:
        """Run the actions, checking every protection again first. `expect` (key -> identity) is what the user
        confirmed: an action whose candidate is not exactly that any more is left alone. Bytes freed are measured
        on the disk; `results` says, item by item, what was done, kept or failed and why."""
        cfg = self.config()
        root, now = cfg["dir"], self.clock()
        trash_dir = root / "trash"
        done, freed, errors, results = 0, 0, [], []

        def note(a: Action, outcome: str, why: str = "", got: int = 0) -> None:
            results.append({**a.public(root), "outcome": outcome, "why": why, "freed_bytes": got})

        for a in acts:
            p = Path(a.path)
            got = 0
            try:
                if expect is not None and expect.get(self._key(a)) != self._identity(a):
                    # An earlier action may have kept a temporary file because this folder is in use.
                    busy = self._in_use(p, a.clip_id, self._rendering())
                    note(a, "kept", "it is being rendered now" if busy else "it changed since the preview")
                    continue
                if a.action == "delete_temp":
                    if not self._temp_ok(p, root):
                        log.warning("refusing to delete unexpected temp path %s", p.name)
                        note(a, "kept", "it is not a temporary file in the app's folders")
                        continue
                    if self._in_use(p, None, self._rendering()):
                        note(a, "kept", "it is being rendered now")
                        continue
                    if a.seen and _fingerprint(p) != a.seen:       # another file at this path since the scan
                        note(a, "kept", "it changed since this cleanup was planned")
                        continue
                    got = _size(p)
                    p.unlink(missing_ok=True)
                elif a.action == "purge_trash":
                    if not (p.parent == trash_dir and TRASH_RE.match(p.name) and not p.is_symlink()):
                        log.warning("refusing to purge unexpected trash path %s", p.name)
                        note(a, "kept", "it is not an entry of the app's trash")
                        continue
                    if why := self._foreign(a.clip_id, p):
                        note(a, "kept", why)
                        continue
                    before = _size(p)
                    self._rm(p)
                    got = before - (_size(p) if p.exists() else 0)
                    if p.exists():
                        errors.append(f"purge_trash {p.name}: some files could not be deleted")
                        freed += got
                        note(a, "failed", "some files could not be deleted (they may be in use)", got)
                        continue
                    self.ctx.db.execute("UPDATE maintenance_clip SET state='deleted' WHERE trash_path=?", (str(p),))
                    self._expire(a.clip_id, a.reason, got)
                else:
                    if why := self._kept_reason(a):
                        note(a, "kept", why)  # protected now, whatever the plan said
                        continue
                    if not self._inside(p, root):
                        note(a, "kept", "it is not inside the storage folder")
                        continue
                    if a.action == "delete_original":
                        got = _size(p)
                        p.unlink(missing_ok=True)
                    elif a.action == "delete_clip":
                        before = _size(p)
                        self._rm(p)
                        got = before - (_size(p) if p.exists() else 0)
                        if p.exists():
                            errors.append(f"delete_clip {p.name}: some files could not be deleted")
                            freed += got
                            note(a, "failed", "some files could not be deleted (they may be in use)", got)
                            continue
                        self.ctx.db.execute("UPDATE maintenance_clip SET state='deleted' WHERE clip_id=? AND unit_path=?",
                                            (a.clip_id, str(p)))
                        self._expire(a.clip_id, a.reason, got)
                    elif a.action == "trash_clip":
                        trash_dir.mkdir(parents=True, exist_ok=True)
                        stamp, safe = int(now), SAFE_ID.sub("_", a.clip_id)[:64]
                        while (dest := trash_dir / f"{safe}-{stamp}").exists():
                            stamp += 1
                        os.rename(p, dest)                 # still on this disk: restorable, nothing freed yet
                        self.ctx.db.execute(
                            "UPDATE maintenance_clip SET state='trash', trash_path=?, trash_at=?, purge_after=? "
                            "WHERE clip_id=? AND unit_path=?",
                            (str(dest), now, now + cfg["trash_keep_h"] * 3600, a.clip_id, str(p)))
                        self._expire(a.clip_id, a.reason)
                done += 1
                freed += got
                note(a, "done", "", got)
            except OSError as e:
                errors.append(f"{a.action} {p.name}: {e.__class__.__name__}")
                note(a, "failed", e.__class__.__name__)
        return {"done": done, "freed_bytes": freed, "errors": errors, "results": results}

    @staticmethod
    def summary(acts: list[Action], sc: dict) -> dict:
        """What a cleanup is about to remove, in the customer's words: posted clips, rejected clips, and the rest
        (older posted clips past their retention time, trash, temporary render files), plus what stays."""
        cats = {"posted": [0, 0], "rejected": [0, 0], "unposted": [0, 0], "other": [0, 0]}
        for a in acts:
            k = ("rejected" if a.reason.endswith("rejected") else "posted" if a.reason.endswith("posted")
                 else "unposted" if a.reason.startswith(UNPOSTED_REASON) else "other")
            cats[k][0] += 1
            cats[k][1] += a.bytes
        return {**{k: {"items": n, "bytes": b} for k, (n, b) in cats.items()}, "kept_bytes": sc["protected_bytes"],
                "kept_posted_bytes": max(0, sc["kept_bytes"] - sc["protected_bytes"])}

    def _report_run(self, out: dict, res: dict, left: list[dict], new: list[Action], sc: dict) -> dict:
        """The result of a deleting pass: the summary counts what was really removed and its measured bytes; `left`
        are confirmed items no fresh plan lists any more, `new` what a fresh plan lists that was not confirmed."""
        results = res["results"] + left
        done = [Action(r["action"], r["path"], r["clip_id"], r["freed_bytes"], r["reason"])
                for r in results if r["outcome"] == "done"]
        out.update(res, results=results, summary=self.summary(done, self.scan() if done else sc),
                   kept=sum(r["outcome"] == "kept" for r in results),
                   not_confirmed={"items": len(new), "bytes": sum(a.bytes for a in new)})
        return out

    def _remember(self, acts: list[Action], manual: bool, root: Path) -> tuple[str, float]:
        """Keep a preview so it can be confirmed: each item's key and identity, in the order shown."""
        items, removed_first = [], set()
        for a in acts:
            items.append({"key": self._key(a), "identity": self._identity(a, frozenset(removed_first)),
                          "public": a.public(root)})
            if a.action in FILE_ACTIONS:                   # a later folder item is checked without this file
                removed_first.add(_norm(a.path))
        pid, now = uuid.uuid4().hex, self.clock()
        with self._plans_lock:
            for k in [k for k, v in self._plans.items() if now - v["at"] > PLAN_TTL_S]:
                del self._plans[k]
            self._plans[pid] = {"at": now, "root": _norm(root), "manual": manual, "items": items}
            while len(self._plans) > PLAN_MAX:
                del self._plans[next(iter(self._plans))]
        return pid, now + PLAN_TTL_S

    def _take(self, plan_id: str) -> dict:
        """The confirmed preview, taken once: a second or simultaneous confirmation of it gets PlanError."""
        now = self.clock()
        with self._plans_lock:
            entry = self._plans.pop(plan_id, None)
            if entry is None:
                if plan_id in self._used:
                    raise PlanError("plan_used", "This cleanup was already run. Preview again to see what is left.")
                raise PlanError("plan_unknown", "This preview is no longer known (the app may have restarted). "
                                                "Preview again, then confirm.")
            if now - entry["at"] > PLAN_TTL_S:
                raise PlanError("plan_expired", "This preview is too old to confirm. Preview again, then confirm.")
            self._used[plan_id] = now
            while len(self._used) > 64:
                del self._used[next(iter(self._used))]
        return entry

    def _run_confirmed(self, plan_id: str) -> dict:
        entry = self._take(plan_id)
        with self._run_lock:
            if entry["manual"]:
                self.adopt_folders()
            sc = self.scan()
            root = sc["cfg"]["dir"]
            if _norm(root) != entry["root"]:
                raise PlanError("plan_changed", "The storage folder changed since the preview. Preview again.")
            fresh = {self._key(a): a for a in self.plan(sc, manual=entry["manual"])}
            confirmed = {tuple(i["key"]) for i in entry["items"]}
            run, left = [], []
            for i in entry["items"]:
                a = fresh.get(tuple(i["key"]))
                if a is None:
                    pub = i["public"]                  # say so when a file of someone's arrived since the preview
                    why = self._foreign(pub.get("clip_id"), root / pub["path"]) if pub.get("clip_id") else ""
                    left.append({**pub, "outcome": "kept", "freed_bytes": 0,
                                 "why": why or "it is no longer eligible"})
                else:
                    run.append(a)
            res = self.execute(run, expect={tuple(i["key"]): i["identity"] for i in entry["items"]})
            out = {"dry_run": False, "plan_id": plan_id, "actions": [a.public(root) for a in run],
                   "would_free_bytes": sum(a.bytes for a in run)}
            return self._report_run(out, res, left, [a for k, a in fresh.items() if k not in confirmed], sc)

    def cleanup(self, dry_run: bool = True, manual: bool = False, plan_id: str | None = None) -> dict:
        """dry_run: plan only, and remember the plan under `plan_id` so it can be confirmed. Not a dry run with a
        `plan_id`: run what that preview listed and nothing else. Not a dry run without one: only the timer's own
        pass (manual false) plans and runs at once; a manual one is refused with PlanError("plan_required") before
        anything is scanned or deleted, so every deletion the user asks for names the preview it confirms."""
        if plan_id is not None and not dry_run:
            return self._run_confirmed(plan_id)
        if manual and not dry_run:
            raise PlanError("plan_required", "Preview required: nothing was deleted. Preview the cleanup first, "
                                             "then confirm that preview.")
        with contextlib.nullcontext() if dry_run else self._run_lock:
            if manual or "expire_unposted" in self.config()["rules"]:   # clips that never reached posting: untracked
                self.adopt_folders()
            sc = self.scan()
            acts, held = self._plan(sc, manual=manual)
            root = sc["cfg"]["dir"]
            out = {"dry_run": dry_run, "actions": [a.public(root) for a in acts], "held": held,
                   "summary": self.summary(acts, sc), "would_free_bytes": sum(a.bytes for a in acts)}
            if dry_run:
                out["plan_id"], out["expires_at"] = self._remember(acts, manual, root)
                return out
            return self._report_run(out, self.execute(acts), [], [], sc)

    def cycle(self) -> dict:
        self.reconcile()
        out = self.cleanup(dry_run=False)
        self.checked_at = self.clock()
        return out

    def _automatic(self, sc: dict) -> dict:
        """What the page says about the timer: when it last looked, when files were last removed (by the timer or
        a press), and when the next clip's time is up under the ticked rules."""
        cfg, now = sc["cfg"], self.clock()
        due = [u["posted_at"] + cfg["retention_days"] * 86400 if u["posted_at"] is not None
               else u["made"] + UNPOSTED_KEEP_H * 3600
               for u in sc["units"] if not u.get("shared", True) and not u.get("busy", True)
               and ("expire_posted" if u["posted_at"] is not None else "expire_unposted") in cfg["rules"]]
        try:
            last = self.ctx.db.execute(                # `at` exists only where this app deleted the files itself
                "SELECT max(json_extract(trigger, '$.media_removed.at')) FROM monitor_clips").fetchone()[0]
        except sqlite3.OperationalError:
            last = None
        ahead = [d for d in due if d > now]
        return {"every_s": CYCLE_S, "checked_at": self.checked_at, "last_removed_at": last,
                "next_due_at": min(ahead, default=None), "waiting": len(ahead)}

    # --- backpressure ---
    def admit_clip(self, active_clips: int = 0, extra: int = 0) -> tuple[bool, str | None]:
        """Same order as the original: low free space, paused captures, over the cap, too many active clips.
        Free space, the pause and the settings are read now; the folder total is the last scan's (every minute):
        walking the whole media folder on each chat trigger blocked the event loop. A missing or late total
        (the pass failing before its scan) admits nothing until a scan succeeds again; nothing is deleted.
        extra: bytes a clip in progress is about to add (a payoff tail), counted against free space and the cap."""
        cfg = self.config()
        try:
            free = self._free(cfg["dir"])
        except OSError:
            free = 0
        if free - extra < cfg["lo"]:
            return False, "low free disk space"
        if self.captures_paused:
            return False, "recording paused for disk space"
        if self.last_total is None or self.clock() - self.last_scan_at > TOTAL_STALE_S:
            return False, "storage use has not been measured recently; new clips wait for the next measurement"
        if self.last_total > cfg["cap_bytes"]:
            return False, "storage cap reached; posted clips are cleaned automatically, unposted ones are kept"
        if self.last_total + extra > cfg["cap_bytes"]:
            return False, "a payoff tail would cross the storage cap"
        if active_clips >= cfg["max_active"]:
            return False, "too many clips in progress"
        return True, None

    def health(self, sc: dict | None = None, active_clips: int = 0) -> dict:
        sc = sc or self.scan()
        cfg, reasons, state = sc["cfg"], [], "healthy"
        if sc["free"] < cfg["crit"]:
            state, reasons = "degraded", ["free disk space is critically low"]
        elif self.captures_paused:
            state, reasons = "degraded", ["recording paused for disk space"]
        else:
            if sc["free"] < cfg["lo"]:
                reasons.append("free disk space is low")
            if sc["total"] > cfg["cap_bytes"]:
                reasons.append("storage cap reached")
            if active_clips >= cfg["max_active"]:
                reasons.append("too many clips in progress")
            if reasons:
                state = "backpressure"
        return {"state": state, "reasons": reasons}

    def enforce_producers(self) -> bool | None:
        """Pause below critical free space, resume at the low mark. Returns the new paused flag on change."""
        cfg = self.config()
        cfg["dir"].mkdir(parents=True, exist_ok=True)
        try:
            free = self._free(cfg["dir"])
        except OSError:
            free = 0
        if not self.captures_paused and free < cfg["crit"]:
            self.captures_paused = True
            return True
        if self.captures_paused and free >= cfg["lo"]:
            self.captures_paused = False
            return False
        return None

    def report(self) -> dict:
        sc = self.scan()
        cfg = sc["cfg"]
        other = max(0, sc["total"] - sc["kept_bytes"] - sc["trash_bytes"] - sc["temp_bytes"])
        return {
            "dir": str(cfg["dir"]), "configured_dir": str(self.ctx.settings.get("storage.dir") or self.ctx.paths.media),
            "usage_bytes": sc["total"], "cap_bytes": cfg["cap_bytes"],
            "free_bytes": sc["free"], "over_cap": sc["total"] > cfg["cap_bytes"],
            "breakdown": {"clips": sc["kept_bytes"], "trash": sc["trash_bytes"], "temporary": sc["temp_bytes"],
                          "other": other},
            "protected_bytes": sc["protected_bytes"],
            "kept_posted_bytes": max(0, sc["kept_bytes"] - sc["protected_bytes"]), "automatic": self._automatic(sc),
            "retry_reserved_bytes": self.retry_reserved(),   # finished videos kept for a sender's quota retry
            "retry_reserve_bytes": self.retry_budget(), "retry_keep_hours": RETRY_KEEP_H,
            "retention_days": cfg["retention_days"], "clean_first": cfg["clean_first"],
            "rules": sorted(cfg["rules"]), "health": self.health(sc),
            "next_cleanup": [a.public(cfg["dir"]) for a in self.plan(sc)][:20],
        }


class CleanupBody(BaseModel):
    dry_run: bool = True
    plan_id: str | None = None      # with dry_run false: run only what this preview listed


class MaintenanceService:
    name = "maintenance"

    def __init__(self, clock=time.time, free_fn=None):
        self.clock, self.free_fn = clock, free_fn
        self.m: Maintenance | None = None
        self.ctx: AppContext | None = None
        self._task: asyncio.Task | None = None
        self._unsub: list = []
        self._last_state = "healthy"
        self.router = APIRouter(prefix="/api/storage")
        self.router.get("")(self.get_storage)
        self.router.post("/cleanup")(self.post_cleanup)

    async def start(self, ctx: AppContext) -> None:
        self.ctx = ctx
        self.m = Maintenance(ctx, self.clock, self.free_fn)
        self._unsub = [
            ctx.bus.subscribe("edit.clip_ready", self._clip_ready),
            ctx.bus.subscribe("publish.delivery", lambda _t, p: self.m.record_delivery(p)),
        ]
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        for u in self._unsub:
            u()
        if self._task:
            self._task.cancel()

    def _clip_ready(self, _topic, p) -> None:
        if p.get("path") is not None and p.get("clip_id") is not None:
            self.m.record_clip(p["clip_id"], p["path"])

    def tick(self) -> dict:
        """One housekeeping pass: producers, cleanup, then tell the user when the state worsens."""
        self.m.enforce_producers()
        try:
            result = self.m.cycle()
        except Exception:
            self.m.scan()          # new clips are admitted on the last measurement: a failing cleanup keeps it fresh
            raise
        state = self.m.health()
        if state["state"] != self._last_state:
            if state["state"] != "healthy":
                self.ctx.notify("Disk space", "; ".join(state["reasons"]).capitalize() + ".")
            self._last_state = state["state"]
        return result

    async def _loop(self) -> None:
        while True:
            try:
                await asyncio.to_thread(self.tick)
            except Exception:
                log.exception("storage cleanup pass failed")
            await asyncio.sleep(CYCLE_S)

    def status(self) -> dict:
        return {"state": self._last_state, "paused": bool(self.m and self.m.captures_paused)}

    def get_storage(self) -> dict:
        return self.m.report()

    def post_cleanup(self, body: CleanupBody) -> dict:
        """A press of the button, not the timer. A deleting request must confirm a preview by its plan_id: without
        one (an older page, a script) it is refused with 409 "plan_required", and an unknown, expired, used or
        changed one is refused (409) too; nothing is deleted in either case."""
        try:
            return self.m.cleanup(dry_run=body.dry_run, manual=True, plan_id=body.plan_id)
        except PlanError as e:
            raise HTTPException(409, {"message": str(e), "code": e.code}) from None
