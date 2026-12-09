"""Automatic layout repair. A finished gaming clip whose video lacks a confirmed camera split
(framing_review.repairable: no split was found, or the presence check it passed is out of date) is rendered
once more from its saved source with its preset's pinned split, when the channel is enrolled: the preset pins
the camera area with a presence reference (live_clipper.presence) and the channel has no layout of its own.
The presence check runs in that render (postprocess.render_video).

Passed: the language goes through selection and the hand-off again, as after any render
(edit_service._Publisher); publishing then queues only deliveries the framing rule held that never reached a
provider (publish.worker.Publisher._repaired). Failed: the clip stays held and framing_review.reason says the
automatic repair could not confirm the camera, for a person.

files.layout_repair[lang] = {"attempt", "for", "made", "at", "result", "why", "handed", "resumed"}: one
attempt per finished video ("for": the final version it repairs, "made": the one it judged), so neither its
own render, a later hand-off nor a restart starts another. Never for a clip a person chose a layout for
(files.layout_chosen); its file is not replaced while the clip is edited, rendered or uploaded."""
from __future__ import annotations

import asyncio
import logging
import time

log = logging.getLogger(__name__)
KEY = "layout_repair"
LIVE = ("uploading", "processing", "uncertain", "needs_confirmation")   # a provider may still read the file


def _fv(clip: dict, lang: str) -> int:
    return int(((clip.get("files") or {}).get("final_version") or {}).get(lang) or 0)


def _rec(clip: dict, lang: str) -> dict:
    r = ((clip.get("files") or {}).get(KEY) or {}).get(lang)
    return r if isinstance(r, dict) else {}


def _save(engine, cid: int, lang: str, **changes) -> None:
    rec = {**_rec(engine.store.clip(cid) or {}, lang), **changes}
    engine.store.merge_json("clips", cid, "files", {KEY: {lang: rec}})


def pinned(engine, clip: dict) -> dict | None:
    """The preset's pinned split with its presence reference when the clip's channel is enrolled."""
    from . import render

    ch = engine.store.channel(clip["channel_id"]) or {}
    if not render.is_legacy_default((ch.get("settings") or {}).get("layout")):
        return None                                  # the channel's own layout frames its clips

    def enrolled(preset_id=None):
        values = engine.for_clip(clip, preset_id).settings.values.get("layout") or {}
        L = {k: v for k, v in values.items() if v is not None}
        return L if render.pinned_split(L) and L.get("presence") else None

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
    """Schedule the one repair of this finished video when it is due (after each final render, at start)."""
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
    _save(engine, cid, lang, attempt=1, made=None, at=round(time.time(), 3), result="pending", why=None,
          handed=False, resumed=False, **{"for": _fv(clip, lang)})
    engine.store.log(f"clip {cid}: {lang} camera split not confirmed; repairing it once with the preset's "
                     "pinned split", clip_id=cid)
    _spawn(engine, cid, lang)
    return True


def _uploading(engine, cid: int, lang: str) -> str | None:
    marks = ",".join("?" * len(LIVE))
    if engine.store.q1(f"SELECT id FROM deliveries WHERE clip_id=? AND language=? AND (reconcile=1 OR "
                       f"status IN ({marks}))", cid, lang, *LIVE):
        return "an upload of this video is in progress"
    return None


async def _run(engine, cid: int, lang: str) -> None:
    from . import postprocess

    store = engine.store
    try:
        async with engine.render_lock(cid):          # after any render or edit of the clip that is running
            clip = store.clip(cid)
            rec = _rec(clip or {}, lang)
            if clip and _fv(clip, lang) != rec.get("for"):
                return _finish(engine, cid, lang)    # rendered before a restart: judged, not rendered again
            if why := blocked(engine, clip, lang) or _uploading(engine, cid, lang):
                return _save(engine, cid, lang, result="skipped", why=why)
            old = clip.get("layout")
            store.update("clips", cid, layout=pinned(engine, clip))
            await postprocess._render_final(engine.for_clip(cid), cid, lang, notify=False)
            if _fv(store.clip(cid), lang) == rec.get("for"):   # the render failed: video and layout stay
                store.update("clips", cid, layout=old)
            _finish(engine, cid, lang)
    except asyncio.CancelledError:
        raise                                        # shutdown: still pending, runs once more at next start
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
    presence check) start their one attempt. Returns how many repairs were started."""
    if getattr(engine, "repair_tasks", None) is None:
        return 0
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return 0
    n = 0
    for row in engine.store.q("SELECT id FROM clips WHERE status='ready' AND json_extract(files, '$.final') "
                              "IS NOT NULL ORDER BY id"):
        cid = row["id"]
        for lang in sorted(((engine.store.clip(cid) or {}).get("files") or {}).get("final") or {}):
            clip = engine.store.clip(cid)
            rec, fv = _rec(clip, lang), _fv(clip, lang)
            if rec.get("result") == "pending":
                if rec.get("resumed") and fv == rec.get("for"):
                    _save(engine, cid, lang, result="failed",
                          why="the repair was interrupted by a restart twice")
                else:
                    _save(engine, cid, lang, resumed=True)
                    _spawn(engine, cid, lang)
                    n += 1
            elif rec.get("result") == "passed" and not rec.get("handed") and rec.get("made") == fv:
                _hand_off(engine, cid, lang)
            else:
                n += maybe_start(engine, cid, lang)
    return n
