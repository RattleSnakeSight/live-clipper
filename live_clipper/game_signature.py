"""On-screen game signatures: is THIS game's own interface on screen, frame by frame, across the whole clip?

A capture-time category plus moving pictures is not proof: a streamer can switch games or sit in a menu under
a stale category. A signature looks for the fixed parts of one game's default interface in the editorial
check's own frames (320 px wide, sampled across the cut) and needs them in most frames and at the end. Only
games with a calibrated signature have one; any other game, or a clip whose frames do not cover the window,
has no passing signature, which holds the clip for a person (fail closed).

League of Legends (default HUD): the minimap in the bottom-right corner (dense map detail, a steady share of
blue-green map colour, mid brightness), the ability bar at the bottom centre (dense icon detail), and the blue
score strip at the top right. Calibrated on 16 Dec 2026 on the app's own frames of 75 League clips, all from
one streamer's layout, and 80 clips of two other games, talk and unrouted streams: on a 30% held-out set no
frame of those other clips passed, and about nine League clips in ten did. Limits: other HUD scales or
positions, a camera over the minimap, spectator or replay views and menus were not in the sample; they are
expected to fail the check (held for a person), which is the safe side, but this is not proven for every case.
"""

from __future__ import annotations

import numpy as np

WIDTH = (300, 340)              # the editorial frames are 320 px wide; other sizes have no calibration
MIN_SHARE = 0.8
UNREAD_END = "the end of the clip was not read"
MIN_FRAMES = 6              # frames a signature needs before it can approve
TAIL_GAP_S = 2.0           # an ending further from the last frame read than this is read exactly
LUMA = np.array([0.299, 0.587, 0.114], "float32")

# shares of the frame (x0, x1, y0, y1)
LOL_MAP = (0.875, 0.995, 0.765, 0.995)
LOL_BAR = (0.29, 0.63, 0.885, 1.0)
LOL_TOP = (0.80, 1.0, 0.0, 0.045)
LOL = {"map_edge": 14.0, "map_teal": (0.18, 0.36), "map_luma": (30.0, 80.0), "bar_edge": 10.0,
       "top_teal": 0.45}


def _crop(frame: np.ndarray, box) -> np.ndarray:
    h, w = frame.shape[:2]
    x0, x1, y0, y1 = box
    return frame[int(y0 * h):int(y1 * h), int(x0 * w):int(x1 * w)].astype("float32")


def _edge(c: np.ndarray) -> float:
    return float(np.abs(np.diff(c @ LUMA, axis=1)).mean())


def _teal(c: np.ndarray) -> float:
    r, g, b = c[..., 0], c[..., 1], c[..., 2]
    return float(((b > r + 10) & (g > r) & (c.max(axis=2) < 170)).mean())


def league_frame(frame: np.ndarray) -> bool:
    """One RGB frame (h, w, 3) shows League's default HUD."""
    m, bar, top = _crop(frame, LOL_MAP), _crop(frame, LOL_BAR), _crop(frame, LOL_TOP)
    if not (m.size and bar.size and top.size):
        return False
    luma = float((m @ LUMA).mean())
    return (_edge(m) >= LOL["map_edge"] and LOL["map_teal"][0] <= _teal(m) <= LOL["map_teal"][1]
            and LOL["map_luma"][0] <= luma <= LOL["map_luma"][1] and _edge(bar) >= LOL["bar_edge"]
            and _teal(top) >= LOL["top_teal"])


SIGNATURES = {"league-of-legends": league_frame}


def check(format_id: str | None, frames, times: list, start: float, duration: float,
          tail=None) -> dict | None:
    """{"game", "frames", "hits", "last", "ok", "why"} for a format with a signature, else None.
    frames: uint8 (n, h, w, 3) RGB with their source times, as the editorial check reads them; start/duration:
    the clip's window in the source. The frames must cover the window (facecam.coverage_problem). When the
    last frame read ends more than TAIL_GAP_S before the window's end, `tail` (one frame read exactly at the
    end) stands for the ending; without it the clip fails: a missing ending is never taken for the game."""
    from .facecam import coverage_problem
    test = SIGNATURES.get(format_id or "")
    if test is None:
        return None
    n = len(frames)
    out = {"game": format_id, "frames": n, "hits": 0, "last": False, "ok": False, "why": None}
    if n < MIN_FRAMES or not (WIDTH[0] <= frames.shape[2] <= WIDTH[1]):
        return {**out, "why": f"fewer than {MIN_FRAMES} frames of the calibrated size"}
    if why := coverage_problem(list(times), start, duration):
        return {**out, "why": why}
    hits = [bool(test(f)) for f in frames]
    late = start + duration - max(times) > TAIL_GAP_S
    if late and tail is None:
        return {**out, "hits": sum(hits), "why": UNREAD_END}
    last = bool(test(tail)) if late else hits[-1]
    ok = sum(hits) >= MIN_SHARE * n and last
    return {**out, "hits": sum(hits), "last": last, "ok": bool(ok),
            "why": None if ok else "the game's interface was not seen in enough frames or at the end"}
