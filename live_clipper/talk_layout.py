"""The vertical layout of a clip of people talking on camera (the preset layout mode "talk"): who is on camera
from moment to moment (live_clipper.adaptive_layout) decides each part's layout, decided once on the clip's
own cut at its first final render and reused by every later render of the same window.

Parts: follow (one person, a close crop following them), group (two people in one crop), stack (two people
far apart, one above the other), camera (a small camera window, enlarged), wide (no one clearly on camera:
the whole picture) and reaction (the streamer's own small camera window on top, what they watch below).
The streamer's camera window is the small face that stays at one place (inset()); it is taken out of the
people the crops follow, so a watched video's people are never mistaken for the streamer. Stream overlays
(a chat box, browser and task bars) are measured per part, on that part's own frames.

Parts are joined with clean cuts. The decision keeps every part's render values, so each render draws exactly
what was decided; a summary goes into the per-render record (files.final_layout). A talking clip posts only
when that record proves a verified layout over the whole cut (verified()): every part a follow, group or stack
without a warning. A reaction shows someone else's video and always carries a warning: it waits for a person.
"""

from __future__ import annotations

import math
import subprocess

from . import adaptive_layout as A

VERSION = 2
FPS = 4.0  # analysis frames per second of the cut
ANALYSIS_W = 320
POSTABLE = ("follow", "group", "stack")  # parts a talking clip may post without a person
TOP = 0.32  # reaction: share of the height for the streamer's camera
SMALL = 0.12  # a face under this share of the picture height can be a camera window's face
RIGHTS = "shows another person's video: posting it needs a person's OK"
OVERLAY_SHOWN = ("a stream overlay (chat box, alert) shows in a panel: viewers' names are not posted "
                 "without a person")
HOST_FLAG = "the host is not on camera here: the other person is followed"


def read_frames(src: str, trim_in: float, duration: float, src_w: int, src_h: int):
    """The cut's frames at FPS, cut after decoding (an input seek in a .ts lands on the next keyframe), and
    their times in seconds into the cut: (frames (n, h, w, 3) uint8, times)."""
    import numpy as np

    w = ANALYSIS_W
    h = max(2, int(round(w * src_h / src_w / 2)) * 2)
    cmd = [
        "ffmpeg",
        "-v",
        "error",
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
        "-",
    ]
    out = subprocess.run(cmd, capture_output=True, timeout=600, check=True).stdout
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


def bands(frames, still: float = 2.5) -> tuple[float, float]:
    """(top, bottom) shares of the picture taken by rows that never change across the middle, from the top
    and from the bottom (a browser's tab bar, a task bar)."""
    import numpy as np

    g = np.asarray(frames, np.float32).mean(axis=3)
    if len(g) < 4:
        return 0.0, 1.0
    h, w = g.shape[1:]
    still_rows = g[:, :, int(w * 0.3) : int(w * 0.7)].std(axis=0).mean(axis=1) < still
    top = 0
    while top < h * 0.15 and still_rows[top]:
        top += 1
    bottom = h
    while bottom > h * 0.85 and still_rows[bottom - 1]:
        bottom -= 1
    return round(top / h, 3), round(bottom / h, 3)


