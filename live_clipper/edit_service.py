"""Edit subsystem: the engine object the media code expects, and the HTTP API for presets, clips, clip media
and operator re-renders.

The media modules (clipper, postprocess, render, captions) keep the original design's `engine` duck type:
`store`, `settings`, `clip_dir`, `render_lock`, `emit`, `publisher`, ... `EditEngine` provides it on top of
the app context; `for_clip()` gives a view whose `settings` come from that clip's effective preset values.
Clips live in the shared pipeline store (`live_clipper.store.Store`); `selection` (live_clipper.pipeline)
decides which finished clips are handed to publishing.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Body, HTTPException
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import ValidationError

from . import drain
from . import presets as P
from .pipeline import Selection
from .presets import EditSettings, PresetStore
from .store import Store

log = logging.getLogger(__name__)
LANGS = ("en", "es")


class _Publisher:
    """publisher.on_language_ready(clip_id, lang) is called when a final is ready: publish edit.clip_ready."""

    def __init__(self, engine: EditEngine):
        self.e = engine

    def on_language_ready(self, clip_id: int, lang: str, force: bool = False) -> bool:
        """Hand a ready final to publishing when selection qualifies it (force: an explicit user publish)."""
        with self.e.review_lock:
            return self._handoff(clip_id, lang, force)

    def _handoff(self, clip_id: int, lang: str, force: bool) -> bool:
        from . import subtitle_review

        c = self.e.store.clip(clip_id)
        name = ((c or {}).get("files", {}).get("final") or {}).get(lang)
        if not c or not name or self.e.bus is None or c["trigger"].get("media_removed"):
            return False
        if ((c["trigger"].get("review") or {}).get("gameplay") or {}).get("state") == "rejected":
            return False
        from .render import size_for

        sel, extra = self.e.selection, {}
        # the selection gate records the subtitle hold itself; a forced publish, or one without selection, is
        # refused here: nothing is handed over before the subtitles are checked
        if (force or sel is None) and subtitle_review.pending(c):
            return False
        from . import framing_review

        if (force or sel is None) and framing_review.pending(c, lang):  # likewise: unconfirmed camera split
            return False
        if sel is not None:
            res = None
            if not force:
                d = sel.gate(clip_id, lang)
                if d["decision"] != "qualified":
                    return False
                res = d["result"]
            extra = sel.publish_fields(c, lang, res)
        w, h = size_for(self.e.for_clip(c).settings.final_height)
        trig = c.get("trigger") or {}
        title = ((c["captions"] or {}).get(lang) or {}).get("title") or c.get("title") or ""
        self.e.bus.publish(
            "edit.clip_ready",
            {
                "clip_id": clip_id,
                "channel_id": c["channel_id"],
                "path": str(self.e.clip_dir(clip_id) / name),
                "language": lang,
                "source_lang": c.get("source_lang"),
                "title": title,
                "description": trig.get("description") or title,
                "hashtags": trig.get("hashtags") or [],
                "duration_s": float(c["files"].get("duration") or 0),
                "width": w,
                "height": h,
                "format_id": trig.get("format_id"),
                "preset_id": c.get("preset_id"),
                **extra,
            },
        )
        return True


class _ClipEngine:
    """A per-clip view of the engine: own `settings`, everything else (store, locks, captioner) shared."""

    def __init__(self, base: EditEngine, settings: EditSettings):
        object.__setattr__(self, "_base", base)
        object.__setattr__(self, "settings", settings)

    def __getattr__(self, k):
        return getattr(self._base, k)

    def __setattr__(self, k, v):  # e.g. postprocess caches engine.captioner: keep it shared
        setattr(self._base, k, v)


class _MediaSlots(asyncio.Semaphore):
    """The bounded media jobs (final encodes, editorial checks); knows which tasks are only queued for one."""

    def __init__(self, n: int):
        super().__init__(n)
        self.queued: set = set()

    async def acquire(self) -> bool:
        task = asyncio.current_task()
        self.queued.add(task)
        try:
            return await super().acquire()
        finally:
            self.queued.discard(task)


class _NoKV:
    def get(self, key, default=None):
        return default


class EditEngine:
    def __init__(self, paths, db, settings_kv=None, bus=None, max_media_jobs: int = 2, *, store=None,
                 clips_dir=None, models_dir=None):
        self.paths, self.kv, self.bus = paths, settings_kv or _NoKV(), bus
        self.store = store or Store(db)
        self.presets = PresetStore(self.store.db)
        media = self.kv.get("storage.dir") or (paths.media if paths else None)
        self.clips_dir = Path(clips_dir or Path(media) / "clips")
        self.models_dir = Path(models_dir or Path(paths.root) / "models")
        self.selection = Selection(self.store.db, self.store, bus)
        self.captioner = None
        self._captioner_lock = threading.Lock()
        self.early_asr: dict = {}
        self.asr_pool = ThreadPoolExecutor(1, thread_name_prefix="live-clipper-asr")
        self.cold = None
        self._slots = _MediaSlots(max_media_jobs)  # bounded concurrent final encodes
        self.maintenance = self
        self.review_lock = threading.RLock()  # serialize a completed final's handoff with an operator review
        self.publisher = _Publisher(self)
        self._locks: dict[int, asyncio.Lock] = {}
        self.clip_tasks: dict[int, asyncio.Task] = {}
        self.framing_tasks: dict[int, asyncio.Task] = {}   # private framing previews (live_clipper.framing)
        self.repair_tasks: dict[tuple[int, str], asyncio.Task] = {}   # live_clipper.layout_repair
        self.repair_slot = asyncio.Semaphore(1)                         # one repair renders at a time
        self.repair_sweep: asyncio.Task | None = None                   # layout_repair.wake
        drain.track("renders", lambda: len(set(self.clip_tasks) | set(self.framing_tasks))
                    + self.repair_slot.locked())
        self.repair_enrolled: dict | None = None                        # channel -> enrolling preset
        self.repair_wanted: tuple[set, set] = (set(), set())            # channels, presets to sweep

    # ---- duck type used by the media code ---------------------------------------------------------------
    def media_slot(self):
        return self._slots

    def queued_for_media(self) -> set:
        """Tasks waiting for a media slot: their footage is saved and they use no processor time meanwhile."""
        return self._slots.queued

    def clip_dir(self, clip_id: int) -> Path:
        return self.clips_dir / str(clip_id)

    def render_lock(self, clip_id: int) -> asyncio.Lock:
        return self._locks.setdefault(clip_id, asyncio.Lock())

    def emit(self, kind: str, payload: dict) -> None:
        if self.bus is not None:
            self.bus.publish(f"edit.{kind}", payload)

    def asr_settings(self) -> dict:
        return {
            "model": self.kv.get("asr.model", "small"),
            "device": self.kv.get("asr.device", "auto"),
            "compute_type": self.kv.get("asr.compute_type"),
        }

    def values_for(
        self, clip: dict | None = None, preset_id: str | None = None, overrides: dict | None = None
    ) -> dict:
        """Effective values: preset (clip's, else default) <- clip overrides <- extra overrides."""
        pid = preset_id or (clip or {}).get("preset_id") or P.DEFAULT_ID
        base = self.presets.get(pid) or self.presets.get(P.DEFAULT_ID) or P.shipped()
        return P.merge(P.merge(base, (clip or {}).get("overrides")), overrides)

    def settings_for(self, values: dict) -> EditSettings:
        return EditSettings(values, self.models_dir, self.asr_settings())

    @property
    def settings(self) -> EditSettings:
        return self.settings_for(self.values_for())

    def for_clip(self, clip, preset_id: str | None = None, overrides: dict | None = None) -> _ClipEngine:
        clip = self.store.clip(clip) if isinstance(clip, int) else clip
        return _ClipEngine(self, self.settings_for(self.values_for(clip, preset_id, overrides)))

    def busy(self, clip_id: int) -> bool:
        repairs = [t for (cid, _lang), t in self.repair_tasks.items() if cid == clip_id]
        return any(t is not None and not t.done()
                   for t in (self.clip_tasks.get(clip_id), self.framing_tasks.get(clip_id), *repairs))

    def spawn(self, clip_id: int, coro) -> asyncio.Task:
        t = asyncio.get_running_loop().create_task(coro)
        self.clip_tasks[clip_id] = t
        t.add_done_callback(
            lambda _t: self.clip_tasks.pop(clip_id, None) if self.clip_tasks.get(clip_id) is _t else None
        )
        return t

    # ---- the live cut path (port of the original Engine._process) -------------------------------------
    def create_clip(
        self,
        channel_id: int,
        window_start: float,
        window_end: float,
        action_time: float,
        *,
        kind: str = "chat_spike",
        trigger: dict | None = None,
        layout: dict | None = None,
        preset_id: str = P.DEFAULT_ID,
        overrides: dict | None = None,
        dedupe_key: str | None = None,
        delay: float | None = None,
    ) -> int | None:
        """A new clip row (None: the dedupe key exists); layout = the channel's own layout, else the preset's
        (see new_clip_layout). The dedupe key defaults to the original `<channel>:<kind>:<action second>`."""
        s = self.settings_for(self.values_for(None, preset_id, overrides))
        return self.store.create_clip(
            channel_id,
            dedupe_key or f"{channel_id}:{kind}:{int(action_time)}",
            kind,
            trigger or {},
            delay=delay,
            window_start=window_start,
            window_end=window_end,
            action_time=action_time,
            layout=s.new_clip_layout(layout),
            preset_id=preset_id,
            overrides=overrides or {},
        )

    async def process(
        self, buffers, channel_id: int, clip_id: int, start: float, end: float, action: float | None = None,
        room=None,
    ) -> None:
        """Cut [start, end] from the rolling buffer (preview, audio, source), then captions and finals.
        room: see post_cut (without it a clip never gets a payoff tail)."""
        from .clipper import cut_clip

        d = self.clip_dir(clip_id)
        eng = self.for_clip(clip_id)
        s = eng.settings
        try:
            self.store.update("clips", clip_id, status="cutting")
            prog: dict = {}

            def on_event(k: str, ts: float) -> None:
                if k in ("fed_until", "clip_start", "trim_in"):
                    prog[k] = ts
                    if k == "clip_start":
                        asyncio.get_running_loop().create_task(self._early_asr(eng, clip_id, d, prog))
                else:
                    self.store.mark(clip_id, k, ts)

            res = await cut_clip(
                buffers,
                channel_id,
                clip_id,
                start,
                end,
                d,
                layout=(self.store.clip(clip_id) or {}).get("layout") or {},
                out_h=s.preview_height,
                preset=s.x264_preset,
                crf=s.preview_crf,
                on_event=on_event,
                prefer=action,
                fps=s.output_fps,
            )
            if not res.ok:
                self._fail(clip_id, res.error or "cut failed")
                self.store.log(f"clip {clip_id} cut failed: {res.error[:200]}", "error", channel_id, clip_id)
                return
            self.store.mark(clip_id, "preview", res.done_at)
            if res.layout is not None:  # the auto decision, reused by every later render
                self.store.update("clips", clip_id, layout=res.layout)
            self.store.update(
                "clips",
                clip_id,
                status="preview_ready",
                window_start=res.start,
                window_end=res.end,
                epoch=res.epoch,
                truncated=res.truncated,
                files={
                    **res.files,
                    "source_t0": res.source_t0,
                    "trim_in": res.trim_in,
                    "duration": res.duration,
                    "source_end": res.source_end,
                },
            )
            self.store.log(
                f"clip {clip_id} playable ({res.duration:.1f}s, encode tail {res.encode_tail_s:.2f}s)"
                + (f" truncated: {res.truncated}" if res.truncated else ""),
                channel_id=channel_id,
                clip_id=clip_id,
            )
            self.emit("clip", {"id": clip_id})
            from .postprocess import post_cut

            await post_cut(eng, clip_id, buffers, room)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.store.log(
                f"clip {clip_id} failed: {traceback.format_exc()[-600:]}", "error", clip_id=clip_id
            )
            self._fail(clip_id, f"{type(e).__name__}: {e}")

    async def resume(self, clip_id: int) -> None:
        """Post-cut work of a clip whose cut finished before a restart (captions, title, finals)."""
        from .postprocess import post_cut

        try:
            await post_cut(self.for_clip(clip_id), clip_id)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.store.log(
                f"clip {clip_id} failed: {traceback.format_exc()[-600:]}", "error", clip_id=clip_id
            )
            self._fail(clip_id, f"{type(e).__name__}: {e}")

    def publish(self, clip_id: int, lang: str | None = None) -> list[str]:
        """The user's explicit publish of ready finals, whatever the selection decided."""
        c = self.store.clip(clip_id) or {}
        langs = [lang] if lang else list((c.get("files") or {}).get("final") or {})
        return [lg for lg in langs if self.publisher.on_language_ready(clip_id, lg, force=True)]

    async def _early_asr(self, eng, clip_id: int, d: Path, prog: dict) -> None:
        from .postprocess import early_transcribe

        try:
            await early_transcribe(eng, clip_id, d, prog)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.early_asr.pop(clip_id, None)
            self.store.log(f"clip {clip_id}: early transcription skipped: {e}", "warn", clip_id=clip_id)

    def _fail(self, clip_id: int, error: str) -> None:
        """Failed clips keep their row (for the operator) but free their media."""
        self.store.update("clips", clip_id, status="failed", error=error[:500])
        self.early_asr.pop(clip_id, None)
        shutil.rmtree(self.clip_dir(clip_id), ignore_errors=True)

    # ---- operator re-render / edit ----------------------------------------------------------------------
    async def rerender(
        self, clip_id: int, edit: dict | None, preset_id: str | None, overrides: dict | None, lang: str | None
    ) -> None:
        """The original edit path (transactional apply_edit) plus preset changes and on-request finals."""
        from . import postprocess

        clip = self.store.clip(clip_id)
        merged = P.merge(clip.get("overrides") or {}, overrides)
        eng = self.for_clip({**clip, "overrides": merged}, preset_id)
        self.store.merge_json("clips", clip_id, "files", {"editing": True})
        try:
            if preset_id is not None or overrides is not None:
                # the choice is stored first: what gets published (edit.clip_ready) describes these renders
                self.store.update(
                    "clips",
                    clip_id,
                    **({"preset_id": preset_id} if preset_id else {}),
                    **({"overrides": merged} if overrides is not None else {}),
                )
            if edit:
                await postprocess.apply_edit(eng, clip_id, **edit)
            if preset_id is not None or overrides is not None:
                if not edit or not ({"layout", "trim"} & set(edit)):
                    await postprocess.rerender_preview(eng, clip_id)
                caps = self.store.clip(clip_id)["captions"] or {}
                for lg in LANGS:
                    if (caps.get(lg) or {}).get("final_status") == "ready" and lg != lang:
                        await postprocess.render_final(eng, clip_id, lg)
            if lang:
                self.store.merge_json("clips", clip_id, "captions", {lang: {"final_status": "rendering"}})
                await postprocess.render_final(eng, clip_id, lang)
        except Exception as e:
            self.store.log(f"clip {clip_id}: edit failed: {e}", "error", clip_id=clip_id)
        finally:
            self.store.merge_json("clips", clip_id, "files", {"editing": False})
            self.emit("clip", {"id": clip_id})

    def make_approved(self, clip_id: int) -> str | None:
        """Approved, but its finished video was never made (selection held it): make it now in the clip's own
        language; the selection gate then hands it to publishing. Marked first, so a restart carries on
        (Engine._reconcile_orphan_renders). Returns the language, None when there is nothing to make."""
        c = self.store.clip(clip_id) or {}
        caps = c.get("captions") or {}
        lang = (caps.get("policy") or {}).get("render_default")
        if (not lang or c["status"] != "ready" or (c["files"] or {}).get("final")
                or (caps.get(lang) or {}).get("status") not in ("ready", "no_speech", "no_audio")):
            return None
        self.store.merge_json("clips", clip_id, "captions", {lang: {"final_status": "rendering"}})
        if not drain.active():                     # closing for an update: the next start makes it
            self.spawn(clip_id, self._make_final(clip_id, lang, self.clip_tasks.get(clip_id)))
        return lang

    async def _make_final(self, clip_id: int, lang: str, running: asyncio.Task | None) -> None:
        if running is not None:
            await asyncio.wait([running])
        c = self.store.clip(clip_id) or {}
        review = ((c.get("trigger") or {}).get("review") or {}).get("gameplay") or {}
        if review.get("state") != "rejected" and not ((c.get("files") or {}).get("final") or {}).get(lang):
            await self.rerender(clip_id, None, None, None, lang)

    def recover(self) -> None:
        """Startup: finish or roll back edits interrupted by a crash (postprocess.recover_edit)."""
        from .postprocess import recover_edit

        for c in self.store.clips(limit=1_000_000):
            if (c["files"] or {}).get("editing") or (self.clip_dir(c["id"]) / ".edit").exists():
                recover_edit(self, c["id"])

    def asr_status(self) -> dict:
        a = self.asr_settings()
        root = self.models_dir / "whisper"
        have = importlib.util.find_spec("faster_whisper") is not None
        cached = root.is_dir() and any(a["model"] in p.name for p in root.iterdir())
        return {
            "available": have,
            "model": a["model"],
            "device": a["device"],
            "compute_type": a["compute_type"],
            "model_downloaded": cached,
            "download_root": str(root),
            "detail": ("ready" if cached else "the model downloads on the first clip with audio")
            if have
            else "faster-whisper is not installed: clips get no captions",
        }


MEDIA_TYPES = {".mp4": "video/mp4", ".jpg": "image/jpeg"}


STALE = "this changed since the page was loaded; load the clip again and answer what it shows now"
AREA_HELP = ("box must be left, top, width and height as shares of the picture (0 to 1), at least 0.04 wide "
             "and high, inside the picture")
DRAINING = "the app is finishing its work for an update; try again in a few minutes"


class EditService:
    name = "edit"

    def __init__(self):
        self.engine: EditEngine | None = None
        self._still: tuple = ()                      # (what it shows, JPEG): the last avatar preview made
        self.ctx = None   # set by start(); a test or tool may attach an engine without one
        self.router = self._router()

    def _heartbeat(self) -> dict | None:
        """The companion sender's last report, or None before the service has its app context."""
        from .publish.social import Social
        return Social(self.ctx).read()[1] if self.ctx is not None else None

    async def start(self, ctx) -> None:
        ff = ctx.settings.get("ffmpeg_path")
        if ff:  # a folder or the ffmpeg binary itself
            folder = str(Path(ff).parent if Path(ff).is_file() else Path(ff))
            os.environ["PATH"] = folder + os.pathsep + os.environ.get("PATH", "")
        self.ctx = ctx
        self.engine = EditEngine(ctx.paths, ctx.db, ctx.settings, ctx.bus)
        self.engine.presets.seed()
        self.engine.recover()
        from . import layout_repair

        self.engine.repair_enrolled = layout_repair.enrolled(self.engine)   # a change sweeps what it alters

        async def wake(_topic, payload):  # a coroutine: the bus runs it on the loop, also from a sync route
            layout_repair.wake(self.engine, set((payload or {}).get("presets") or ()))

        self._unsub = [ctx.bus.subscribe(t, wake) for t in ("edit.presets_changed", "select.formats_changed")]

    async def stop(self) -> None:
        if not self.engine:
            return
        for u in getattr(self, "_unsub", []):
            u()
        for t in [*self.engine.clip_tasks.values(), *self.engine.framing_tasks.values(),
                  *self.engine.repair_tasks.values(), self.engine.repair_sweep]:
            if t is not None:
                t.cancel()
        self.engine.asr_pool.shutdown(wait=False, cancel_futures=True)

    def status(self) -> dict:
        if not self.engine:
            return {"running": False}
        return {
            "running": True,
            "rendering": sorted(set(self.engine.clip_tasks) | set(self.engine.framing_tasks)),
            "asr": self.engine.asr_status(),
            "ffmpeg": shutil.which("ffmpeg"),
        }

    # ---- HTTP -----------------------------------------------------------------------------------------
    def _e(self) -> EditEngine:
        if self.engine is None:
            raise HTTPException(503, "the edit service is not started")
        return self.engine

    def _clip(self, cid: int) -> dict:
        c = self._e().store.clip(cid)
        if not c:
            raise HTTPException(404, "clip not found")
        return c

    def _usable(self, cid: int) -> dict:
        """The clip, for an action that needs its files. A page left open can still offer the action after a
        cleanup removed them."""
        c = self._clip(cid)
        if c["status"] == "expired" or (c.get("trigger") or {}).get("media_removed"):
            raise HTTPException(409, "This clip's files were removed from this computer, so it cannot be "
                                     "rendered or posted. The record of where it was posted is kept.")
        return c

    def _router(self) -> APIRouter:
        r = APIRouter()

        def presets() -> PresetStore:
            return self._e().presets

        def changed(doc, before: dict | None = None):
            """A saved preset whose pinned split or presence reference is new or changed may enroll channels:
            their held clips get their layout repair (layout_repair.wake). Other edits wake nothing."""
            from .layout_repair import enrolling

            ids = [d["id"] for d in (doc if isinstance(doc, list) else [doc])
                   if (now := enrolling((presets().get(d["id"]) or {}).get("layout")))
                   and now != enrolling((before or {}).get("layout"))]
            if ids:
                self._e().emit("presets_changed", {"presets": ids})
            return doc

        def bad(e: ValidationError):
            return HTTPException(400, {"code": "invalid", "errors": json.loads(e.json(include_url=False))})

        @r.get("/api/presets")
        def list_presets():
            return presets().list()

        @r.get("/api/presets/schema")
        def preset_schema():
            return P.Preset.model_json_schema()

        @r.get("/api/presets/{pid}")
        def get_preset(pid: str):
            return presets().get(pid) or _404("preset")

        @r.post("/api/presets", status_code=201)
        def create_preset(body: dict = Body(...)):
            try:
                return changed(presets().create(body))
            except ValidationError as e:
                raise bad(e) from None
            except KeyError:
                raise HTTPException(409, "a preset with this id exists") from None

        @r.put("/api/presets/{pid}")
        def update_preset(pid: str, body: dict = Body(...)):
            if body.get("id", pid) != pid:
                message = "This preset ID is fixed. Duplicate the preset to make a copy."
                raise HTTPException(422, {"errors": {"id": message}})
            before = presets().get(pid)
            try:
                return changed(presets().update(pid, body), before)
            except ValidationError as e:
                raise bad(e) from None
            except LookupError:
                raise HTTPException(404, "preset not found") from None

        @r.delete("/api/presets/{pid}")
        def delete_preset(pid: str):
            try:
                presets().delete(pid)
            except PermissionError as e:
                raise HTTPException(400, str(e)) from None
            except LookupError:
                raise HTTPException(404, "preset not found") from None
            return {"ok": True}

        @r.post("/api/presets/{pid}/duplicate", status_code=201)
        def duplicate_preset(pid: str, body: dict = Body(default={})):
            try:
                return changed(presets().duplicate(pid, (body or {}).get("name")))
            except LookupError:
                raise HTTPException(404, "preset not found") from None
            except ValidationError as e:
                raise bad(e) from None

        @r.post("/api/presets/{pid}/reset")
        def reset_preset(pid: str):
            before = presets().get(pid)
            try:
                return changed(presets().reset(pid), before)
            except PermissionError as e:
                raise HTTPException(400, str(e)) from None

        @r.get("/api/presets/{pid}/export")
        def export_preset(pid: str):
            d = presets().get(pid) or _404("preset")
            return JSONResponse(
                d, headers={"Content-Disposition": f'attachment; filename="{pid}.preset.json"'}
            )

        @r.post("/api/presets/import", status_code=201)
        def import_preset(body: dict | list = Body(...), replace: bool = False):
            items = body if isinstance(body, list) else [body]
            try:
                return changed([presets().import_(x, replace=replace) for x in items if isinstance(x, dict)]
                               or _400())
            except ValidationError as e:
                raise bad(e) from None

        @r.post("/api/presets/{pid}/presence")
        def capture_presence(pid: str, body: dict = Body(...)):
            """Take the presence reference of a preset's pinned split from a clip whose camera picture is on
            screen throughout (optionally only at `at`: seconds from the clip start). Clips of the preset are
            then checked for it at render (live_clipper.presence)."""
            from . import presence

            before = presets().get(pid) or _404("preset")
            lay = before.get("layout") or {}
            if lay.get("mode") != "split" or not lay.get("facecam"):
                raise HTTPException(400, "pin a split with a camera area in this preset first")
            at = body.get("at")
            if at is not None and (not isinstance(at, list) or not 1 <= len(at) <= 8 or not all(
                    isinstance(t, (int, float)) and not isinstance(t, bool) and 0 <= t <= 600 for t in at)):
                raise HTTPException(400, "at must be 1 to 8 moments in seconds from the clip start")
            try:
                c = self._usable(int(body.get("clip_id")))
            except (TypeError, ValueError):
                raise HTTPException(400, "clip_id must be a clip number") from None
            f = c.get("files") or {}
            src = self._e().clip_dir(c["id"]) / str(f.get("source") or "")
            if not f.get("source") or not src.is_file():
                raise HTTPException(409, "this clip's original is not on this computer")
            try:
                sig = presence.capture(src, float(f.get("trim_in") or 0), float(f.get("duration") or 1),
                                       lay["facecam"], at)
            except ValueError as e:
                raise HTTPException(400, str(e)) from None
            return changed(presets().update(pid, {"layout": {"presence": sig}}), before)

        @r.get("/api/clips")
        def list_clips(channel_id: int | None = None, limit: int = 50, offset: int = 0,
                       status: str | None = None):
            """Newest first. Clips whose files were removed from this computer are left out unless asked for
            with status=expired."""
            return [
                self._view(c)
                for c in self._e().store.clips(channel_id, max(1, min(limit, 500)), max(0, offset), status)
            ]

        @r.get("/api/subtitle-review")
        def subtitle_review_list():
            """Clips whose subtitles wait for a person, newest first. Reading changes nothing."""
            items = subtitle_items()
            return {"count": len(items), "items": items}

        @r.get("/api/attention")
        def attention_list():
            """What needs a person, for the Notifications bell (live_clipper.attention). Reading changes
            nothing."""
            from . import attention as AT
            from . import subtitle_review as SR
            from .logging_setup import redact
            from .publish.social import Social, seen_at

            e, now = self._e(), time.time()
            sql = ("SELECT id, provider, label, status, enabled, status_detail FROM publish_destinations "
                   "WHERE provider != 'test'")
            dests = [dict(d) for d in e.store.q(sql)]
            real = {d["id"] for d in dests}
            rows = []
            sql = ("SELECT id, clip_id, destination_id, status, last_error, updated_at "
                   "FROM publish_deliveries "
                   "WHERE status IN ('failed','needs_confirmation','uncertain','paused','held','blocked')")
            for d in e.store.q(sql):  # no age limit: an unresolved hold stays listed until it is resolved
                if d["destination_id"] not in real:
                    continue
                c = e.store.clip(d["clip_id"])
                if not c or SR.gone(c):
                    continue  # nothing left to act on
                caps = (c.get("captions") or {}).get(c.get("source_lang") or "en") or {}
                rows.append({**dict(d), "last_error": redact(d["last_error"] or ""),
                             "clip_title": caps.get("title") or c.get("title") or f"Clip {c['id']}"})
            route = None
            try:  # a read-only snapshot: Social.state()/owned() would record ownership while polling
                social = Social(self.ctx)
                if social.preference() == "metricool":
                    status, hb = social.read()
                    try:  # the private sender's claims table exists only where the sender was installed
                        waiting = e.store.q("SELECT count(*) AS n FROM local_english_claims WHERE pending=1")
                    except Exception:  # noqa: BLE001
                        waiting = []
                    alive = social._alive(hb)  # a stale heartbeat's issue is old news: it is not reporting
                    route = {"status": status, "alive": alive, "seen_at": seen_at(hb),
                             "issue": (hb or {}).get("issue") if alive else None,
                             "owned": sorted(social._registered() | social._named(hb)),
                             "posting": sorted(social._posting(hb)) if alive else [],
                             "waiting": int(waiting[0]["n"]) if waiting else 0,
                             "paused": (hb or {}).get("paused")}  # written by the sender's own pause command
            except Exception:  # noqa: BLE001 - no sender tables (a test setup): nothing to say about it
                route = None
            recent = []
            for c in e.store.q("SELECT status, json_extract(trigger, '$.topic') AS topic, "
                               "json_extract(trigger, '$.selection') AS selection, "
                               "json_extract(trigger, '$.format_id') AS format_id FROM clips "
                               "WHERE created_at > ? AND status = 'ready'", now - 24 * 3600):
                recent.append({"status": c["status"], "format_id": c["format_id"],
                               "trigger": {"topic": json.loads(c["topic"] or "{}"),
                                           "selection": json.loads(c["selection"] or "{}")}})
            names = {}
            for f in e.store.q("SELECT id, data_json FROM select_formats"):
                names[f["id"]] = (json.loads(f["data_json"] or "{}").get("name") or f["id"])
            fmts = sorted({names.get(c["format_id"], c["format_id"]) for c in recent if c["format_id"]})
            summary = AT.selection_summary(recent, 24, fmts)
            channels = []
            services = getattr(self.ctx, "services", [])
            mon = next((s for s in services if getattr(s, "name", "") == "monitor"), None)
            if mon is not None and getattr(mon, "store", None) is not None:
                try:  # the same views the Channels page shows; reading changes nothing
                    channels = [mon.channel_view(c) for c in mon.store.channels()]
                except Exception:  # noqa: BLE001 - the monitor is starting or stopped: nothing to add
                    channels = []
            framing_held = []
            from . import framing_review

            sql = ("SELECT id FROM clips WHERE status = 'ready' "
                   "AND json_extract(files, '$.final') IS NOT NULL "
                   "ORDER BY created_at DESC")  # every finished clip: a missing video record holds too
            for row in e.store.q(sql):
                c = e.store.clip(row["id"])
                why = c and not SR.gone(c) and framing_review.reason(c)
                if why and _a_person_can_unblock(c):
                    caps = (c.get("captions") or {}).get(c.get("source_lang") or "en") or {}
                    av = None
                    if (c.get("files") or {}).get("avatar"):   # a suggestion waits for an answer on its page
                        from . import avatar_find

                        av = avatar_find.view(c, e.store.channel(c["channel_id"]))
                    framing_held.append({"clip_id": c["id"], "why": why, "created_at": c.get("created_at"),
                                         "avatar": bool(av and av["state"] == "proposed"),
                                         "title": caps.get("title") or c.get("title") or f"Clip {c['id']}"})
            items = AT.build(subtitle_items(bell=True), rows, dests, route, summary, now, channels,
                             framing_held)
            return {"count": len(items), "items": items}

        def _a_person_can_unblock(c: dict) -> bool:
            """A layout or subtitle check is worth a person's time only when those checks are all that stops
            the clip: not when the selection rejected it or holds it for another reason too (a low score, an
            unclear scene). Only the bell asks less; every hold and the clip page stay as they are."""
            from . import framing_review
            from . import subtitle_review as SR

            sel = (c.get("trigger") or {}).get("selection") or {}
            d = sel.get(c.get("source_lang") or "en") or sel.get("en") or sel.get("any")
            if not isinstance(d, dict):
                return True                           # no selection record: the checks are all that is known
            if d.get("decision") == "rejected":
                return False
            fixable = {SR.HOLD, framing_review.reason(c)}
            return d.get("decision") == "qualified" or all(r in fixable for r in d.get("reasons") or [])

        def subtitle_items(bell: bool = False):
            from . import subtitle_review as SR

            e, items = self._e(), []
            sql = ("SELECT id FROM clips WHERE json_array_length(captions, '$.asr.timing_review') > 0 "
                   "OR json_array_length(captions, '$.en.fit.unfit') > 0 "
                   "OR json_array_length(captions, '$.es.fit.unfit') > 0 ORDER BY created_at DESC")
            for row in e.store.q(sql):
                c = e.store.clip(row["id"])
                if not c or SR.gone(c) or not SR.pending(c) or (bell and not _a_person_can_unblock(c)):
                    continue
                ch = e.store.channel(c["channel_id"]) or {}
                caps = (c.get("captions") or {}).get(c.get("source_lang") or "en") or {}
                title = caps.get("title") or c.get("title") or f"Clip {c['id']}"
                items.append({"clip_id": c["id"], "title": title,
                              "channel": ch.get("name") or "", "created_at": c.get("created_at"),
                              "findings": SR.shown(c),
                              "has_video": bool((c.get("files") or {}).get("final")),
                              "link": f"#/clips/{c['id']}"})
            return items

        @r.post("/api/clips/{cid}/subtitle-review/checked")
        def subtitle_review_checked(cid: int, body: dict = Body(default={})):
            """A person checked the subtitles of the version they saw (body.token from the clip page).
            The clip then goes back through the usual selection rules; nothing is posted by this, and
            held deliveries still wait for Post."""
            from . import subtitle_review as SR

            e = self._e()
            self._usable(cid)
            d = e.clip_dir(cid)

            def files_ok(clip):
                return all((d / n).is_file() for n in ((clip.get("files") or {}).get("final") or {}).values())

            if why := SR.mark_checked(e.store, cid, str((body or {}).get("token") or ""), files_ok):
                raise HTTPException(409, why)
            if e.publisher:
                for lg in (e.store.clip(cid).get("files") or {}).get("final") or {}:
                    e.publisher.on_language_ready(cid, lg)
            e.emit("clip", {"id": cid})
            return {"checked": True}

        @r.post("/api/clips/{cid}/talk-review/checked")
        def talk_review_checked(cid: int, body: dict = Body(default={})):
            """A person checked the talking-layout video they saw (body: lang, token from the clip page). The
            clip then goes back through the usual selection rules; nothing is posted by this, and held
            deliveries still wait for Post."""
            from . import talk_review as TR

            e = self._e()
            self._usable(cid)
            d = e.clip_dir(cid)
            lang = str((body or {}).get("lang") or "")

            def files_ok(clip):
                name = ((clip.get("files") or {}).get("final") or {}).get(lang)
                return bool(name) and (d / name).is_file()

            if why := TR.mark_checked(e.store, cid, lang, str((body or {}).get("token") or ""), files_ok):
                raise HTTPException(409, why)
            if e.publisher:
                e.publisher.on_language_ready(cid, lang)
            e.emit("clip", {"id": cid})
            return {"checked": True}

        @r.get("/api/clips/{cid}")
        def get_clip(cid: int):
            c = self._clip(cid)
            v = {**self._view(c), "page": self._page(cid)}
            d = self._e().clip_dir(cid)
            v["srt"] = {
                lg: (d / x["srt"]).read_text(encoding="utf-8")
                for lg, x in (c["captions"] or {}).items()
                if isinstance(x, dict) and x.get("srt") and (d / x["srt"]).is_file()
            }
            v["values"] = self._e().values_for(c)
            from . import talk_review

            v["talk_review"] = talk_review.view(cid, c)
            from . import avatar_find

            ch = self._e().store.channel(c["channel_id"]) if c.get("channel_id") else None
            v["avatar"] = avatar_find.view(c, ch)
            return v

        @r.get("/api/clips/{cid}/trail")
        def clip_trail(cid: int):
            """What happened to this clip, from what is stored (live_clipper.clip_trail). Reading changes
            nothing."""
            from .clip_trail import trail
            from .logging_setup import redact
            from .publish.social import clip_receipts

            c, store = self._clip(cid), self._e().store
            try:
                ds = store.q("SELECT d.id, d.destination_id, t.provider, t.label, d.language, d.status, "
                             "d.attempts, d.last_error, d.next_attempt_at, d.history, d.provider_url, "
                             "d.public_at "
                             "FROM publish_deliveries d JOIN publish_destinations t "
                             "ON t.id = d.destination_id "
                             "WHERE d.clip_id = ? AND t.provider != 'test' ORDER BY d.id", cid)
            except Exception:  # noqa: BLE001 - publishing not set up: no deliveries
                ds = []
            for d in ds:
                d["last_error"] = redact(d["last_error"] or "")
            try:  # the outside sender's table exists only where that sender was installed
                cl = store.q("SELECT * FROM local_english_claims WHERE clip_id = ?", cid)
            except Exception:  # noqa: BLE001
                cl = []
            keep = ("owner", "network", "pending", "occupies", "post_time", "state", "status", "reason")
            rc = clip_receipts(self._heartbeat(), cid)  # read-only, from the folder the sender names
            return trail(c, ds, [{k: r[k] for k in keep if k in r} for r in cl], time.time(), rc)

        @r.get("/api/clips/{cid}/media/{kind}")
        async def clip_media(
            cid: int, kind: Literal["preview", "final", "thumbnail"], lang: str | None = None
        ):
            from .postprocess import EditError, contained

            c = self._clip(cid)
            d = self._e().clip_dir(cid)
            f = c["files"] or {}
            if kind == "preview":
                name = f.get("preview")
            elif kind == "final":
                finals = f.get("final") or {}
                name = finals.get(lang or c.get("source_lang") or "") or (
                    None if lang else next(iter(finals.values()), None)
                )
            else:
                name = await asyncio.to_thread(_thumbnail, d, f)
            try:
                p = contained(d, name) if name else None
            except EditError:
                p = None
            if p is None or not p.is_file():
                raise HTTPException(404, f"no {kind} for this clip")
            return FileResponse(p, media_type=MEDIA_TYPES.get(p.suffix, "application/octet-stream"))

        # automatic framing: private previews in the clip's framing/ folder, never used for posting
        @r.get("/api/clips/{cid}/framing")
        def clip_framing(cid: int):
            from . import framing

            c = self._clip(cid)
            return framing.state(self._e().for_clip(c), c)

        @r.post("/api/clips/{cid}/framing")
        async def make_clip_framing(cid: int, body: dict = Body(default={})):
            """Make the private framing output: {"size": "preview" | "full"}. Writes only to framing/; the
            clip's finished videos, layout and posting are untouched."""
            from . import framing

            size = (body or {}).get("size", "preview")
            if size not in framing.OUTPUTS:
                raise HTTPException(400, "size must be preview or full")
            e = self._e()
            c = self._usable(cid)
            if c["status"] not in ("ready", "preview_ready") or not (c["files"] or {}).get("source"):
                raise HTTPException(409, f"clip is {c['status']}; framing previews need a finished cut")
            if framing.running(cid) or e.busy(cid) or (c["files"] or {}).get("editing"):
                raise HTTPException(409, "another render of this clip is running; try again when it finishes")
            if drain.active():
                raise HTTPException(409, DRAINING)
            framing.start(e.for_clip(c), cid, size)
            return {"ok": True, "status": "started", "size": size}

        @r.get("/api/clips/{cid}/framing/media/{size}")
        def clip_framing_media(cid: int, size: Literal["preview", "full"]):
            from . import framing

            c = self._clip(cid)
            p = framing.servable(self._e().for_clip(c), c, size)
            if p is None:
                raise HTTPException(404, f"no current framing {size} for this clip")
            return FileResponse(p, media_type="video/mp4", headers={"Cache-Control": "no-store"})

        @r.get("/api/clips/{cid}/avatar/preview")
        async def avatar_preview(cid: int, box: str | None = None):
            """A picture of this clip framed with an avatar area on top, as confirming it frames the clip:
            the suggested area, or `box` = left,top,width,height (shares of the picture) to try another."""
            from . import avatar_find

            e = self._e()
            c = self._usable(cid)
            av = avatar_find.view(c, e.store.channel(c["channel_id"]) if c.get("channel_id") else None)
            try:
                given = avatar_find.area([float(v) for v in box.split(",")]) if box else None
            except ValueError:
                given = None
            if box and given is None:
                raise HTTPException(400, AREA_HELP)
            f = c["files"] or {}
            src = e.clip_dir(cid) / str(f.get("source") or "")
            if not av or av["state"] not in ("none", "proposed") or not (given or av.get("box")):
                raise HTTPException(404, "no avatar area to show for this clip")
            if not f.get("source") or not src.is_file():
                raise HTTPException(409, "this clip's original is not on this computer")
            layout = avatar_find.split(given or av["box"], c["layout"])
            middle = float(f.get("trim_in") or 0) + float(f.get("duration") or 1) / 2
            key = (cid, json.dumps(layout, sort_keys=True), round(middle, 3), src.stat().st_size)
            if self._still[:1] != (key,):            # the last picture made is kept: a reload makes nothing
                async with e.media_slot():
                    jpg = await asyncio.to_thread(avatar_find.still, src, middle, layout)
                if jpg is None:
                    raise HTTPException(500, "the picture could not be made from this clip's original")
                self._still = (key, jpg)
            return Response(self._still[1], media_type="image/jpeg", headers={"Cache-Control": "no-store"})

        @r.post("/api/clips/{cid}/avatar")
        async def answer_avatar(cid: int, body: dict = Body(...)):
            """The streamer's avatar, for a channel whose camera is a drawn figure: {"answer": "look" |
            "confirm" | "reject" | "undo", "token": the token of the clip's `avatar` as last read}.
            look searches this clip for one figure that stays on screen and moves a little, and stores what
            it finds as a suggestion; nothing is changed by it. confirm (the suggestion, or "box": [left,
            top, width, height] in shares of the picture, given by hand) saves the area with a reference
            picture of the avatar as the layout of the clip's channel: its new clips are framed with the
            avatar on top when the app finds it in them and wait for a person when it does not, and this
            clip, when it waits for its layout, is rendered once more the same way. reject changes no clip
            and ends the suggestions for the channel. undo takes the channel's answer back, from any of its
            clips; videos already made stay as they are. 409: the state changed since the token was read."""
            from . import avatar_find, facecam, layout_repair, presence, render

            e = self._e()
            c = self._clip(cid)
            what, token = (body or {}).get("answer"), (body or {}).get("token")
            if what not in ("look", "confirm", "reject", "undo"):
                raise HTTPException(400, "answer must be look, confirm, reject or undo")
            av = avatar_find.view(c, e.store.channel(c["channel_id"]) if c.get("channel_id") else None)
            if av is None:
                raise HTTPException(404, "this clip's channel takes no avatar: it has a layout of its own")
            if av["token"] != token:
                raise HTTPException(409, STALE)
            allowed = {"none": ("look", "confirm"), "proposed": ("look", "confirm", "reject")}
            if what not in allowed.get(av["state"], ("undo",)):
                raise HTTPException(409, f"this channel's avatar is {av['state']}: {what} does not apply")
            given = (body or {}).get("box")
            box = avatar_find.area(given) if given is not None else av.get("box")
            if what == "confirm" and box is None:
                raise HTTPException(400, AREA_HELP)
            out = {"ok": True}
            if what in ("look", "confirm"):          # these read the clip's original
                c = self._usable(cid)
                f = c["files"] or {}
                src = e.clip_dir(cid) / str(f.get("source") or "")
                if not f.get("source") or not src.is_file():
                    raise HTTPException(409, "this clip's original is not on this computer")
                if not avatar_find.ready(c):
                    raise HTTPException(409, "another edit of this clip is running, or it is not finished")
                cut = (src, float(f.get("trim_in") or 0), float(f.get("duration") or 1))
                window = render.window_key(f["source"], src.stat().st_size, *cut[1:])
                made_for = ((f.get("avatar") or {}).get("for") or {}) if av["state"] == "proposed" else window
                if drain.active():
                    raise HTTPException(409, DRAINING)
                if what == "confirm" and given is None and made_for != window:
                    # suggested for other bytes of this source: dropped, so the page offers a new look
                    e.store.merge_json("clips", cid, "files", {"avatar": None})
                    raise HTTPException(409, STALE)
            if what == "look":
                async with e.media_slot():
                    info = await asyncio.to_thread(facecam.probe, src)
                    found = await asyncio.to_thread(avatar_find.propose_clip, *cut, info)
                if drain.active():
                    raise HTTPException(409, DRAINING)
                new = avatar_find.suggest(e.store, cid, token, found, window)
                out["found"] = bool(found)
            else:
                change = avatar_find.undone if what == "undo" else avatar_find.rejected(cid)
                if what == "confirm":
                    try:
                        async with e.media_slot():
                            sig = await asyncio.to_thread(presence.capture, *cut, box)
                    except ValueError as err:
                        raise HTTPException(400, str(err)) from None
                    if drain.active():
                        raise HTTPException(409, DRAINING)
                    change = avatar_find.confirmed(cid, box, sig)
                # checked again in one transaction, after the waiting: the state, and for a confirmation the
                # clip itself (a trim, an edit or a cleanup since the page was read installs nothing)
                new = avatar_find.decide(e.store, cid, token, change, reads_clip=what == "confirm")
            if new is None:
                raise HTTPException(409, STALE)
            if what == "confirm":                    # this clip too, when it waits for its layout
                finals = sorted((self._clip(cid)["files"] or {}).get("final") or {})
                out["rendering"] = any([layout_repair.maybe_start(e, cid, lg) for lg in finals])
            return {**out, "avatar": new}

        @r.post("/api/clips/{cid}/render")
        async def render_clip(cid: int, body: dict = Body(default={})):
            """Re-render with a per-clip override: trim [a, b] (seconds from the clip start), layout, srt
            {lang: text}, title {lang: text}, preset_id, overrides (partial preset values), lang (render that
            language's final on request), override (selection values by dotted key, e.g.
            {"output.title_template": "...", "output.preset_id": "..."}: the per-clip layer of the selection
            precedence, stored with the clip)."""
            from . import formats
            from .postprocess import EditError, validate_edit

            e = self._e()
            c = self._usable(cid)
            body = dict(body or {})
            preset_id, overrides, lang = (
                body.pop("preset_id", None),
                body.pop("overrides", None),
                body.pop("lang", None),
            )
            sel_override = body.pop("override", None)
            if sel_override is not None and e.selection is not None:
                if not isinstance(sel_override, dict):
                    raise HTTPException(400, "override must be an object of selection values by dotted key")
                trig = {**(c.get("trigger") or {}), "override": {**(c["trigger"].get("override") or {}),
                                                                 **sel_override}}
                try:
                    res = e.selection.resolve(c["channel_id"], {**c, "trigger": trig})
                except formats.FormatError as err:
                    raise HTTPException(400, err.message) from None
                if {"window.pre", "window.post"} & set(sel_override):
                    body["trim"] = await self._window_trim(e, c, res["values"], body.get("trim"))
                e.store.merge_json("clips", cid, "trigger", {"override": trig["override"]})
                c = self._clip(cid)
                if preset_id is None and "output.preset_id" in sel_override:
                    preset_id = e.selection.preset_id(res["values"], presets())
                titles = {}
                for lg, cap in (c["captions"] or {}).items():
                    if lg in LANGS and isinstance(cap, dict) and cap.get("title_base"):
                        t = e.selection.apply_template(res, c, cap["title_base"])
                        if t == cap.get("title"):
                            continue
                        if cap.get("status") == "ready":  # an edit (re-renders that language's final)
                            titles[lg] = t
                        else:  # no captions in this language: nothing to render, keep its title in step
                            e.store.merge_json("clips", cid, "captions", {lg: {"title": t}})
                if titles and "title" not in body:
                    body["title"] = titles
            if preset_id is not None and presets().get(preset_id) is None:
                raise HTTPException(400, f"unknown preset {preset_id!r}")
            if overrides is not None and not isinstance(overrides, dict):
                raise HTTPException(400, "overrides must be an object of preset values")
            if lang not in (None, *LANGS):
                raise HTTPException(400, "lang must be en or es")
            cap = (c["captions"] or {}).get(lang) or {} if lang else {}
            if lang and cap.get("status") not in ("ready", "no_speech", "no_audio"):
                raise HTTPException(400, f"{lang} captions are not ready ({cap.get('status', 'missing')})")
            final = ((c["files"] or {}).get("final") or {}).get(lang) if lang else None
            if (
                final
                and cap.get("final_status") == "ready"
                and (e.clip_dir(cid) / final).is_file()
                and not body
                and preset_id is None
                and overrides is None
            ):
                return {"ok": True, "status": "already_rendered"}
            if e.busy(cid) or (c["files"] or {}).get("editing"):
                raise HTTPException(409, "another edit or render of this clip is running")
            if drain.active():
                raise HTTPException(409, DRAINING)
            if c["status"] not in ("ready", "preview_ready"):
                raise HTTPException(409, f"clip is {c['status']}; edit it when it is ready")
            try:
                view = e.for_clip({**c, "overrides": P.merge(c.get("overrides") or {}, overrides)}, preset_id)
            except ValidationError as err:
                raise bad(err) from None
            edit = None
            if body:
                try:
                    edit = await asyncio.to_thread(validate_edit, view, c, body)
                except EditError as err:
                    raise HTTPException(400, str(err)) from None
            elif preset_id is None and overrides is None and lang is None:
                raise HTTPException(
                    400, "nothing to change: send trim, layout, srt, title, preset_id, overrides or lang"
                )
            e.spawn(cid, e.rerender(cid, edit, preset_id, overrides, lang))
            return {"ok": True, "status": "rendering"}

        @r.post("/api/clips/{cid}/review")
        async def review_clip(cid: int, body: dict = Body(...)):
            """The user's gameplay review (approved true/false, note). Ready finals go through selection
            again, so an approval can still hand the clip to publishing; a missing final is made first
            ("making": its language)."""
            out = await asyncio.to_thread(review, cid, body)
            if body["approved"]:
                out["making"] = self._e().make_approved(cid)
            return out

        def review(cid: int, body: dict) -> dict:
            from . import gameplay

            e = self._e()
            self._clip(cid)
            if not isinstance(body.get("approved"), bool):
                raise HTTPException(400, "approved must be true or false")
            if body["approved"]:
                self._usable(cid)
            with e.review_lock:
                approved = body["approved"]
                ev = gameplay.review(e.store, cid, approved, str(body.get("note") or ""))
                out = {"evidence": ev, "published": []}
                if approved:
                    finals = self._clip(cid)["files"].get("final") or {}
                    out["published"] = [lg for lg in finals if e.publisher.on_language_ready(cid, lg)]
                else:
                    services = {s.name: s for s in self.ctx.services}
                    m = getattr(services.get("maintenance"), "m", None)
                    if m is not None:
                        monitor = getattr(services.get("monitor"), "engine", None)
                        rendering = e.busy(cid) or cid in getattr(monitor, "clip_tasks", {})
                        out["media"] = m.reject_clip(cid, rendering=rendering)
                    else:
                        pub = getattr(services.get("publish"), "pub", None)
                        if pub is not None:
                            pub.cancel_waiting(cid)
                out["selection"] = self._clip(cid)["trigger"].get("selection")
                return out

        @r.post("/api/clips/{cid}/publish")
        def publish_clip(cid: int, body: dict = Body(default={})):
            """Hand ready finals to publishing whatever selection decided (the user's explicit choice)."""
            e = self._e()
            c = self._usable(cid)
            if e.store.channel(c["channel_id"]) is None:
                raise HTTPException(
                    409, "The original channel is unknown; its posting permissions cannot be verified."
                )
            lang = (body or {}).get("lang")
            if lang not in (None, *LANGS):
                raise HTTPException(400, "lang must be en or es")
            from . import subtitle_review

            if subtitle_review.pending(c):
                raise HTTPException(409, "Check this clip's subtitles first: open it, look at the moments "
                                         "listed and mark the subtitles as checked. Then post it.")
            from . import framing_review

            if framing_review.talk(c) and (why := framing_review.reason(c, lang)):
                raise HTTPException(409, why[0].upper() + why[1:])
            if framing_review.pending(c, lang):
                raise HTTPException(409, "Pick this clip's layout first: its camera split could not be "
                                         "confirmed. Choose the layout on this page, then post it.")
            sent = e.publish(cid, lang)
            if not sent:
                raise HTTPException(409, "no ready final to publish")
            return {"published": sent}

        return r

    @staticmethod
    async def _window_trim(e: EditEngine, c: dict, values: dict, trim) -> list[float]:
        """A per-clip `window.pre/post` override as a re-cut from the clip's source: the trim that gives that
        window around the trigger moment. 400 when it does not fit the captured source."""
        from .postprocess import EditError, validate_edit

        if trim is not None:
            raise HTTPException(400, "send either trim or a window.pre/window.post override, not both")
        at, start = c.get("action_time"), c.get("window_start")
        if at is None or start is None:
            raise HTTPException(400, "this clip has no trigger moment to place a window around; use trim")
        pre, post = float(values["window.pre"]), float(values["window.post"])
        t = [at - pre - start, at + post - start]
        try:
            await asyncio.to_thread(validate_edit, e.for_clip(c), c, {"trim": t})
        except EditError as err:
            raise HTTPException(400, f"window {pre:g} s before / {post:g} s after the moment cannot be cut "
                                     f"from this clip's captured source: {err}") from None
        return t

    def _view(self, c: dict) -> dict:
        f = c["files"] or {}
        base = f"/api/clips/{c['id']}/media"
        media = {
            "preview": f"{base}/preview" if f.get("preview") else None,
            "thumbnail": f"{base}/thumbnail",
            "final": {lg: f"{base}/final?lang={lg}" for lg in (f.get("final") or {})},
        }
        if (c.get("trigger") or {}).get("media_removed"):
            media = {"preview": None, "thumbnail": None, "final": {}}
        from . import subtitle_review as SR

        review = {"pending": SR.pending(c), "token": SR.token(c), "findings": SR.shown(c),
                  "has_video": bool(f.get("final"))}
        return {**c, "media": media, "rendering": self._e().busy(c["id"]), "subtitle_review": review,
                "posting": self._posting(c)}

    def _page(self, cid: int) -> dict | None:
        """{name, by}: the page this clip was given to (publish/pages.py); no name: the main accounts, said
        only while there are pages. None: nothing to say, or not handed to publishing yet."""
        from .publish import pages

        try:
            rows = self._e().store.q("SELECT json_extract(payload, '$.page') AS page FROM publish_clips "
                                     "WHERE clip_id=? AND language='en'", cid)
        except sqlite3.OperationalError:                # publishing not set up
            return None
        page = json.loads(rows[0]["page"]) if rows and rows[0]["page"] else None
        if page:
            return {"name": page["name"], "by": page["by"]}
        some = rows and self.ctx is not None and pages.load(self.ctx.settings)
        return {"name": "", "by": []} if some else None

    def _posting(self, c: dict) -> dict:
        """Where this clip stands on each platform it is meant for, from recorded evidence only."""
        from .posting_status import collect

        store = self._e().store
        return collect(store.q, c, store.channel(c["channel_id"]), self._heartbeat())


def _404(what: str):
    raise HTTPException(404, f"{what} not found")


def _400():
    raise HTTPException(400, "nothing to import")


def _thumbnail(d: Path, files: dict) -> str | None:
    """A JPEG poster frame for the UI, made once from the preview (or a final). The original produced none."""
    out = d / "thumbnail.jpg"
    if out.is_file():
        return out.name
    src = files.get("preview") or next(iter((files.get("final") or {}).values()), None)
    if not src or not (d / src).is_file():
        return None
    from .proc import LOW_PRIO
    from .render import INPUT_THREADS

    with contextlib.suppress(subprocess.SubprocessError, OSError):
        subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                *INPUT_THREADS,
                "-ss",
                "1.0",
                "-i",
                str(d / src),
                "-frames:v",
                "1",
                "-vf",
                "scale=360:-2",
                "-threads:v",
                "1",
                str(out),
            ],
            capture_output=True,
            timeout=30,
            **LOW_PRIO,
        )
    return out.name if out.is_file() else None
