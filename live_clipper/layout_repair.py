"""Automatic layout repair. A finished gaming clip whose video lacks a confirmed camera split
(framing_review.repairable: no split was found, or the presence check it passed is out of date) is rendered
once more from its saved source with its preset's pinned split, when the channel is enrolled: the preset pins
the camera area with a presence reference (live_clipper.presence) and the channel has no layout of its own.
The clip a person confirmed the channel's avatar on (live_clipper.avatar_find) is rendered the same way with
the channel's layout; no other clip of that channel is.
The presence check runs in that render (postprocess.render_video).

Passed: the language goes through selection and the hand-off again, as after any render
(edit_service._Publisher); publishing then queues only deliveries the framing rule held that never reached a
provider (publish.worker.Publisher._repaired). Failed: the clip stays held and framing_review.reason says the
automatic repair could not confirm the camera, for a person.

files.layout_repair[lang] = {"attempt", "for", "made", "at", "result", "why", "handed", "resumed"}: one
attempt per finished video ("for": the final version it repairs, "made": the one it judged), so neither its
own render, a later hand-off nor a restart starts another. Never for a clip a person chose a layout for
(files.layout_chosen); its file is not replaced while the clip is edited, rendered or uploaded.

Started after a final render (maybe_start), at engine start (resume) and after a change that may enroll a
channel while the app runs (wake: a preset, a selection rule or format). Repairs render one at a time
(engine.repair_slot), so a backlog of held clips never starts dozens of renders at once."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time

from . import drain

log = logging.getLogger(__name__)
KEY = "layout_repair"
LIVE = ("uploading", "processing", "uncertain", "needs_confirmation")   # a provider may still read the file
SWEEP_DELAY = 3.0   # seconds: a burst of changes (a preset saved, then its rule) makes one sweep


def _fv(clip: dict, lang: str) -> int:
    return int(((clip.get("files") or {}).get("final_version") or {}).get(lang) or 0)


def _rec(clip: dict, lang: str) -> dict:
    r = ((clip.get("files") or {}).get(KEY) or {}).get(lang)
    return r if isinstance(r, dict) else {}


def _save(engine, cid: int, lang: str, **changes) -> None:
    rec = {**_rec(engine.store.clip(cid) or {}, lang), **changes}
    engine.store.merge_json("clips", cid, "files", {KEY: {lang: rec}})


def enrolling(layout: dict | None) -> dict | None:
    """A preset layout that pins the camera area with a presence reference (None-valued keys dropped)."""
    from . import render

    L = {k: v for k, v in (layout or {}).items() if v is not None}
    return L if render.pinned_split(L) and L.get("presence") else None


def pinned(engine, clip: dict) -> dict | None:
    """The preset's pinned split with its presence reference when the clip's channel is enrolled."""
    from . import avatar_find, render

    ch = engine.store.channel(clip["channel_id"]) or {}
    own, ans = (ch.get("settings") or {}).get("layout"), (ch.get("settings") or {}).get("avatar") or {}
    if not render.is_legacy_default(own):
        # the channel's own layout frames its new clips; only the clip its avatar was confirmed on is
        # rendered with it once more, unless that clip's video must stay as it is
        mine = ans.get("state") == "confirmed" and ans.get("clip_id") == clip["id"]
        return enrolling(own) if mine and not avatar_find.kept_as_it_is(engine, clip["id"]) else None

    def enrolled(preset_id=None):
        return enrolling(engine.for_clip(clip, preset_id).settings.values.get("layout"))

    L = enrolled()
    sel = getattr(engine, "selection", None)
    if L is None and sel is not None:  # captured before the channel was enrolled: its preset as of now
        try:
            now = sel.preset_id(sel.resolve(clip["channel_id"], clip)["values"], engine.presets)
        except Exception:  # noqa: BLE001 - no selection answer: only the captured preset counts
            now = None
        if now and now != clip.get("preset_id"):
            L = enrolled(now)
    return L


def blocked(engine, clip: dict | None, lang: str) -> str | None:
    """Why the clip's `lang` video is not repaired automatically now (None: it may be)."""
    from . import framing_review

    if not clip:
        return "the clip is gone"
    files, trig = clip.get("files") or {}, clip.get("trigger") or {}
    if clip.get("status") in ("discarded", "expired", "failed") or trig.get("media_removed"):
        return "the clip's files are gone"
    if ((trig.get("review") or {}).get("gameplay") or {}).get("state") == "rejected":
        return "a person rejected the clip"
    if files.get("layout_chosen"):
        return "a person chose its layout"
    if files.get("editing") or files.get("edit_incomplete"):
        return "the clip is being edited"
    if not framing_review.repairable(clip, lang):
        return "its camera split needs no repair"
    if not pinned(engine, clip):
        return "its channel does not pin the camera area with a presence reference"
    return None


def due(clip: dict, lang: str) -> bool:
    rec = _rec(clip, lang)
    if not rec or rec.get("result") == "skipped":
        return True
    return _fv(clip, lang) not in (rec.get("for"), rec.get("made"))


