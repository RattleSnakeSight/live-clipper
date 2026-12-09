"""Is the pinned camera picture really there? An opt-in check for a pinned split (layout {"mode": "split",
"facecam": box, "presence": reference}), for a camera the detector cannot confirm, such as an animated avatar.

The reference is taken once from frames a person knows are good (capture): a few small crops of the area, each
with a mask of the pixels whose colours are the area's own (rare in the rest of those frames: the avatar,
not the game behind it). At render the clip's own frames are compared with it (check_clip): in each sampled
moment the masked pixels must reappear within a colour tolerance near the area (small shifts and scales, for
an avatar that bobs, turns and moves a little), and most moments must match. It recognises nothing else: a
scene change, a pause screen or another layout simply does not match. Without a reference nothing is checked.
"""
from __future__ import annotations

import base64

import numpy as np

VERSION = 2                     # 2: two missed moments in a row fail the clip
N = 32                          # reference crops are N x N RGB
SCALES = (0.55, 0.65, 0.8, 1.0, 1.2)
SHIFTS = (-0.24, -0.16, -0.08, 0.0, 0.08, 0.16, 0.24)   # in box sizes
TOLERANCE = 40                  # per colour channel (0-255): a rendered avatar keeps its colours
MIN_SHARE = 0.55                # a moment matches when this share of a reference's own pixels is found
MOST = 2 / 3                    # a clip matches when this share of its read moments match
MIN_FRAMES = 4
MIN_OWN = 0.05                  # a reference needs this share of pixels in colours of its own
REFS = 3
ANALYSIS_W = 640


def _grab(f, box, s: float = 1.0, dx: float = 0.0, dy: float = 0.0):
    """The box (scaled by 1/s about its centre, moved by dx, dy box sizes) sampled to N x N."""
    H, W = f.shape[:2]
    x, y, w, h = (float(v) for v in box)
    cw, ch = w / s, h / s
    cx, cy = x + w / 2 + dx * w, y + h / 2 + dy * h
    xs = ((cx - cw / 2 + (np.arange(N) + 0.5) / N * cw) * W).astype(int).clip(0, W - 1)
    ys = ((cy - ch / 2 + (np.arange(N) + 0.5) / N * ch) * H).astype(int).clip(0, H - 1)
    return f[np.ix_(ys, xs)].astype(np.int16)


def _bins(px):
    """Coarse colour classes per pixel: 18 hues x 3 saturations, and 4 grey levels."""
    p = px.reshape(-1, 3).astype(np.float32) / 255
    mx, mn = p.max(1), p.min(1)
    d = np.maximum(mx - mn, 1e-6)
    s = np.where(mx > 0, (mx - mn) / np.maximum(mx, 1e-6), 0)
    r, g, b = p.T
    h = np.where(mx == r, ((g - b) / d) % 6, np.where(mx == g, (b - r) / d + 2, (r - g) / d + 4)) / 6
    chroma = np.minimum(17, (h * 18).astype(int)) * 3 + np.minimum(2, ((s - 0.2) / 0.8 * 3).astype(int))
    return np.where((s >= 0.2) & (mx >= 0.15), chroma, 54 + np.minimum(3, (mx * 4).astype(int)))


def _box_px(f, box):
    H, W = f.shape[:2]
    x, y, w, h = (float(v) for v in box)
    return f[int(y * H):int((y + h) * H), int(x * W):int((x + w) * W)]


def signature(frames, box) -> dict:
    """The reference from frames that show the camera picture (RGB arrays of one source)."""
    F = [np.asarray(f, np.uint8) for f in frames]
    if not F:
        raise ValueError("no frame to take the reference from")
    inside = sum(np.bincount(_bins(_box_px(f, box)), minlength=58) for f in F).astype(float)
    outside = sum(np.bincount(_bins(f), minlength=58) for f in F) - inside
    a, b = inside / max(1.0, inside.sum()), outside / max(1.0, outside.sum())
    own = (a > 2 * b) & (a > 0.005)     # colours the area has and the rest of the picture hardly has
    refs = []
    for i in np.linspace(0, len(F) - 1, min(REFS, len(F))).round().astype(int):
        t = _grab(F[i], box).astype(np.uint8)
        m = own[_bins(t)].reshape(N, N)
        if m.mean() < MIN_OWN:
            raise ValueError("the camera area has too few colours of its own against the rest of the picture")
        refs.append(base64.b64encode(t.tobytes() + np.packbits(m).tobytes()).decode())
    return {"version": VERSION, "box": [round(float(v), 4) for v in box], "refs": refs}


