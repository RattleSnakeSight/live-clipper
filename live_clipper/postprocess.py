"""After the cut: captions (source language first, then translation), titles, per-language
final renders with burned captions, then publishing. Also operator edits (trim, reframe,
caption correction) that reuse the clip's source.ts and transcript — never the whole stream.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import os
import shutil
import time
from pathlib import Path
from typing import Optional

from .proc import BACKGROUND
from .render import INPUT_THREADS, layout_filter, size_for, thread_limited_args, wrap_title

log = logging.getLogger(__name__)

REFERENCE_TITLE_FONT = "/usr/share/fonts/opentype/inter/Inter-ExtraBold.otf"   # Debian fonts-inter


def resolve_title_font() -> str | None:
    """Inter ExtraBold for the hook title on every OS: the bundled copy (SIL OFL, live_clipper/fonts), else the
    Debian system path the original design used, else None (drawtext then uses its default font)."""
    for p in (Path(__file__).parent / "fonts" / "Inter-ExtraBold.otf", Path(REFERENCE_TITLE_FONT)):
        if p.is_file():
            return p.as_posix()        # forward slashes: no backslash escaping inside the filtergraph
    return None


TITLE_FONT = resolve_title_font()
SYNC_TOLERANCE_S = 0.15  # most the video and audio of a rendered file may start apart


def _probe_streams(path) -> list[dict]:
    """Only trust a complete stream list from a successful probe."""
    import subprocess

    try:
        p = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,start_time", "-of",
                            "json", str(path)], capture_output=True, text=True, timeout=30, **BACKGROUND)
        if p.returncode != 0 or p.stderr:
            return []
        streams = json.loads(p.stdout)["streams"]
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        return []
    if not isinstance(streams, list):
        return []
    for stream in streams:
        if not isinstance(stream, dict) or not isinstance(stream.get("codec_type"), str) or not stream["codec_type"]:
            return []
    return streams


def av_gap(path, *, silent_source: Path | None = None) -> float | None:
    """Absolute start gap in seconds, or None if the render could not be verified.

    Only an on-request no_audio draft can omit audio, and only if its source confirms that too.
    """
    starts = {}
    for stream in _probe_streams(path):
        kind = stream["codec_type"]
        if kind not in ("video", "audio"):
            continue
        raw = stream.get("start_time")
        if isinstance(raw, bool) or kind in starts:
            return None
        try:
            start = float(raw)
        except (ValueError, TypeError, OverflowError):
            return None
        if not math.isfinite(start):
            return None
        starts[kind] = start
    if "video" not in starts:
        return None
    if "audio" not in starts:
        if silent_source is not None:
            kinds = [s["codec_type"] for s in _probe_streams(silent_source)]
            if "video" in kinds and "audio" not in kinds:
                return 0.0
        return None
    gap = abs(starts["video"] - starts["audio"])
    return gap if math.isfinite(gap) else None


ASR_KEYS = ("language", "language_probability", "language_share_en_es", "top_language", "top_language_probability",
            "speech_s", "no_speech_prob", "speech_status", "speech_note", "windows", "check_pending", "original_check",
            "timing_review", "analysed_trim_in")
CHECKED = "__original_language_checked__"
LANGS = ("en", "es")


def subtitle_fit(clip_dir: Path, clip: dict, lang: str, title_secs: float = 0.0) -> dict | None:
    """The measured fit of the subtitles a finished vertical video used (captions.fit): {"unfit": [...], "at"}.
    Split and talk layouts are checked with the same subtitle placement as the render. None when
    there are no subtitles. A file that cannot be drawn is reported, never treated as fitting."""
    import tempfile

    from . import render
    from .captions import fit

    rel = (clip["captions"].get(lang) or {}).get("ass")
    if not rel:
        return None
    try:
        with tempfile.TemporaryDirectory() as tmp:
            layout = clip.get("layout") or {}
            effective = render.effective(layout)
            src, dst = Path(clip_dir) / rel, Path(tmp) / "placed.ass"
            bands = []
            if effective.get("mode") == "talk":
                from . import talk_layout

                hold = render.talk_title_secs(effective, title_secs)
                drawn = talk_layout.place_captions(src, dst, effective, title_hold=hold)
                for part in effective.get("parts") or []:
                    if part.get("band"):
                        a, b = round(part["start"], 2), round(part["end"], 2)
                        top, bottom = part["band"]
                        if a < hold:
                            bands.append((a, min(b, hold), top + talk_layout.TITLE, bottom))
                        bands.append((max(a, hold), b, top, bottom))
            else:
                drawn = render.split_ass(src, dst, layout)
            unfit = fit.unfit(drawn, bands=bands)
    except Exception as e:  # noqa: BLE001 - unknown is not safe: a person looks
        unfit = [{"start": 0.0, "phrase": f"(the subtitles could not be checked: {type(e).__name__})"}]
    return {"unfit": unfit, "at": round(time.time(), 3)}


def _rel(clip_dir: Path, p: str) -> str:
    return os.path.relpath(p, clip_dir)


def get_captioner(engine):
    with engine._captioner_lock:            # called from the event loop thread and the ASR thread
        return _get_captioner(engine)


def _get_captioner(engine):
    if engine.captioner is None:
        from .captions.asr import Transcriber, cpu_threads
        from .captions.translate import Translator
        s = engine.settings
        engine.captioner = (Transcriber(s.whisper_model, s.whisper_device, s.asr_threads,
                                        download_root=str(s.models_dir / "whisper"),
                                        compute_type=getattr(s, "whisper_compute_type", None)),
                            Translator(str(s.models_dir), threads=cpu_threads(s.asr_threads)))
    return engine.captioner



def _study_before(engine, clip: dict, lang: str, usual):
    """The openings study's headline for this render, if any (it never blocks or fails a render)."""
    from . import openings_study
    try:
        return openings_study.before(engine, clip, lang, usual)
    except Exception as e:                      # noqa: BLE001  the study is optional; the render is not
        log.warning("openings study skipped for clip %s: %s", clip.get("id"), e)
        return None, None


async def _study_after(engine, note, path, version) -> None:
    from . import openings_study
    if not note:
        return
    try:                                        # hashing the file happens off the event loop
        await asyncio.to_thread(openings_study.after, engine.store, note, path, int(version))
    except Exception as e:                      # noqa: BLE001
        log.warning("openings study render not recorded: %s", e)


def _render_record(engine, clip: dict, layout) -> dict:
    """What THIS render used, immutable per media version, plus small numeric facts about the clip (no words
    or media) for learning from posts after the files are cleaned up. The facts never block a render."""
    from .openings_study import folder
    from .render import snapshot
    from .winners import facts
    snap = snapshot(layout)
    try:
        found = facts(folder(engine, clip), clip)
    except Exception as e:                      # noqa: BLE001  facts are optional; the render is not
        log.warning("render facts skipped for clip %s: %s", clip.get("id"), e)
        found = None
    if found:
        snap["facts"] = found
    return snap


async def run_ffmpeg(args: list[str], cwd: str | None = None, *, boost: bool = False) -> tuple[int, str]:
    from .proc import LOW_PRIO, niced
    args = thread_limited_args(args, boost=boost)
    p = await asyncio.create_subprocess_exec(*niced(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], 8),
                                             stderr=asyncio.subprocess.PIPE, cwd=cwd, **LOW_PRIO)
    try:
        _, err = await p.communicate()
    except asyncio.CancelledError:
        if p.returncode is None:
            p.kill()
            await p.wait()
        raise
    return p.returncode, (err or b"").decode(errors="replace")[-400:]


