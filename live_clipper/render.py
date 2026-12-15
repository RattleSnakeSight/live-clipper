"""9:16 layouts as pure FFmpeg filtergraphs (no per-frame Python), suitable for gaming footage.

layout dict:
  mode: "auto"  (new clips) a detected or configured webcam inset -> "split"; otherwise "fit" (live_clipper/facecam.py).
                The decision is stored once per clip in layout["resolved"] and reused by every later render.
        "split" facecam on top (facecam_frac, default 0.32 of the height), the WHOLE gameplay frame below, aspect
                kept, centred in its panel over a blurred backdrop of itself; the inset is smoothed out of the
                gameplay panel so the face is not shown twice. Nothing of the gameplay or HUD is cropped. Captions
                sit in the padding just below the seam (never over the gameplay); the hook just above the seam.
        "fit"   full gameplay scaled to width over a blurred fill (nothing is cut off)
        "crop"  9:16 crop of the gameplay; cx (0..1) horizontal centre, zoom >= 1
        "stack" facecam region on top, gameplay crop below (older preset, kept as it was)
        "fill"  automatic framing (live_clipper.framing; private previews only): camera crop on top (facecam_frac),
                the game cropped to FILL the rest; `camera` and `game` are normalised source rects; `hide` (optional)
                is the stream's camera, smoothed out of the game picture
  zoom: float        fit/crop zoom (fit: >1 crops the sides a bit for a bigger picture)
  dy: float          fit: vertical offset of the gameplay as a fraction of output height
  cx: float          crop centre x (0..1)
  facecam: [x,y,w,h] normalized source rect (stack; split: the camera area). A split with its own facecam (a
                     preset or a person's choice, pinned_split) shows the smallest panel-shaped window around the
                     whole area (render_window) and its headline below the seam, never over the camera
  gameplay: [x,y,w,h] normalized source rect (stack; default centre region)
  facecam_frac: float  share of output height for the facecam (stack, default 0.36)
  presence: dict     split with facecam (opt-in): a reference of the camera picture the clip's frames must match
                     (live_clipper.presence); the result per window is kept in presence_check
  minimap: [x,y,w,h] fill or pinned split (opt-in, a preset's layout): the game's minimap as a normalised source
                     rect, shown in the camera panel beside a narrower camera crop (minimap_box), so it never covers
                     the game; captions then sit at the seam. A pinned split with it renders as a fill (pinned_fill):
                     the camera area filling its part beside the minimap, the game cropped to fill the rest
  minimap_at: "left" | "right"  the side of the camera panel it takes (default right)
"""
from __future__ import annotations

import math
import os
import time

DEFAULT_LAYOUT = {"mode": "fit", "zoom": 1.0, "dy": -0.06, "cx": 0.5,
                  "facecam": [0.0, 0.0, 0.25, 0.3], "gameplay": [0.1, 0.0, 0.8, 1.0], "facecam_frac": 0.36}
LAYOUT_VERSION = 1
SPLIT_FRAC = 0.32                       # measured reference: 32 % facecam, 68 % gameplay, full-width seam
SPLIT_CAPTION_GAP = 0.015               # split: captions sit just below the seam, in the padding above the gameplay
HOOK_SIZE, PINNED_HOOK_SIZE = 0.038, 0.032   # headline font size (share of the height); pinned: 20 chars fit the safe width
SOURCE_16_9 = (1920, 1080)
CARD_TOP, CARD_SIZE, CARD_LINE = 0.012, 0.032, 1.6   # fill headline cards: gap under the seam, font size, line height
MINIMAP_KEYS = ("minimap", "minimap_at")
MINIMAP_W, MINIMAP_GAP = 0.3, 0.015   # widest minimap (share of the width); gap to the camera and the seam

# Before -i: a single decoder and one worker for each simple graph (including audio resampling).
INPUT_THREADS = ("-threads", "1", "-filter_threads", "1")


