"""The vertical layout of a clip of people talking on camera (the preset layout mode "talk"): who is on camera
from moment to moment (live_clipper.adaptive_layout) decides each part's layout, decided once on the clip's
own cut at its first final render and reused by every later render of the same window.

Parts: follow (one person, a close crop following them), group (two people in one crop), stack (two people
far apart, one above the other), camera (a small camera window, enlarged), wide (no one clearly on camera:
the whole picture), reaction (the streamer's own camera window on top, the whole of what they watch below)
and shared (a game board whole, the people beside it above it). The streamer's camera window is a small
face that stays at one place (inset()) or a face inside a small window with lasting edges
(shared_source.pane); every face in it is taken out of the people the crops follow, so the streamer is never
mistaken for someone in the video they watch. A board is measured (shared_source.board), never guessed from
who is on camera, and the faces drawn on it are not people; a board with a video player's controls over it
(shared_source.player) is a video being watched, and waits for a person. Stream overlays (a chat box, browser
and task bars) are measured per part, on that part's own frames.

A reaction and a shared part are drawn fitted: each panel (source pixels) scaled whole into its box (shares
of the output), black around it, with a band between the two rows kept free for the title and the captions.

Parts are joined with clean cuts. The decision keeps every part's render values, so each render draws exactly
what was decided; a summary goes into the per-render record (files.final_layout). A talking clip posts only
when that record proves a verified layout over the whole cut (verified()): every part a follow, group, stack
or shared without a warning, each with the numbers it is drawn from (summary() warns when they are missing).
A reaction shows someone else's video and always carries a warning: it waits for a person.
"""

from __future__ import annotations

import math
import subprocess

from . import adaptive_layout as A
from . import shared_source as S

VERSION = 3
FPS = 4.0  # analysis frames per second of the cut
ANALYSIS_W = 320
POSTABLE = ("follow", "group", "stack", "shared")  # parts a talking clip may post without a person
TOP = 0.32  # a reaction decided before version 3: share of the height for the streamer's camera
BAND = 0.22  # fitted parts: share of the height kept free between the two rows (the title, the captions)
TITLE = 0.11  # the upper part of that band, where the title sits while it shows
SAFE = (0.14, 0.73)  # rows (shares of the height) a caption stays inside: adaptive_layout.SAFE_TOP/BOTTOM
LINES = 0.1  # the height (share) of a caption, outlines included, at most
SMALL = 0.12  # a face under this share of the picture height can be a camera window's face
RIGHTS = "shows another person's video: posting it needs a person's OK"
OVERLAY_SHOWN = ("a stream overlay (chat box, alert) shows in a panel: viewers' names are not posted "
                 "without a person")
HOST_FLAG = "the host is not on camera here: the other person is followed"
NOBODY = "no one clearly on camera"  # adaptive_layout's warning of a part without people
AROUND = "people on more than one side of the board: the whole picture, for a person"
CROWD = "more than two people on camera: all shown, for a person"
MIXED = "another picture shows during this part: for a person"
INVALID = "its layout values are missing or invalid"
# warnings a person may clear by looking at the video (talk_review), and the kinds a part with one of them may
# have; a missing or invalid layout or an incomplete analysis is never cleared that way
CHECKABLE = (RIGHTS, OVERLAY_SHOWN, HOST_FLAG, NOBODY, AROUND, CROWD, MIXED)
CHECKABLE_KINDS = (*POSTABLE, "reaction", "wide")
SCENE = 15.0  # mean grey change (0-255) of the whole picture, frame to frame, that may be a change of scene


def read_frames(src: str, trim_in: float, duration: float, src_w: int, src_h: int):
    """The cut's frames at FPS, cut after decoding (an input seek in a .ts lands on the next keyframe), and
    their times in seconds into the cut: (frames (n, h, w, 3) uint8, times)."""
    import numpy as np

    w = ANALYSIS_W
    h = max(2, int(round(w * src_h / src_w / 2)) * 2)
    from .proc import BACKGROUND
    from .render import INPUT_THREADS

    cmd = [
        "ffmpeg",
        "-v",
        "error",
        *INPUT_THREADS,
        "-i",
        str(src),
        "-ss",
        f"{trim_in:.3f}",
        "-t",
        f"{duration:.3f}",
        "-vf",
        f"fps={FPS},scale={w}:{h}",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-threads",
        "1",
        "-",
    ]
    out = subprocess.run(cmd, capture_output=True, timeout=600, check=True, **BACKGROUND).stdout
    n = len(out) // (w * h * 3)
    return np.frombuffer(out[: n * w * h * 3], np.uint8).reshape(n, h, w, 3), [
        round((i + 0.5) / FPS, 3) for i in range(n)
    ]


def _same(a: dict, b: dict) -> bool:
    return (
        abs(a["x"] + a["w"] / 2 - b["x"] - b["w"] / 2) < 0.05
        and abs(a["y"] + a["h"] / 2 - b["y"] - b["h"] / 2) < 0.05
        and 0.7 <= a["h"] / max(1e-6, b["h"]) <= 1.4
    )