async def render_video(engine, clip: dict, out: Path, *, height: int, lang: str | None = None,
                       title: str | None = None, private: bool = False,
                       title_secs: float | None = None) -> tuple[int, str]:
    """private=True only for live_clipper.framing's previews. A "fill" layout (automatic framing) is rendered only
    by private previews or when it is the clip's own framing decision (layout.resolved from live_clipper.framing,
    made at the first final when the preset's framing.posting is on and the clip is a confident gaming clip);
    anything else treats it as the whole frame."""
    d = engine.clip_dir(clip["id"])
    f = clip["files"]
    s = engine.settings                        # optional preset values default to the original constants
    ass = str(d / clip["captions"][lang]["ass"]) if lang and clip["captions"].get(lang, {}).get("ass") else None
    hooks: list = []                           # headline files written for this render (removed on every path)
    tmp = out.with_name(f"{out.stem}.{os.getpid()}.{time.monotonic_ns()}.part.mp4")   # unique per render
    temps: list = []
    mt = getattr(engine, "maintenance", None)
    cold = getattr(engine, "cold", None)
    if cold is not None and f.get("source"):   # an original released to the cold tier comes back (verified) first
        await cold.ensure_local_async(clip["id"], f["source"])

    def write_hook(fill: bool):
        """The headline as UTF-8 files with fixed safe names: ffmpeg runs in the clip folder and reads them via
        drawtext textfile=, so no punctuation in the text can reach the filtergraph parser. A filled layout gets one
        short line per card (LF only)."""
        if not title:
            return None
        tag = f"{os.getpid()}_{time.monotonic_ns() % 10**9}"
        if fill:
            for i, line in enumerate(wrap_title(title, 26).splitlines()):
                name = f"hook_{lang or 'x'}{chr(97 + i)}_{tag}.txt"
                (d / name).write_bytes(line.encode("utf-8"))
                hooks.append(name)
            return list(hooks)
        name = f"hook_{lang or 'x'}_{tag}.txt"
        (d / name).write_bytes(wrap_title(title, getattr(s, "title_wrap", 20)).encode("utf-8"))  # LF only: a CRLF draws a blank line
        hooks.append(name)
        return name
    try:                                       # temp files are removed on every path, exceptions included
        from . import facecam, framing, render
        src_path = d / f["source"]
        info = await asyncio.to_thread(facecam.probe, src_path)
        lay = clip.get("layout") or {}
        win = render.window_key(f["source"], src_path.stat().st_size if src_path.exists() else 0,
                                float(f.get("trim_in") or 0), float(f.get("duration") or 0))
        decide = render.needs_detection(lay, win)  # first final, or a different window (trim): decide on it
        requested_secs = title_secs if title_secs is not None else getattr(s, "title_secs", 2.8)

        def build(lay):
            eff = render.effective(lay)
            fill = eff.get("mode") == "fill" and (private or render.framing_decided(lay))
            sub = ass
            # the preset's title duration; 0 turns the headline off for every layout. A filled layout shows it
            # for framing.HEADLINE_S (the approved 5 s) whenever it is on.
            secs = requested_secs
            if eff.get("mode") == "talk":
                secs = render.talk_title_secs(eff, secs)
            if fill and secs > 0 and title_secs is None:
                secs = framing.headline_s(s)
            hook = write_hook(fill) if secs > 0 else None
            # captions below the seam, never on play (a fill with a minimap too: League)
            if sub and (eff.get("mode") in ("split", "talk") or fill and eff.get("minimap")):
                split_name = f"split_{lang or 'x'}_{os.getpid()}_{time.monotonic_ns() % 10**9}.ass"
                if eff["mode"] in ("split", "fill"):
                    sub = render.split_ass(sub, d / split_name, lay, hold=secs if title else 0.0,
                                           title_lines=len(hook) if isinstance(hook, list) else 0)
                else:                              # a talk render: only the lines of its reaction parts
                    from . import talk_layout

                    sub = talk_layout.place_captions(sub, d / split_name, eff, title_hold=secs if title else 0.0)
                temps.append(d / split_name)
            graph = layout_filter(lay, height, ass=sub, title_file=hook,
                                  font=TITLE_FONT, private=private, title_secs=secs,
                                  fps=render.fps_cap(s.output_fps, (info or {}).get("fps")))
            seek, audio = ["-ss", f"{f['trim_in']:.3f}", "-i", str(d / f["source"])], []
            # An input seek in an MPEG-TS recording lands on the next keyframe: the video started up to ~2 s after
            # the audio. For a .ts (or when asked) the whole source is decoded and cut exactly inside the graph,
            # before the subtitles and the headline, so their clock is the clip's own clock (0 at trim_in).
            if getattr(s, "accurate_seek", False) or str(f["source"]).lower().endswith(".ts"):
                cut = f"start={float(f['trim_in']):.3f}:duration={float(f['duration']):.3f}"
                seek = seek[2:]
                graph = graph.replace("[0:v]", f"[0:v]trim={cut},setpts=PTS-STARTPTS,", 1)
                audio = ["-af", f"atrim={cut},asetpts=PTS-STARTPTS"]
            return [*seek, "-t", f"{f['duration']:.3f}",
                    "-filter_complex", graph, "-map", "[v]", "-map", "0:a:0?", *audio,
                    "-c:v", "libx264", "-preset", s.x264_preset, "-crf", str(int(getattr(s, "render_crf", 21))),
                    "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", "-ar", "48000",
                    "-movflags", "+faststart", "-f", "mp4", str(tmp)]
        presence_due = render.needs_presence(lay, win)
        args = None if decide or presence_due else build(lay)
        async with (mt.media_slot() if mt else contextlib.nullcontext()):    # bounded encodes; wait at critical disk
            if presence_due:                       # a pinned split: is its camera picture in this clip?
                from . import avatar_follow, presence

                look = presence.check_clip if lay.get("follow") is False else avatar_follow.check_clip
                chk = await asyncio.to_thread(look, src_path, float(f.get("trim_in") or 0),
                                              float(f.get("duration") or 1), info, lay)
                lay = {**lay, "presence_check": {**chk, "window": win}}
                clip["layout"] = lay
                if not clip.get("_staged"):
                    cur = engine.store.clip(clip["id"]) or {}
                    if (cur.get("layout") or {}).get("presence") == lay["presence"]:
                        engine.store.update("clips", clip["id"], layout=lay)
                args = build(lay)
            elif decide and lay.get("mode") == "talk":   # who is on camera, part by part, on the cut itself
                from . import talk_layout

                dec = await asyncio.to_thread(talk_layout.analyze, str(src_path), float(f.get("trim_in") or 0),
                                              float(f.get("duration") or 1), info, out_h=height,
                                              title_secs=requested_secs)
                lay = render.resolve_talk(lay, dec, window=win)
                clip["layout"] = lay
                if not clip.get("_staged"):
                    cur = engine.store.clip(clip["id"]) or {}
                    if (cur.get("layout") or {}).get("mode") == "talk":
                        engine.store.update("clips", clip["id"], layout=lay)
                args = build(lay)
            elif decide:                           # the auto decision on the FULL window, inside the media slot
                dec, why = await framing.posting_decision(engine, clip, src_path, info)
                if dec:
                    lay = render.resolve_framing(lay, dec, window=win)
                else:
                    det = await facecam.detect_async(facecam.window_samples(src_path, float(f.get("trim_in") or 0),
                                                                            float(f.get("duration") or 1)),
                                                     info, rect=lay.get("facecam"))
                    lay = render.resolve(lay, det, window=win)
                    if why:                        # the preset asked for framing: say why it is not used
                        lay["resolved"]["framing_skipped"] = why
                    from . import avatar_find

                    if avatar_find.wanted(engine.store, clip, lay):   # no camera: a drawn avatar instead?
                        try:
                            found = await asyncio.to_thread(avatar_find.propose_clip, src_path,
                                                            float(f.get("trim_in") or 0),
                                                            float(f.get("duration") or 1), info)
                        except Exception:  # noqa: BLE001 - a suggestion for a person: the render goes on
                            log.exception("clip %s: looking for an avatar failed", clip["id"])
                            found = None
                        avatar_find.looked(engine.store, clip["channel_id"])
                        if found:
                            engine.store.merge_json("clips", clip["id"], "files",
                                                    {"avatar": {**found, "for": win}})
                clip["layout"] = lay               # the caller persists it (edits stage it with the rest)
                if not clip.get("_staged"):
                    cur = engine.store.clip(clip["id"]) or {}
                    if (cur.get("layout") or {}).get("mode") == "auto":
                        engine.store.update("clips", clip["id"], layout=lay)
                args = build(lay)
            budget = getattr(engine, "render_budget", None)
            if budget is None:
                rc, err = await run_ffmpeg(args, cwd=str(d))
            else:
                async with budget.render() as boost:
                    rc, err = await run_ffmpeg(args, cwd=str(d), boost=boost)
        if rc == 0:
            cap = (clip.get("captions") or {}).get(lang or "en") or {}
            silent_source = src_path if not f.get("audio") and cap.get("status") == "no_audio" else None
            gap = await asyncio.to_thread(av_gap, tmp, silent_source=silent_source)
            if gap is None:
                return 1, "could not verify the rendered video and audio start times. Check ffprobe and retry the render."
            if gap > SYNC_TOLERANCE_S:
                return 1, f"the rendered video and audio start {gap:.2f} s apart, so it is not used"
            os.replace(tmp, out)
        return rc, err
    finally:
        for name in hooks:
            (d / name).unlink(missing_ok=True)
        for t_ in temps:
            t_.unlink(missing_ok=True)
        tmp.unlink(missing_ok=True)


