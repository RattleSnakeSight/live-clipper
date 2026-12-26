"""Automatic framing for gaming clips with a camera inset: a PRIVATE preview, never used for posting.

Off by default. A person asks for it on a clip's page, or a preset turns on `framing.auto_preview` (then a
preview is made after the clip's first final). Everything this module writes lives in the clip's own
`framing/` folder: `decision.json` (what was decided and why), `preview.mp4` (preview size) and `full.mp4`
(final size, on request). It never writes `final_*` files and never changes the clip's layout, files or
captions in the database; nothing in publishing reads the `framing/` folder, so posting keeps using the clip's
normal finished video.

The decision, from the clip's own frames only:
  * the streamer's face: the face (YuNet, live_clipper.faces) found at the same place in most frames;
  * the camera inset: from that face outward to the nearest border that stays put through the clip (the
    frame edge counts); a second border just outside is reported and the game crop keeps clear of it;
  * rejected (whole frame kept, "needs review", nothing hidden) when no steady face is found, the box has an
    implausible size, or it differs between the two halves of the clip;
  * camera panel: one still crop for the clip, the face at about 45 % of the panel height and 45 % down;
  * game panel: filled and centred, or moved just clear of the stream's camera; if that is impossible, the
    camera is hidden in the game picture and the clip needs review.
Bounded: at most MAX_FRAMES small frames per clip, one decode after the cut, one framing job at a time.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections.abc import Callable
from pathlib import Path

log = logging.getLogger(__name__)

VERSION = 1
FOLDER = "framing"
OUTPUTS = {"preview": "preview.mp4", "full": "full.mp4"}
MAX_FRAMES = 48
HEADLINE_S = 5.0  # the headline under the seam shows for the first 5 s in framing renders
PREFS = {
    "camera_share": 0.33,
    "face_y": 0.45,
    "face_h": 0.45,
    "inset_w": (0.08, 0.45),
    "inset_h": (0.10, 0.60),
    "outer_look": 0.08,
    "outer_gap": 0.012,  # a second border must be at least this far out (not the same thick line)
    "motion_band": 8,  # columns or rows compared on each side of a candidate border
    "motion_ratio": 1.5,  # beyond a real border the game changes at least this much more than the camera side
    "margin": 0.005,
    "min_face_share": 0.5,
    # a cut-off face is often missed (real clips: down to 0.23 of the frames of one half), a stray find is
    # rarer: seen this often in each half of the clip, it is a camera
    # shortcut: a camera taken away after about 60 % of the clip passes too, and one stray find in each half
    # of a clip under 7 s; compare where the finds sit in the clip if such clips turn up
    "cut_off_share": 0.2,
    "min_halves": 0.8,
    # border-less (cut-out) cameras, analyze -> _cutout
    "cutout_face_share": 0.8,
    "cutout_drift": 0.03,  # the face's centre may move at most this far between the clip's halves
    "cutout_face_h": (0.08, 0.35),
    "cutout_stacked": 0.2,  # more frames than this with two faces in the camera area: not a single cut-out
    "cutout_face_aspect": 1.25,  # face height / width in pixels below this: cut by the camera's edge
    "cutout_game_motion": 4.0,  # mean grey standard deviation (0-255) of the game beside the camera
    "cutout_panel_w": 3.5,  # the camera panel may reach this many face widths from the face's centre
    # a camera whose top edge cuts the head off, _cropped (real clips: 0.79-1.0, other rows at most a third)
    "cropped_edge": 0.6,  # share of the head's width where the edge above it stays through the clip
    # shortcut: fits cameras up to about 0.3 of the frame wide, find their side edge if a wider one shows up
    "cropped_w": 1.4,  # the camera reaches this many face widths from the face's centre: head and shoulders
}
# framing_review reads this in the record of a video. Not the words of 0.5.9, which said it with fewer checks
CUT_OFF = "the face at the side looks cut off by the edge of the stream's camera"
_jobs: dict = {}  # clip id -> running task
_sizes: dict = {}  # clip id -> the size that task makes
_gate: asyncio.Semaphore | None = None


# ---------------------------------------------------------------------------------------------------- analysi
def _streamer_face(per_frame: list) -> tuple[list | None, float]:
    """The most persistent face as a per-frame track [cx, cy, w, h] (normalised), and the share of frames
    with it."""
    import numpy as np

    pts = [(i, d["x"] + d["w"] / 2, d["y"] + d["h"] / 2) for i, f in enumerate(per_frame) for d in f]
    if not pts:
        return None, 0.0
    P = np.array(pts)
    best, best_n = None, 0
    for _, cx, cy in pts:
        near = P[(np.abs(P[:, 1] - cx) < 0.06) & (np.abs(P[:, 2] - cy) < 0.06)]
        n = len(set(near[:, 0].astype(int)))
        if n > best_n:
            best, best_n = (cx, cy), n
    track: list = [None] * len(per_frame)
    for i, f in enumerate(per_frame):
        near = [
            d
            for d in f
            if abs(d["x"] + d["w"] / 2 - best[0]) < 0.06 and abs(d["y"] + d["h"] / 2 - best[1]) < 0.06
        ]
        if near:
            d = max(near, key=lambda d: d["w"] * d["h"])
            track[i] = [d["x"] + d["w"] / 2, d["y"] + d["h"] / 2, d["w"], d["h"]]
    return track, best_n / len(per_frame)


def _inset(L, face: list) -> tuple[list, dict, list]:
    """(inset, sides found, outer box): from the face outward to the nearest persistent border whose far side
    moves clearly more than the camera side (normalised boxes); the frame edge counts as a border."""
    import numpy as np

    n, h, w = L.shape
    q = 20 if n >= 5 else 0
    Pv = np.percentile(np.abs(L[:, :, 1:] - L[:, :, :-1]), q, axis=0)
    Ph = np.percentile(np.abs(L[:, 1:, :] - L[:, :-1, :]), q, axis=0)
    tv, th = max(8.0, 3 * float(np.median(Pv))), max(8.0, 3 * float(np.median(Ph)))
    cx, cy, fw, fh = face[0] * w, face[1] * h, face[2] * w, face[3] * h
    y0, y1 = int(max(0, cy - fh)), int(min(h - 1, cy + fh))
    x0, x1 = int(max(0, cx - fw)), int(min(w - 2, cx + fw))
    col = (Pv[y0:y1] > tv).mean(axis=0)
    row = (Ph[:, x0:x1] > th).mean(axis=1)
    # how much each column / row changes over the clip: the game beyond a real camera border moves more than
    # the streamer's room inside it, so a still line in the room (a shelf, a door) is not taken for the border
    M = L.std(axis=0)
    mcol, mrow = M[y0:y1].mean(axis=0), M[:, x0:x1].mean(axis=1)

    def border(motion, i, step):
        k = PREFS["motion_band"]
        inner = motion[max(0, i - k):max(0, i - 1)] if step > 0 else motion[i + 2:i + 2 + k]
        outer = motion[i + 2:i + 2 + k] if step > 0 else motion[max(0, i - k):max(0, i - 1)]
        if not len(outer) or not len(inner):
            return True                               # at the frame edge: nothing beyond to compare
        return float(outer.mean()) >= PREFS["motion_ratio"] * float(inner.mean()) + 1.0

    def scan(score, start, step, stop, motion=None):
        i = int(start)
        while 0 <= i < len(score) and (stop is None or i != stop):
            if score[i] >= 0.6 and (motion is None or border(motion, i, step)):
                return i + (1 if step > 0 else 0), True
            i += step
        return (0 if step < 0 else len(score)), False

    (left, lb), (right, rb) = scan(col, cx - fw, -1, None, mcol), scan(col, cx + fw, 1, None, mcol)
    (top, tb), (bottom, bb) = scan(row, cy - fh, -1, None, mrow), scan(row, cy + fh, 1, None, mrow)
    box = [left / w, top / h, (right - left) / w, (bottom - top) / h]
    sides = {
        "left": lb or left == 0,
        "right": rb or right >= w - 1,
        "top": tb or top == 0,
        "bottom": bb or bottom >= h - 1,
    }
    look, gap, outer = int(PREFS["outer_look"] * w), max(3, int(PREFS["outer_gap"] * w)), list(box)
    if rb and right < w - 2:
        nxt, ok = scan(col, right + gap, 1, min(len(col), right + look))
        if ok:
            outer[2] = (nxt - left) / w
    if lb and left > 1:
        nxt, ok = scan(col, left - gap, -1, None)
        if ok and left - nxt <= look:
            outer[0], outer[2] = nxt / w, outer[2] + (left - nxt) / w
    return box, sides, outer


def _sides(face: list) -> tuple[bool, bool]:
    """Whether a camera around this face would reach the left / the right edge of the picture."""
    return face[0] - 2 * face[2] <= 0.02, face[0] + 2 * face[2] >= 0.98


def _beside(track: list, face: list) -> bool:
    """A face of a camera's size at the side of the picture, seen often enough in both halves of the clip."""
    from .editorial import MIDDLE

    h = len(track) // 2
    seen = min(sum(map(bool, part)) / len(part) for part in (track[:h], track[h:]))
    return (seen >= PREFS["cut_off_share"] and face[3] >= PREFS["cutout_face_h"][0]
            and not MIDDLE[0] <= face[0] <= MIDDLE[1] and any(_sides(face)))


