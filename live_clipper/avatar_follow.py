"""Following the avatar of a pinned split through a clip, like a camera operator.

For a pinned split with a presence reference (live_clipper.presence); `"follow": false` in the layout keeps
the still window and the plain presence check. The reference is looked for in every analysis frame of the cut
(read_frames, at most MAX_FRAMES of them): near the pin first, then near where it was last seen. The whole
frame is searched only when it is not there, at most FULL_SEARCHES times a clip, and a place found that way
counts only when it matches well, beats every other place clearly and is still there in the next frames: a
game character or a HUD block that shares the avatar's colours is another place, not the avatar. Nothing is
recognised by name.

The window keeps the size the pinned split shows (render.render_window). It stays still while the avatar is
inside it (a bob or a lean that the window still shows moves nothing), eases after the avatar when it would
be cut off, holds its place while the avatar is out of sight for a moment, and cuts to the avatar when it is
found somewhere else afterwards.

The answer has the shape of a presence check, so a clip whose avatar was not found, was out of sight too long
or could not be told from something else waits for a person exactly as before; "path" is what the render
follows.
"""
from __future__ import annotations

import math

import numpy as np

from . import presence

VERSION = 1
SCALES = (0.8, 1.0, 1.25)        # the avatar may be this much larger or smaller than in the reference
REACH = 0.6                      # box sizes searched around the last place, one analysis frame later
SEEN = 0.5                       # share of a reference's own pixels: still the avatar, next to where it was
FAR = 0.65                       # the score a place found in the whole frame needs
MARGIN = 0.12                    # and it must beat every other place by this
CONFIRM = 3                      # and still be there this many analysis frames in a row before it counts
FULL_SEARCHES = 6                # whole-frame searches a clip (each costs about forty local ones)
RETRY_S = 1.0                    # seconds between two whole-frame searches while the avatar is out of sight
LOST_RUN_S = 3.0                 # out of sight longer than this in one go: the clip waits for a person
EDGE = 0.005                     # frame shares: how exactly the window is put, and what counts as touching
SPEED = 0.2                      # frame shares a second: the fastest the window moves
MAX_KEYS = 32                    # points of the path handed to the render
STEP = 2                         # every 2nd place of the resampled grid is scored
MAX_PLACES = 6000                # places scored in one search: beyond that the grid gets coarser
BLOCK = 8_000_000                # numbers compared at a time in a search (a few tens of MB at most)
MIN_BOX = 0.04                   # frame shares: a smaller camera area is checked where it is, not followed
MAX_FRAMES = 240                 # analysis frames a clip: a longer cut is looked at less often
FPS = 4.0                        # analysis frames a second of the cut, while that stays under MAX_FRAMES
ANALYSIS_W = 320                 # their width; the height follows the source's shape


def _refs(sig):
    T, M = presence._refs(sig)
    return T, M, M.sum((1, 2)).astype(float)