def _content(
    person: dict | None, cam: list, top: float, bottom: float, src_w: int, src_h: int, W: int, H: int
) -> list[int]:
    """Reaction: the source rect (x, y, w, h, pixels) shown below the camera, the panel's aspect, inside the
    picture's still bands, around the watched person when there is one, and clear of the camera window."""
    aspect = W / (H - _even(H * TOP))
    lo, hi = top * src_h, bottom * src_h
    ch = min(hi - lo, src_w / aspect)
    if person:
        ch = min(ch, max(person["h"] * src_h * 3.6, 0.5 * src_h))
    cw = ch * aspect
    cx = (person["x"] + person["w"] / 2) * src_w if person else src_w / 2
    cy = (person["y"] + person["h"] / 2) * src_h if person else (lo + hi) / 2
    x = min(max(cx - cw / 2, 0), src_w - cw)
    y = min(max(cy - 0.4 * ch, lo), hi - ch)
    right, low = (cam[0] + cam[2]) * src_w, (cam[1] + cam[3]) * src_h
    if x < right and y < low:  # the camera window is shown above: start below it, closer if needed
        y = max(y, low)
        if y + ch > hi:
            ch = hi - y
            cw = ch * aspect
            x = min(max(cx - cw / 2, 0), src_w - cw)
    return [int(x) // 2 * 2, int(y) // 2 * 2, int(cw) // 2 * 2, int(ch) // 2 * 2]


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
    frames, for overlays and still bands per part (None: no overlays). Pure apart from numpy."""
    cam = inset(faces)
    people = faces
    if cam is not None:  # the camera window's face is not one of the people the crops follow
        people = [[f for f in fs if not (f["h"] < SMALL and _same(cam[0], f))] for fs in faces]
    segs = A.plan(people, FPS, src_w, src_h, times=times)
    if not segs:
        return [{"start": 0.0, "end": round(duration, 3), "kind": "wide", "flags": ["no frames were read"]}]
    segs[0]["start"], segs[-1]["end"] = 0.0, round(duration, 3)
    W, H = _even(out_h * 9 / 16), _even(out_h)
    out = []
    for s in segs:
        idx = [i for i, t in enumerate(times) if s["start"] <= t < s["end"]]
        part = {"start": s["start"], "end": s["end"], "kind": s["kind"], "why": s.get("why", ""), "flags": []}
        if cam is not None:
            seen = [times[i] for i in cam[1]]
            overlap = max(0.0, min(s["end"], seen[-1] + 1) - max(s["start"], seen[0] - 1))
            if overlap >= 0.4 * (s["end"] - s["start"]):  # the streamer watches something here
                window = A.camera_window(cam[0], src_w, src_h)
                top, bottom = bands(frames[idx]) if frames is not None and len(idx) >= 4 else (0.0, 1.0)
                part.update(
                    kind="reaction",
                    why="the streamer's camera on top, what they watch below",
                    cam=[round(float(v), 4) for v in window],
                    flags=[RIGHTS],
                    content=_content((s["people"] or [None])[0], window, top, bottom, src_w, src_h, W, H),
                )
                out.append(part)
                continue
        elif HOST_FLAG in (s.get("flags") or []):
            part["flags"].append(HOST_FLAG)
        if frames is not None and len(idx) >= 4:  # this part's own overlays, not the whole clip's
            small = frames[idx][:, ::2, ::2]
            s["overlays"] = A.overlay_boxes(small, [people[i] for i in idx])
            s["overlay_top"] = A.overlay_top(small)
        if s["kind"] in ("follow", "group"):
            (x, y, cw, ch), notes = A._crop(s, src_w, src_h)
            part["flags"] += notes
            s["flags"] = list(part["flags"])  # pan() keeps clean what this crop keeps clean
            part.update(crop=[x, y, cw, ch], pan=[[round(t, 3), int(px)] for t, px in A.pan(s, src_w, src_h)])
            if not out and s["kind"] == "group" and s["end"] >= title_secs:
                center = _opening_gap((people[i] for i in idx if times[i] < title_secs), y, ch, src_h)
                if center is not None:
                    part.update(title_center=center, title_checked_s=title_secs)
        elif s["kind"] == "stack":
            part["panels"] = [list(A.panel(p, src_w, src_h)) for p in s["people"][:2]]
            rects = [(o["x"] * src_w, o["y"] * src_h, (o["x"] + o["w"]) * src_w, (o["y"] + o["h"]) * src_h)
                     for o in s.get("overlays") or []]
            if any(r[0] < x + w and x < r[2] and r[1] < y + h and y < r[3]
                   for r in rects for x, y, w, h in part["panels"]):
                part["flags"].append(OVERLAY_SHOWN)
        elif s["kind"] == "camera":
            part["cam"] = [round(float(v), 4) for v in s["cam"]]
            part["flags"] += list(s.get("flags") or [])
        else:
            part["flags"] += list(s.get("flags") or [])
        out.append(part)
    if frames is not None:
        _after_dissolves(out, frames, times)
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


def summary(resolved: dict) -> dict:
    """The per-render record: version, the cut's length, each part's kind, times and warnings."""
    parts = [
        {"start": p.get("start"), "end": p.get("end"), "kind": p.get("kind"), "flags": p.get("flags")}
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


def verified(snap: dict | None) -> str | None:
    """None when the per-render record of a finished video proves a verified talk layout covering the whole
    rendered cut (parts back to back from 0 to its length, each a postable kind with an empty warning list),
    else why not."""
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
        if p["flags"]:
            return f"a part ({p.get('kind')}) needs a person: " + "; ".join(map(str, p["flags"][:2]))
        if p.get("kind") not in POSTABLE:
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


def _part(part: dict, W: int, H: int, i: int) -> str:
    """One part's filter from its input to its output, its pad names suffixed with i."""
    k = part.get("kind")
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


def place_captions(src, dst, resolved: dict) -> str:
    """For a talk render with reaction parts: a copy of the ASS file whose lines starting in a reaction sit
    top-centred just below the seam (over the top of the watched picture, not over the faces); every other
    line keeps its place. Returns dst, or src when there is no reaction part."""
    from pathlib import Path

    spans = [
        (float(p["start"]), float(p["end"]))
        for p in resolved.get("parts") or []
        if p.get("kind") == "reaction"
    ]
    if not spans:
        return str(src)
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
            start = _secs(vals[fmt.index("Start")])
            if any(a <= start < b for a, b in spans):
                vals[-1] = f"{{\\an8\\pos({play_w // 2},{y})}}" + vals[-1]
                ln = "Dialogue:" + ",".join(vals)
        out.append(ln)
    Path(dst).write_text("\n".join(out) + "\n", encoding="utf-8")
    return str(dst)


def graph(resolved: dict, W: int, H: int) -> str:
    """The filtergraph from [0:v] to [base] (the cut's own clock: 0 at trim_in): each part trimmed to its
    time and laid out, the parts joined with cuts."""
    parts = resolved.get("parts") or []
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