def _cropped(track: list, face: list, inset: list, L, src_w: int, src_h: int) -> list | None:
    """The box of a camera in a bottom corner whose own top edge cuts the streamer's head: that edge is the
    one straight line at the top of a face that looks cut off, at the same height in both halves of the clip.
    It proves the camera, so the face may lean and be missed at times. The other side is the border `inset`
    found, or else set from the face. None without such a line."""
    import numpy as np

    n, h, w = L.shape
    cx, cy, fw, fh = face
    lo, hi = int(max(0.0, cy - 0.8 * fh) * h), int((cy - 0.2 * fh) * h)
    if not _cut_off(track, face, src_w, src_h) or cy + 2.4 * fh < 1 or hi - lo < 8:
        return None
    steps = np.abs(np.diff(L[:, :, int(max(0.0, cx - fw / 2) * w):int((cx + fw / 2) * w)], axis=1))[:, lo:hi]

    def rows(part):
        return (np.percentile(part, 30, axis=0) > 8).mean(axis=1)

    whole = rows(steps)
    edge, first, second = (int(np.argmax(s)) for s in (whole, rows(steps[: n // 2]), rows(steps[n // 2:])))
    others = np.delete(whole, range(max(0, edge - 1), min(len(whole), edge + 2)))
    if whole[edge] < PREFS["cropped_edge"] or abs(first - second) > 1 or others.max() > whole[edge] / 2:
        return None
    top, wide = (lo + edge + 1) / h, min(cx, 1 - cx) + PREFS["cropped_w"] * fw
    found = inset[0] + inset[2] if cx < 0.5 else 1 - inset[0]
    wide = max(wide, found) if found <= PREFS["inset_w"][1] else wide
    return [0.0 if cx < 0.5 else round(1 - wide, 4), round(top, 4), round(wide, 4), round(1 - top, 4)]


def _cut_off(track: list, face: list, src_w: int, src_h: int) -> str | None:
    """Why the face looks cut by the camera's own edge, or None. Only for a camera at the side (_beside):
    such a clip may post by itself (framing_review), any other doubt may not."""
    if not _beside(track, face):
        return None
    # shortcut: a face cut at the top of the stream's camera comes out short for its width (whole faces
    # measured ~1.31, faces cut at the forehead or eyes 1.18-1.21); upgrade to eye landmarks if this misjudges
    aspect = face[3] * src_h / max(1e-6, face[2] * src_w)
    if aspect < PREFS["cutout_face_aspect"]:
        return f"{CUT_OFF} (only {aspect:.2f}x as tall as wide); a person can choose the layout"
    return None


def _keyed(track: list, share: float, face: list, src_w: int, src_h: int) -> list | str:
    """The box [x, y, w, h] around the face of a border-less camera, or why not: see _cutout."""
    import numpy as np

    cx, cy, fw, fh = face
    if why := _cut_off(track, face, src_w, src_h):
        return why
    if share < PREFS["cutout_face_share"]:
        return f"the face was in only {round(share * 100)} % of the frames"
    h = len(track) // 2
    a, b = ([t for t in part if t] for part in (track[:h], track[h:]))
    if not a or not b:
        return "the face was missing in one half of the clip"
    ma, mb = np.median(np.array(a), axis=0), np.median(np.array(b), axis=0)
    if max(abs(ma[0] - mb[0]), abs(ma[1] - mb[1])) > PREFS["cutout_drift"] or not (
            0.85 < ma[3] / mb[3] < 1.18):
        return "the face moved or changed size between the two halves of the clip"
    if not PREFS["cutout_face_h"][0] <= fh <= PREFS["cutout_face_h"][1]:
        return "the face size is not that of a camera cut-out"
    left, right = _sides(face)
    if not (left or right):
        return "the face is not against the left or right edge"
    x0, x1 = (0.0 if left else cx - 2 * fw), (1.0 if right else cx + 2 * fw)
    y0, y1 = max(0.0, cy - 1.8 * fh), min(1.0, cy + 2.4 * fh)
    return [round(x0, 4), round(y0, 4), round(x1 - x0, 4), round(y1 - y0, 4)]


def _cutout(box: list | str, per_frame: list, L) -> list | str:
    """A camera without a border all around (the streamer keyed onto the game at one side): its box, or why
    not. `box` comes from the camera's own top edge (_cropped) or else from a steady face (_keyed). Every
    condition must hold, otherwise the clip keeps the whole frame (fail closed): that face is in most frames,
    at the same place and size in both halves, of a plausible size and whole (not cut by the camera's own
    edge), against the left or right edge; and for both, the face is alone in the camera area and the game
    beside it moves (a menu or a paused game is not framed)."""
    import numpy as np

    if isinstance(box, str):
        return box
    x0, y0, x1, y1 = box[0], box[1], box[0] + box[2], box[1] + box[3]
    if x1 - x0 > PREFS["inset_w"][1]:
        return "the camera area would be too wide"
    inside = sum(1 for f in per_frame if sum(1 for d in f if x0 <= d["x"] + d["w"] / 2 <= x1
                                            and y0 <= d["y"] + d["h"] / 2 <= y1) > 1)
    if inside > PREFS["cutout_stacked"] * len(per_frame):
        return "more than one face shares the camera area"
    n, h, w = L.shape
    game = np.ones((h, w), bool)
    game[:, int(x0 * w):int(np.ceil(x1 * w))] = False
    moving = float(L.std(axis=0)[game].mean()) if game.any() else 0.0
    if moving < PREFS["cutout_game_motion"]:
        return "the game beside the camera does not move (a menu, a pause or a still screen)"
    return box


def _iou(a, b) -> float:
    ix = max(0.0, min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1]))
    inter = ix * iy
    return inter / (a[2] * a[3] + b[2] * b[3] - inter) if inter else 0.0


def _camera(face: list, bounds: list, src_w: int, src_h: int, out_w: int, out_h: int) -> list:
    """Normalised crop for the camera panel: the face at the target height and position, inside `bounds`."""
    ph = out_h * PREFS["camera_share"]
    aspect = out_w / ph
    bx, by, bw, bh = bounds[0] * src_w, bounds[1] * src_h, bounds[2] * src_w, bounds[3] * src_h
    ch = face[3] * src_h / PREFS["face_h"]
    cw = ch * aspect
    k = min(1.0, bw / cw, bh / ch)
    cw, ch = cw * k, ch * k
    x = min(max(face[0] * src_w - cw / 2, bx), bx + bw - cw)
    y = min(max(face[1] * src_h - PREFS["face_y"] * ch, by), by + bh - ch)
    return [round(x / src_w, 4), round(y / src_h, 4), round(cw / src_w, 4), round(ch / src_h, 4)]


def _game(outer: list | None, src_w: int, src_h: int, out_w: int, out_h: int) -> dict:
    gh = out_h - out_h * PREFS["camera_share"]
    cw = min(src_w, src_h * out_w / gh)
    x0, note, hide = (src_w - cw) / 2, "centred", None
    if outer:
        il, ir = outer[0] * src_w, (outer[0] + outer[2]) * src_w
        if il < x0 + cw and ir > x0:
            m = PREFS["margin"] * src_w
            if ir + m + cw <= src_w and outer[0] + outer[2] / 2 < 0.5:
                x0, note = ir + m, "moved just right of the stream's camera"
            elif il - m - cw >= 0:
                x0, note = il - m - cw, "moved just left of the stream's camera"
            else:
                note, hide = "the stream's camera stays inside the crop and is hidden there", list(outer)
    return {
        "crop": [round(x0 / src_w, 4), 0.0, round(cw / src_w, 4), 1.0],
        "note": note,
        "hide": hide,
        "framing_percent": round((x0 + cw / 2) / src_w * 100, 1),
    }


def analyze(
    F, src_w: int, src_h: int, detect: Callable | None = None, out_w: int = 1080, out_h: int = 1920
) -> dict:
    """The framing decision for analysis frames F (n, h, w, 3), from those frames alone. Pure apart
    from `detect` (the face detector, faces.detect_faces by default)."""
    import numpy as np

    if detect is None:
        from . import faces

        detect = faces.detect_faces
    res: dict = {
        "version": VERSION,
        "source": [int(src_w), int(src_h)],
        "frames": int(len(F)),
        "camera": None,
        "uncertain": [],
        "fallbacks": [],
    }
    if src_w <= src_h * 1.2 or len(F) < 4:
        res["fallbacks"].append("portrait source or too few frames: the whole frame is kept")
        return _finish(res, None)
    per_frame = [detect(f) for f in F]
    track, share = _streamer_face(per_frame)
    med = [float(v) for v in np.median(np.array([t for t in track if t]), axis=0)] if track else []
    L = F.astype(np.float32) @ np.array([0.299, 0.587, 0.114], np.float32)
    inset, sides, outer = _inset(L, med) if track else ([], {}, [])
    cropped = _cropped(track, med, inset, L, src_w, src_h) if track else None
    if cropped and isinstance(_cutout(cropped, per_frame, L), str):
        cropped = None                                # refused: the reason framing_review reads stays
    often = share >= PREFS["min_face_share"]
    if not often and not cropped:
        why = _cut_off(track, med, src_w, src_h) if track else None
        res["fallbacks"].append(f"{why or 'no steady streamer face found'}: the whole frame is kept")
        return _finish(res, None)
    half = len(F) // 2
    halves = min(_iou(_inset(L[:half], med)[0], inset), _iou(_inset(L[half:], med)[0], inset))
    plausible = (
        PREFS["inset_w"][0] <= inset[2] <= PREFS["inset_w"][1]
        and PREFS["inset_h"][0] <= inset[3] <= PREFS["inset_h"][1]
    )
    cut = None
    if not plausible or halves < PREFS["min_halves"] or not often:
        cut = _cutout(cropped or _keyed(track, share, med, src_w, src_h), per_frame, L)
    bounds = outer  # where the camera panel may take its crop from
    if isinstance(cut, list):  # a border-less cut-out camera: its box is set from the steady face
        inset, outer, halves, plausible = cut, cut, 1.0, True
        sides = {"left": True, "right": True, "top": True, "bottom": True}
        res["camera_kind"] = "cut-out (no border): the box is set from the face, which stays put"
        reach = PREFS["cutout_panel_w"] * med[2]  # a cut-out has no edge: the panel may show its surroundings
        bx0, bx1 = (0.0, min(1.0, med[0] + reach)) if cut[0] == 0 else (max(0.0, med[0] - reach), 1.0)
        bounds = [bx0, 0.0, bx1 - bx0, 1.0]
        if cropped:
            res["camera_kind"] = "cut-out: the box is set from the camera's top edge, which cuts the head off"
            bounds = cut                              # nothing of the game above the cut head
    if not plausible or halves < PREFS["min_halves"]:
        res["rejected"] = {
            "inset": [round(v, 4) for v in inset],
            "halves_overlap": round(halves, 2),
            "plausible_size": plausible,
        }
        res["fallbacks"].append(
            f"no usable camera box ({cut}), so the whole frame is kept, nothing is hidden" if cut else
            "the camera box was implausible or changed during the clip: the whole frame is kept, "
            "nothing is hidden"
        )
        return _finish(res, None)
    res["camera"] = {
        "face_share": round(share, 3),
        "face": [round(v, 4) for v in med],
        "inset": [round(v, 4) for v in inset],
        "outer": [round(v, 4) for v in outer],
        "sides": sides,
        "halves_overlap": round(halves, 2),
        "crop": _camera(med, bounds, src_w, src_h, out_w, out_h),
    }
    if share < 0.8 and cut is None:
        res["uncertain"].append(f"the face was found in only {round(share * 100)} % of the sampled frames")
    if not all(sides.values()):
        res["uncertain"].append("the camera's border was not found on every side: its edge is estimated")
    if outer != inset:
        res["uncertain"].append(
            "a second border lies just outside the camera: it may be larger, so the game crop "
            "keeps clear of the outer edge"
        )
    game = _game(outer, src_w, src_h, out_w, out_h)
    if game["hide"]:
        res["fallbacks"].append(
            "the stream's camera is hidden inside the game picture: check that no action is covered"
        )
    return _finish(res, game)


def _finish(res: dict, game: dict | None) -> dict:
    res["game"] = game
    res["status"] = "review" if res["uncertain"] or res["fallbacks"] else "automatic"
    if res["camera"] and game:
        res["layout"] = {
            "mode": "fill",
            "camera": res["camera"]["crop"],
            "game": game["crop"],
            "hide": game["hide"],
            "facecam_frac": PREFS["camera_share"],
            "source": res["source"],
        }
    else:
        res["layout"] = {"mode": "fit"}
    return res


# ---------------------------------------------------------------------------------------------------- files
def folder(engine, clip_id: int) -> Path:
    return engine.clip_dir(clip_id) / FOLDER


def _stat(p: Path | None) -> list:
    try:
        s = p.stat() if p else None
    except OSError:
        s = None
    return [s.st_size, s.st_mtime_ns] if s else [0, 0]


def fingerprint(engine, clip: dict) -> dict:
    """What a framing output depends on; a different value means the output is out of date: the
    source file (size and modification time, so a same-size replacement counts), the window, the language, its
    title and captions file, and the clip's effective render settings."""
    import hashlib

    f = clip.get("files") or {}
    d = engine.clip_dir(clip["id"])
    lang = clip.get("source_lang") or "en"
    cap = (clip.get("captions") or {}).get(lang) or {}
    settings = json.dumps(getattr(engine.settings, "values", {}) or {}, sort_keys=True, default=str)
    return {
        "version": VERSION,
        "source": f.get("source"),
        "source_stat": _stat(d / f["source"] if f.get("source") else None),
        "trim_in": round(float(f.get("trim_in") or 0), 3),
        "duration": round(float(f.get("duration") or 0), 3),
        "lang": lang,
        "title": cap.get("title") or "",
        "captions_stat": _stat(d / cap["ass"] if cap.get("ass") else None),
        "settings": hashlib.sha256(settings.encode()).hexdigest()[:16],
    }


def read(engine, clip_id: int) -> dict | None:
    p = folder(engine, clip_id) / "decision.json"
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write(engine, clip_id: int, data: dict) -> bool:
    """Write decision.json; never recreates a clip folder that is gone (removed by a cleanup meanwhile)."""
    if not engine.clip_dir(clip_id).is_dir():
        return False
    d = folder(engine, clip_id)
    d.mkdir(exist_ok=True)
    tmp = d / "decision.json.tmp"
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    os.replace(tmp, d / "decision.json")
    return True


def state(engine, clip: dict) -> dict:
    """What the clip page shows: none | running | ready | stale | failed, the decision, and the outputs."""
    from . import render

    cid = clip["id"]
    data = read(engine, cid) or {}
    fp = fingerprint(engine, clip) if (clip.get("files") or {}).get("source") else None
    outs = {}
    for size, name in OUTPUTS.items():
        o = (data.get("outputs") or {}).get(size)
        if o and (folder(engine, cid) / name).is_file():
            outs[size] = {
                "url": f"/api/clips/{cid}/framing/media/{size}?v={int((o.get('made_at') or 0) * 1000)}",
                "made_at": o.get("made_at"),
                "stale": o.get("fingerprint") != fp,
            }
    t = _jobs.get(cid)
    running = t is not None and not t.done()
    st = (
        "running"
        if running
        else "failed"
        if data.get("error")
        else "stale"
        if outs and all(o["stale"] for o in outs.values())
        else "ready"
        if outs
        else "none"
    )
    files = clip.get("files") or {}
    finals = {}
    for lang, name in (files.get("final") or {}).items():
        ver = str((files.get("final_version") or {}).get(lang, ""))
        snap = ((files.get("final_layout") or {}).get(lang) or {}).get(ver)
        if snap and (engine.clip_dir(cid) / name).is_file():
            finals[lang] = {"mode": snap.get("mode"), "framing_skipped": snap.get("framing_skipped")}
    posted = render.snapshot(clip.get("layout"))
    return {
        "state": st,
        "decision": data.get("decision"),
        "error": data.get("error"),
        "outputs": outs,
        "running_size": _sizes.get(cid) if running else None,
        "posting_layout": {  # what the next render would use (no final yet, or a language still missing)
            "mode": posted["mode"],
            "fallback": posted["fallback"],
            "framing_skipped": posted.get("framing_skipped"),
            "asked": bool((clip.get("layout") or {}).get("framing_posting")),
        },
        "finals": finals,  # what each existing finished video actually used (its per-render record)
    }


# ---------------------------------------------------------------------------------------------------- jobs
def servable(engine, clip: dict, size: str) -> Path | None:
    """The output file of this size only while it is tracked and current; an untracked, superseded or
    out-of-date file is never served."""
    if clip.get("status") == "expired" or (clip.get("trigger") or {}).get("media_removed"):
        return None                                  # a removed clip shows nothing, even if bytes remain
    o = ((read(engine, clip["id"]) or {}).get("outputs") or {}).get(size)
    p = folder(engine, clip["id"]) / OUTPUTS[size]
    if not o or not p.is_file() or o.get("fingerprint") != fingerprint(engine, clip):
        return None
    return p


def running(clip_id: int) -> bool:
    t = _jobs.get(clip_id)
    return t is not None and not t.done()


def start(engine, clip_id: int, size: str = "preview") -> asyncio.Task:
    """Start one framing job for this clip (the caller checked that none is running)."""
    global _gate
    if _gate is None:
        _gate = asyncio.Semaphore(1)  # one framing job at a time, beside the normal renders
    t = asyncio.get_running_loop().create_task(_run(engine, clip_id, size))
    # its own registry, never in place of the clip's task: edits answer "busy", the cleanup leaves the clip's
    # folder alone and shutdown cancels it (EditEngine.framing_tasks)
    reg = getattr(engine, "framing_tasks", None)
    if isinstance(reg, dict):
        reg[clip_id] = t
        t.add_done_callback(lambda _t: reg.pop(clip_id, None) if reg.get(clip_id) is _t else None)
    _jobs[clip_id], _sizes[clip_id] = t, size
    t.add_done_callback(lambda _t: _jobs.pop(clip_id, None) if _jobs.get(clip_id) is _t else None)
    return t


async def _run(engine, clip_id: int, size: str) -> None:
    assert _gate is not None
    async with _gate:
        try:
            await make(engine, clip_id, size)
        except Exception as e:  # noqa: BLE001 - a failed preview never affects the clip itself
            log.warning("framing preview of clip %s failed: %s", clip_id, e)
            data = read(engine, clip_id) or {}
            _write(
                engine, clip_id, {**data, "error": f"{type(e).__name__}: {e}"[:300], "failed_at": time.time()}
            )


async def frames(
    src: Path,
    trim_in: float,
    duration: float,
    src_w: int,
    src_h: int,
    n: int = MAX_FRAMES,
    timeout: float = 90.0,
):
    """(frames (n, h, 640, 3), their source times): ONE bounded decode spread over the whole window, at
    low priority. A timeout or a short read raises; nothing is guessed from part of a clip."""
    import numpy as np

    from .proc import LOW_PRIO, niced
    from .render import INPUT_THREADS

    aw = 640
    ah = max(2, int(round(aw * src_h / src_w / 2)) * 2)
    dur = max(0.5, float(duration))
    rate = n / dur
    cmd = niced(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            *INPUT_THREADS,
            "-ss",
            f"{float(trim_in):.3f}",
            "-t",
            f"{dur:.3f}",
            "-i",
            str(src),
            "-vf",
            f"fps={rate:.5f},scale={aw}:{ah}",
            "-frames:v",
            str(n),
            "-threads:v",
            "1",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-",
        ],
        8,
    )
    p = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, **LOW_PRIO
    )
    try:
        out, _ = await asyncio.wait_for(p.communicate(), timeout)
    except (TimeoutError, asyncio.CancelledError):
        if p.returncode is None:
            p.kill()
            await p.wait()
        raise
    size = aw * ah * 3
    got = len(out) // size
    times = [round(float(trim_in) + (i + 0.5) / rate, 3) for i in range(got)]
    # the whole window must be covered: a decoder error, missing frames or a missing tail mean no decision
    if p.returncode != 0 or got < n - 1 or not times or times[-1] < float(trim_in) + dur - 2.5 / rate:
        raise RuntimeError(f"the clip could not be read completely for analysis ({got} of {n} frames)")
    F = np.frombuffer(out[: got * size], np.uint8).reshape(got, ah, aw, 3)
    return F, times