def _refs(sig):
    T, M = [], []
    for r in sig["refs"]:
        raw = base64.b64decode(r, validate=True)
        if len(raw) != N * N * 3 + N * N // 8:
            raise ValueError("bad reference size")
        T.append(np.frombuffer(raw[:N * N * 3], np.uint8).reshape(N, N, 3).astype(np.int16))
        M.append(np.unpackbits(np.frombuffer(raw[N * N * 3:], np.uint8)).reshape(N, N).astype(bool))
    if not T:
        raise ValueError("no reference")
    return np.stack(T), np.stack(M)


def score(frame, refs, box) -> float:
    """The largest share of a reference's own pixels found near the box in this frame."""
    T, M = refs
    own = M.sum((1, 2))
    best = 0.0
    for s in SCALES:
        for dx in SHIFTS:
            for dy in SHIFTS:
                close = np.abs(_grab(frame, box, s, dx, dy)[None] - T).max(-1) < TOLERANCE
                best = max(best, float(((close & M).sum((1, 2)) / own).max()))
    return best


def check(frames, sig, box) -> dict:
    """{"matched": k, "of": n, "ok", "reason"}: in how many of the frames the reference was found."""
    n = len(frames)
    out = {"version": VERSION, "matched": 0, "of": n, "ok": False}
    try:
        refs = _refs(sig)
        same = all(abs(float(a) - float(b)) < 1e-3 for a, b in zip(sig["box"], box, strict=True))
    except (KeyError, TypeError, ValueError):
        return {**out, "reason": "the presence reference cannot be read; take it again"}
    if not same:
        return {**out, "reason": "the presence reference was taken for another camera area; take it again"}
    scores = [score(np.asarray(f), refs, box) for f in frames]
    k = sum(s >= MIN_SHARE for s in scores)
    out.update(matched=k, scores=[round(s, 2) for s in scores])
    if n < MIN_FRAMES:
        return {**out, "reason": f"only {n} moments of the clip could be read (need {MIN_FRAMES})"}
    # an isolated miss is a passing glance (a scene cut); two in a row (~8 s): the picture was gone a while
    gone = any(a < MIN_SHARE and b < MIN_SHARE for a, b in zip(scores, scores[1:], strict=False))
    if k < MOST * n:
        return {**out, "reason": f"seen in {k} of {n} sampled moments"}
    return {**out, "ok": not gone, "reason": "not seen in two sampled moments in a row" if gone else None}


def _frames(samples, info):
    from . import facecam

    F, _times, _ = facecam.frames_timed(samples, info["w"], info["h"], aw=ANALYSIS_W,
                                        offset=float(info.get("start") or 0))
    return list(F)


def check_clip(path, trim_in: float, duration: float, info, layout: dict) -> dict:
    """The check on the clip window's own frames (facecam.window_samples). Callers hold the media slot."""
    from . import facecam

    if not info:
        return {"version": VERSION, "matched": 0, "of": 0, "ok": False,
                "reason": "the source could not be read"}
    F = _frames(facecam.window_samples(path, trim_in, duration), info)
    return check(F, layout.get("presence"), layout.get("facecam"))


def capture(path, trim_in: float, duration: float, box, at=None) -> dict:
    """A reference from a clip whose camera picture is on screen: its window samples, or the moments `at`
    (seconds from the clip start). It must find itself in those moments, so a clip where the picture is
    missing for a while is refused."""
    from . import facecam

    info = facecam.probe(path)
    if not info:
        raise ValueError("the clip's source could not be read")
    samples = ([(path, trim_in + float(t)) for t in at] if at else
               facecam.window_samples(path, trim_in, duration))
    F = _frames(samples, info)
    sig = signature(F, box)
    res = check(F, sig, box)
    if res["matched"] < MOST * len(F):
        raise ValueError(f"the reference was found in only {res['matched']} of {len(F)} moments of this "
                         "clip: pick a clip or moments where the camera picture is on screen")
    return sig