async def render_final(engine, clip_id: int, lang: str, notify: bool = True) -> None:
    async with engine.render_lock(clip_id):      # one render per clip at a time (pipeline vs. operator edits)
        await _render_final(engine, clip_id, lang, notify)


async def _render_final(engine, clip_id: int, lang: str, notify: bool = True) -> None:
    store = engine.store
    clip = store.clip(clip_id)
    if not clip or clip["status"] in ("discarded", "expired"):
        return
    out = engine.clip_dir(clip_id) / f"final_{lang}.mp4"
    t0 = time.time()
    title = (clip["captions"].get(lang) or {}).get("title") or clip["title"] or None
    swap, study = _study_before(engine, clip, lang, title)
    title = swap or title
    try:
        rc, err = await render_video(engine, clip, out, height=engine.settings.final_height, lang=lang, title=title)
    except asyncio.CancelledError:
        raise
    except Exception as e:                     # e.g. the hook file could not be written: a retryable failure
        rc, err = -1, f"{type(e).__name__}: {e}"
        if type(e).__name__ == "ColdError":    # the original is archived and could not be restored now: retryable
            rc, err = -1, str(e)
    if rc != 0:
        store.log(f"clip {clip_id}: final {lang} render failed: {err}", "error", clip_id=clip_id)
        store.merge_json("clips", clip_id, "captions", {lang: {**clip["captions"].get(lang, {}), "final_status": "failed",
                                                                "final_error": (err or f"ffmpeg exit {rc}")[-300:],
                                                                "final_failed_at": time.time()}})
        return
    store.mark(clip_id, f"final_{lang}")
    hold = getattr(engine.settings, "title_secs", 2.8) if title else 0.0
    fitted = await asyncio.to_thread(subtitle_fit, engine.clip_dir(clip_id), clip, lang, hold)
    with store._lock:
        c = store.clip(clip_id)
        files = c["files"]
        files.setdefault("final", {})[lang] = out.name
        fv = files.setdefault("final_version", {})
        fv[lang] = int(fv.get(lang, 0)) + 1         # media version: lets publishing tell edited clips apart
        files.setdefault("final_layout", {}).setdefault(lang, {})[str(fv[lang])] = _render_record(
            engine, clip, clip["layout"])
        caps = c["captions"]
        caps.setdefault(lang, {})["final_status"] = "ready"
        caps[lang].pop("final_error", None)
        caps[lang].pop("final_failed_at", None)
        caps[lang]["final_render_s"] = round(time.time() - t0, 2)
        if fitted is None:
            caps[lang].pop("fit", None)
        else:
            caps[lang]["fit"] = fitted
        store.update("clips", clip_id, files=files, captions=caps)
    await _study_after(engine, study, out, fv[lang])
    engine.emit("clip", {"id": clip_id})
    if notify:
        _notify(engine, clip_id, [lang])
    if lang == (c.get("source_lang") or lang):       # the preset may ask for a private framing preview (off by default)
        from . import framing
        framing.maybe_auto(engine, clip_id)
    from . import layout_repair  # an enrolled channel's unconfirmed camera split: repair once
    layout_repair.maybe_start(engine, clip_id, lang)


def caption_style(engine, play_res) -> dict | None:
    """The preset's ASS caption style for this resolution (None: subs.default_style)."""
    f = getattr(engine.settings, "caption_style", None)
    return f(play_res) if callable(f) else None


PAYOFF_MAX_S = 8.0     # most source added after a countdown (~6 MB at 6 Mbit/s), only for such clips


class _Payoff(Exception):
    """Raised from the speech pass before anything is captioned: the clip wants a payoff tail first."""

    def __init__(self, reason: str, transcript: dict):
        super().__init__(reason)
        self.reason, self.transcript = reason, transcript


async def payoff_tail(engine, clip_id: int, buffers, reason: str) -> bool:
    """Up to PAYOFF_MAX_S more seconds from the rolling buffer for a clip whose speech shows a countdown still
    running at its end. True when the window grew. Order, so a final never holds a second that was not captioned
    and language-checked: (1) source.ts grows atomically and files.payoff_tail records it (a second call does
    nothing); (2) audio.wav and preview.mp4 of the longer window are made beside the old ones; (3) both are
    swapped in and files.duration, window_end and the layout grow in one transaction, all or nothing (_swap_in).
    post_cut then captions and checks the new audio.wav before any final. A failure anywhere leaves the old
    window with its own audio and preview, whose transcript post_cut reuses. Never raises."""
    from .clipper import extend_source
    store = engine.store
    clip = store.clip(clip_id) or {}
    f = clip.get("files") or {}
    if f.get("payoff_tail") or f.get("source_end") is None or not f.get("source") or not f.get("audio"):
        return False
    d = engine.clip_dir(clip_id)
    trim_in, dur0 = float(f["trim_in"]), float(f["duration"])
    start = float(f["source_t0"]) + trim_in
    max_s = min(PAYOFF_MAX_S, float(engine.settings.max_clip_seconds) - dur0)   # never past the app's longest clip
    if max_s < 1:
        store.log(f"clip {clip_id}: payoff tail skipped ({reason}): the clip is already at its longest", clip_id=clip_id)
        return False
    until = start + dur0 + max_s
    wav_tmp, prev_tmp = d / "audio.tail.wav", d / "preview.tail.mp4"
    try:
        async with engine.render_lock(clip_id):
            new_end = await extend_source(buffers, clip["channel_id"], clip_id, d / f["source"],
                                          float(f["source_end"]), int(clip["epoch"]), until, max_s)
            if new_end is None:
                store.log(f"clip {clip_id}: payoff tail wanted ({reason}) but the buffer had nothing contiguous after "
                          f"the clip", clip_id=clip_id)
                return False
            store.merge_json("clips", clip_id, "files", {"source_end": new_end, "payoff_tail": {"reason": reason}})
            dur = min(until, new_end) - start
            new = store.clip(clip_id)
            new["files"]["duration"], new["_staged"] = dur, True    # the render's layout decision is stored below
            rc, err = await run_ffmpeg(["-i", str(d / f["source"]), "-ss", f"{trim_in:.3f}", "-t", f"{dur:.3f}",
                                        "-map", "0:a:0", "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le",
                                        str(wav_tmp)])
            if rc == 0:
                rc, err = await render_video(engine, new, prev_tmp, height=engine.settings.preview_height)
            if rc != 0:
                store.log(f"clip {clip_id}: payoff tail dropped ({reason}): {err}", "warn", clip_id=clip_id)
                return False
            if not (wav_tmp.stat().st_size and prev_tmp.stat().st_size):
                raise RuntimeError("the new audio or preview is empty")
            added = round(dur - dur0, 3)

            def commit():                          # one transaction: the window and its record grow together
                with store.tx():
                    store.merge_json("clips", clip_id, "files", {"duration": dur,
                                                                 "payoff_tail": {"reason": reason, "added_s": added}})
                    store.update("clips", clip_id, window_end=start + dur, layout=new["layout"])
            _swap_in([(prev_tmp, d / f["preview"]), (wav_tmp, d / f["audio"])], commit)
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001 - the clip goes on with the window it has
        store.log(f"clip {clip_id}: payoff tail dropped ({reason}): {type(e).__name__}: {e}", "warn", clip_id=clip_id)
        return False
    finally:
        wav_tmp.unlink(missing_ok=True)
        prev_tmp.unlink(missing_ok=True)
    store.log(f"clip {clip_id}: payoff tail +{added:.1f}s ({reason})", clip_id=clip_id)
    engine.emit("clip", {"id": clip_id})
    return True


