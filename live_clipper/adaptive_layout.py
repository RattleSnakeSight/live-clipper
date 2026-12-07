"""Adaptive vertical layouts for chat, conversation and video-call clips: which layout to use from moment to
moment, where the crop goes and where subtitles may sit. Pure (numbers in, numbers out); not used by the app
yet: the private prototypes render with it for review.

Layouts, chosen from who is on camera:
  * follow: one person, framed close with room above the head, the crop following them;
  * camera: one person in a small camera window (a video call): that window shown whole, enlarged;
  * group:  two people who fit in one 9:16 frame;
  * stack:  two people too far apart: the host on top, the other below;
  * wide:   no one clearly on camera: the whole picture, flagged for a person.
A change shorter than MIN_HOLD seconds does not flip the layout when keeping the layout shows no one who is
gone: a person looking away for a moment between two identical layouts (in a two-person layout only up to
DROPOUT seconds), or someone appearing only briefly. Any
change that would otherwise show an absent person is shown when it happens, however short: when a call
participant leaves, the other one gets a single-person layout at once (no empty panel); when the host leaves,
the remaining person is followed; when nobody is left, the whole picture is shown and flagged."""

from __future__ import annotations

import math

MIN_HOLD = 2.0  # seconds a layout is kept at least
MIN_PART = 0.5  # seconds: a shorter part (a missed sighting at a cut in the stream) joins the next one
DROPOUT = 1.0  # a two-person layout hides an absence only up to this long (a missed detection, a glance away)
PRESENT = 0.6  # a person counts as present in a moment when seen in this share of the frames around it
WINDOW = 1.0  # seconds around each moment used to judge who is present
SMALL_FACE = 0.1  # a face under this share of the picture height sits in a small camera window
LINK = 0.15  # how far (share of the picture) a face may move between sightings and still be the same person
DEADBAND = 0.05  # share of the crop width the people may move before the crop follows (no jitter at rest)
MARGIN = 0.12  # share of the crop width kept between a group's outermost face and the crop's edge
EASE = 0.2  # seconds over which a crop movement starts and stops (centred, so it adds no delay)
OUT_W, OUT_H = 1080, 1920
# The part of a 1080 x 1920 post that platform overlays leave free, conservatively for TikTok, Reels and
# Shorts together: below the top bar (tabs, live badge), left of the column of buttons on the right and above
# the bottom block (name, caption, hashtags, music). Every subtitle pixel, outline included, stays inside this
# box; phrases are centred, so their lines are at most SAFE_W wide.
SAFE_LEFT, SAFE_RIGHT, SAFE_TOP, SAFE_BOTTOM = 150, 930, 270, 1400
SAFE_W = SAFE_RIGHT - SAFE_LEFT
PREFER_Y = 1180  # a phrase's usual centre when nothing is in the way: just below the middle, always
FACE_PAD = 24  # pixels kept between a phrase and a face


def tracks(faces: list[list[dict]], fps: float) -> list[dict[int, dict]]:
    """People over time: face boxes (normalised x, y, w, h) linked frame to frame by position; a person may be
    missed for up to two seconds without becoming a new one. Longest first."""
    out: list[dict[int, dict]] = []
    for i, fs in enumerate(faces):
        for f in sorted(fs, key=lambda f: -f["h"]):
            cx, cy = f["x"] + f["w"] / 2, f["y"] + f["h"] / 2
            best, gap = None, None
            for t in out:
                if i in t:  # one face per person per frame: two faces at once are two people
                    continue
                j = max(t)
                dx = abs(t[j]["x"] + t[j]["w"] / 2 - cx)
                dy = abs(t[j]["y"] + t[j]["h"] / 2 - cy)
                if i - j <= 2 * fps and dx < LINK and dy < LINK and (gap is None or dx + dy < gap):
                    best, gap = t, dx + dy
            if best is not None:
                best[i] = f
            else:
                out.append({i: f})
    return sorted((t for t in out if len(t) >= 2), key=len, reverse=True)