def inset(faces: list) -> tuple[dict, list[int]] | None:
    """The streamer's small camera window: a small face seen at the same place in at least 15 % of the frames
    (at least 4). (its median box, the frames it is seen in), or None."""
    best = None
    for f in (f for fs in faces for f in fs if f["h"] < SMALL):
        seen = [i for i, fs in enumerate(faces) if any(g["h"] < SMALL and _same(f, g) for g in fs)]
        if len(seen) >= max(4, 0.15 * len(faces)) and (best is None or len(seen) > len(best[1])):
            best = (f, seen)
    if best is None:
        return None
    boxes = [g for i in best[1] for g in faces[i] if g["h"] < SMALL and _same(best[0], g)]
    return {k: sorted(b[k] for b in boxes)[len(boxes) // 2] for k in ("x", "y", "w", "h")}, best[1]


def _camera(faces: list, frames, src_w: int, src_h: int) -> tuple[dict, list[int], list[float], bool] | None:
    """The streamer's camera window over what they show: (its face's usual box, the frames it is seen in,
    the window [x, y, w, h] in shares of the picture, measured). Measured on the frames when the face sits in
    a small window with lasting edges: of the windows measured around the small face of inset() and around
    each person, the one with a face in it most of the time, then the larger (an edge inside the camera's
    own picture gives a smaller one); else, for a small face only, estimated from the face."""
    small = inset(faces)
    if frames is not None:
        boxes = [small[0]] if small else []
        boxes += [A._median(list(t.values())) for t in A.tracks(faces, FPS)]
        best = None
        for box in boxes:
            window = S.pane(frames, box) if box["h"] < 0.3 else None
            if window:
                seen = [i for i, fs in enumerate(faces) if any(_inside(f, window) for f in fs)]
                rank = (round(len(seen) / len(faces), 1), window[2] * window[3])
                if len(seen) >= max(4, 0.15 * len(faces)) and (best is None or rank > best[0]):
                    best = (rank, (box, seen, window, True))
        if best is not None:
            return best[1]
    if small is None:
        return None
    return small[0], small[1], A.camera_window(small[0], src_w, src_h), False


def _inside(f: dict, rect) -> bool:
    """The face's centre is inside the rectangle (shares of the picture)."""
    cx, cy = f["x"] + f["w"] / 2, f["y"] + f["h"] / 2
    return rect[0] <= cx <= rect[0] + rect[2] and rect[1] <= cy <= rect[1] + rect[3]


def _box(x0: float, y0: float, x1: float, y1: float, src_w: int, src_h: int) -> list[int]:
    """Source pixels (x, y, w, h), even, inside the picture."""
    x0, y0 = _even(max(0.0, x0)), _even(max(0.0, y0))
    return [x0, y0, _even(min(src_w, x1) - x0), _even(min(src_h, y1) - y0)]


def _beside(r: list, src_w: int, src_h: int, overlays=()) -> list[int]:
    """The largest whole strip of the picture beside a rectangle (pixels): left or right of it, above or
    below it. What a camera window sits over, or where the people beside a board are. When the stream
    overlays (x0, y0, x1, y1) leave twice as much picture free in another strip (the largest one is mostly
    chat), where the watched picture is is not clear: the whole picture, so nothing is lost. A caption
    burned into a watched video is an overlay too, so less than that decides nothing."""
    x, y, w, h = r

    def free(s):
        covered = sum(max(0, min(s[2], o[2]) - max(s[0], o[0])) * max(0, min(s[3], o[3]) - max(s[1], o[1]))
                      for o in overlays)
        return (s[2] - s[0]) * (s[3] - s[1]) - covered

    strips = ((0, 0, x, src_h), (x + w, 0, src_w, src_h), (0, 0, src_w, y), (0, y + h, src_w, src_h))
    best = max(strips, key=lambda s: (s[2] - s[0]) * (s[3] - s[1]))
    return _box(*(best if 2 * free(best) >= max(map(free, strips)) else (0, 0, src_w, src_h)), src_w, src_h)


def _watched(window: list, measured: bool, frames, faces: list, src_w: int, src_h: int) -> list[list[int]]:
    """A camera window (shares of the picture) and the scene it sits over, as panels (source pixels). The
    scene is chosen once for all these frames, with their stream overlays, so it does not change with the
    parts. A window only estimated from its face has no known edges: nothing says which side of it the
    watched picture is on, so the scene is the whole picture."""
    x, y, w, h = window
    px = _box(x * src_w, y * src_h, (x + w) * src_w, (y + h) * src_h, src_w, src_h)
    if not measured:
        return [px, _box(0, 0, src_w, src_h, src_w, src_h)]
    found = A.overlay_boxes(frames[:, ::2, ::2], faces) if frames is not None and len(frames) >= 4 else []
    rects = [(o["x"] * src_w, o["y"] * src_h, (o["x"] + o["w"]) * src_w, (o["y"] + o["h"]) * src_h)
             for o in found]
    return [px, _beside(px, src_w, src_h, rects)]


def _touches(o: tuple, r: list) -> bool:
    """The overlay (x0, y0, x1, y1) is partly or wholly inside the rectangle (x, y, w, h), pixels."""
    return o[0] < r[0] + r[2] and r[0] < o[2] and o[1] < r[1] + r[3] and r[1] < o[3]


def _fit(top: list, bottom: list, W: int, H: int) -> tuple[list, list]:
    """Where two panels (source pixels) go in a W x H output: ([top box, bottom box], band), shares of it.
    The lower one, what is shared, gets the full width when the upper one is then enlarged at least as much;
    else both get the same enlargement. The band between them is BAND of the height or more."""
    room = (1 - BAND) * H
    zb = min(W / bottom[2], 0.75 * room / bottom[3])
    zt = min(W / top[2], (room - zb * bottom[3]) / top[3])
    if zt < zb:
        zt = zb = min(room / (top[3] + bottom[3]), W / max(top[2], bottom[2]))
    th, bh = zt * top[3] / H, zb * bottom[3] / H
    tw, bw = zt * top[2] / W, zb * bottom[2] / W
    boxes = [[(1 - tw) / 2, 0.0, tw, th], [(1 - bw) / 2, 1 - bh, bw, bh]]
    return [[round(v, 4) for v in b] for b in boxes], [round(th, 4), round(1 - bh, 4)]


def _edge(grey, x0: float, x1: float, y0: float, y1: float, src_w: int, src_h: int) -> float | None:
    """The row (source pixels) of a lasting straight edge across x0..x1 between rows y0 and y1 of the cut's
    usual picture (shared_source.still): a camera window's border. It must show over three quarters of the
    width, so a chat bubble or a line of text is not one. None when no row stands out."""
    import numpy as np

    h, w = grey.shape
    a, b = max(1, int(y0 * h / src_h)), min(h - 1, int(y1 * h / src_h) + 1)
    c0, c1 = int(x0 * w / src_w), max(int(x0 * w / src_w) + 1, int(x1 * w / src_w))
    if b - a < 3:
        return None
    step = np.percentile(np.abs(grey[a + 1 : b + 1, c0:c1] - grey[a - 1 : b - 1, c0:c1]), 25, axis=1)
    k = int(np.argmax(step))
    return (a + k) * src_h / h if step[k] >= max(8.0, 2 * float(np.median(step)) + 1) else None


def _close(
    p: dict, other: dict | None, board: list, grey, aspect: float, src_w: int, src_h: int
) -> list[int] | None:
    """A close crop (source pixels, the given aspect) on one person beside a board, inside that person's own
    part of the picture: off the board, on their side of the line between them and the other person (their
    camera windows' border when one lasts there, else halfway), between their own window's upper and lower
    borders when those last. It is the given aspect, or wider or taller where the face has moved further
    (the panel is then fitted into its box). None when that is less than a close-up or does not hold
    everywhere the face has been."""
    cx, cy, fh = (p["x"] + p["w"] / 2) * src_w, (p["y"] + p["h"] / 2) * src_h, p["h"] * src_h
    x0, y0, x1, y1 = 0.0, 0.0, float(src_w), float(src_h)
    bx, by, bw, bh = board
    side = max((bx - cx, "left"), (cx - bx - bw, "right"), (by - cy, "above"), (cy - by - bh, "below"))[1]
    if side == "left":
        x1 = bx
    elif side == "right":
        x0 = bx + bw
    elif side == "above":
        y1 = by
    else:
        y0 = by + bh
    if other is not None:
        ox, oy = (other["x"] + other["w"] / 2) * src_w, (other["y"] + other["h"] / 2) * src_h
        if abs(oy - cy) >= abs(ox - cx):  # one above the other
            upper, lower = (p, other) if oy > cy else (other, p)
            a, b = upper["bottom"] * src_h, lower["top"] * src_h
            line = _edge(grey, x0, x1, a, b, src_w, src_h) or (a + b) / 2
            y0, y1 = (y0, min(y1, line)) if oy > cy else (max(y0, line + src_h / grey.shape[0]), y1)
        elif ox > cx:
            x1 = min(x1, (p["right"] + other["left"]) / 2 * src_w)
        else:
            x0 = max(x0, (other["right"] + p["left"]) / 2 * src_w)
    above = max(y0, (p["top"] - 1.5 * p["h"]) * src_h)
    top = _edge(grey, x0, x1, above, (p["top"] - 0.3 * p["h"]) * src_h, src_w, src_h)
    if top is not None:
        y0 = max(y0, top + src_h / grey.shape[0])
    below = min(y1, (p["bottom"] + 1.5 * p["h"]) * src_h)
    low = _edge(grey, x0, x1, (p["bottom"] + 0.3 * p["h"]) * src_h, below, src_w, src_h)
    if low is not None:
        y1 = min(y1, low)
    been_w, been_h = (p["right"] - p["left"]) * src_w, (p["bottom"] - p["top"]) * src_h
    ch = min(y1 - y0, max(min((x1 - x0) / aspect, A.CLOSE * fh), been_h + 0.4 * fh))
    cw = min(x1 - x0, max(ch * aspect, been_w + 0.4 * p["w"] * src_w))
    if ch < 1.8 * fh:
        return None
    x = min(max((p["left"] + p["right"]) / 2 * src_w - cw / 2, x0), x1 - cw)
    y = min(max(cy - 0.45 * ch, y0, p["bottom"] * src_h - ch), y1 - ch, p["top"] * src_h)
    crop = _box(x, y, x + cw, y + ch, src_w, src_h)
    whole = (crop[0] <= p["left"] * src_w and p["right"] * src_w <= crop[0] + crop[2]
             and crop[1] <= p["top"] * src_h and p["bottom"] * src_h <= crop[1] + crop[3])
    return crop if whole else None


def _shared(s: dict, found: dict, grey, rects: list, src_w: int, src_h: int, W: int, H: int) -> dict:
    """A part around a board: the board whole below, the people beside it above. One or two people get a
    close crop each, side by side, when each is a clean close-up; else the whole strip of the picture beside
    the board. A stream overlay (rects, pixels) in any panel, more than two people or nobody: shown, for a
    person. People on more than one side of the board: the whole picture, for a person."""
    bx, by, bw, bh = found["rect"]
    pad = 0.03 * bw * src_w  # the measure is good to a pixel of the small frames: never cut the board's edge
    x0, y0, x1, y1 = bx * src_w - pad, by * src_h - pad, (bx + bw) * src_w + pad, (by + bh) * src_h + pad
    x0, y0 = 0 if x0 < 0.04 * src_w else x0, 0 if y0 < 0.04 * src_h else y0  # that near the picture's border:
    x1, y1 = src_w if x1 > 0.96 * src_w else x1, src_h if y1 > 0.96 * src_h else y1  # up to the border
    board = _box(x0, y0, x1, y1, src_w, src_h)
    strip = _beside(board, src_w, src_h)
    ps, others = s["people"][:2], s.get("others") or []
    flags = [f for f in s.get("flags") or [] if f == HOST_FLAG]
    everyone = [*ps, *others]
    area = [strip[0] / src_w, strip[1] / src_h, strip[2] / src_w, strip[3] / src_h]
    if min(strip[2:]) <= 0 or not all(_inside(q, area) for q in everyone):  # no strip: all of it is board
        return {"kind": "wide", "why": "a board with no strip beside it for the people: the whole picture",
                "flags": [AROUND if everyone else NOBODY]}
    board_h = W * board[3] / board[2]  # the board at the full width
    top_h = (1 - BAND) * H - board_h
    crops = None
    if ps and not others and top_h >= 0.15 * H:
        aspect = W / 2 / top_h
        pairs = [(q, next((o for o in ps if o is not q), None)) for q in ps]
        crops = [_close(q, o, board, grey, aspect, src_w, src_h) for q, o in pairs]
        if any(c is None for c in crops):
            crops = None
    if crops:
        n = len(crops)
        panels = [*crops, board]
        left = 0.25 if n == 1 else 0.0  # one person: the same size as each of two, in the middle
        boxes = [[round(left + k / 2, 4), 0.0, 0.5, round(top_h / H, 4)] for k in range(n)]
        boxes.append([0.0, round(1 - board_h / H, 4), 1.0, round(board_h / H, 4)])
        band = [round(top_h / H, 4), round(1 - board_h / H, 4)]
    else:
        panels = [strip, board]
        boxes, band = _fit(strip, board, W, H)
        flags += [NOBODY] if not ps else [CROWD] if others else []
    if any(_touches(o, q) for o in rects for q in panels):
        flags.append(OVERLAY_SHOWN)
    return {
        "kind": "shared",
        "why": "a board and the people beside it: the board whole, the people above it",
        "flags": flags,
        "panels": panels,
        "boxes": boxes,
        "band": band,
        "proof": {"board": found, "people": "close" if crops else "strip"},
    }


def _held(grey, greys, rect: list) -> list[bool]:
    """For each grey frame: the board measured on the picture `grey` is what the frame shows there (with a
    result card over it too; another scene is not)."""
    import numpy as np

    h, w = grey.shape
    x0, y0 = int(rect[0] * w), int(rect[1] * h)
    x1, y1 = int((rect[0] + rect[2]) * w), int((rect[1] + rect[3]) * h)
    if x1 - x0 < 2 or y1 - y0 < 2 or not len(greys):
        return [False] * len(greys)
    a = grey[y0:y1, x0:x1].ravel() - grey[y0:y1, x0:x1].mean()
    f = greys[:, y0:y1, x0:x1].reshape(len(greys), -1)
    f = f - f.mean(axis=1, keepdims=True)
    near = (f @ a) / (np.linalg.norm(f, axis=1) * float(np.linalg.norm(a)) + 1e-6)
    return [bool(v >= 0.25) for v in near]


def _sections(greys, n: int) -> list[tuple[int, int]]:
    """The cut as runs of frames [a, b) between changes of the whole picture (a stream's change of scene, a
    cut in a watched video), each at least 2 s: a shorter run joins the one after it, the last the one
    before. Each is measured on its own, so a board or a camera window shown for part of the cut counts."""
    import numpy as np

    if greys is None or n < 2:
        return [(0, n)]
    change = np.abs(np.diff(greys[:, ::6, ::6], axis=0)).mean(axis=(1, 2))
    edges = [0, *(k + 1 for k in range(n - 1) if change[k] > SCENE), n]
    short, runs = int(2 * FPS), []
    for a, b in zip(edges, edges[1:], strict=False):
        if runs and runs[-1][1] - runs[-1][0] < short:
            runs[-1] = (runs[-1][0], b)
        else:
            runs.append((a, b))
    if len(runs) > 1 and runs[-1][1] - runs[-1][0] < short:
        runs[-2:] = [(runs[-2][0], runs[-1][1])]
    return runs


def _even(v: float) -> int:
    return int(v) // 2 * 2


def _opening_gap(people, y, height, src_h):
    """Find room for the title between two vertically separated speakers in the opening crop."""
    gaps = []
    for faces in people:
        if len(faces) != 2:
            return None
        upper, lower = sorted(faces, key=lambda f: f["y"])
        bottom = ((upper["y"] + upper["h"]) * src_h - y) / height
        top = (lower["y"] * src_h - y) / height
        gaps.append((bottom, top))
    if len(gaps) >= 3:
        lo, hi = max(g[0] for g in gaps), min(g[1] for g in gaps)
        if 0 < lo and hi < 1 and hi - lo >= 0.13:
            return round(float((lo + hi) / 2), 4)
    return None


def plan(
    faces: list, times: list, src_w: int, src_h: int, duration: float, frames=None, out_h: int = 1920,
    title_secs: float = 2.8,
) -> list[dict]:
    """The parts with their render values (source pixels), covering 0..duration. frames: the small analysis
    frames, for a board, the camera window's edges and the overlays (None: none of these is looked for).
    Each scene of the cut (_sections) is measured and planned on its own. Pure apart from numpy."""
    # read_frames samples the middle of each interval. Rounding the final partial interval is
    # normal, extending one crop across seconds that were never decoded is not.
    if times and (len(times) != len(faces) or (frames is not None and len(times) != len(frames))
                  or abs(len(times) / FPS - duration) > 1 / FPS
                  or any(not math.isfinite(t) or abs(t - (i + 0.5) / FPS) > 0.51 / FPS
                         for i, t in enumerate(times))):
        return [{"start": 0.0, "end": round(duration, 3), "kind": "wide",
                 "flags": ["the frame analysis did not cover the whole clip"]}]
    W, H = _even(out_h * 9 / 16), _even(out_h)
    greys = None
    if frames is not None and len(frames):
        import numpy as np

        greys = np.asarray(frames, np.float32).mean(axis=3)
    runs = _sections(greys, len(faces))
    whole = _camera(faces, frames, src_w, src_h) if len(runs) > 1 else None  # one window for the whole cut
    seen = []  # per section: its usual picture, the board measured on it, its camera window
    for a, b in runs:
        grey = S.still(frames[a:b]) if greys is not None and b > a else None
        found = S.board(grey) if grey is not None else None
        cam = None
        if found is None and whole is not None and whole[3]:
            inside = [i for i, fs in enumerate(faces[a:b]) if any(_inside(f, whole[2]) for f in fs)]
            cam = (whole[0], inside, whole[2], True) if len(inside) >= max(1, 0.15 * (b - a)) else None
        if found is None and cam is None:
            cam = _camera(faces[a:b], None if frames is None else frames[a:b], src_w, src_h)
        seen.append([grey, found, cam])
    for k, (a, b) in enumerate(runs):  # what was measured in one section counts in another where it holds
        if greys is None or seen[k][1] is not None or (seen[k][2] is not None and seen[k][2][3]):
            continue
        for grey, found, cam in [v[:] for j, v in enumerate(seen) if j != k]:
            if found is not None and sum(_held(grey, greys[a:b], found["rect"])) >= 0.5 * (b - a):
                seen[k] = [grey, found, None]
                break
            if cam is not None and cam[3]:
                inside = [i for i, fs in enumerate(faces[a:b]) if any(_inside(f, cam[2]) for f in fs)]
                if len(inside) >= max(1, 0.15 * (b - a)):
                    seen[k] = [seen[k][0], None, (cam[0], inside, cam[2], True)]
                    break
    k = 1
    while k < len(runs):  # sections that measure the same are one scene: planned in one piece
        (_, fa, ca), (_, fb, cb) = seen[k - 1], seen[k]
        if fa is not None and fb is not None:
            same = all(abs(u - v) < 0.02 for u, v in zip(fa["rect"], fb["rect"], strict=True))
        elif ca is not None and cb is not None:
            same = fa is None and fb is None and (ca[2], ca[3]) == (cb[2], cb[3])
        else:
            same = fa is None and fb is None and ca is None and cb is None
        if not same:
            k += 1
            continue
        if ca is not None:
            later = [i + runs[k][0] - runs[k - 1][0] for i in cb[1]]
            seen[k - 1][2] = (ca[0], [*ca[1], *later], ca[2], ca[3])
        runs[k - 1 : k + 1] = [(runs[k - 1][0], runs[k][1])]
        del seen[k]
    scenes = {}  # one scene per camera window, over every section that has it
    for (a, b), (_, _, cam) in zip(runs, seen, strict=True):
        if cam is not None:
            scenes.setdefault((*cam[2], cam[3]), []).extend(range(a, b))
    for window, idx in scenes.items():
        own = None if frames is None else frames[idx]
        scenes[window] = _watched(list(window[:4]), window[4], own, [faces[i] for i in idx], src_w, src_h)
    out = []
    for (a, b), (grey, found, cam) in zip(runs, seen, strict=True):
        cam = cam and (*cam, scenes[(*cam[2], cam[3])])
        own = (None, None) if greys is None else (frames[a:b], greys[a:b])
        out += _section(faces[a:b], times[a:b], *own, grey, found, cam, a / FPS,
                        round(duration, 3) if b == len(faces) else b / FPS, src_w, src_h, W, H,
                        title_secs if not out else None)
    if not out:
        return [{"start": 0.0, "end": round(duration, 3), "kind": "wide", "flags": ["no frames were read"]}]
    return out


def _section(
    faces: list, times: list, frames, greys, grey, found, cam, start: float, end: float, src_w: int,
    src_h: int, W: int, H: int, title_secs: float | None, again: bool = True,
) -> list[dict]:
    """The parts of one section of the cut (start..end seconds; frames and their greys), with what was
    measured for it: a board (found, on the picture grey) or the streamer's camera window (cam, with its
    two panels last). title_secs: the title's time when the section opens the cut."""
    people = faces
    if found is not None:  # a face drawn on the board (a result card's portrait) is not a person on camera
        people = [[f for f in fs if not _inside(f, found["rect"])] for fs in faces]
    if cam is not None and cam[3]:  # every face in the measured window is the streamer, whatever its size
        people = [[f for f in fs if not _inside(f, cam[2])] for fs in people]
    elif cam is not None:
        people = [[f for f in fs if not (f["h"] < SMALL and _same(cam[0], f))] for fs in people]
    segs = A.plan(people, FPS, src_w, src_h, times=times)
    if not segs:
        return []
    for s in segs:
        s["start"], s["end"] = round(s["start"] + start, 3), round(s["end"] + start, 3)
    segs[0]["start"], segs[-1]["end"] = round(start, 3), round(end, 3)
    played = S.player(frames, found["rect"]) if found is not None else 0  # the board is in a video player
    out = []
    for s in segs:
        idx = [i for i, t in enumerate(times) if s["start"] <= t < s["end"]]
        part = {"start": s["start"], "end": s["end"], "kind": s["kind"], "why": s.get("why", ""), "flags": []}
        small = frames[idx][:, ::2, ::2] if frames is not None and len(idx) >= 4 else None
        if small is not None:  # this part's own overlays, not the whole clip's
            s["overlays"] = A.overlay_boxes(small, [people[i] for i in idx])
            s["overlay_top"] = A.overlay_top(small)

        def pixels(overlays):
            return [(o["x"] * src_w, o["y"] * src_h, (o["x"] + o["w"]) * src_w, (o["y"] + o["h"]) * src_h)
                    for o in overlays or []]

        rects, watch = pixels(s.get("overlays")), None
        if cam is not None:
            # the streamer watches something here: a measured window is on screen for its whole section,
            # with or without a face found in it; an estimated one from a second before its face is first
            # seen to a second after it is last seen, the whole part when that is 40 % of it
            seen = [times[i] for i in cam[1]]
            a0, b0 = (max(s["start"], seen[0] - 1), min(s["end"], seen[-1] + 1)) if seen else (0.0, 0.0)
            here = [t for t in seen if s["start"] <= t < s["end"]]
            if cam[3] or b0 - a0 >= 0.4 * (s["end"] - s["start"]):
                a0, b0 = s["start"], s["end"]
            elif here:  # only where its face was seen in this part
                a0, b0 = max(s["start"], here[0] - 1), min(s["end"], here[-1] + 1)
            else:
                a0 = b0 = 0.0
            a0 = s["start"] if a0 - s["start"] < A.MIN_PART else a0  # no sliver of another layout around it
            b0 = s["end"] if s["end"] - b0 < A.MIN_PART else b0
            if b0 > a0:
                boxes, band = _fit(*cam[4], W, H)
                watch = {**part, "start": round(a0, 3), "end": round(b0, 3), "kind": "reaction",
                         "why": "the streamer's camera on top, what they watch below", "flags": [RIGHTS],
                         "panels": [list(q) for q in cam[4]], "boxes": boxes, "band": band,
                         "proof": {"window": [round(float(v), 4) for v in cam[2]], "measured": cam[3]}}
                if (a0, b0) == (s["start"], s["end"]):
                    out.append(watch)
                    continue
        elif HOST_FLAG in (s.get("flags") or []):
            part["flags"].append(HOST_FLAG)
        if found is not None:
            held = _held(grey, greys[idx], found["rect"])
            if sum(held) >= 0.5 * len(idx) and idx:
                if small is not None:  # chat beside a speaker too: only each face's own columns are theirs
                    own = [[{**f, "x": f["x"] + f["w"] / 3, "w": f["w"] / 3} for f in people[i]] for i in idx]
                    rects = pixels(A.overlay_boxes(small, own))
                part.update(_shared(s, found, grey, rects, src_w, src_h, W, H))
                if len(held) - sum(held) > 1:
                    part["flags"].append(MIXED)
                if played >= 2 and part["kind"] == "shared":  # in two frames or more: not a flicker
                    part["flags"].append(RIGHTS)
                    part["proof"]["player_frames"] = played
                out.append(part)
                continue
            if again and idx:  # another scene inside a board's section: measured on its own frames
                i0, i1 = idx[0], idx[-1] + 1
                own = S.still(frames[i0:i1])
                board = S.board(own)
                camera = None if board is not None else _camera(faces[i0:i1], frames[i0:i1], src_w, src_h)
                camera = camera and (*camera, _watched(camera[2], camera[3], frames[i0:i1], faces[i0:i1],
                                                       src_w, src_h))
                out += _section(faces[i0:i1], times[i0:i1], frames[i0:i1], greys[i0:i1], own, board, camera,
                                s["start"], s["end"], src_w, src_h, W, H, None, again=False)
                continue
        if again and found is None and cam is None and frames is not None and 8 <= len(idx) < len(times):
            # other people than before, in a scene with no board and no window found: this part's own frames
            i0, i1 = idx[0], idx[-1] + 1  # may hold a camera window that was not there for the whole scene
            camera = _camera(faces[i0:i1], frames[i0:i1], src_w, src_h)
            if camera is not None and camera[3]:
                camera = (*camera, _watched(camera[2], True, frames[i0:i1], faces[i0:i1], src_w, src_h))
                out += _section(faces[i0:i1], times[i0:i1], frames[i0:i1], greys[i0:i1], None, None, camera,
                                s["start"], s["end"], src_w, src_h, W, H, None, again=False)
                continue
        if s["kind"] in ("follow", "group"):
            (x, y, cw, ch), notes = A._crop(s, src_w, src_h)
            part["flags"] += notes
            s["flags"] = list(part["flags"])  # pan() keeps clean what this crop keeps clean
            part.update(crop=[x, y, cw, ch], pan=[[round(t, 3), int(px)] for t, px in A.pan(s, src_w, src_h)])
            if title_secs is not None and not out and s["kind"] == "group" and s["end"] >= title_secs:
                center = _opening_gap((people[i] for i in idx if times[i] < title_secs), y, ch, src_h)
                if center is not None:
                    part.update(title_center=center, title_checked_s=title_secs)
        elif s["kind"] == "stack":
            part["panels"] = [list(A.panel(p, src_w, src_h)) for p in s["people"][:2]]
            if any(_touches(o, q) for o in rects for q in part["panels"]):
                part["flags"].append(OVERLAY_SHOWN)
        elif s["kind"] == "camera":
            part["cam"] = [round(float(v), 4) for v in s["cam"]]
            part["flags"] += list(s.get("flags") or [])
        else:
            part["flags"] += list(s.get("flags") or [])
        if watch is None:
            out.append(part)
        else:  # the camera window was there for a stretch of this part only: that stretch waits
            out += [q for q in ({**part, "end": watch["start"]}, watch, {**part, "start": watch["end"]})
                    if q["end"] > q["start"]]
    out = _steady(out)
    if frames is not None:  # inside this section only: where it starts, the scene itself changes
        _after_dissolves(out, frames, times)
    return out


def _steady(parts: list) -> list:
    """A shared part under MIN_HOLD seconds that shows fewer people than the shared part next to it, with
    the same warnings, is drawn like that neighbour: a face missed for a moment is still in its window, and
    the neighbour's crops are fixed places in the picture."""
    out = []
    for p in parts:
        q = out[-1] if out else None
        both = q is not None and q["kind"] == p["kind"] == "shared" and q["flags"] == p["flags"]
        if both and len(p["panels"]) < len(q["panels"]) and p["end"] - p["start"] < A.MIN_HOLD:
            q["end"] = p["end"]
        elif both and len(q["panels"]) < len(p["panels"]) and q["end"] - q["start"] < A.MIN_HOLD:
            out[-1] = {**p, "start": q["start"]}
        else:
            out.append(p)
    return out


def _after_dissolves(parts: list, frames, times: list, longest: float = 1.5) -> None:
    """Move each change of part to the first settled frame when it falls inside a gradual change of the whole
    picture (a stream's dissolve between scenes), so neither layout shows the blend for long."""
    import numpy as np

    g = np.asarray(frames, np.float32).mean(axis=3)
    if len(g) < 3:
        return
    diff = np.abs(np.diff(g, axis=0)).mean(axis=(1, 2))  # diff[k]: frame k to k + 1
    busy = max(6.0, 3 * float(np.median(diff)))
    for a, b in zip(parts, parts[1:], strict=False):
        k = next((i for i, t in enumerate(times) if t >= b["start"]), len(times) - 1)
        while 0 < k < len(times) - 1 and diff[k - 1] > busy and times[k] - b["start"] <= longest:
            k += 1
        at = round(times[k] - 0.5 / FPS, 3)
        if b["start"] < at < b["end"] - 0.5:
            a["end"] = b["start"] = at


def analyze(src: str, trim_in: float, duration: float, info: dict, out_h: int = 1920,
            *, title_secs: float = 2.8) -> dict:
    """Blocking (inside the media slot): the decision for this cut, as the layout's "resolved" value."""
    from . import faces as face_finder

    W, H = int(info["w"]), int(info["h"])
    F, times = read_frames(src, trim_in, duration, W, H)
    found = face_finder.faces_per_frame(F) if len(F) else []
    parts = plan(found, times, W, H, duration, frames=F if len(F) else None, out_h=out_h,
                 title_secs=title_secs)
    return {
        "mode": "talk",
        "talk_version": VERSION,
        "source": [W, H],
        "parts": parts,
        "fallback": verified({"mode": "talk", "talk_version": VERSION, "duration": duration, "parts": parts}),
    }


def _drawable(part: dict, source) -> bool:
    """The part has the numbers its kind is drawn from, inside the source picture when its size is known:
    a crop (follow, group), two panels (stack), panels with a box each and a band (shared, fitted parts)."""
    known = isinstance(source, list) and len(source) == 2 and all(map(_num, source))
    sw, sh = source if known else (None, None)

    def rect(r, w=sw, h=sh):
        return (isinstance(r, list) and len(r) == 4 and all(map(_num, r)) and r[0] >= 0 and r[1] >= 0
                and r[2] > 0 and r[3] > 0 and (w is None or (r[0] + r[2] <= w and r[1] + r[3] <= h)))

    kind, panels, boxes, band = part.get("kind"), part.get("panels"), part.get("boxes"), part.get("band")
    if kind == "shared" or boxes is not None:
        from .framing_review import valid_destinations

        return (isinstance(panels, list) and valid_destinations(boxes) and len(panels) == len(boxes)
                and all(map(rect, panels))
                and isinstance(band, list) and len(band) == 2 and all(map(_num, band))
                and 0 <= band[0] < band[1] <= 1
                and all(y + height <= band[0] + .0001 or y >= band[1] - .0001
                        for _, y, _, height in boxes))
    if kind in ("follow", "group"):
        return rect(part.get("crop"))
    if kind == "stack":
        return isinstance(panels, list) and len(panels) == 2 and all(map(rect, panels))
    return True


def summary(resolved: dict) -> dict:
    """The per-render record: version, the cut's length, each part's kind, times and warnings. A part
    without the numbers it is drawn from (it is drawn as the whole picture) gets the warning INVALID."""
    source = resolved.get("source")
    parts = [
        {"start": p.get("start"), "end": p.get("end"), "kind": p.get("kind"),
         "flags": p["flags"] + [INVALID] if isinstance(p.get("flags"), list) and not _drawable(p, source)
         else p.get("flags")}
        for p in resolved.get("parts") or []
        if isinstance(p, dict)
    ]
    return {
        "talk_version": resolved.get("talk_version"),
        "duration": (resolved.get("window") or {}).get("duration"),
        "parts": parts,
    }


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def verified(snap: dict | None, flags_ok: bool = False) -> str | None:
    """None when the per-render record of a finished video proves a verified talk layout covering the whole
    rendered cut (parts back to back from 0 to its length, each a postable kind with an empty warning list),
    else why not. flags_ok: warnings a person has checked (talk_review) do not count; nothing else changes."""
    if not isinstance(snap, dict) or snap.get("mode") != "talk":
        return "its video was not made with a talk layout"
    if snap.get("talk_version") != VERSION:
        return "its video was made with an older talk layout"
    dur, parts = snap.get("duration"), snap.get("parts")
    if not _num(dur) or dur <= 0 or not isinstance(parts, list) or not parts:
        return "there is no complete record of its parts"
    at = 0.0
    for p in parts:
        if not isinstance(p, dict) or not _num(p.get("start")) or not _num(p.get("end")):
            return "a part has no times"
        if abs(p["start"] - at) > 0.01 or p["end"] <= p["start"]:
            return f"the parts leave a gap or overlap at {at:.2f} s"
        if not isinstance(p.get("flags"), list):
            return "a part has no record of its warnings"
        checkable = flags_ok and p.get("kind") in CHECKABLE_KINDS and all(f in CHECKABLE for f in p["flags"])
        if p["flags"] and not checkable:
            return f"a part ({p.get('kind')}) needs a person: " + "; ".join(map(str, p["flags"][:2]))
        if p.get("kind") not in POSTABLE and not (checkable and p["flags"]):
            return f"a part ({p.get('kind')}) is not a verified layout"
        at = float(p["end"])
    if abs(at - dur) > 0.05:
        return f"the parts cover {at:.2f} s of a {float(dur):.2f} s video"
    return None


def _pan_expr(part: dict, a: float) -> str:
    """The crop's x along its pan, interpolated on every frame (t counts from the part's own start a)."""
    pts = part.get("pan") or [[a, part["crop"][0]]]
    terms = [
        f"({x1 - x0})*clip((t+{a:.3f}-{t0:.3f})/{max(0.001, t1 - t0):.3f},0,1)"
        for (t0, x0), (t1, x1) in zip(pts, pts[1:], strict=False)
        if x1 != x0
    ]

    def tree(ts):  # balanced: FFmpeg refuses a long flat sum
        return ts[0] if len(ts) == 1 else f"({tree(ts[: len(ts) // 2])}+{tree(ts[len(ts) // 2 :])})"

    return f"{pts[0][1]}+{tree(terms)}" if terms else str(pts[0][1])


def _fitted(part: dict, W: int, H: int, i: int) -> str:
    """Each panel scaled whole into its box, centred in it, on black."""
    n = len(part["panels"])
    g, joins = ["split=" + str(n) + "".join(f"[q{k}_{i}]" for k in range(n))], []
    for k, ((px, py, pw, ph), (bx, by, bw, bh)) in enumerate(zip(part["panels"], part["boxes"], strict=True)):
        z = min(bw * W / pw, bh * H / ph)
        sw, sh = max(2, min(W, _even(pw * z))), max(2, min(H, _even(ph * z)))
        x = min(W - sw, max(0, _even(bx * W + (bw * W - sw) / 2)))
        y = min(H - sh, max(0, _even(by * H + (bh * H - sh) / 2)))
        base = f"[q{k}_{i}]crop={int(pw)}:{int(ph)}:{int(px)}:{int(py)},scale={sw}:{sh},setsar=1"
        g.append(base + (f",pad={W}:{H}:{x}:{y}:black" if k == 0 else "") + f"[c{k}_{i}]")
        if k:
            joins.append(f"[{'c0' if k == 1 else f'o{k - 1}'}_{i}][c{k}_{i}]overlay={x}:{y}"
                         + (f"[o{k}_{i}]" if k < n - 1 else ""))
    return ";".join(g + joins)


def _part(part: dict, W: int, H: int, i: int) -> str:
    """One part's filter from its input to its output, its pad names suffixed with i."""
    k = part.get("kind")
    if part.get("boxes") is not None and _drawable(part, None):
        return _fitted(part, W, H, i)
    if k in ("follow", "group") and part.get("crop"):
        y, cw, ch = (int(v) for v in part["crop"][1:])
        return f"crop={cw}:{ch}:'{_pan_expr(part, float(part['start']))}':{y}:exact=1,scale={W}:{H},setsar=1"
    if k == "stack" and len(part.get("panels") or []) == 2:
        (ax, ay, aw, ah), (bx, by, bw, bh) = part["panels"]
        half = _even(H / 2)
        return (
            f"split=2[a{i}][b{i}];[a{i}]crop={aw}:{ah}:{ax}:{ay},scale={W}:{half},setsar=1[a2{i}];"
            f"[b{i}]crop={bw}:{bh}:{bx}:{by},scale={W}:{H - half},setsar=1[b2{i}];[a2{i}][b2{i}]vstack=2"
        )
    if k == "reaction" and part.get("cam") and len(part.get("content") or []) == 4:
        cx, cy, cw, ch = part["cam"]
        x, y, w, h = part["content"]
        top = _even(H * TOP)
        return (
            f"split=2[a{i}][b{i}];[a{i}]crop=iw*{cw}:ih*{ch}:iw*{cx}:ih*{cy},"
            f"scale={W}:{top}:force_original_aspect_ratio=increase,crop={W}:{top},setsar=1[a2{i}];"
            f"[b{i}]crop={w}:{h}:{x}:{y},scale={W}:{H - top},setsar=1[b2{i}];[a2{i}][b2{i}]vstack=2"
        )
    pre = ""
    if k == "camera" and part.get("cam"):
        cx, cy, cw, ch = part["cam"]
        pre = f"crop=iw*{cw}:ih*{ch}:iw*{cx}:ih*{cy},"
    return (
        f"{pre}split=2[a{i}][b{i}];[a{i}]scale={W // 8}:{H // 8}:force_original_aspect_ratio=increase,"
        f"crop={W // 8}:{H // 8},boxblur=6:2,eq=brightness=-0.12,scale={W}:{H}[a2{i}];"
        f"[b{i}]scale={W}:-2[b2{i}];[a2{i}][b2{i}]overlay=x=0:y=(H-h)/2:shortest=1,setsar=1"
    )


def _secs(t: str) -> float:
    h, m, s = t.strip().split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


def place_captions(src, dst, resolved: dict, *, title_hold: float = 0.0) -> str:
    """Move subtitles with the picture, splitting cues at changes of layout. Keep each cue's text,
    emphasis and timing. Version 2 reactions retain the original placement below the camera."""
    from pathlib import Path

    from .captions.fit import TAG
    from .captions.subs import _ass_ts

    spans = [
        (float(p["start"]), float(p["end"]), p.get("band") if _drawable(p, None) else None)
        for p in resolved.get("parts") or []
        if p.get("kind") == "reaction" or p.get("boxes") is not None
    ]
    if not spans:
        return str(src)
    cuts = sorted({round(t, 2) for a, b, _ in spans for t in (a, b)})
    lines = Path(src).read_text(encoding="utf-8").splitlines()
    play_w = next((int(ln.split(":", 1)[1]) for ln in lines if ln.startswith("PlayResX:")), 1080)
    play_h = next((int(ln.split(":", 1)[1]) for ln in lines if ln.startswith("PlayResY:")), 1920)
    y = int(play_h * (TOP + 0.02))
    fmt, out = None, []
    for ln in lines:
        if ln.startswith("Format:") and "Start" in ln and "Text" in ln:
            fmt = [f.strip() for f in ln.split(":", 1)[1].split(",")]
        if ln.startswith("Dialogue:") and fmt:
            vals = ln.split(":", 1)[1].split(",", len(fmt) - 1)
            si, ei = fmt.index("Start"), fmt.index("End")
            start, end = _secs(vals[si]), _secs(vals[ei])
            points = [start, *(t for t in cuts if start < t < end), end]
            for left, right in zip(points, points[1:], strict=False):
                cue = vals.copy()
                if len(points) > 2:
                    cue[si], cue[ei] = _ass_ts(left), _ass_ts(right)
                for a, b, band in spans:
                    if not a <= (left + right) / 2 < b:
                        continue
                    place = f"\\an8\\pos({play_w // 2},{y})"
                    if band:
                        top = band[0] + (TITLE if left < title_hold else 0.0)
                        mid = min(max((top + band[1]) / 2, SAFE[0] + LINES / 2), SAFE[1] - LINES / 2)
                        place = f"\\an5\\pos({play_w // 2},{int(play_h * mid)})"
                        # The opening headline shares this band. Leave room for a third
                        # wrapped line without changing the timing or the word highlights.
                        if left < title_hold and len(TAG.sub("", cue[-1])) > 38:
                            place += r"\fscx80\fscy80"
                    cue[-1] = "{" + place + "}" + cue[-1]
                    break
                out.append("Dialogue:" + ",".join(cue))
            continue
        out.append(ln)
    Path(dst).write_text("\n".join(out) + "\n", encoding="utf-8")
    return str(dst)


def graph(resolved: dict, W: int, H: int) -> str:
    """The filtergraph from [0:v] to [base] (the cut's own clock: 0 at trim_in): each part trimmed to its
    time and laid out, the parts joined with cuts."""
    # Cuts in the watched video can leave the actual layout unchanged. Avoid another set of
    # filters for each cut, without altering the original evidence or its per-part warnings.
    parts: list[dict] = []
    for part in resolved.get("parts") or []:
        if (parts and part.get("boxes") and part["start"] == parts[-1]["end"]
                and all(part.get(k) == parts[-1].get(k) for k in ("kind", "panels", "boxes", "band"))):
            parts[-1] = {**parts[-1], "end": part["end"]}
        else:
            parts.append(part)
    if not parts:
        raise ValueError("a talk layout without parts")
    n = len(parts)
    g = [f"[0:v]split={n}" + "".join(f"[s{i}]" for i in range(n)) if n > 1 else "[0:v]null[s0]"]
    for i, p in enumerate(parts):
        trim = (
            f"trim=start={float(p['start']):.3f}:end={float(p['end']):.3f},setpts=PTS-STARTPTS,"
            if n > 1
            else ""
        )
        g.append(f"[s{i}]{trim}{_part(p, W, H, i)}[p{i}]")
    g.append(
        "".join(f"[p{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=0[base]" if n > 1 else "[p0]null[base]"
    )
    return ";".join(g)