def _swap_in(pairs: list, commit) -> None:
    """Put each new file (new, live) in place of the live one, then commit(): all or nothing. Every live file is
    moved aside before anything else changes; on Windows that move is refused while a reader holds the file (a
    preview open in the browser), so list that one first. On any failure the old files go back, audio before
    preview, and the record is not touched. The old files are removed only after commit()."""
    moved = []
    try:
        for _, cur in pairs:
            old = cur.with_name(cur.name + ".old")
            os.replace(cur, old)
            moved.append((old, cur))
        for new, cur in pairs:
            os.replace(new, cur)
        commit()
    except BaseException:
        for old, cur in reversed(moved):
            os.replace(old, cur)
        raise
    for old, _ in moved:  # after the commit the new window is real: a backup that cannot go yet is not a failure
        try:
            old.unlink(missing_ok=True)
        except OSError as e:  # e.g. held open on Windows; its name is the clip's own, so cleanup removes it later
            log.warning("could not remove %s yet: %s", old.name, type(e).__name__)


def _tail_bytes(d: Path, f: dict) -> int:
    """The most extra disk a payoff tail holds at once: the temporary copy of source.ts with up to PAYOFF_MAX_S
    of new segments (at the source's own rate), and the new audio (16 kHz mono s16) and preview made beside the
    old ones."""
    dur = float(f["duration"])
    grown = dur + PAYOFF_MAX_S
    span = max(1.0, float(f["source_end"]) - float(f["source_t0"]))
    return int((d / f["source"]).stat().st_size * (1 + PAYOFF_MAX_S / span) + 32000 * grown
               + (d / f["preview"]).stat().st_size * grown / max(1.0, dur))


async def post_cut(engine, clip_id: int, buffers=None, room=None, reuse: Optional[dict] = None) -> None:
    """buffers + room (a callable given the bytes a tail needs, _tail_bytes: "" when the app has that space, else
    why not) let a clip
    whose speech shows a countdown still running at its end grow by a payoff tail before it is captioned; a
    resumed clip gets neither. reuse: the speech pass already made for this exact audio.wav."""
    from . import payoff
    from .language_policy import channel_pref, decide, original_language_check  # owned by the selection side
    store = engine.store
    clip = store.clip(clip_id)
    d = engine.clip_dir(clip_id)
    files = clip["files"] or {}
    tail = (buffers is not None and room is not None and files.get("source_end") is not None
            and not files.get("payoff_tail"))
    if not clip["files"].get("audio"):
        # no audio track: a playable draft held for review (finals can still be rendered on request)
        store.update("clips", clip_id, status="ready",
                     captions={**{l: {"status": "no_audio", "final_status": "on_request"} for l in LANGS},
                               "asr": {"speech_status": "no_speech", "speech_note": "clip has no audio track"}})
        engine.emit("clip", {"id": clip_id})
        return
    store.update("clips", clip_id, status="captioning",
                 captions={l: {"status": "pending"} for l in LANGS})
    loop = asyncio.get_running_loop()
    ready_q: asyncio.Queue = asyncio.Queue()
    ch = store.channel(clip["channel_id"]) or {"settings": {}}
    glossary = (ch["settings"] or {}).get("glossary") or []
    play_res = size_for(engine.settings.final_height)
    style = caption_style(engine, play_res)
    render_both = getattr(engine.settings, "render_languages", "original") == "both"

    holder: dict = {}

    def on_ready(lang, paths, secs):
        now = time.time()
        store.mark(clip_id, f"{lang}_ready", now)
        store.merge_json("clips", clip_id, "captions",
                         {lang: {"status": "ready", **{k: _rel(d, v) for k, v in paths.items()}}})
        loop.call_soon_threadsafe(ready_q.put_nowait, lang)

    prompts = speech_prompts(engine, store.clip(clip_id))
    early = engine.early_asr.pop(clip_id, None)
    if early and "future" not in early:
        early = None                               # early pass never got submitted; transcribe the whole clip

    class _Keep:                       # keeps the transcript so titles can be made before translation ends
        def __init__(self, tr): self.tr = tr
        def transcribe(self, wav):
            if reuse is not None:
                t = reuse
            else:
                t = split_transcribe(self.tr, wav, early, d, prompts) if early else _tx(self.tr, wav, prompts=prompts)
            if t.get("speech_status") == "no_speech":
                # Whisper can hallucinate text over music/game audio: keep it for audit, caption nothing
                t = {**t, "discarded_segments": t["segments"], "segments": []}
            elif t.get("speech_status") == "speech":
                why = tail and payoff.pending(t, float(files.get("duration") or 0))
                if why:                            # decided before any caption, check or final uses this audio
                    try:
                        refused = room(_tail_bytes(d, files))
                    except Exception as e:  # noqa: BLE001 - unknown space is no space
                        refused = f"{type(e).__name__}: {e}"
                    if not refused:
                        raise _Payoff(why, t)
                    store.log(f"clip {clip_id}: payoff tail skipped ({why}): {refused}", clip_id=clip_id)
                t["check_pending"] = True          # original-language check runs before translation
            # persist speech status BEFORE any language-ready dispatch: the auto-post policy reads it
            t["analysed_trim_in"] = float((clip.get("files") or {}).get("trim_in") or 0)  # the times' clock
            store.merge_json("clips", clip_id, "captions", {"asr": {k: t.get(k) for k in ASR_KEYS}})
            holder["transcript"] = dict(t)
            return t

    def check_original(t):
        """Runs in the ASR thread after the source captions and before translation: positive per-window evidence
        that the speech is coherently in the detected language. Persisted before any automatic render."""
        if t.get("speech_status") == "speech":
            tr = get_captioner(engine)[0]
            try:
                w = tr.window_languages(wav_path, t["segments"]) if hasattr(tr, "window_languages") else {"windows": []}
            except Exception as e:
                w = {"windows": [{"start": 0, "end": 0, "lang": "", "prob": 0, "error": str(e)[:120]}]}
            t["windows"] = w["windows"]
            t["original_check"] = original_language_check(t.get("language"), w["windows"])
        t["check_pending"] = False
        store.merge_json("clips", clip_id, "captions", {"asr": {k: t.get(k) for k in ASR_KEYS}})
        loop.call_soon_threadsafe(ready_q.put_nowait, CHECKED)

    wav_path = str(d / clip["files"]["audio"])

    def work():
        from .captions.pipeline import caption_clip
        tr, tl = get_captioner(engine)
        # the other language only when the preset makes both finals and there is speech to translate
        return caption_clip(wav_path, d, _Keep(tr), tl, play_res=play_res, glossary_terms=glossary,
                            on_ready=on_ready, before_translate=check_original, style=style,
                            translate=lambda t: render_both and t.get("speech_status") == "speech")

    fut = asyncio.wrap_future(engine.asr_pool.submit(work))
    ready: set[str] = set()
    checked = False
    target: Optional[str] = None
    rendered: list[str] = []

    async def maybe_render():
        # preset render_languages="both": the other language follows the original-language final automatically
        for lang in ([target] + [x for x in LANGS if x != target] if render_both and target else [target]):
            if checked and lang and lang in ready and lang not in rendered:
                # the editorial check runs on the actual clip (frames + speech + chat) BEFORE the expensive final; a
                # rejected moment is not rendered (an operator can still review it and render on request)
                if (await editorial_gate(engine, clip_id, holder.get("transcript"), lang)
                        and _worth_rendering(engine, clip_id, target, lang)):
                    await render_final(engine, clip_id, lang, notify=False)   # dispatch waits until analysis is saved
                rendered.append(lang)

    while len(ready) < len(LANGS) or not checked:
        getter = asyncio.ensure_future(ready_q.get())
        done, _ = await asyncio.wait({getter, fut}, return_when=asyncio.FIRST_COMPLETED)
        if getter not in done:
            getter.cancel()
            if isinstance(fut.exception(), _Payoff):   # nothing is captioned yet: grow the window, caption it whole
                p = fut.exception()
                grown = await payoff_tail(engine, clip_id, buffers, p.reason)
                return await post_cut(engine, clip_id, reuse=None if grown else p.transcript)
            if fut.exception() is not None:
                # keep whatever is usable (preview, original-language final); mark the rest failed, visibly
                e = fut.exception()
                msg = f"captions failed: {type(e).__name__}: {e}"[:300]
                missing = [l for l in LANGS if l not in ready]
                store.merge_json("clips", clip_id, "captions",
                                 {l: {"status": "failed", "error": msg} for l in missing})
                store.update("clips", clip_id, status="ready", error=f"{', '.join(missing)} {msg}")
                store.log(f"clip {clip_id}: {', '.join(missing)} {msg}", "error", clip_id=clip_id)
                _notify(engine, clip_id, rendered)
                engine.emit("clip", {"id": clip_id})
                return
            await asyncio.sleep(0)           # deliver callbacks the worker thread scheduled before finishing
            if ready_q.empty():
                break
            continue
        ev = getter.result()
        if (store.clip(clip_id) or {}).get("status") in ("discarded", "expired"):
            return
        if ev == CHECKED:
            checked = True
            asr = (store.clip(clip_id)["captions"] or {}).get("asr")
            sel = getattr(engine, "selection", None)
            fmt = sel.fmt(store.clip(clip_id)) if sel is not None else None
            pref = channel_pref((store.channel(clip["channel_id"]) or {}).get("settings"), fmt)
            dec = decide(asr, pref, fmt)
            target = dec["lang"] if dec["status"] == "ok" else None
            if target is None and sel is not None:     # nothing is rendered or judged: visible as held, not Ready
                sel.language_hold(clip_id, dec["reason"])
            store.merge_json("clips", clip_id, "captions", {
                "policy": {"render_default": target, "pref_at_render": pref, "reason": dec["reason"]},
                **{l: {"final_status": "on_request"} for l in LANGS if l != target and not (render_both and target)}})
            await maybe_render()
            continue
        if not ready:
            tr = holder.get("transcript") or {"segments": []}
            _set_titles(engine, clip_id, tr, tr.get("language", ev))
            store.update("clips", clip_id, source_lang=tr.get("language", ev), status="rendering")
        ready.add(ev)
        if checked and ev != target and not (render_both and target):
            store.merge_json("clips", clip_id, "captions", {ev: {"final_status": "on_request"}})
        await maybe_render()
    res = await fut
    if (store.clip(clip_id) or {}).get("status") in ("discarded", "expired"):
        return
    tr = res["transcript"]
    asr = {k: tr.get(k) for k in ASR_KEYS}
    patch = {"asr": asr}
    if asr.get("speech_status") == "no_speech":
        patch.update({l: {"status": "no_speech", "note": asr.get("speech_note", "")} for l in LANGS})
    else:                                           # not made on purpose: neither pending nor failed
        patch.update({l: {"status": "not_made", "final_status": "not_made",
                          "note": "only the spoken language is made (preset: original language)"}
                      for l in LANGS if l not in res["files"]})
    store.merge_json("clips", clip_id, "captions", patch)
    (d / "transcript.json").write_text(json.dumps(res["transcript"], ensure_ascii=False), encoding="utf-8")
    store.merge_json("clips", clip_id, "timings", {"caption_detail": {k: round(v, 3) for k, v in res["timings"].items()
                                                                       if isinstance(v, (int, float))}})
    store.update("clips", clip_id, status="ready")
    _notify(engine, clip_id, rendered)              # speech status + language check are persisted by now
    engine.emit("clip", {"id": clip_id})