def _spawn(engine, cid: int, lang: str) -> None:
    t = asyncio.get_running_loop().create_task(_run(engine, cid, lang))
    tasks, key = engine.repair_tasks, (cid, lang)
    tasks[key] = t
    t.add_done_callback(lambda _t: tasks.pop(key, None) if tasks.get(key) is _t else None)


def maybe_start(engine, cid: int, lang: str) -> bool:
    """Queue the one repair of this finished video when it is due (after each final render, at start, after
    a change that enrolls its channel). Nothing is recorded until it starts (_run): a queued repair that a
    restart drops is found again by resume(), never counted as interrupted."""
    tasks = getattr(engine, "repair_tasks", None)
    if tasks is None or ((t := tasks.get((cid, lang))) is not None and not t.done()):
        return False
    clip = engine.store.clip(cid)
    if blocked(engine, clip, lang) or not due(clip, lang):
        return False
    try:
        asyncio.get_running_loop()
    except RuntimeError:                             # a synchronous caller: the next start picks it up
        return False
    _spawn(engine, cid, lang)
    return True


def _uploading(engine, cid: int, lang: str) -> str | None:
    marks = ",".join("?" * len(LIVE))
    if engine.store.q1(f"SELECT id FROM deliveries WHERE clip_id=? AND language=? AND (reconcile=1 OR "
                       f"status IN ({marks}))", cid, lang, *LIVE):
        return "an upload of this video is in progress"
    return None


async def _admitted(engine, cid: int) -> contextlib.AsyncExitStack:
    """The repair slot and this clip's render lock, held only while no update drain is on: a repair already
    queued on the slot when the drain begins gives both back and waits for it to end."""
    while True:
        await drain.opened()
        held = contextlib.AsyncExitStack()
        try:
            await held.enter_async_context(engine.repair_slot)
            await held.enter_async_context(engine.render_lock(cid))
        except BaseException:
            await held.aclose()
            raise
        if not drain.active():
            return held
        await held.aclose()


async def _run(engine, cid: int, lang: str) -> None:
    from . import postprocess

    store = engine.store
    try:
        async with await _admitted(engine, cid):      # one repair at a time, after any render
            clip = store.clip(cid)
            rec = _rec(clip or {}, lang)
            started = rec.get("result") == "pending"     # begun before a restart (resume)
            if started and clip and _fv(clip, lang) != rec.get("for"):
                return _finish(engine, cid, lang)    # rendered before a restart: judged, not rendered again
            if not started and clip and not due(clip, lang):
                return                               # attempted while this one waited
            if why := blocked(engine, clip, lang) or _uploading(engine, cid, lang):
                return _save(engine, cid, lang, result="skipped", why=why)
            if not started:                          # the attempt begins: from here a restart counts
                _save(engine, cid, lang, attempt=1, made=None, at=round(time.time(), 3), result="pending",
                      why=None, handed=False, resumed=False, **{"for": _fv(clip, lang)})
                store.log(f"clip {cid}: {lang} camera split not confirmed; repairing it once with the "
                          "pinned split", clip_id=cid)
                rec = _rec(store.clip(cid), lang)
            old = clip.get("layout")
            store.update("clips", cid, layout=pinned(engine, clip))
            try:
                await postprocess._render_final(engine.for_clip(cid), cid, lang, notify=False)
            finally:
                if _fv(store.clip(cid), lang) == rec.get("for"):   # failed or stopped: video and layout stay
                    store.update("clips", cid, layout=old)
            _finish(engine, cid, lang)
    except asyncio.CancelledError:
        raise                                        # shutdown: begun or queued, it runs at the next start
    except Exception as e:  # noqa: BLE001 - recorded for a person; the clip stays held
        log.exception("layout repair of clip %s %s failed", cid, lang)
        _save(engine, cid, lang, result="failed", why=f"{type(e).__name__}: {e}"[:300])


def _finish(engine, cid: int, lang: str) -> None:
    """Judge the video now finished: passed hands it off again, anything else is kept for a person."""
    from . import framing_review

    clip = engine.store.clip(cid)
    rec, made = _rec(clip, lang), _fv(clip, lang)
    if made == rec.get("for"):
        err = ((clip.get("captions") or {}).get(lang) or {}).get("final_error")
        return _save(engine, cid, lang, result="failed", why=f"the render failed ({err})" if err else
                     "the render did not finish")
    if framing_review.reason(clip, lang):            # the record is still pending: the plain hold
        snap = (((clip.get("files") or {}).get("final_layout") or {}).get(lang) or {}).get(str(made)) or {}
        why = (snap.get("presence") or {}).get("reason") or "its camera split is still not confirmed"
        engine.store.log(f"clip {cid}: {lang} automatic layout repair failed: {why}", "warn", clip_id=cid)
        return _save(engine, cid, lang, made=made, result="failed", why=why)
    _save(engine, cid, lang, made=made, result="passed", why=None)
    engine.store.log(f"clip {cid}: {lang} camera split confirmed by the automatic repair", clip_id=cid)
    _hand_off(engine, cid, lang)