def thread_limited_args(args: list[str], *, boost: bool = False) -> list[str]:
    """Budget one single-input preview, final or audio extraction. Leave the media arguments intact."""
    if "-c:v" not in args:
        return [*INPUT_THREADS, *args]
    # Two renders can overlap each other and CPU transcription. FFmpeg and x264 size separate pools.
    cpus = os.cpu_count() or 1
    if boost:
        decoder, filters, encoder = 2, 3, 6
    else:
        decoder, filters, encoder = 1, 2 if cpus >= 12 else 1, max(1, min(3, cpus // 4))
    # Scope the encoder to the video output, never the preview's second (WAV) output.
    video = args.index("-c:v")
    return ["-threads", str(decoder), "-filter_threads", "1", "-filter_complex_threads", str(filters),
            *args[:video], "-threads:v", str(encoder), *args[video:]]


def minimap_box(raw: dict, W: int, H: int) -> tuple[int, int, int, int]:
    """Output rect (x, y, w, h) of a fill layout's minimap: the source box scaled as large as fits in the camera panel
    inside the platform safe area (captions.subs.SAFE_*: below the top bar, off the sides), at most MINIMAP_W wide,
    resting just above the seam on the right (or minimap_at "left"). The camera crop takes the rest of the panel."""
    from .captions.subs import SAFE_SIDE, SAFE_TOP

    src = raw.get("source") or []
    sw, sh = src if len(src) == 2 and src[0] and src[1] else SOURCE_16_9
    mw, mh = float(raw["minimap"][2]) * sw, float(raw["minimap"][3]) * sh
    fh, gap = _even(H * float(raw.get("facecam_frac", SPLIT_FRAC))), int(W * MINIMAP_GAP)
    k = min(W * MINIMAP_W / mw, (fh - gap - H * SAFE_TOP) / mh)
    w, h = int(mw * k) // 2 * 2, int(mh * k) // 2 * 2
    x = math.ceil(W * SAFE_SIDE) if raw.get("minimap_at") == "left" else int(W * (1 - SAFE_SIDE)) - w
    return x, fh - gap - h, w, h


def pinned_fill(raw: dict, W: int, H: int) -> dict:
    """A pinned split with a minimap as a fill layout: the camera area fills its part of the panel beside the minimap
    copy (its middle, never anything outside it), the game is cropped to fill the rest and kept clear of the camera,
    or the camera is hidden in it (framing._game, as automatic framing does)."""
    from .framing import _game

    src = raw.get("source") or []
    sw, sh = src if len(src) == 2 and src[0] and src[1] else SOURCE_16_9
    game = _game(list(raw["facecam"]), sw, sh, W, H)
    return {**raw, "mode": "fill", "source": [sw, sh], "camera": raw["facecam"], "game": game["crop"],
            "hide": game["hide"]}


def pinned_split(L) -> bool:
    """A split whose camera area was given (a preset or a person's choice), not an automatic decision."""
    return isinstance(L, dict) and L.get("mode") == "split" and bool(L.get("facecam"))


def render_window(box, frac: float = SPLIT_FRAC, source=None) -> list[float]:
    """The source area a pinned split shows in its top panel: the smallest window with the panel's aspect that holds
    the whole camera box, inside the frame. It grows sideways (or up and down) around the box and moves the other
    way at a frame edge; only a box the frame cannot hold in that aspect leaves room that the panel pads.
    shortcut: a layout without its source size is taken as 16:9, the shape every supported capture has."""
    sw, sh = source if source and len(source) == 2 and source[0] and source[1] else SOURCE_16_9
    a = 9 / 16 / float(frac) * sh / sw                # panel width / height in shares of the source
    bx, by, bw, bh = (float(v) for v in box)
    w, h = min(1.0, max(bw, bh * a)), min(1.0, max(bh, bw / a))
    x = min(max(bx + bw / 2 - w / 2, 0.0), 1.0 - w)
    y = min(max(by + bh / 2 - h / 2, 0.0), 1.0 - h)
    return [round(v, 4) for v in (x, y, w, h)]


def is_legacy_default(L) -> bool:
    """A channel layout that only carries the old built-in default (fit): treated as "auto" for NEW clips.
    {"mode": "fit", "pin": true} keeps fit deliberately."""
    if not isinstance(L, dict) or not L:
        return True
    if L.get("pin") or set(L) - set(DEFAULT_LAYOUT):
        return False
    return L.get("mode", "fit") == "fit" and all(L[k] == DEFAULT_LAYOUT[k] for k in L if k != "mode")


def channel_layout(L) -> dict:
    """The layout a NEW clip of this channel starts with. Explicit presets and coordinates are kept as they are."""
    return {"mode": "auto"} if is_legacy_default(L) else dict(L)


def window_key(source: str, size: int, trim_in: float, duration: float) -> dict:
    """The exact media a decision was made on: a later render reuses it only for the same window."""
    return {"source": str(source), "size": int(size), "trim_in": round(float(trim_in), 3),
            "duration": round(float(duration), 3)}


def needs_presence(L, window: dict | None = None) -> bool:
    """A pinned split with a presence reference (live_clipper.presence) not yet checked on this window, or
    checked the other way (followed or still, live_clipper.avatar_follow)."""
    from . import avatar_follow, presence

    done = L.get("presence_check") or {} if isinstance(L, dict) else {}
    how = None if isinstance(L, dict) and L.get("follow") is False else avatar_follow.VERSION
    return (isinstance(L, dict) and L.get("mode") == "split" and bool(L.get("presence"))
            and (done.get("window") != window or done.get("version") != presence.VERSION
                 or done.get("follow") != how))


def followed(L) -> dict | None:
    """The check of a pinned split whose top panel follows its avatar (live_clipper.avatar_follow): it passed,
    it has a path, and the layout does not ask for the still window ("follow": false)."""
    from . import avatar_follow

    chk = L.get("presence_check") if isinstance(L, dict) and pinned_split(L) and L.get("presence") else None
    if not isinstance(chk, dict) or L.get("follow") is False or not chk.get("ok"):
        return None
    return chk if chk.get("follow") == avatar_follow.VERSION and chk.get("path") and chk.get("size") else None


def follow_position(keys: list) -> tuple[str, str]:
    """crop x and y (frame shares, as functions of the clip's time) along a followed window's path: straight
    lines between its points, the first held before it and the last after it."""
    keys = ([[0.0, *keys[0][1:]]] if keys[0][0] > 0 else []) + [list(k) for k in keys]

    def along(i: int) -> str:
        e = f"{keys[-1][i]:.4f}"
        for a, b in reversed(list(zip(keys, keys[1:], strict=False))):
            flat = abs(b[i] - a[i]) < 1e-4 or b[0] <= a[0]
            seg = f"{a[i]:.4f}" if flat else f"{a[i]:.4f}+({b[i] - a[i]:.4f})*(t-{a[0]:.3f})/{b[0] - a[0]:.3f}"
            e = f"if(lt(t,{b[0]:.3f}),{seg},{e})"
        return e

    return along(1), along(2)


def needs_detection(L, window: dict | None = None) -> bool:
    """An auto layout needs a (new) decision for this window. A channel calibration (auto + facecam) is validated
    per window too; an explicit split with coordinates (operator edit or channel preset) never is."""
    if not isinstance(L, dict) or L.get("mode") not in ("auto", "talk"):
        return False
    r = L.get("resolved")
    if not isinstance(r, dict) or not r or (window is not None and r.get("window") != window):
        return True
    if L["mode"] == "talk":
        from . import talk_layout

        return r.get("mode") != "talk" or r.get("talk_version") != talk_layout.VERSION
    return False


def resolve_talk(L: dict, decision: dict, now: float | None = None, window: dict | None = None) -> dict:
    """A talk layout with its decision for this window (live_clipper.talk_layout.analyze)."""
    r = {**decision, "layout_version": LAYOUT_VERSION, "resolved_at": round(now or time.time(), 3), "window": window}
    return {**L, "resolved": r}


def resolve(L: dict, det: dict | None = None, now: float | None = None, window: dict | None = None) -> dict:
    """The clip layout with the decision for this window stored under "resolved" (reused by every later render of
    the same window). A calibrated area is used only when det validated it in this window."""
    if not isinstance(L, dict) or L.get("mode") != "auto":
        return L
    frac = float(L.get("facecam_frac", SPLIT_FRAC))
    if det and det.get("facecam"):
        r = {"mode": "split", "facecam": det["facecam"], "facecam_frac": frac, "fallback": None, "detector": det}
    else:
        why = (det or {}).get("reason") or ("the calibrated webcam area was not validated in this window"
                                            if L.get("facecam") else "no detection ran")
        r = {"mode": "fit", "fallback": why, "detector": det or {}}
    r.update(layout_version=LAYOUT_VERSION, resolved_at=round(now or time.time(), 3),
             source=(det or {}).get("source"), window=window)
    return {**L, "resolved": r}


def resolve_framing(L: dict, decision: dict, now: float | None = None, window: dict | None = None) -> dict:
    """The clip layout with a confident automatic framing decision (live_clipper.framing) as its resolved layout:
    every later render of the same window (finals in each language, re-renders) uses the same framing."""
    r = {**decision["layout"], **{k: L[k] for k in MINIMAP_KEYS if k in L},     # the preset's minimap
         "framing_version": decision.get("version"), "fallback": None,
         "framing": {"status": decision.get("status"), "game_note": (decision.get("game") or {}).get("note"),
                     "inset": (decision.get("camera") or {}).get("inset")},
         "layout_version": LAYOUT_VERSION, "resolved_at": round(now or time.time(), 3), "window": window}
    return {**L, "resolved": r}


def framing_decided(L) -> bool:
    """A "fill" layout that is the clip's own framing decision (not a raw layout from an edit or a preset)."""
    e = effective(L)
    return e.get("mode") == "fill" and bool(e.get("framing_version")) and bool((L or {}).get("resolved"))


def preview_layout(L: dict) -> dict:
    """Provisional decision for the cut-time preview only, without probing any frames: always the whole frame (a
    calibrated area is never used before it is validated). The first final decides on the full clip window."""
    if not isinstance(L, dict) or L.get("mode") != "auto" or L.get("resolved"):
        return L
    return {**L, "preview": {"mode": "fit", "provisional": True,
                             "fallback": "preview: the layout is decided at the first final render"}}


def effective(L) -> dict:
    """What a render uses: an auto layout's final decision, else its provisional preview decision, else the whole
    frame; any other layout as it is."""
    L = L or {}
    if L.get("mode") == "talk":                    # undecided (a cut-time preview): the whole frame
        r = L.get("resolved")
        return dict(r) if isinstance(r, dict) and r.get("mode") == "talk" else {"mode": "fit"}
    if L.get("mode") == "auto":
        if L.get("resolved"):
            return dict(L["resolved"])
        if L.get("preview"):
            return dict(L["preview"])
        return {"mode": "fit"}
    return L


def snapshot(L) -> dict:
    """The per-render record (files.final_layout[lang][media_version]): what this exact render used."""
    e = effective(L)
    mode = e.get("mode", "fit")
    if mode == "fill" and not framing_decided(L):
        mode = "fit"                                # what a final actually renders for a raw fill layout
    snap = {"layout_version": LAYOUT_VERSION, "requested": (L or {}).get("mode", "fit"), "mode": mode,
            "facecam": e.get("facecam") if mode in ("split", "stack") else None,
            "facecam_frac": (float(e.get("facecam_frac", SPLIT_FRAC)) if mode == "split" else
                             float(e.get("facecam_frac", DEFAULT_LAYOUT["facecam_frac"])) if mode == "stack" else None),
            "fallback": e.get("fallback"), "confidence": (e.get("detector") or {}).get("confidence")}
    if mode == "fill":                              # automatic framing: recorded only when it applies
        snap["framing"] = e.get("framing")
        if e.get("minimap"):
            snap["minimap"] = e["minimap"]
    if mode == "talk":
        from . import talk_layout

        snap.update(talk_layout.summary(e))
    if e.get("framing_skipped"):
        snap["framing_skipped"] = e["framing_skipped"]
    if mode == "split" and pinned_split(L) and e.get("minimap"):     # the camera area fills its part (pinned_fill)
        snap["minimap"] = e["minimap"]
    elif mode == "split" and pinned_split(L):
        snap["render_window"] = render_window(e["facecam"], snap["facecam_frac"], e.get("source"))
        if chk := followed(L):                      # what the top panel showed instead: the window along this path
            snap["follow"] = {"version": chk.get("follow"), "size": chk["size"], "path": chk["path"]}
    if mode == "split" and (L or {}).get("mode") == "split" and L.get("presence"):   # live_clipper.presence
        chk = L.get("presence_check") or {"reason": "the check did not run"}
        snap["presence"] = {"matched": chk.get("matched", 0), "of": chk.get("of", 0), "ok": bool(chk.get("ok")),
                            "reason": chk.get("reason"), "version": chk.get("version")}
    return snap


def _below_camera(layout) -> bool:
    """Protect the camera panel on pinned splits and automatic posting renders."""
    return pinned_split(layout) or bool(layout and layout.get("framing_posting")
                                        and effective(layout).get("mode") == "split")


def split_ass(src, dst, layout, hold: float = 0.0, title_lines: int = 0) -> str:
    """For a split render, or a fill render with a minimap: a copy of the ASS file whose styles sit top-centred just
    below the seam (never over the gameplay). Returns dst; any other layout returns src unchanged.
    hold: a split's headline shows below the seam for this many seconds. Lines starting before then keep the
    file's own (safe) placement, so they never run into it. A minimap fill moves those lines just below its
    headline cards (title_lines of them) instead, so they stay near the seam, off the fight."""
    from pathlib import Path
    e = effective(layout)
    mini = e.get("mode") == "fill" and bool(e.get("minimap"))
    if not (mini or e.get("mode") == "split" and e.get("facecam")):
        return str(src)
    text = Path(src).read_text(encoding="utf-8")
    play_h = 1280
    for line in text.splitlines():
        if line.startswith("PlayResY:"):
            try:
                play_h = int(line.split(":", 1)[1].strip())
            except ValueError:
                pass
    frac = float(e.get("facecam_frac", SPLIT_FRAC))
    top = int(round((frac + SPLIT_CAPTION_GAP) * play_h))
    below = int(round((frac + CARD_TOP + title_lines * CARD_SIZE * CARD_LINE + SPLIT_CAPTION_GAP) * play_h))
    fmt, ev, own, out = None, None, {}, []
    hold = hold if _below_camera(layout) or mini else 0.0
    for line in text.splitlines():
        if line.startswith("Format:") and fmt is None and "Alignment" in line:
            fmt = [f.strip() for f in line.split(":", 1)[1].split(",")]
        elif line.startswith("Format:") and "Text" in line:
            ev = [f.strip() for f in line.split(":", 1)[1].split(",")]
        if line.startswith("Style:") and fmt:
            vals = [v.strip() for v in line.split(":", 1)[1].split(",")]
            if len(vals) == len(fmt):
                own[vals[0]] = (vals[fmt.index("Alignment")], vals[fmt.index("MarginV")])
                vals[fmt.index("Alignment")] = "8"              # top centre
                vals[fmt.index("MarginV")] = str(top)
                line = "Style: " + ",".join(vals)
        elif hold > 0 and ev and line.startswith("Dialogue:"):
            f = line.split(":", 1)[1].split(",", len(ev) - 1)
            hh, mm, ss = f[ev.index("Start")].strip().split(":")
            style = own.get(f[ev.index("Style")].strip())
            if style and int(hh) * 3600 + int(mm) * 60 + float(ss) < hold:
                if mini:
                    f[ev.index("MarginV")] = str(below)
                else:
                    f[ev.index("MarginV")] = style[1]
                    f[-1] = "{\\an" + style[0] + "}" + f[-1]
                line = "Dialogue:" + ",".join(f)
        out.append(line)
    Path(dst).write_text("\n".join(out) + "\n", encoding="utf-8")
    return str(dst)


def fps_cap(cap: int, src_fps: float | None) -> int:
    """The fps filter value: the configured cap only when the source is faster (never duplicate frames)."""
    if not cap or cap <= 0:
        return 0
    if src_fps and src_fps <= cap + 0.01:
        return 0
    return int(cap)


def _even(v: float) -> int:
    return max(2, int(round(v / 2)) * 2)


def _esc(path: str) -> str:
    return path.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'").replace(",", "\\,")


def talk_title_secs(raw: dict, seconds: float) -> float:
    """Keep the opening headline in one place. Stop before a different panel arrangement."""
    parts = raw.get("parts") or []
    if not parts or seconds <= 0:
        return 0.0
    seam = parts[0].get("band")
    if seam is not None:
        # Reserve the upper 11% of the picture for up to three lines, leaving 9% for subtitles.
        if not (isinstance(seam, (list, tuple)) and len(seam) == 2
                and all(isinstance(v, (int, float)) for v in seam)
                and 0.14 <= seam[0] < seam[1] <= 0.73 and seam[1] - seam[0] >= 0.20 - 1e-6):
            return 0.0
    for p in parts[1:]:
        if p.get("band") != seam:
            return min(seconds, p["start"])
    return seconds


def _talk_title_center(raw: dict, title_secs: float) -> float | None:
    if raw.get("mode") == "talk" and raw.get("parts"):
        part = raw["parts"][0]
        if part.get("band") and talk_title_secs(raw, title_secs):
            return part["band"][0] + 0.055
        middle = part.get("title_center")
        if (part.get("kind") == "group" and isinstance(middle, (int, float)) and 0.25 <= middle <= 0.6
                and title_secs <= min(part.get("title_checked_s", 0), part.get("end", 0))):
            return middle
    return None


def title_y(layout: dict | None, out_h: int, title_secs: float = 2.8) -> str:
    """Vertical position for the hook title: centred in the top fill for 'fit', else near the top."""
    raw = effective(layout)
    L = {**DEFAULT_LAYOUT, **raw}
    H = _even(out_h)
    if L["mode"] == "split":
        fh = _even(H * float(raw.get("facecam_frac", SPLIT_FRAC)))
        if _below_camera(layout):
            return str(fh + int(H * 0.012) + int(H * PINNED_HOOK_SIZE) // 2)
        return f"max(h*0.03\\,{fh}-text_h-h*0.025)"         # just above the seam, as in the reference
    if L["mode"] == "fit":
        W = _even(H * 9 / 16)
        top = (H - W * max(1.0, float(L["zoom"])) * 9 / 16) / 2 + float(L["dy"]) * H
        return f"max(h*0.03\\,({int(top)}-text_h)/2)"
    if (middle := _talk_title_center(raw, title_secs)) is not None:
        return f"h*{middle:.4f}-text_h/2"
    return "h*0.06"


SAFE_NAME = __import__("re").compile(r"^[A-Za-z0-9_.-]{1,64}$")


def layout_filter(layout: dict | None, out_h: int, *, ass: str | None = None,
                  title_file: str | list | None = None, title_secs: float = 2.8, font: str | None = None,
                  fps: int = 0, private: bool = False) -> str:
    """Return a -filter_complex graph from [0:v] to [v]. fps > 0 caps the output frame rate first.
    title_file: a plain file NAME (run ffmpeg with the clip folder as working directory) holding the UTF-8 hook text.
    The text itself never enters the filtergraph (quotes, commas, colons, percent signs or newlines in a hook used to
    break drawtext parsing); expansion=none keeps '%' literal."""
    raw = effective(layout)
    L = {**DEFAULT_LAYOUT, **raw}
    H = _even(out_h)
    W = _even(H * 9 / 16)
    mode = L["mode"]
    if mode == "talk" and title_file:
        title_secs = talk_title_secs(raw, title_secs)
        if title_secs <= 0:
            title_file = None
    if mode == "fill" and not (private or framing_decided(layout)):   # never a raw fill layout in a final
        raw, L, layout = {}, {**DEFAULT_LAYOUT}, {"mode": "fit"}
        mode = "fit"
    pin_mini = mode == "split" and pinned_split(layout) and bool(raw.get("minimap"))
    if pin_mini:                                    # camera + minimap on top, the game filling the rest
        raw = pinned_fill(raw, W, H)
    if (mode == "fill" or pin_mini) and raw.get("camera") and raw.get("game"):
        fh = _even(H * float(raw.get("facecam_frac", SPLIT_FRAC)))
        gh = H - fh
        cx, cy, cw, ch = (float(v) for v in raw["camera"])
        gx, gy, gw, ghh = (float(v) for v in raw["game"])
        src, hide = raw.get("source") or [], ""
        if raw.get("hide") and len(src) == 2:
            sw, sh = int(src[0]), int(src[1])
            hx, hy, hw, hh = (float(v) for v in raw["hide"])
            x0, y0 = max(1, int(hx * sw)), max(1, int(hy * sh))
            x1, y1 = min(sw - 2, int((hx + hw) * sw)), min(sh - 2, int((hy + hh) * sh))
            hide = f"delogo=x={x0}:y={y0}:w={max(1, x1 - x0)}:h={max(1, y1 - y0)}," if x1 > x0 and y1 > y0 else ""
        top = (f"[fc]crop=iw*{cw}:ih*{ch}:iw*{cx}:ih*{cy},"
               f"scale={W}:{fh}:force_original_aspect_ratio=increase:flags=lanczos,crop={W}:{fh}[top];")
        if raw.get("minimap"):                      # the source's minimap beside a narrower camera, never on the game
            mx, my, mw, mh = (float(v) for v in raw["minimap"])
            ix, iy, iw, ih = minimap_box(raw, W, H)
            gap = int(W * MINIMAP_GAP)
            px = 0 if ix > W // 2 else ix + iw + gap                  # the camera's left edge in the panel
            pw = (ix - gap if ix > W // 2 else W - px) // 2 * 2
            top = (f"[fc]crop=iw*{cw}:ih*{ch}:iw*{cx}:ih*{cy},"
                   f"scale={pw}:{fh}:force_original_aspect_ratio=increase:flags=lanczos,crop={pw}:{fh},"
                   f"pad={W}:{fh}:{px}:0:black[cam];"
                   f"[mm]crop=iw*{mw}:ih*{mh}:iw*{mx}:ih*{my},scale={iw}:{ih}:flags=lanczos[mini];"
                   f"[cam][mini]overlay=x={ix}:y={iy}[top];")
        g = (f"[0:v]split={3 if raw.get('minimap') else 2}[fc][gp]{'[mm]' if raw.get('minimap') else ''};{top}"
             f"[gp]{hide}crop=iw*{gw}:ih*{ghh}:iw*{gx}:ih*{gy},"
             f"scale={W}:{gh}:force_original_aspect_ratio=increase:flags=lanczos,crop={W}:{gh}[bot];"
             f"[top][bot]vstack=2,setsar=1[base]")
    elif mode == "fill":                            # no decision: never invent a crop
        L["mode"] = mode = "fit"
    if mode == "fill" or pin_mini:
        pass                                        # built above
    elif mode == "split" and raw.get("facecam"):
        fh = _even(H * float(raw.get("facecam_frac", SPLIT_FRAC)))
        gh = H - fh
        fx, fy, fw, fhh = (float(v) for v in raw["facecam"])
        src = raw.get("source") or []
        if pinned_split(layout):                    # the whole camera area, padded only if the frame cannot hold it
            wx, wy, ww, wh = render_window(raw["facecam"], float(raw.get("facecam_frac", SPLIT_FRAC)), src)
            place = f"iw*{wx}:ih*{wy}"
            if chk := followed(layout):             # the window goes where the avatar goes
                ww, wh = chk["size"]
                px, py = follow_position(chk["path"])
                place = f"x='iw*({px})':y='ih*({py})'"
            top = (f"[fc]crop=iw*{ww}:ih*{wh}:{place},"
                   f"scale={W}:{fh}:force_original_aspect_ratio=decrease:flags=lanczos,"
                   f"pad={W}:{fh}:(ow-iw)/2:(oh-ih)/2[top];")
        else:
            top = (f"[fc]crop=iw*{fw}:ih*{fhh}:iw*{fx}:ih*{fy},"
                   f"scale={W}:{fh}:force_original_aspect_ratio=increase:flags=lanczos,"
                   f"crop={W}:{fh}:(iw-ow)/2:(ih-oh)*0.3[top];")                 # head and shoulders, headroom kept
        if len(src) == 2 and src[0] and src[1]:     # smooth the inset out of the gameplay (delogo needs pixels)
            sw, sh = int(src[0]), int(src[1])
            mx, my = max(2, int(sw * 0.008)), max(2, int(sh * 0.008))        # the inset's own frame/border too
            x0, y0 = max(1, int(fx * sw) - mx), max(1, int(fy * sh) - my)
            x1, y1 = min(sw - 2, int((fx + fw) * sw) + mx), min(sh - 2, int((fy + fhh) * sh) + my)
            hide = f"delogo=x={x0}:y={y0}:w={max(1, x1 - x0)}:h={max(1, y1 - y0)}," if x1 > x0 and y1 > y0 else ""
        else:
            hide = ""
        g = (f"[0:v]split=3[fc][gp][bk];{top}"
             f"[bk]scale={W // 8}:{gh // 8}:force_original_aspect_ratio=increase,crop={W // 8}:{gh // 8},"
             f"boxblur=6:2,eq=brightness=-0.15:saturation=1.1,scale={W}:{gh}[bg];"
             f"[gp]{hide}scale={W}:{gh}:force_original_aspect_ratio=decrease:flags=lanczos[fg];"
             f"[bg][fg]overlay=x=(W-w)/2:y=(H-h)/2:shortest=1[bot];"            # whole frame, centred in its panel
             f"[top][bot]vstack=2,setsar=1[base]")
    elif mode == "split":                           # no coordinates: never invent a camera
        L["mode"] = mode = "fit"
    if mode == "talk" and not raw.get("parts"):     # never a talk layout without its decision
        L["mode"] = mode = "fit"
    if mode in ("split", "fill"):
        pass                                        # built above
    elif mode == "talk":
        from . import talk_layout

        g = talk_layout.graph(raw, W, H)
    elif mode == "crop":
        z = max(1.0, float(L["zoom"]))
        cx = min(1.0, max(0.0, float(L["cx"])))
        # crop a 9:16 window of height ih/z, centred at cx
        g = (f"[0:v]crop=w='min(iw,ih/{z}*9/16)':h='ih/{z}':"
             f"x='max(0,min(iw-ow,{cx}*iw-ow/2))':y='(ih-oh)/2',scale={W}:{H},setsar=1[base]")
    elif mode == "stack":
        fh = _even(H * float(L["facecam_frac"]))
        gh = H - fh
        fx, fy, fw, fhh = L["facecam"]
        gx, gy, gw, ghh = L["gameplay"]
        g = (f"[0:v]split=2[fc][gp];"
             f"[fc]crop=iw*{fw}:ih*{fhh}:iw*{fx}:ih*{fy},scale={W}:{fh}:force_original_aspect_ratio=increase,crop={W}:{fh}[top];"
             f"[gp]crop=iw*{gw}:ih*{ghh}:iw*{gx}:ih*{gy},scale={W}:{gh}:force_original_aspect_ratio=increase,crop={W}:{gh}[bot];"
             f"[top][bot]vstack=2,setsar=1[base]")
    else:  # fit
        z = max(1.0, float(L["zoom"]))
        fw = _even(W * z)
        dy = int(float(L["dy"]) * H)
        g = (f"[0:v]split=2[a][b];"
             f"[a]scale={W // 8}:{H // 8}:force_original_aspect_ratio=increase,crop={W // 8}:{H // 8},"
             f"boxblur=6:2,eq=brightness=-0.12:saturation=1.2,scale={W}:{H}[bg];"
             f"[b]scale={fw}:-2[fg];"
             f"[bg][fg]overlay=x=(W-w)/2:y=(H-h)/2+{dy}:shortest=1,setsar=1[base]")
    tail = "[base]"
    if ass:
        g += f";{tail}ass='{_esc(ass)}'[subs]"         # split: pass split_ass() output (captions below the seam)
        tail = "[subs]"
    if title_file and isinstance(title_file, (list, tuple)):     # fill (private previews): a card per line
        fontfile = f":fontfile='{_esc(font)}'" if font else ""
        size, lh = int(H * CARD_SIZE), int(H * CARD_SIZE * CARD_LINE)
        if mode == "fill":                          # just below the seam
            top = _even(H * float(raw.get("facecam_frac", SPLIT_FRAC))) + int(H * CARD_TOP)
        else:                                       # whole-frame fallback: centred in the empty band above the picture
            band = (H - W * max(1.0, float(L["zoom"])) * 9 / 16) / 2 + float(L["dy"]) * H
            top = max(int(H * 0.03), int((band - len(title_file) * lh) / 2))
        for i, name in enumerate(title_file):
            if not SAFE_NAME.match(name):
                raise ValueError("title_file must be a plain safe file name")
            g += (f";{tail}drawtext=textfile={name}:expansion=none{fontfile}:fontsize={size}:fontcolor=black:"
                  f"box=1:boxcolor=white:boxborderw={size // 3}:x=(w-text_w)/2:y={top + i * lh}:"
                  f"enable='lt(t,{title_secs})'[t{i}]")
            tail = f"[t{i}]"
        title_file = None
    if title_file:
        if not SAFE_NAME.match(title_file):
            raise ValueError("title_file must be a plain safe file name")
        fontfile = f":fontfile='{_esc(font)}'" if font else ""
        scale = PINNED_HOOK_SIZE if _below_camera(layout) else HOOK_SIZE
        if _talk_title_center(raw, title_secs) is not None:
            scale = 0.022 if raw["parts"][0].get("band") else 0.025
        size = int(H * scale)
        g += (f";{tail}drawtext=textfile={title_file}:expansion=none{fontfile}:fontsize={size}:fontcolor=white:"
              f"line_spacing={size // 4}:"
              f"box=1:boxcolor=black@0.62:boxborderw={size // 2}:x=(w-text_w)/2:y={title_y(layout, out_h, title_secs)}:"
              f"enable='lt(t,{title_secs})'[titled]")
        tail = "[titled]"
    if fps and fps > 0:
        g = g.replace("[0:v]", f"[0:v]fps={int(fps)},", 1)
    return g + f";{tail}null[v]"


def wrap_title(text: str, width: int) -> str:
    words, lines, cur = text.split(), [], ""
    for w in words:
        if cur and len(cur) + 1 + len(w) > width:
            lines.append(cur)
            cur = w
        else:
            cur = f"{cur} {w}".strip()
    if cur:
        lines.append(cur)
    return "\n".join(lines[:3])


def size_for(out_h: int) -> tuple[int, int]:
    H = _even(out_h)
    return _even(H * 9 / 16), H