async def editorial_gate(engine, clip_id: int, transcript: Optional[dict], lang: str) -> bool:
    """Run (or reuse) the clip's editorial verdict; False = do not render the final (rejected). Never raises: a failed
    check leaves the verdict missing (held, retried by the sweep) and the final is rendered as before."""
    from . import editorial
    clip = engine.store.clip(clip_id) or {}
    if ((clip.get("trigger") or {}).get("review") or {}).get("gameplay"):
        return True                                   # an operator already decided about this clip
    v = editorial.current(clip)
    sel = getattr(engine, "selection", None)
    if v is None:
        try:
            v = await editorial.check(engine, clip_id, transcript, fmt=sel.fmt(clip) if sel is not None else None)
        except Exception as e:                        # noqa: BLE001 - the sweep retries; nothing is lost
            engine.store.log(f"clip {clip_id}: editorial check failed: {type(e).__name__}: {e}", "warn",
                             clip_id=clip_id)
            return True
    if v and v.get("state") == "rejected":
        engine.store.merge_json("clips", clip_id, "captions", {lang: {
            "final_status": "held_editorial", "note": f"final not rendered: {v['reason']}"[:300]}})
        if sel is not None:
            sel.rejected(clip_id, v)
        return False
    return True


def _worth_rendering(engine, clip_id: int, target: str, lang: str) -> bool:
    """False: selection already holds or rejects this clip, so its full-size video (the most expensive step) is made
    only when a person asks for it on the clip page. Judged by the original language `target`: a translation never
    posts by itself, yet the preset asked for it. Never raises: when in doubt the video is made, as before."""
    from . import editorial
    sel, clip = getattr(engine, "selection", None), engine.store.clip(clip_id) or {}
    trig = clip.get("trigger") or {}
    if (sel is None or trig.get("kind") not in ("chat_spike", "audio_spike") or trig.get("input") == "vod_import"
            or (trig.get("review") or {}).get("gameplay") or editorial.current(clip) is None
            or (trig.get("topic") or {}).get("kind") in ("no_lookup_yet", "lookup_failed")):  # may still be answered
        return True
    try:
        if sel.gate(clip_id, target, final=False)["decision"] == "qualified":
            return True
    except Exception as e:                        # noqa: BLE001 - the gate runs again after the render
        engine.store.log(f"clip {clip_id}: selection before the render failed: {type(e).__name__}: {e}", "warn",
                         clip_id=clip_id)
        return True
    engine.store.merge_json("clips", clip_id, "captions", {lang: {"final_status": "on_request"}})
    return False


def _notify(engine, clip_id: int, langs) -> None:
    if engine.publisher:
        for lang in langs:
            try:
                engine.publisher.on_language_ready(clip_id, lang)
            except Exception as e:
                # nothing is lost: the next start hands ready finals without a decision/delivery over again
                engine.store.log(f"publisher hook failed (retried at the next start): {e}", "error", clip_id=clip_id)


# ---------------------------------------------------------------- split transcription
MIN_EARLY_S = 8.0


def _remove_split_wav(wav: Path) -> None:
    try:
        wav.unlink(missing_ok=True)
    except OSError as e:  # a file held open on Windows can be retired by maintenance later
        log.warning("could not remove %s yet: %s", wav.name, type(e).__name__)