def _hand_off(engine, cid: int, lang: str) -> None:
    pub = getattr(engine, "publisher", None)
    try:
        if pub is not None:                          # selection decides again, as after any render
            pub.on_language_ready(cid, lang)
    except Exception as e:  # noqa: BLE001 - handed off again at the next start
        engine.store.log(f"clip {cid}: hand-off after the layout repair failed (retried at the next start): "
                         f"{e}", "error", clip_id=cid)
        return
    _save(engine, cid, lang, handed=True)


def resume(engine) -> int:
    """At start: a repair left pending runs once more (left pending twice before its render: failed); a
    passed one whose hand-off did not happen is handed off; finished videos that became repairable (an older
    presence check) are queued for their one attempt. Returns how many repairs were queued."""
    if getattr(engine, "repair_tasks", None) is None:
        return 0
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return 0
    engine.repair_enrolled = enrolled(engine)       # what this walk covers; wake() sweeps only what changes
    n = 0
    for cid, lang in _finished(engine.store):
        clip = engine.store.clip(cid)
        rec, fv = _rec(clip, lang), _fv(clip, lang)
        if rec.get("result") == "pending":
            if rec.get("resumed") and fv == rec.get("for"):
                _save(engine, cid, lang, result="failed", why="the repair was interrupted by a restart twice")
            else:
                _save(engine, cid, lang, resumed=True)
                _spawn(engine, cid, lang)
                n += 1
        elif rec.get("result") == "passed" and not rec.get("handed") and rec.get("made") == fv:
            _hand_off(engine, cid, lang)
        else:
            n += maybe_start(engine, cid, lang)
    return n


def _finished(store, channels=None, presets=None):
    """(clip id, language) of finished videos, oldest clip first: all, or those of `channels` and those
    captured with one of `presets`."""
    sql, args = "SELECT id FROM clips WHERE status='ready' AND json_extract(files, '$.final') IS NOT NULL", []
    if channels is not None:
        ch, pr = sorted(channels), sorted(presets or ())
        sql += f" AND (channel_id IN ({','.join('?' * len(ch))}) OR preset_id IN ({','.join('?' * len(pr))}))"
        args = [*ch, *pr]
    for row in store.q(sql + " ORDER BY id", *args):
        for lang in sorted(((store.clip(row["id"]) or {}).get("files") or {}).get("final") or {}):
            yield row["id"], lang


def enrolled(engine) -> dict:
    """{channel id: preset} of each channel without a layout of its own whose new clips selection gives a
    preset that pins the camera area with a presence reference (the channel's answer, without clip facts)."""
    from . import render

    sel, out = getattr(engine, "selection", None), {}
    if sel is None:
        return out
    for row in engine.store.q("SELECT id FROM channels ORDER BY id"):
        ch = engine.store.channel(row["id"]) or {}
        if not render.is_legacy_default((ch.get("settings") or {}).get("layout")):
            continue
        try:
            pid = sel.preset_id(sel.resolve(row["id"])["values"], engine.presets)
        except Exception:  # noqa: BLE001 - no selection answer for this channel: not enrolled
            continue
        if enrolling((engine.presets.get(pid) or {}).get("layout")):
            out[row["id"]] = pid
    return out


def wake(engine, presets=()) -> bool:
    """After a change through the presets, rules or formats API. Only channels it enrolled (newly, or moved
    to another enrolling preset) and clips captured with `presets` (presets whose pinned split or presence
    reference changed) are swept, SWEEP_DELAY later: each due video gets its one attempt (maybe_start, with
    every guard it has after a render). A change that enrolls nothing schedules nothing. Coalesced: one sweep
    task; changes while it waits or walks are added to what it walks. Call on the event loop. Returns whether
    a sweep task was created."""
    if getattr(engine, "repair_tasks", None) is None:
        return False
    now, before = enrolled(engine), engine.repair_enrolled or {}
    engine.repair_enrolled = now
    chans = {c for c, p in now.items() if p in presets or before.get(c) != p}
    if not chans and not presets:
        return False
    engine.repair_wanted[0].update(chans)
    engine.repair_wanted[1].update(presets)
    t = engine.repair_sweep
    if t is not None and not t.done():
        return False
    engine.repair_sweep = asyncio.get_running_loop().create_task(_sweep(engine))
    return True


async def _sweep(engine) -> None:
    n = 0
    while engine.repair_wanted[0] or engine.repair_wanted[1]:
        await asyncio.sleep(SWEEP_DELAY)
        (chans, pids), engine.repair_wanted = engine.repair_wanted, (set(), set())
        try:
            for i, (cid, lang) in enumerate(_finished(engine.store, chans, pids)):
                n += maybe_start(engine, cid, lang)
                if i % 25 == 24:
                    await asyncio.sleep(0)           # a large backlog never holds the event loop
        except Exception:  # noqa: BLE001 - the next change or start sweeps again
            log.exception("layout repair sweep failed")
    if n:
        engine.store.log(f"{n} held videos of enrolled channels queued for their one automatic layout repair")
