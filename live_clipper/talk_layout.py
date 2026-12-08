"""The vertical layout of a clip of people talking on camera (the preset layout mode "talk"): who is on camera
from moment to moment (live_clipper.adaptive_layout) decides each part's layout, decided once on the clip's
own cut at its first final render and reused by every later render of the same window.

Parts: follow (one person, a close crop following them), group (two people in one crop), stack (the host on
top, the other person below), camera (a small camera window, enlarged) and wide (no one clearly on camera:
the whole picture). Parts are joined with clean cuts. The decision keeps every part's render values, so each
render draws exactly what was decided, and a short summary of it goes into the per-render record
(files.final_layout). A talking clip posts only when that record shows a verified layout: every part a
follow, group or stack with no warning (verified()). Anything else waits for a person."""

from __future__ import annotations

import subprocess

from . import adaptive_layout as A

VERSION = 1
FPS = 4.0  # analysis frames per second of the cut
ANALYSIS_W = 320
POSTABLE = ("follow", "group", "stack")  # parts a talking clip may post without a person


def read_frames(src: str, trim_in: float, duration: float, src_w: int, src_h: int):
    """The cut's frames at FPS, cut after decoding (an input seek in a .ts lands on the next keyframe), and
    their times in seconds into the cut: (frames (n, h, w, 3) uint8, times)."""
    import numpy as np

    w = ANALYSIS_W
    h = max(2, int(round(w * src_h / src_w / 2)) * 2)
    p = subprocess.run(
        [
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
        ],
        capture_output=True,
        timeout=600,
        check=True,
    )
    n = len(p.stdout) // (w * h * 3)
    F = np.frombuffer(p.stdout[: n * w * h * 3], np.uint8).reshape(n, h, w, 3)
    return F, [round((i + 0.5) / FPS, 3) for i in range(n)]


def plan(
    faces: list, times: list, src_w: int, src_h: int, duration: float, overlay_top=None, overlays=None
) -> list[dict]:
    """The parts with their render values (source pixels), covering 0..duration. Pure."""
    segs = A.plan(faces, FPS, src_w, src_h, overlay_top=overlay_top, times=times, overlays=overlays)
    if not segs:
        return [{"start": 0.0, "end": round(duration, 3), "kind": "wide", "flags": ["no frames were read"]}]
    segs[0]["start"], segs[-1]["end"] = 0.0, round(duration, 3)
    out = []
    for s in segs:
        part = {
            "start": s["start"],
            "end": s["end"],
            "kind": s["kind"],
            "why": s.get("why", ""),
            "flags": list(s.get("flags") or []),
        }
        if s["kind"] in ("follow", "group"):
            x, y, cw, ch = A.crop(s, src_w, src_h)
            part.update(crop=[x, y, cw, ch], pan=[[round(t, 3), int(px)] for t, px in A.pan(s, src_w, src_h)])
        elif s["kind"] == "stack":
            part["panels"] = [list(A.panel(p, src_w, src_h)) for p in s["people"][:2]]
        elif s["kind"] == "camera":
            part["cam"] = [round(float(v), 4) for v in s["cam"]]
        out.append(part)
    return out


def analyze(src: str, trim_in: float, duration: float, info: dict) -> dict:
    """Blocking (inside the media slot): the decision for this cut, as the layout's "resolved" value."""
    from . import faces as face_finder

    W, H = int(info["w"]), int(info["h"])
    F, times = read_frames(src, trim_in, duration, W, H)
    found = face_finder.faces_per_frame(F) if len(F) else []
    small = F[:, ::2, ::2] if len(F) else F
    parts = plan(
        found,
        times,
        W,
        H,
        duration,
        overlay_top=A.overlay_top(small) if len(F) else None,
        overlays=A.overlay_boxes(small, found) if len(F) else None,
    )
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
    return isinstance(v, (int, float)) and not isinstance(v, bool)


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
        if p.get("kind") not in POSTABLE:
            return f"a part ({p.get('kind')}) is not a verified layout"
        if not isinstance(p.get("flags"), list):
            return "a part has no record of its warnings"
        if p["flags"]:
            return f"a part ({p['kind']}) is not a verified layout: " + "; ".join(map(str, p["flags"][:2]))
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


def _part(part: dict, W: int, H: int) -> str:
    k = part.get("kind")
    if k in ("follow", "group") and part.get("crop"):
        _x, y, cw, ch = (int(v) for v in part["crop"])
        return f"crop={cw}:{ch}:'{_pan_expr(part, float(part['start']))}':{y}:exact=1,scale={W}:{H},setsar=1"
    if k == "stack" and len(part.get("panels") or []) == 2:
        (ax, ay, aw, ah), (bx, by, bw, bh) = part["panels"]
        half = H // 2 // 2 * 2
        return (
            f"split=2[pa][pb];[pa]crop={aw}:{ah}:{ax}:{ay},scale={W}:{half},setsar=1[pa2];"
            f"[pb]crop={bw}:{bh}:{bx}:{by},scale={W}:{H - half},setsar=1[pb2];[pa2][pb2]vstack=2"
        )
    if k == "camera" and part.get("cam"):
        cx, cy, cw, ch = part["cam"]
        pre = f"crop=iw*{cw}:ih*{ch}:iw*{cx}:ih*{cy},"
    else:
        pre = ""
    return (
        f"{pre}split=2[wa][wb];[wa]scale={W // 8}:{H // 8}:force_original_aspect_ratio=increase,"
        f"crop={W // 8}:{H // 8},boxblur=6:2,eq=brightness=-0.12,scale={W}:{H}[wbg];"
        f"[wb]scale={W}:-2[wfg];[wbg][wfg]overlay=x=0:y=(H-h)/2:shortest=1,setsar=1"
    )


def graph(resolved: dict, W: int, H: int) -> str:
    """The filtergraph from [0:v] to [base] (the cut's own clock: 0 at trim_in): each part trimmed to its
    time and laid out, the parts joined with cuts."""
    parts = resolved.get("parts") or []
    if not parts:
        raise ValueError("a talk layout without parts")
    n = len(parts)
    g = [f"[0:v]split={n}" + "".join(f"[s{i}]" for i in range(n)) if n > 1 else "[0:v]null[s0]"]
    for i, p in enumerate(parts):
        a, b = float(p["start"]), float(p["end"])
        trim = f"trim=start={a:.3f}:end={b:.3f},setpts=PTS-STARTPTS," if n > 1 else ""
        body = _part(p, W, H).replace("[pa]", f"[pa{i}]").replace("[pb]", f"[pb{i}]")
        body = body.replace("[pa2]", f"[pa2{i}]").replace("[pb2]", f"[pb2{i}]").replace("[wa]", f"[wa{i}]")
        body = body.replace("[wb]", f"[wb{i}]").replace("[wbg]", f"[wbg{i}]").replace("[wfg]", f"[wfg{i}]")
        g.append(f"[s{i}]{trim}{body}[p{i}]")
    if n > 1:
        g.append("".join(f"[p{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=0[base]")
    else:
        g.append("[p0]null[base]")
    return ";".join(g)