async def early_transcribe(engine, clip_id: int, d: Path, prog: dict) -> None:
    """Pass A: speech recognition of the pre-roll that is already buffered at trigger time."""
    clip_start = prog["clip_start"]
    split = time.time() - clip_start - 1.0        # media up to ~now is in the buffer
    if split < MIN_EARLY_S:
        return
    pending = {"pending": True}
    engine.early_asr[clip_id] = pending
    wav = fut = None
    try:
        end = time.time() + 5
        while prog.get("fed_until", 0) < clip_start + split and time.time() < end:
            await asyncio.sleep(0.05)
        split = min(split, prog.get("fed_until", clip_start) - clip_start - 0.3)
        if split < MIN_EARLY_S or engine.early_asr.get(clip_id) is not pending:
            return
        wav = d / "audio_pre.wav"
        src = d / "source.ts"            # being written by the cut; holds everything fed so far
        rc, err = await run_ffmpeg(["-i", str(src), "-ss", f"{max(0.0, prog.get('trim_in', 0.0)):.3f}", "-t", f"{split:.3f}",
                                    "-map", "0:a:0", "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav)])
        if rc != 0:
            raise RuntimeError(err)
        tr, _ = await asyncio.to_thread(get_captioner, engine)
        if engine.early_asr.get(clip_id) is not pending:
            return                       # cut finished first / clip gone: skip, don't waste ASR time
        fut = engine.asr_pool.submit(_tx, tr, str(wav), None, speech_prompts(engine, engine.store.clip(clip_id)))
        # Only the worker reads this file. The clip can be cancelled or fall back to full ASR meanwhile.
        fut.add_done_callback(lambda _: _remove_split_wav(wav))
        engine.early_asr[clip_id] = {"split": split, "future": fut, "t0": time.time()}
    finally:
        if engine.early_asr.get(clip_id) is pending:
            engine.early_asr.pop(clip_id)
        if wav is not None and fut is None:
            _remove_split_wav(wav)


def speech_prompts(engine, clip: dict | None) -> dict | None:
    """The clip's selection-format words for speech recognition, or None (the original GTA VI words)."""
    sel = getattr(engine, "selection", None)
    try:
        fmt = sel.fmt(clip) if sel is not None and clip else None
    except Exception:  # noqa: BLE001 - captions never fail on a format lookup
        return None
    return getattr(getattr(fmt, "language", None), "speech_prompt", None) or None


def _tx(tr, wav, language: str | None = None, prompts: dict | None = None) -> dict:
    """tr.transcribe with the format's words when there are any (fakes and older transcribers take none)."""
    import inspect
    kw = {"language": language} if language else {}
    try:
        takes = "prompts" in inspect.signature(tr.transcribe).parameters
    except (TypeError, ValueError):
        takes = False
    return tr.transcribe(wav, **kw, prompts=prompts) if prompts is not None and takes else tr.transcribe(wav, **kw)


def split_transcribe(tr, wav_full, early: dict, d: Path, prompts: dict | None = None) -> dict:
    """Pass B (tail only) merged with pass A at a pause between words near the split point."""
    import subprocess
    fut = early["future"]
    if not fut.done() or fut.exception() is not None:
        return _tx(tr, wav_full, prompts=prompts)
    a = fut.result()
    split = early["split"]
    words_a = [w for s in a["segments"] for w in s.get("words", [])]
    # cut in the widest gap between A's words inside [split-4, split-1.5] (fallback split-2)
    cut, best = split - 2.0, -1.0
    for w1, w2 in zip(words_a, words_a[1:]):
        if split - 4.0 <= w1["end"] <= split - 1.5 and w2["start"] - w1["end"] > best:
            best, cut = w2["start"] - w1["end"], (w1["end"] + w2["start"]) / 2
    b_start = max(0.0, cut - 1.0)
    tail = d / "audio_tail.wav"
    try:
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *INPUT_THREADS,
                        "-ss", f"{b_start:.3f}", "-i", str(wav_full),
                        "-c:a", "pcm_s16le", str(tail)], check=True, **BACKGROUND)
        b = _tx(tr, str(tail), language=a["language"], prompts=prompts)
    finally:
        _remove_split_wav(tail)
    segs = []
    for s in a["segments"]:
        ws = [w for w in s.get("words", []) if w["start"] < cut]
        if ws:
            segs.append({"start": ws[0]["start"], "end": ws[-1]["end"], "text": "".join(w["word"] for w in ws).strip(), "words": ws})
    for s in b["segments"]:
        ws = [{**w, "start": round(w["start"] + b_start, 3), "end": round(w["end"] + b_start, 3)} for w in s.get("words", [])]
        ws = [w for w in ws if w["start"] >= cut]
        if ws:
            segs.append({"start": ws[0]["start"], "end": ws[-1]["end"], "text": "".join(w["word"] for w in ws).strip(), "words": ws})
    meta = {k: a.get(k) for k in ("language_share_en_es", "top_language", "top_language_probability", "no_speech_prob")}
    speech_s = round(sum(max(0.0, s["end"] - s["start"]) for s in segs), 2)
    from .captions.asr import classify_speech
    status, note = (classify_speech({a.get("top_language") or a["language"]: a.get("top_language_probability") or 0.0,
                                     a["language"]: a.get("language_probability") or 0.0}, a["language"], speech_s,
                                    a.get("duration", 0) + b.get("duration", 0), a.get("no_speech_prob") or 0.0)
                    if a.get("language_probability") is not None else ("speech", ""))
    return {**meta, "speech_s": speech_s, "speech_status": status, "speech_note": note,
            "language": a["language"], "language_probability": a.get("language_probability"),
            "duration": a.get("duration", 0) + b.get("duration", 0), "segments": segs,
            "timing": {"split_at_s": round(cut, 2), "pre_roll_s": a["timing"]["transcribe_s"],
                       "tail_s": b["timing"]["transcribe_s"]}}


def _set_titles(engine, clip_id: int, transcript: dict, src_lang: str) -> None:
    from .titles import make_title
    clip = engine.store.clip(clip_id)
    trig = clip["trigger"]
    msgs = trig.get("sample_messages") or []
    titles = {}
    sel = getattr(engine, "selection", None)  # effective selection format + title template (live_clipper.pipeline)
    bases = {}
    for lang in LANGS:
        try:
            if sel is not None:
                bases[lang], titles[lang] = sel.title(clip, transcript, msgs, trig.get("reason", ""), lang)
            else:
                titles[lang] = make_title(transcript, msgs, trig.get("reason", ""), lang=lang)
        except Exception as e:
            engine.store.log(f"title ({lang}) failed: {e}", "warn", clip_id=clip_id)
    if titles:
        # atomic merge: the caption thread may mark the other language ready meanwhile (no lost update)
        engine.store.merge_json("clips", clip_id, "captions", {
            lang: {"title": t, **({"title_base": bases[lang]} if lang in bases else {})}
            for lang, t in titles.items()})
        engine.store.update("clips", clip_id, title=titles.get("en") or titles.get(src_lang, ""))


# ---------------------------------------------------------------- operator edits
class EditError(ValueError):
    """Invalid edit input; nothing was scheduled or changed."""


EDIT_LANGS = ("en", "es")
TITLE_MAX = 100
LAYOUT_MODES = ("fit", "crop", "stack", "split", "auto", "talk")
MAX_SRT_BYTES = 200_000


def _num(v, name: str, lo: float, hi: float) -> float:
    import math
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
        raise EditError(f"{name} must be a finite number")
    v = float(v)
    if not lo <= v <= hi:
        raise EditError(f"{name} must be between {lo:g} and {hi:g}")
    return v


def contained(base: Path, rel: str) -> Path:
    """Resolve rel inside base or raise (no writes outside the clip directory)."""
    p = (base / rel).resolve()
    if base.resolve() not in p.parents:
        raise EditError(f"path escapes the clip directory: {rel!r}")
    return p