def _gone(engine, clip_id: int) -> bool:
    c = engine.store.clip(clip_id)
    return (
        not c
        or c.get("status") == "expired"
        or bool((c.get("trigger") or {}).get("media_removed"))
        or not engine.clip_dir(clip_id).is_dir()
    )


async def make(engine, clip_id: int, size: str = "preview") -> dict:
    """Analyse the clip (or reuse a current decision) and render the private output of this size. The
    output is kept only if the clip did not change while it was made."""
    from . import facecam, postprocess

    if _gone(engine, clip_id):
        return {}
    clip = engine.store.clip(clip_id)
    f = clip["files"] or {}
    d = engine.clip_dir(clip_id)
    cold = getattr(engine, "cold", None)
    if cold is not None and f.get("source"):  # an original released to the cold tier comes back first
        await cold.ensure_local_async(clip_id, f["source"])
    src = d / f["source"]
    if not src.is_file():
        raise RuntimeError("the clip's source recording is not available on this computer")
    fp = fingerprint(engine, clip)
    data = read(engine, clip_id) or {}
    data.pop("error", None)
    dec = data.get("decision")
    if not dec or data.get("fingerprint") != fp:
        info = await asyncio.to_thread(facecam.probe, src)
        if not info:
            raise RuntimeError("the clip's source could not be read")
        dur = float(f.get("duration") or 1)
        F, times = await frames(
            src,
            float(f.get("trim_in") or 0),
            dur,
            info["w"],
            info["h"],
            max(8, min(MAX_FRAMES, int(dur * 1.5))),
        )
        dec = await asyncio.to_thread(analyze, F, info["w"], info["h"])
        dec["sampled"] = [times[0], times[-1], len(times)]
        for name in OUTPUTS.values():                # outputs of an earlier decision are superseded: removed
            (folder(engine, clip_id) / name).unlink(missing_ok=True)
        data = {"decision": dec, "fingerprint": fp, "decided_at": time.time(), "outputs": {}}
    out = folder(engine, clip_id) / OUTPUTS[size]
    height = engine.settings.preview_height if size == "preview" else engine.settings.final_height
    lang = clip.get("source_lang") or "en"
    title = ((clip.get("captions") or {}).get(lang) or {}).get("title")
    from .render import MINIMAP_KEYS

    mini = {k: v for k, v in (clip.get("layout") or {}).items() if k in MINIMAP_KEYS}  # the preset's minimap
    view = {**clip, "layout": {**dec["layout"], **mini}, "_staged": True}  # a copy: the clip is untouched
    async with engine.render_lock(clip_id):
        if _gone(engine, clip_id):
            return {}
        out.parent.mkdir(exist_ok=True)
        rc, err = await postprocess.render_video(
            engine, view, out, height=height, lang=lang, title=title, private=True,
            title_secs=headline_s(engine.settings),
        )
    if rc != 0:
        raise RuntimeError(f"the framing render failed: {(err or '')[-200:]}")
    now = engine.store.clip(clip_id)
    if (
        _gone(engine, clip_id) or fingerprint(engine, now) != fp
    ):  # changed meanwhile: never show a stale output
        out.unlink(missing_ok=True)
        if not _gone(engine, clip_id):
            _write(
                engine,
                clip_id,
                {
                    **data,
                    "error": "the clip changed while the preview was made; make it again",
                    "failed_at": time.time(),
                },
            )
        return {}
    data.setdefault("outputs", {})[size] = {"made_at": time.time(), "fingerprint": fp, "height": height}
    _write(engine, clip_id, data)
    return data