def _scores(f, refs, box, s: float, region):
    """The masked match (presence.score's) of the box scaled by 1/s at every STEP-th place inside `region`
    (x0, y0, x1, y1 in frame shares): (scores, centre x of each column, centre y of each row)."""
    from numpy.lib.stride_tricks import sliding_window_view

    T, M, own = refs
    H, W = f.shape[:2]
    n = presence.N
    x0, y0, x1, y1 = region
    nx = max(n, int(round((x1 - x0) / (box[2] / s) * n)))
    ny = max(n, int(round((y1 - y0) / (box[3] / s) * n)))
    xs = ((x0 + (np.arange(nx) + 0.5) / nx * (x1 - x0)) * W).astype(int).clip(0, W - 1)
    ys = ((y0 + (np.arange(ny) + 0.5) / ny * (y1 - y0)) * H).astype(int).clip(0, H - 1)
    g = f[np.ix_(ys, xs)].astype(np.int16)
    places = (nx - n + 1) * (ny - n + 1) / STEP ** 2
    step = STEP * max(1, math.ceil(math.sqrt(places / MAX_PLACES)))   # bounded work whatever the box's size
    win = sliding_window_view(g, (n, n), axis=(0, 1)).transpose(0, 1, 3, 4, 2)[::step, ::step]
    best = np.zeros(win.shape[:2])
    rows = max(1, BLOCK // (win.shape[1] * n * n * 3))                # a view until compared: block by block
    for i in range(0, win.shape[0], rows):
        part = win[i:i + rows]
        for r in range(len(T)):
            close = (np.abs(part - T[r]).max(-1) < presence.TOLERANCE) & M[r]
            best[i:i + rows] = np.maximum(best[i:i + rows], close.sum((2, 3)) / own[r])
    cx = x0 + (np.arange(best.shape[1]) * step + n / 2) / nx * (x1 - x0)
    cy = y0 + (np.arange(best.shape[0]) * step + n / 2) / ny * (y1 - y0)
    return best, cx, cy


def find(f, refs, box, near=None, scales=SCALES) -> dict:
    """The best place for the avatar in this frame: {"score", "x", "y", "s", "other"}. near (x, y): only
    around that centre; None: the whole frame, and "other" is then the best score a whole box away from it."""
    bw, bh = float(box[2]), float(box[3])
    maps = []
    for s in scales:
        w, h = bw / s, bh / s
        region = (0.0, 0.0, 1.0, 1.0)
        if near is not None:
            rx, ry = (0.5 + REACH) * w, (0.5 + REACH) * h
            region = (max(0.0, near[0] - rx), max(0.0, near[1] - ry),
                      min(1.0, near[0] + rx), min(1.0, near[1] + ry))
        if region[2] - region[0] >= w and region[3] - region[1] >= h:   # else the box does not fit here
            maps.append((s, *_scores(f, refs, box, s, region)))
    if not maps:
        return {"score": 0.0, "x": 0.0, "y": 0.0, "s": 1.0, "other": 0.0}
    s, sc, cx, cy = max(maps, key=lambda m: float(m[1].max()))
    i, j = np.unravel_index(sc.argmax(), sc.shape)
    best = {"score": float(sc[i, j]), "x": float(cx[j]), "y": float(cy[i]), "s": float(s), "other": 0.0}
    if near is None:
        for _s, m, mx, my in maps:
            far = (np.abs(mx[None, :] - best["x"]) >= bw) | (np.abs(my[:, None] - best["y"]) >= bh)
            if far.any():
                best["other"] = max(best["other"], float(m[far].max()))
    return best


def track(frames, times, refs, box, full: int = FULL_SEARCHES) -> list[dict]:
    """Where the avatar is in each frame: {"t", "x", "y", "s", "score", "seen"}; "unclear": a whole-frame
    search found two places that look like it. A frame where it is not found repeats the last place.
    full: how many whole-frame searches it may spend."""
    pin = (box[0] + box[2] / 2, box[1] + box[3] / 2)
    out, last, maybe, searches, tried = [], None, None, 0, -1e9
    for f, t in zip(frames, times, strict=True):
        f = np.asarray(f)
        hit, unclear = None, False
        if last is not None:
            near = find(f, refs, box, (last["x"], last["y"]))
            hit = near if near["score"] >= SEEN else None
        if hit is None:
            first = find(f, refs, box, pin)            # the pin is where it usually is
            hit = first if first["score"] >= presence.MIN_SHARE else None
        if hit is not None:
            maybe = None
        elif maybe is not None:                        # a place the whole frame showed: is it still there?
            again = find(f, refs, box, (maybe["x"], maybe["y"]))
            maybe = {**again, "n": maybe["n"] + 1} if again["score"] >= presence.MIN_SHARE else None
            if maybe and maybe["n"] >= CONFIRM:
                hit, maybe = maybe, None
        elif searches < full and t - tried >= RETRY_S:
            searches, tried = searches + 1, t
            wide = find(f, refs, box)
            if wide["score"] >= FAR and wide["score"] - wide["other"] >= MARGIN:
                maybe = {**wide, "n": 1}
            else:
                unclear = wide["score"] >= presence.MIN_SHARE
        if hit is not None:
            last = hit
        place = last or {"x": pin[0], "y": pin[1], "s": 1.0}
        out.append({"t": round(float(t), 3), "x": round(place["x"], 4), "y": round(place["y"], 4),
                    "s": place["s"], "score": round(hit["score"], 2) if hit else 0.0, "seen": hit is not None,
                    **({"unclear": True} if unclear else {})})
    return out


def extent(sig) -> tuple[float, float, float, float]:
    """Where the avatar itself is inside the pinned box, (left, top, right, bottom) in box shares: the rows
    and columns where every reference picture holds its own colours (what is behind it changes from one
    picture to the next). The box is drawn a little larger than the avatar."""
    _T, M, _own = _refs(sig)
    m = M.all(0)
    cols, rows = np.nonzero(m.sum(0) >= 3)[0], np.nonzero(m.sum(1) >= 3)[0]
    if not len(cols) or not len(rows):
        return 0.0, 0.0, 1.0, 1.0
    n = presence.N
    return cols[0] / n, rows[0] / n, (cols[-1] + 1) / n, (rows[-1] + 1) / n


def path(samples: list[dict], box, window, inner=(0.0, 0.0, 1.0, 1.0)) -> list[list[float]]:
    """The window's top-left corner over time, [[t, x, y], ...] in frame shares, for a window of the size
    (w, h): still while the avatar (the part `inner` of the box, see extent) is inside it, easing after the
    avatar when it would be cut off, held while it is out of sight, and a cut when it is found again more
    than a window away."""
    w, h = float(window[0]), float(window[1])
    bw, bh = float(box[2]), float(box[3])

    def inside(cx, cy):                                # the window's centre, kept inside the frame
        return min(max(cx, w / 2), 1 - w / 2), min(max(cy, h / 2), 1 - h / 2)

    def body(x, y, s):                                 # the avatar's own left, top, right, bottom
        return (x + (inner[0] - 0.5) * bw / s, y + (inner[1] - 0.5) * bh / s,
                x + (inner[2] - 0.5) * bw / s, y + (inner[3] - 0.5) * bh / s)

    def cut_off(c, b):                                 # would the window at c cut it, where it could show it?
        tx, ty = inside((b[0] + b[2]) / 2, (b[1] + b[3]) / 2)
        return ((b[0] < c[0] - w / 2 or b[2] > c[0] + w / 2) and abs(tx - c[0]) > EDGE
                or (b[1] < c[1] - h / 2 or b[3] > c[1] + h / 2) and abs(ty - c[1]) > EDGE)

    keys, c, moving, lost, recent = [], None, False, False, []
    prev_t = None
    for sm in samples:
        t = sm["t"]
        if not sm["seen"]:
            lost = c is not None
            recent = []
            if c is not None:
                keys.append([t, c[0], c[1]])
            prev_t = t
            continue
        recent = (recent + [(sm["x"], sm["y"])])[-3:]
        b = body(*(float(np.median([p[i] for p in recent])) for i in (0, 1)), sm["s"])
        aim = inside((b[0] + b[2]) / 2, (b[1] + b[3]) / 2)
        if c is None:                                  # the first sight: the pin's own window when it fits
            pin = inside(box[0] + bw / 2, box[1] + bh / 2)
            c = aim if cut_off(pin, b) else pin
        elif lost and (abs(aim[0] - c[0]) > w or abs(aim[1] - c[1]) > h):
            keys.append([round(t - 0.001, 3), c[0], c[1]])   # found elsewhere after a gap: cut, do not pan
            c, moving = aim, False
        else:
            moving = moving or cut_off(c, b)
            if moving:
                reach = SPEED * max(0.0, t - (prev_t if prev_t is not None else t))
                c = (c[0] + float(np.clip(aim[0] - c[0], -reach, reach)),
                     c[1] + float(np.clip(aim[1] - c[1], -reach, reach)))
                moving = abs(aim[0] - c[0]) > EDGE or abs(aim[1] - c[1]) > EDGE
        lost = False
        keys.append([t, c[0], c[1]])
        prev_t = t
    keys = [[t, round(x - w / 2, 4), round(y - h / 2, 4)] for t, x, y in keys]
    return _thin(keys)


def _thin(keys: list) -> list:
    """The same path with fewer points: one on a straight stretch says nothing; then, while there are more
    than MAX_KEYS, a coarser one."""
    eps = 0.0015
    while True:
        out = []
        for k in keys:
            while len(out) >= 2:
                (t0, x0, y0), (t1, x1, y1) = out[-2], out[-1]
                a = (t1 - t0) / (k[0] - t0) if k[0] > t0 else 0.0
                if abs(x0 + (k[1] - x0) * a - x1) <= eps and abs(y0 + (k[2] - y0) * a - y1) <= eps:
                    out.pop()
                else:
                    break
            out.append(k)
        if len(out) <= MAX_KEYS:
            return out
        eps *= 2


def check(frames, times, sig, box, window) -> dict:
    """A presence check that also says where the window goes: {"version" (presence's), "matched", "of", "ok",
    "reason", "follow": VERSION, "path", "size": the window's width and height}."""
    n = len(frames)
    out = {"version": presence.VERSION, "matched": 0, "of": n, "ok": False, "follow": VERSION}
    try:
        refs = _refs(sig)
        same = all(abs(float(a) - float(b)) < 1e-3 for a, b in zip(sig["box"], box, strict=True))
    except (KeyError, TypeError, ValueError):
        return {**out, "reason": "the presence reference cannot be read; take it again"}
    if not same:
        return {**out, "reason": "the presence reference was taken for another camera area; take it again"}
    if n < presence.MIN_FRAMES:
        return {**out, "reason": f"only {n} moments of the clip could be read (need {presence.MIN_FRAMES})"}
    samples = track(frames, times, refs, box)
    k = sum(s["seen"] for s in samples)
    out["matched"] = k
    if not k:
        two = any(s.get("unclear") for s in samples)
        why = "two places in the picture look like the avatar" if two else "not seen in this clip"
        return {**out, "reason": why}
    step = (samples[-1]["t"] - samples[0]["t"]) / max(1, n - 1)
    gone, run = 0.0, None
    for s in samples:                                  # the longest stretch out of sight: a miss is a step
        run = None if s["seen"] else (s["t"] if run is None else run)
        if run is not None:
            gone = max(gone, s["t"] - run + step)
    out.update(path=path(samples, box, window, extent(sig)), size=[round(float(v), 4) for v in window])
    if gone > LOST_RUN_S:
        two = "; two places in the picture look like it" if any(s.get("unclear") for s in samples) else ""
        return {**out, "reason": f"out of sight for {gone:.0f} s in a row{two}"}
    if k < presence.MOST * n:
        return {**out, "reason": f"seen in {k} of {n} sampled moments"}
    return {**out, "ok": True, "reason": None}


def sampling(duration: float, src_w: int, src_h: int) -> tuple[float, int, int]:
    """(frames a second, width, height) of the analysis frames: FPS, or fewer so that the whole cut gives at
    most MAX_FRAMES; ANALYSIS_W wide, or narrower for a tall source so that no frame has more pixels than a
    16:9 one."""
    fps = min(FPS, MAX_FRAMES / max(float(duration), 1e-3))
    w = min(ANALYSIS_W, max(2, int(ANALYSIS_W * 9 / 16 * src_w / src_h / 2) * 2))
    return fps, w, max(2, int(round(w * src_h / src_w / 2)) * 2)


def read_command(src: str, trim_in: float, duration: float, fps: float, w: int, h: int) -> list[str]:
    """One decode of the cut, cut after decoding (an input seek in a .ts lands on the next keyframe), that
    gives at most MAX_FRAMES small frames, so their bytes are bounded before anything is read."""
    from .render import INPUT_THREADS

    return ["ffmpeg", "-v", "error", *INPUT_THREADS, "-i", str(src), "-ss", f"{trim_in:.3f}", "-t",
            f"{duration:.3f}", "-vf", f"fps={fps:.5f},scale={w}:{h}", "-frames:v", str(MAX_FRAMES), "-f",
            "rawvideo", "-pix_fmt", "rgb24", "-threads", "1", "-"]


def read_frames(src: str, trim_in: float, duration: float, src_w: int, src_h: int):
    """(frames (n, h, w, 3) uint8, their times in seconds into the cut), spread over the whole cut."""
    import subprocess

    from .proc import BACKGROUND

    fps, w, h = sampling(duration, src_w, src_h)
    out = subprocess.run(read_command(src, trim_in, duration, fps, w, h), capture_output=True, timeout=600,
                         check=True, **BACKGROUND).stdout
    n = len(out) // (w * h * 3)
    return (np.frombuffer(out[: n * w * h * 3], np.uint8).reshape(n, h, w, 3),
            [round((i + 0.5) / fps, 3) for i in range(n)])


def check_clip(path_, trim_in: float, duration: float, info, layout: dict) -> dict:
    """The check on the cut's own frames. Callers hold the media slot."""
    from . import render

    if not info:
        return {"version": presence.VERSION, "matched": 0, "of": 0, "ok": False, "follow": VERSION,
                "reason": "the source could not be read"}
    box = layout.get("facecam")
    if min(float(box[2]), float(box[3])) < MIN_BOX:    # too small to tell apart elsewhere: the plain check
        return {**presence.check_clip(path_, trim_in, duration, info, layout), "follow": VERSION}
    F, times = read_frames(str(path_), trim_in, duration, int(info["w"]), int(info["h"]))
    window = render.render_window(box, float(layout.get("facecam_frac") or render.SPLIT_FRAC),
                                  [info["w"], info["h"]])[2:]
    return check(F, times, layout.get("presence"), box, window)