def validate_edit(engine, clip: dict, body: dict) -> dict:
    """Validate an edit request completely before anything is scheduled. Returns the normalized edit."""
    from .captions.subs import parse_srt
    if not isinstance(body, dict):
        raise EditError("edit body must be an object")
    unknown = set(body) - {"layout", "trim", "srt", "title"}
    if unknown:
        raise EditError(f"unknown edit fields: {sorted(unknown)}")
    out: dict = {}
    d = engine.clip_dir(clip["id"])
    files = clip["files"] or {}
    if not files.get("source") or not (d / files["source"]).is_file():
        cold = getattr(engine, "cold", None)
        if cold is not None and files.get("source") and cold.archived(clip["id"], files["source"]):
            raise EditError("cold: this clip's original is archived in the cold tier and is not restored yet")
        raise EditError("this clip has no source media any more (expired or discarded)")
    src_len = _duration(d / files["source"])
    if body.get("trim") is not None:
        t = body["trim"]
        if not isinstance(t, (list, tuple)) or len(t) != 2:
            raise EditError("trim must be [start, end] in seconds relative to the current clip start")
        a = _num(t[0], "trim start", -600, 600)
        b = _num(t[1], "trim end", -600, 600)
        new_in = files["trim_in"] + a
        if b - a < 2:
            raise EditError("trimmed clip would be shorter than 2 s")
        if b - a > engine.settings.max_clip_seconds:
            raise EditError(f"trimmed clip would be longer than {engine.settings.max_clip_seconds:g} s")
        if new_in < -0.05 or new_in + (b - a) > src_len + 0.05:
            raise EditError(f"trim must stay inside the captured source ({-files['trim_in']:.1f} s to "
                            f"{src_len - files['trim_in']:.1f} s relative to the clip start)")
        out["trim"] = (a, b)
    if body.get("layout") is not None:
        L = body["layout"]
        if not isinstance(L, dict) or not L:
            raise EditError("layout must be an object")
        bad = set(L) - {"mode", "zoom", "dy", "cx", "facecam", "gameplay", "facecam_frac", "pin"}
        if bad:
            raise EditError(f"unknown layout fields: {sorted(bad)}")
        n = {}
        if "mode" in L:
            if L["mode"] not in LAYOUT_MODES:
                raise EditError(f"layout mode must be one of {LAYOUT_MODES}")
            n["mode"] = L["mode"]
        for k, lo, hi in (("zoom", 1.0, 4.0), ("dy", -0.5, 0.5), ("cx", 0.0, 1.0), ("facecam_frac", 0.15, 0.6)):
            if k in L:
                n[k] = _num(L[k], f"layout {k}", lo, hi)
        for k in ("facecam", "gameplay"):
            if k in L:
                r = L[k]
                if not isinstance(r, (list, tuple)) or len(r) != 4:
                    raise EditError(f"layout {k} must be [x, y, w, h] as fractions of the source")
                x, y, w, h = (_num(v, f"layout {k}", 0, 1) for v in r)
                if w <= 0 or h <= 0 or x + w > 1.0001 or y + h > 1.0001:
                    raise EditError(f"layout {k} rectangle must lie inside the frame")
                n[k] = [x, y, w, h]
        if "pin" in L:
            if not isinstance(L["pin"], bool):
                raise EditError("layout pin must be true or false")
            n["pin"] = L["pin"]
        if n.get("mode") == "split" and "facecam" not in L and not (clip.get("layout") or {}).get("facecam"):
            raise EditError("split needs facecam coordinates [x, y, w, h] (or use auto)")
        out["layout"] = n
    if body.get("srt") is not None:
        S = body["srt"]
        if not isinstance(S, dict) or not S:
            raise EditError("srt must be an object like {\"en\": \"...\"}")
        dur = (out["trim"][1] - out["trim"][0]) if "trim" in out else files.get("duration") or src_len
        norm = {}
        for lang, text in S.items():
            if lang not in EDIT_LANGS:
                raise EditError(f"caption language must be one of {EDIT_LANGS}, not {lang!r}")
            if not isinstance(text, str) or not text.strip():
                raise EditError(f"{lang} captions must be non-empty SRT text")
            if len(text.encode()) > MAX_SRT_BYTES:
                raise EditError(f"{lang} captions are too large")
            try:
                cues = parse_srt(text)
            except Exception as e:
                raise EditError(f"{lang} captions are not valid SRT: {e}")
            if not cues:
                raise EditError(f"{lang} captions contain no cues")
            for c in cues:
                if not (0 <= c["start"] < c["end"] <= dur + 1.0):
                    raise EditError(f"{lang} cue {c['start']:.2f}-{c['end']:.2f} s is outside the clip (0-{dur:.1f} s)")
            cap = (clip["captions"] or {}).get(lang) or {}
            contained(d, cap.get("srt") or f"captions/{lang}.srt")
            norm[lang] = text
        out["srt"] = norm
    if body.get("title") is not None:
        T = body["title"]
        if not isinstance(T, dict) or not T:
            raise EditError('title must be an object like {"es": "..."}')
        titles = {}
        for lang, text in T.items():
            if lang not in EDIT_LANGS:
                raise EditError(f"title language must be one of {EDIT_LANGS}")
            if not isinstance(text, str):
                raise EditError(f"{lang} title must be text")
            t = " ".join(text.split())
            if not 1 <= len(t) <= TITLE_MAX:
                raise EditError(f"{lang} title must be 1-{TITLE_MAX} characters")
            if any(ord(ch) < 32 for ch in t):
                raise EditError(f"{lang} title contains control characters")
            if ((clip["captions"] or {}).get(lang) or {}).get("status") != "ready":
                raise EditError(f"no {lang} captions to title")
            titles[lang] = t
        out["title"] = titles
    if not out:
        raise EditError("nothing to change: send trim, layout, srt or title")
    return out


async def rerender_preview(engine, clip_id: int) -> None:
    clip = engine.store.clip(clip_id)
    d = engine.clip_dir(clip_id)
    async with engine.render_lock(clip_id):
        rc, err = await render_video(engine, clip, d / "preview.mp4", height=engine.settings.preview_height)
    if rc != 0:
        raise RuntimeError(err)