def headline_s(settings) -> float:
    """Seconds the headline shows in framed videos: the preset's framing.headline_s (5 s by default), 0 when
    the preset turns the title off."""
    if getattr(settings, "title_secs", 2.8) <= 0:
        return 0.0
    framed = (getattr(settings, "values", None) or {}).get("framing") or {}
    return float(framed.get("headline_s", HEADLINE_S))


GAMING_KINDS = ("gameplay", "reaction")               # editorial kinds with the game on screen


async def posting_decision(
    engine, clip: dict, src: Path, info: dict | None
) -> tuple[dict | None, str | None]:
    """At the first final of a clip (or a new window after an edit): (decision, None) when the posted
    video may use automatic framing, else (None, why); why is None when the clip never asked for it.
    Required, all of them: the clip was created while its preset had framing.posting on
    (layout.framing_posting); it was not already decided with the standard layout; the gameplay check
    qualified it with the game on screen; and the framing decision is confident ("automatic")."""
    lay = clip.get("layout") or {}
    if not lay.get("framing_posting") or (lay.get("resolved") or {}).get("mode") not in (None, "fill"):
        return None, None
    from . import editorial

    ed = editorial.current(clip) or {}  # valid for this cut and check version only
    if ed.get("state") != "qualified" or ed.get("kind") not in GAMING_KINDS:
        return None, (
            "the gameplay check has not found the game on screen for this cut (it checks the game of the "
            "selection format), so the standard layout is used"
        )
    if not info:
        return None, "the source could not be read for framing, so the standard layout is used"
    f = clip.get("files") or {}
    try:
        dur = float(f.get("duration") or 1)
        F, _times = await frames(src, float(f.get("trim_in") or 0), dur, info["w"], info["h"],
                                 max(8, min(MAX_FRAMES, int(dur * 1.5))))
        dec = await asyncio.to_thread(analyze, F, info["w"], info["h"])
    except Exception as e:  # noqa: BLE001 - framing never blocks a final: the standard layout is used
        log.warning("framing for the posted video of clip %s failed: %s", clip.get("id"), e)
        return None, "the framing analysis could not finish, so the standard layout is used"
    if dec["status"] != "automatic" or dec["layout"].get("mode") != "fill":
        reasons = "; ".join(dec["uncertain"] + dec["fallbacks"]) or "the framing was not certain"
        return None, f"framing not used ({reasons}), so the standard layout is used"
    return dec, None


def maybe_auto(engine, clip_id: int) -> None:
    """After a clip's first final: start a preview when the clip's preset asks for it (default off)."""
    try:
        on = bool(((engine.settings.values or {}).get("framing") or {}).get("auto_preview"))
    except AttributeError:
        on = False
    if on and not running(clip_id):
        try:
            start(engine, clip_id, "preview")
        except RuntimeError:  # no running loop (tests calling synchronously)
            pass