def _median(boxes: list[dict]) -> dict:
    vals = {k: sorted(b[k] for b in boxes) for k in ("x", "y", "w", "h")}
    return {k: v[len(v) // 2] for k, v in vals.items()}


def _apart(a: dict, b: dict, src_w: int, src_h: int) -> bool:
    """Too far apart for one 9:16 frame of a sensible size."""
    span = max(a["x"] + a["w"], b["x"] + b["w"]) - min(a["x"], b["x"])
    return span * src_w > src_h * 9 / 16 * 0.95


def plan(
    faces: list[list[dict]],
    fps: float,
    src_w: int,
    src_h: int,
    overlay_top: float | None = None,
    times: list[float] | None = None,
    overlays: list[dict] | None = None,
) -> list[dict]:
    """Segments [{start, end, kind, people: [box...], cam, flags, why}] covering the clip, in seconds.
    Sample i covers i/fps to (i+1)/fps; `times` gives the moment each sample shows (seconds from the clip's
    start), by default (i + 0.5)/fps as framing.frames reports them."""
    n = len(faces)
    if not n:
        return []
    T = tracks(faces, fps)
    host = T[0] if T else None
    half = max(1, int(round(WINDOW * fps / 2)))

    def present(t, i):
        lo, hi = max(0, i - half), min(n, i + half + 1)
        return sum(1 for k in range(lo, hi) if k in t) >= PRESENT * (hi - lo)

    want = []  # the layout each frame asks for, before holding
    for i in range(n):
        here = [t for t in T if present(t, i)]
        if host in here:  # the host first, always
            here = [host] + [t for t in here if t is not host]
        want.append(tuple(id(t) for t in here[:2]))
    runs = []  # (first frame, last frame, who)
    for i, who in enumerate(want):
        if runs and runs[-1][2] == who:
            runs[-1][1] = i
        else:
            runs.append([i, i, who])
    hold = max(1, int(round(MIN_HOLD * fps)))
    merged = []
    for k, r in enumerate(runs):
        brief = r[1] - r[0] + 1 < hold
        # a dropout between the same layout: up to the hold for one person (the crop still covers where they
        # were), only up to DROPOUT for two (a panel of someone who is gone must not stay up)
        limit = hold if len(merged[-1][2] if merged else ()) <= 1 else max(1, int(round(DROPOUT * fps)))
        between_same = (
            merged and k + 1 < len(runs) and merged[-1][2] == runs[k + 1][2] and r[1] - r[0] + 1 < limit
        )
        only_present = merged and set(merged[-1][2]) <= set(r[2])  # keeping it shows no one who is gone
        if merged and (merged[-1][2] == r[2] or (brief and (between_same or only_present))):
            merged[-1][1] = r[1]  # a brief change that hides no one's absence keeps the layout
        else:
            merged.append(list(r))
    if len(merged) > 1 and merged[0][1] - merged[0][0] + 1 < hold and set(merged[1][2]) <= set(merged[0][2]):
        merged[1][0] = merged[0][0]  # a brief opening with someone extra: start with the next layout
        merged.pop(0)
    flash = max(1, int(round(MIN_PART * fps)))
    k = 0
    while len(merged) > 1 and k < len(merged):  # too short to see as a layout (a missed sighting at a cut)
        if merged[k][1] - merged[k][0] + 1 >= flash:
            k += 1
        elif k + 1 < len(merged):
            merged[k + 1][0] = merged[k][0]  # the next layout starts a moment early
            merged.pop(k)
        else:
            merged[k - 1][1] = merged[k][1]
            merged.pop(k)
    by_id = {id(t): t for t in T}
    out = []
    for a, b, who in merged:
        people = []
        for tid in who:
            boxes = [by_id[tid][i] for i in range(a, b + 1) if i in by_id[tid]]
            if boxes:
                people.append(
                    {
                        **_median(boxes),
                        "top": min(x["y"] for x in boxes),
                        "bottom": max(x["y"] + x["h"] for x in boxes),
                        "left": min(x["x"] for x in boxes),
                        "right": max(x["x"] + x["w"] for x in boxes),
                        "host": by_id[tid] is host,
                    }
                )
        extents = []  # (time, top, bottom) of each shown face, frame by frame, for placing each phrase
        path, last = [], {}  # (time, left, right) of the people shown, a missed sighting kept where it was
        for i in range(a, b + 1):
            at = round(times[i] if times else (i + 0.5) / fps, 3)
            fs = [by_id[tid][i] for tid in who if i in by_id[tid]]
            if fs:
                extents += [(at, f["y"], f["y"] + f["h"]) for f in fs]
            last.update({tid: by_id[tid][i] for tid in who if i in by_id[tid]})
            if last:
                seen = last.values()
                path.append((at, min(f["x"] for f in seen), max(f["x"] + f["w"] for f in seen)))
        others = []  # people on camera in this part but not shown on purpose (a third person, a passer-by)
        for t in T:
            if id(t) not in who:
                boxes = [t[i] for i in range(a, b + 1) if i in t]
                if len(boxes) >= 0.2 * (
                    b - a + 1
                ):  # everywhere they were in this part, not where they mostly were
                    lo, hi = min(x["x"] for x in boxes), max(x["x"] + x["w"] for x in boxes)
                    others.append({**_median(boxes), "x": lo, "w": hi - lo})
        seg = {
            "start": round(a / fps, 3),
            "end": round((b + 1) / fps, 3),
            "people": people,
            "flags": [],
            "extents": extents,
            "path": path,
            "others": others,
            "overlay_top": overlay_top,
            "overlays": overlays or [],
        }
        seg.update(_layout(people, src_w, src_h))
        if seg["kind"] in ("follow", "group"):
            seg["flags"] += _crop_notes(seg, src_w, src_h)
        if not any(p["host"] for p in people) and people and host is not None:
            seg["flags"].append("the host is not on camera here: the other person is followed")
        out.append(seg)
    return out


def _layout(people: list[dict], src_w: int, src_h: int) -> dict:
    if not people:
        return {
            "kind": "wide",
            "why": "no one clearly on camera: the whole picture",
            "flags": ["no one clearly on camera"],
        }
    if len(people) == 1:
        p = people[0]
        if p["h"] < SMALL_FACE:
            return {
                "kind": "camera",
                "cam": camera_window(p, src_w, src_h),
                "why": "one person in a small camera window: that window, whole, enlarged",
                "flags": ["the camera window is estimated from the face"],
            }
        return {"kind": "follow", "why": "one person: framed close, following them", "flags": []}
    if not _apart(people[0], people[1], src_w, src_h):
        return {"kind": "group", "why": "both fit in one frame", "flags": []}
    return {"kind": "stack", "why": "two people too far apart: the host on top, the other below", "flags": []}


def camera_window(p: dict, src_w: int, src_h: int) -> list[float]:
    """A small webcam window estimated from its face (16:9, the face about a third of its height)."""
    wh = min(1.0, p["h"] * 3.3)
    ww = min(1.0, wh * src_h * 16 / 9 / src_w)
    cx, cy = p["x"] + p["w"] / 2, p["y"] + p["h"] / 2
    return [min(max(cx - ww / 2, 0.0), 1 - ww), min(max(cy - 0.42 * wh, 0.0), 1 - wh), ww, wh]


def crop(seg: dict, src_w: int, src_h: int) -> tuple[int, int, int, int]:
    """(x, y, w, h) in source pixels of the 9:16 crop for follow/group: close on the people, faces about 38 %
    down so there is room above the head, as far as the source allows. Someone on camera who is not shown is
    kept fully out of the frame, or taken fully in when that fits; a stream overlay along the bottom of the
    source (seg["overlay_top"]) is kept out when the faces still fit with room above them."""
    return _crop(seg, src_w, src_h)[0]


def _crop(seg: dict, src_w: int, src_h: int) -> tuple[tuple[int, int, int, int], list[str]]:
    notes = []
    ps = seg["people"]
    fh = max(p["h"] for p in ps) * src_h
    left, right = min(p["x"] for p in ps) * src_w, max(p["x"] + p["w"] for p in ps) * src_w
    ch = int(min(src_h, max(0.45 * src_h, fh * 4.2, (right - left) * 1.25 * 16 / 9))) // 2 * 2
    cw = int(ch * 9 / 16) // 2 * 2
    x = int(min(max((left + right) / 2 - cw / 2, 0), src_w - cw))
    # the people shown stay whole wherever they were in this part; an extra face partly inside is moved fully
    # out, else taken fully in, else flagged
    span_l = min(p.get("left", p["x"]) for p in ps) * src_w
    span_r = max(p.get("right", p["x"] + p["w"]) for p in ps) * src_w
    for o in seg.get("others", []):
        ol, orr = o["x"] * src_w, (o["x"] + o["w"]) * src_w
        if orr <= x or ol >= x + cw or (ol >= x and orr <= x + cw):
            continue
        options = [
            nx
            for nx in (int(orr) + 1, int(ol) - cw, int(min(ol, left)), int(max(orr, right)) - cw)
            if 0 <= nx <= src_w - cw and nx <= span_l and nx + cw >= span_r
        ]
        clear = [nx for nx in options if orr <= nx or ol >= nx + cw or (ol >= nx and orr <= nx + cw)]
        if clear:
            x = min(clear, key=lambda nx: abs(nx - x))
        else:
            notes.append("another person is partly in the frame")
    top = min(p["top"] for p in ps) * src_h
    cy = sum(p["y"] + p["h"] / 2 for p in ps) / len(ps) * src_h
    y = int(min(max(cy - 0.38 * ch, 0), src_h - ch))
    limit = seg.get("overlay_top")
    if limit is not None and y + ch > limit * src_h:  # a stream overlay along the bottom of the source
        ny = int(limit * src_h) - ch
        if ny >= 0 and ny <= top - 0.08 * ch:
            y = ny
        else:
            small = int(min(ch, limit * src_h - max(0.0, top - 0.12 * ch))) // 2 * 2
            if small >= min(fh * 3.4, 0.85 * ch):  # a little closer, still with room above the head
                ch, cw = small, int(small * 9 / 16) // 2 * 2
                x = int(min(max((left + right) / 2 - cw / 2, 0), src_w - cw))
                y = int(limit * src_h) - ch
            else:
                notes.append("a stream overlay along the bottom stays in the frame")
    (x, y, cw, ch), cut = _clear_overlays(seg, (x, y, cw, ch), (span_l, span_r), top, fh, src_w, src_h)
    return (x, y, cw, ch), notes + cut


OVERLAY_CUT = "a stream overlay (chat box, alert, banner) would be cut at the edge of the frame"
CLOSE = 2.6  # the tightest crop (in face heights) used to keep an overlay out: a close-up, face ~38 % tall


def _cuts(o: tuple, box: tuple) -> bool:
    """The overlay rectangle o (pixels) is partly, not wholly, inside box (x, y, w, h)."""
    x, y, cw, ch = box
    ox0, oy0, ox1, oy1 = o
    if min(ox1, x + cw) <= max(ox0, x) or min(oy1, y + ch) <= max(oy0, y):
        return False  # outside
    return not (ox0 >= x and ox1 <= x + cw and oy0 >= y and oy1 <= y + ch)


def _clear_overlays(seg, box, span, top, fh, src_w, src_h):
    """Move the crop so each overlay on screen (seg["overlays"]) is fully out of it or fully in it, keeping
    the people's span whole: sideways out, below it, or a little closer below it. Otherwise flag it."""
    rects = [(o["x"] * src_w, o["y"] * src_h, (o["x"] + o["w"]) * src_w, (o["y"] + o["h"]) * src_h)
             for o in seg.get("overlays") or []]
    for o in rects:
        if not _cuts(o, box):
            continue
        x, y, cw, ch = box
        opts = [(nx, y, cw, ch) for nx in (int(o[2]) + 1, int(o[0]) - cw)
                if 0 <= nx <= src_w - cw and nx <= span[0] and nx + cw >= span[1]]
        below = int(o[3]) + 1
        if below + ch <= src_h and below <= top - 0.06 * ch:
            opts.append((x, below, cw, ch))
        small = int(min(ch, src_h - below)) // 2 * 2
        if small >= fh * CLOSE and below <= top - 0.06 * small:  # closer, below it: a talk close-up
            scw = int(small * 9 / 16) // 2 * 2
            sx = int(min(max((span[0] + span[1]) / 2 - scw / 2, 0), src_w - scw))
            if sx <= span[0] and sx + scw >= span[1]:
                opts.append((sx, below, scw, small))
        good = [b for b in opts if not any(_cuts(r, b) for r in rects)]
        if good:
            box = min(good, key=lambda b: (b[3] != ch, abs(b[0] - x) + abs(b[1] - y)))
    return box, ([OVERLAY_CUT] if any(_cuts(r, box) for r in rects) else [])


def _crop_notes(seg: dict, src_w: int, src_h: int) -> list[str]:
    return _crop(seg, src_w, src_h)[1]


def pan(seg: dict, src_w: int, src_h: int) -> list[tuple[float, int]]:
    """The follow/group crop's x over time, [(seconds, x)] at the detection times; crop() gives its size
    and y. The crop stays still while the people move less than DEADBAND of its width, follows at once when
    they move further, and eases over EASE seconds centred on the movement (no delay). A group's crop stays
    still for as long as everyone fits with a MARGIN. A single odd sighting is not a move. The people shown
    stay whole at every moment; someone kept out of the frame stays out unless that would cut the people
    shown. The renderer interpolates between samples on every frame."""
    x0, y0, cw, ch = crop(seg, src_w, src_h)
    path = seg.get("path") or []
    if len(path) < 2:
        return [(seg["start"], x0)]
    c = [(lo + hi) / 2 * src_w for _, lo, hi in path]
    c = [c[0]] + [sorted(c[i - 1 : i + 2])[1] for i in range(1, len(c) - 1)] + [c[-1]]
    held, x = [], c[0]
    for v, (_, left, right) in zip(c, path, strict=True):
        dz = DEADBAND * cw
        if len(seg["people"]) > 1:  # a group: still for as long as everyone fits with a margin
            dz = max(dz, (cw - (right - left) * src_w) / 2 - MARGIN * cw)
        x = min(max(x, v - dz), v + dz)
        held.append(x)
    ts = [t for t, _, _ in path]
    eased = []
    for t in ts:
        w = [(math.exp(-(((u - t) / EASE) ** 2) / 2), h) for u, h in zip(ts, held, strict=True)
             if abs(u - t) <= 3 * EASE]
        eased.append(sum(a * h for a, h in w) / sum(a for a, _ in w))
    lo, hi = 0, src_w - cw
    if "another person is partly in the frame" not in seg["flags"]:
        for o in seg.get("others", []):
            ol, orr = o["x"] * src_w, (o["x"] + o["w"]) * src_w
            if orr <= x0:
                lo = max(lo, orr)
            elif ol >= x0 + cw:
                hi = min(hi, ol - cw)
            else:  # taken fully in
                lo, hi = max(lo, orr - cw), min(hi, ol)
    if OVERLAY_CUT not in seg["flags"]:  # overlays the crop keeps clean stay clean while it moves
        for o in seg.get("overlays") or []:
            if (o["y"] + o["h"]) * src_h <= y0 or o["y"] * src_h >= y0 + ch:
                continue  # above or below the crop: no constraint sideways
            ol, orr = o["x"] * src_w, (o["x"] + o["w"]) * src_w
            if orr <= x0:
                lo = max(lo, orr)
            elif ol >= x0 + cw:
                hi = min(hi, ol - cw)
            else:
                lo, hi = max(lo, orr - cw), min(hi, ol)
    out = []
    for (t, left, right), v in zip(path, eased, strict=True):
        x = min(max(v - cw / 2, lo), hi)
        x = min(max(x, right * src_w - cw), left * src_w)  # the people shown stay whole
        out.append((t, int(round(min(max(x, 0), src_w - cw)))))
    return out


def overlay_boxes(frames, faces: list[list[dict]], change: float = 6.0, often: float = 0.25,
                  sharp: float = 25.0) -> list[dict]:
    """Stream overlays that change over time (a chat box, alerts), from frames (n, h, w, 3) and the faces seen
    in them: cells of a 16 x 9 grid where the picture changes in more than `often` of frame pairs and has
    dense sharp edges (text), away from the people (their faces widened, down to the bottom). Each group of at
    least two touching cells is one overlay {x, y, w, h} (shares of the picture), with a cell of margin."""
    import numpy as np

    g = np.asarray(frames, np.float32).mean(axis=3)
    if len(g) < 4:
        return []
    n, h, w = g.shape
    gh, gw = 9, 16
    ch_, cw_ = h // gh, w // gw

    def grid(a):
        a = a[..., : gh * ch_, : gw * cw_]
        return a.reshape(*a.shape[:-2], gh, ch_, gw, cw_).mean(axis=(-3, -1))

    moving = (grid(np.abs(np.diff(g, axis=0))) > change).mean(axis=0)
    edge = np.abs(np.diff(g, axis=2))[:, :-1, :] + np.abs(np.diff(g, axis=1))[:, :, :-1]
    dense = grid(np.pad(edge, ((0, 0), (0, 1), (0, 1)))).mean(axis=0)
    hot = (moving > often) & (dense > sharp)
    for fs in faces:  # the people move and have edges too: never an overlay
        for f in fs:
            c0 = max(0, int((f["x"] - f["w"]) * gw))
            c1 = min(gw, int((f["x"] + 2 * f["w"]) * gw) + 1)
            hot[max(0, int((f["y"] - 0.25 * f["h"]) * gh)):, c0:c1] = False
    seen, out = np.zeros_like(hot), []
    for r in range(gh):
        for c in range(gw):
            if not hot[r, c] or seen[r, c]:
                continue
            stack, cells = [(r, c)], []
            seen[r, c] = True
            while stack:
                a, b = stack.pop()
                cells.append((a, b))
                for da, db in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                    y2, x2 = a + da, b + db
                    if 0 <= y2 < gh and 0 <= x2 < gw and hot[y2, x2] and not seen[y2, x2]:
                        seen[y2, x2] = True
                        stack.append((y2, x2))
            if len(cells) >= 2:  # one cell of margin all round: an overlay is never under-measured
                rs, cs = [a for a, _ in cells], [b for _, b in cells]
                r0, r1 = max(0, min(rs) - 1), min(gh, max(rs) + 2)
                c0, c1 = max(0, min(cs) - 1), min(gw, max(cs) + 2)
                out.append({"x": c0 / gw, "y": r0 / gh, "w": (c1 - c0) / gw, "h": (r1 - r0) / gh})
    return out


def overlay_top(frames, still: float = 2.5, share: float = 0.6) -> float | None:
    """Where a fixed overlay along the bottom of the source starts (share of the height), from frames
    (n, h, w, 3): rows from the bottom up that never change across the middle of the picture, where the crops
    sit (a scoreboard, a ticker). None when there is no such band."""
    import numpy as np

    g = np.asarray(frames, np.float32).mean(axis=3)
    if len(g) < 4:
        return None
    w = g.shape[2]
    rows = (g[:, :, int(w * 0.3) : int(w * 0.7)].std(axis=0) < still).mean(axis=1)
    h = len(rows)
    k = h
    while k > int(h * 0.75) and rows[k - 1] >= share:
        k -= 1
    return None if k >= h - 2 else round(k / h, 3)


def transitions(segs: list[dict], scene_changes: list[float], fade_min: float = 1.5) -> list[str]:
    """For each change between segments: "fade" (0.3 s) only between two segments of at least fade_min
    seconds each and away from a scene change in the source; otherwise a clean "cut", so there are never two
    fades close together and a change of scene is not blurred into a double picture."""
    out = []
    for a, b in zip(segs, segs[1:], strict=False):
        short = min(a["end"] - a["start"], b["end"] - b["start"]) < fade_min
        scene = any(abs(t - b["start"]) <= 0.35 for t in scene_changes)
        out.append("cut" if short or scene else "fade")
    return out


def panel(p: dict, src_w: int, src_h: int) -> tuple[int, int, int, int]:
    """(x, y, w, h) of one 9:8 stack panel around a person, face about 42 % down."""
    ch = min(src_h, int(p["h"] * src_h * 3.2) // 2 * 2)
    cw = min(src_w, int(ch * 9 / 8) // 2 * 2)
    ch = int(cw * 8 / 9) // 2 * 2
    x = int(min(max((p["x"] + p["w"] / 2) * src_w - cw / 2, 0), src_w - cw))
    y = int(min(max((p["y"] + p["h"] / 2) * src_h - ch * 0.42, 0), src_h - ch))
    return x, y, cw, ch


def face_rows(
    seg: dict, src_w: int, src_h: int, at: float | None = None, until: float | None = None
) -> list[tuple[float, float]]:
    """The rows (top, bottom) of the 1080 x 1920 output where the shown faces are: for follow and group every
    position seen from 1.5 s before `at` (a phrase's start) to 0.5 s after `until` (its end; 3 s after the
    start when not given), the whole segment without `at`, so a face missed while the head is bowed, or one
    that moves while the phrase is shown, is still avoided; for the other layouts where each face sits."""
    kind, ps = seg["kind"], seg["people"]
    if kind in ("follow", "group"):
        _, y, _, ch = crop(seg, src_w, src_h)
        end = (until if until is not None else (at or 0) + 3.0) + 0.5  # the whole time the phrase is shown
        near = [(tp, bt) for tm, tp, bt in seg.get("extents", []) if at is None or at - 1.5 <= tm <= end]
        return [((tp * src_h - y) / ch * OUT_H, (bt * src_h - y) / ch * OUT_H)
                for tp, bt in near or [(p["top"], p["bottom"]) for p in ps]]
    if kind == "stack":
        rows = []
        for k, p in enumerate(ps[:2]):
            _, py, _, ph = panel(p, src_w, src_h)
            rows.append((k * OUT_H / 2 + (p["top"] * src_h - py) / ph * OUT_H / 2,
                         k * OUT_H / 2 + (p["bottom"] * src_h - py) / ph * OUT_H / 2))
        return rows
    if kind == "camera":
        cx, cy, cw, chh = seg["cam"]
        fg = OUT_W * (chh * src_h) / (cw * src_w)
        top = OUT_H / 2 - fg / 2
        return [(top + (p["top"] - cy) / chh * fg, top + (p["bottom"] - cy) / chh * fg) for p in ps]
    return []


def caption_place(
    seg: dict,
    src_w: int,
    src_h: int,
    at: float | None = None,
    height: float = 200,
    prev: float | None = None,
    until: float | None = None,
) -> tuple[int, bool]:
    """(centre y, clear) of a phrase `height` pixels tall (outlines included) in the 1080 x 1920 output. It
    stays inside the platform-safe area (SAFE_*) and off the faces; it keeps the previous phrase's place
    (`prev`) when that is still clear, so it does not jump, else the clear place nearest the usual one
    (PREFER_Y, the seam of a stack). clear is False when no place in the safe area is off the faces: then the
    place covering the least face is given and the phrase must be marked for review; it never moves into
    the platform overlays."""
    half = height / 2
    lo, hi = SAFE_TOP + half, SAFE_BOTTOM - half
    if lo > hi:  # taller than the safe area: centred in it, for review
        return int((SAFE_TOP + SAFE_BOTTOM) / 2), False
    rows = [(t - FACE_PAD, b + FACE_PAD) for t, b in face_rows(seg, src_w, src_h, at, until)]

    def covered(y):
        return sum(max(0.0, min(b, y + half) - max(t, y - half)) for t, b in rows)

    prefer = OUT_H / 2 if seg["kind"] == "stack" else PREFER_Y
    cands = [lo + k * 4 for k in range(int((hi - lo) // 4) + 1)] + [hi]
    cands += [prefer] if lo <= prefer <= hi else []
    if prev is not None and lo <= prev <= hi and not covered(prev):
        return int(prev), True
    clear = [y for y in cands if not covered(y)]
    if clear:
        return int(min(clear, key=lambda y: abs(y - prefer))), True
    return int(min(cands, key=lambda y: (covered(y), abs(y - prefer)))), False


def caption_y(seg: dict, src_w: int, src_h: int, at: float | None = None) -> int:
    """caption_place for a two-line phrase."""
    return caption_place(seg, src_w, src_h, at)[0]