async def apply_edit(engine, clip_id: int, *, layout: dict | None = None, trim: tuple[float, float] | None = None,
                     srt: dict | None = None, title: dict | None = None) -> None:
    """Transactional edit: new captions and videos are produced in a staging area and swapped in only when
    every render succeeded. On any failure the existing clip (files, captions, DB row) is left untouched.
    Inputs must already be validated by validate_edit()."""
    from .captions.pipeline import load_words, regenerate_from_srt
    from .captions.subs import attach_words, parse_srt, shift_cues, to_srt
    store = engine.store
    d = engine.clip_dir(clip_id)
    stage = d / ".edit"
    play_res = size_for(engine.settings.final_height)
    style = caption_style(engine, play_res)
    async with engine.render_lock(clip_id):
        clip = store.clip(clip_id)
        if clip["status"] in ("discarded", "expired", "failed"):
            raise EditError(f"clip is {clip['status']}")
        shutil.rmtree(stage, ignore_errors=True)
        (stage / "captions").mkdir(parents=True)
        # No sender may use the old qualification while this edit runs or after it changes the files: every
        # language is held until the selection gate checks the new video (on_language_ready below). A failed
        # edit leaves the files as they were and restores the decisions. A decision against a language without
        # a video stands: there is nothing to send, and maybe no new video that would be checked.
        before_sel = (clip.get("trigger") or {}).get("selection") or {}
        if before_sel:
            store.merge_json("clips", clip_id, "trigger", {"selection": {
                lg: {**v, "decision": "held", "reasons": ["the clip is being edited; it is checked again after"]}
                for lg, v in before_sel.items() if isinstance(v, dict)
                and (v.get("decision") == "qualified" or lg in (clip["files"].get("final") or {}))}})
        new = json.loads(json.dumps(clip))           # in-memory candidate row
        new["_staged"] = True                        # renders stage an auto decision with the rest of the edit
        caps = new["captions"]
        langs: set[str] = set()
        try:
            if layout is not None:
                merged = {**new["layout"], **layout}
                if {"mode", "facecam"} & set(layout):  # an explicit operator choice: decided again from it
                    merged.pop("resolved", None)
                    merged.pop("presence", None)       # and trusted: the preset's presence check no longer applies
                    merged.pop("presence_check", None)
                elif "facecam_frac" in layout and merged.get("resolved"):
                    merged["resolved"] = {**merged["resolved"], "facecam_frac": layout["facecam_frac"]}
                new["layout"] = merged
                langs |= {l for l in LANGS if caps.get(l, {}).get("final_status") == "ready"}
            shift = 0.0
            if trim is not None:
                a, b = trim
                f = new["files"]
                shift = a
                f.update(trim_in=f["trim_in"] + a, duration=b - a)
                new["window_start"] = clip["window_start"] + a
                new["window_end"] = new["window_start"] + (b - a)
                langs |= set(f.get("final") or {})   # every finished video follows the new cut, captions or not
                for lang in LANGS:
                    c = caps.get(lang) or {}
                    if c.get("srt") and (lang not in (srt or {})):
                        cues = parse_srt(contained(d, c["srt"]).read_text(encoding="utf-8"))
                        cues = shift_cues(attach_words(cues, load_words(d / "captions", lang)), -shift, b - a)
                        (stage / f"{lang}.in.srt").write_text(to_srt(cues), encoding="utf-8")
                        regenerate_from_srt(stage / f"{lang}.in.srt", stage, lang, style=style, play_res=play_res,
                                            words=[w for x in cues for w in x.get("words", [])])
                        langs.add(lang)
            for lang, text in (srt or {}).items():
                (stage / f"{lang}.in.srt").write_text(text, encoding="utf-8")
                regenerate_from_srt(stage / f"{lang}.in.srt", stage, lang, style=style, play_res=play_res,
                                    words=load_words(d / "captions", lang, shift))
                caps[lang] = {**caps.get(lang, {}), "status": "ready", "edited": True}
                langs.add(lang)
            for lang, t in (title or {}).items():    # a new hook title re-renders that language's final only
                caps[lang] = {**caps.get(lang, {}), "title": t, "title_edited": True}
                if caps[lang].get("final_status") == "ready" or (new["files"].get("final") or {}).get(lang):
                    langs.add(lang)
            for lang in langs:                       # renders read the staged ASS
                if (stage / "captions" / f"{lang}.ass").exists():
                    caps.setdefault(lang, {})["ass"] = f".edit/captions/{lang}.ass"
            outs, fits = {}, {}
            if layout is not None or trim is not None:
                rc, err = await render_video(engine, new, stage / "preview.mp4", height=engine.settings.preview_height)
                if rc != 0:
                    raise RuntimeError(f"preview render failed: {err}")
                outs["preview.mp4"] = stage / "preview.mp4"
            for lang in sorted(langs):
                title = (caps.get(lang) or {}).get("title") or new["title"] or None
                rc, err = await render_video(engine, new, stage / f"final_{lang}.mp4", height=engine.settings.final_height,
                                             lang=lang, title=title)
                if rc != 0:
                    raise RuntimeError(f"{lang} render failed: {err}")
                outs[f"final_{lang}.mp4"] = stage / f"final_{lang}.mp4"
                hold = getattr(engine.settings, "title_secs", 2.8) if title else 0.0
                fits[lang] = await asyncio.to_thread(subtitle_fit, d, new, lang, hold)
        except BaseException:
            shutil.rmtree(stage, ignore_errors=True)
            if before_sel:                            # nothing changed: the earlier decisions stand again
                store.merge_json("clips", clip_id, "trigger", {"selection": before_sel})
            raise
        # ---- commit: journal first (so a crash can be rolled forward), then swap files, then update the row
        files = new["files"]
        fv = files.setdefault("final_version", {})
        for lang in langs:
            refs = ({"srt": f"captions/{lang}.srt", "vtt": f"captions/{lang}.vtt", "ass": f"captions/{lang}.ass"}
                    if (stage / "captions" / f"{lang}.srt").exists() else {})  # never name files not written
            caps[lang] = {**caps.get(lang, {}), **refs, "final_status": "ready"}
            if lang in fits:
                if fits[lang] is None:
                    caps[lang].pop("fit", None)
                else:
                    caps[lang]["fit"] = fits[lang]
            if f"final_{lang}.mp4" in outs:
                files.setdefault("final", {})[lang] = f"final_{lang}.mp4"
                fv[lang] = int(fv.get(lang, 0)) + 1
                files.setdefault("final_layout", {}).setdefault(lang, {})[str(fv[lang])] = _render_record(
                    engine, new, new["layout"])
        files["edit_count"] = int(files.get("edit_count", 0)) + 1
        if layout is not None:                    # a person's layout: never replaced automatically (layout_repair)
            files["layout_chosen"] = True
        files.pop("editing", None)
        files.pop("edit_incomplete", None)
        moves = [[f".edit/captions/{p.name}", f"captions/{p.name}"] for p in (stage / "captions").iterdir()]
        moves += [[f".edit/{name}", name] for name in outs]
        journal = {"moves": moves, "db": {"files": files, "captions": caps, "layout": new["layout"],
                                          "window_start": new["window_start"], "window_end": new["window_end"]}}
        _write_journal(stage, journal)
        try:
            commit_edit(engine, clip_id)
        except Exception as e:                    # same handling as a crash mid-swap: flag, hold deliveries
            store.merge_json("clips", clip_id, "files", {"edit_incomplete": f"{e}; re-run an edit to rebuild the media"})
            raise
    engine.emit("clip", {"id": clip_id})
    if engine.publisher:
        for lang in sorted(langs):
            engine.publisher.on_language_ready(clip_id, lang)


JOURNAL = "COMMIT.json"


def _write_journal(stage: Path, journal: dict) -> None:
    tmp = stage / (JOURNAL + ".tmp")
    with open(tmp, "w") as f:
        json.dump(journal, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, stage / JOURNAL)              # the edit is committed from here on


def commit_edit(engine, clip_id: int) -> str:
    """Apply (or finish applying) a journaled edit: move staged files into place, then write the row.
    Idempotent: safe to run again after a crash at any point. Returns "committed" or raises."""
    d = engine.clip_dir(clip_id)
    stage = d / ".edit"
    j = json.loads((stage / JOURNAL).read_text())
    (d / "captions").mkdir(exist_ok=True)
    missing = []
    for src, dst in j["moves"]:
        s, t = contained(d, src), contained(d, dst)
        if s.exists():
            os.replace(s, t)
        elif not t.exists():
            missing.append(dst)                       # neither staged nor in place: cannot be made consistent
    if missing:
        raise RuntimeError(f"edit swap incomplete, missing: {', '.join(missing)}")
    db = j["db"]
    engine.store.update("clips", clip_id, files=db["files"], captions=db["captions"], layout=db["layout"],
                        window_start=db["window_start"], window_end=db["window_end"])
    shutil.rmtree(stage, ignore_errors=True)
    return "committed"


def recover_edit(engine, clip_id: int) -> str:
    """At startup, for a clip whose edit reservation survived a crash.
    - no journal: the edit never committed -> drop staging; the last good media and row are untouched
    - journal:    roll forward (finish moves, write the row) so files and metadata agree
    - journal that cannot complete: keep the clip, flag it, and keep deliveries off it until it is fixed
    Returns "rolled_back" | "rolled_forward" | "incomplete" | "cleared"."""
    store = engine.store
    d = engine.clip_dir(clip_id)
    stage = d / ".edit"
    result = "cleared"
    if (stage / JOURNAL).exists():
        try:
            commit_edit(engine, clip_id)
            result = "rolled_forward"
        except Exception as e:
            store.merge_json("clips", clip_id, "files", {"editing": False,
                                                        "edit_incomplete": f"{e}; re-run an edit to rebuild the media"})
            store.log(f"clip {clip_id}: interrupted edit could not be completed ({e}); deliveries held", "error",
                      clip_id=clip_id)
            return "incomplete"
    elif stage.exists():
        shutil.rmtree(stage, ignore_errors=True)
        result = "rolled_back"
    store.merge_json("clips", clip_id, "files", {"editing": False})
    store.log(f"clip {clip_id}: edit interrupted by a restart -> {result.replace('_', ' ')}", "warn", clip_id=clip_id)
    return result


def _duration(p: Path) -> float:
    import subprocess
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(p)],
                       capture_output=True, text=True, **BACKGROUND)
    return float(r.stdout.strip() or 0)
