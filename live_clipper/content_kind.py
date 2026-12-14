"""What kind of content a clip shows, segment by segment: game, IRL, reaction (watching a video),
conversation, solo chat, or mixed/uncertain. An observer only: it proposes a format and preset with its
reasons and never changes a live decision. Pure apart from `detect` (faces.detect_faces by default).

The stream category recorded at capture is the main signal (game, IRL or chat). The frames add what they show
clearly, per segment, so a change within a clip is followed:
  * the streamer's camera: faces at the same place in most frames of the segment;
  * how much of the picture the camera fills, and whether two people are on camera at once;
  * other people in the rest of the picture;
  * hard cuts: the brightness distribution changes at once (an edited or watched video);
  * speech share, when given.
The frames alone do not tell a game from an IRL view, nor which game: that is left to the category, and
without one such a segment is "uncertain", never a guess. A reaction to a gameplay video without cuts looks
like the game. Edited clips (titles, bars, cuts) are harder than the app's own clips."""

from __future__ import annotations

from collections.abc import Callable

KINDS = ("game", "irl", "reaction", "conversation", "solo_chat", "uncertain")
LABELS = {
    "game": "game",
    "irl": "IRL",
    "reaction": "reaction to a video",
    "conversation": "conversation",
    "solo_chat": "solo chat",
    "uncertain": "mixed or uncertain",
}
PROPOSAL = {
    "game": (
        "a gaming format for the stream's category (the frames do not say which game)",
        "a gaming preset with automatic framing (camera on top, game filling the rest)",
    ),
    "irl": (
        "an IRL format (review only, not built yet)",
        "a whole-picture preset that keeps the person and what they show (no game crop)",
    ),
    "reaction": (
        "Just Chatting with a reaction layout. Review the source and your permission to post it.",
        "camera above the video when the app can separate them",
    ),
    "conversation": (
        "Just Chatting for a conversation in that category",
        "the speakers and any detected chessboard, with captions",
    ),
    "solo_chat": (
        "Just Chatting for a speaker in that category",
        "the streamer's face centred, subtitles",
    ),
    "uncertain": (
        "none: the signals disagree or are too weak",
        "the standard layout, for a person to choose",
    ),
}
SEGMENT_S = 4.0
CUT = 38.0  # mean grey difference (0-255) of the content that counts as a cut


def _grey(F):
    import numpy as np

    return np.asarray(F, np.float32).mean(axis=3)


def _face_region(faces_per_frame: list, h: int, w: int):
    """A mask of the streamer's camera: the faces found at the same place in at least 40 % of the frames,
    each widened to roughly the camera panel around them (2.5 x the face width, 3 x its height)."""
    import numpy as np

    mask = np.zeros((h, w), bool)
    boxes = [b for fs in faces_per_frame for b in fs]
    n = max(1, len(faces_per_frame))
    persistent = []
    for b in boxes:
        cx, cy = b["x"] + b["w"] / 2, b["y"] + b["h"] / 2
        same = sum(
            1
            for fs in faces_per_frame
            if any(abs(f["x"] + f["w"] / 2 - cx) < 0.08 and abs(f["y"] + f["h"] / 2 - cy) < 0.08 for f in fs)
        )
        if same / n >= 0.4 and not any(abs(p[0] - cx) < 0.08 and abs(p[1] - cy) < 0.08 for p in persistent):
            persistent.append((cx, cy, b["w"], b["h"]))
    for cx, cy, fw, fh in persistent:
        x0, x1 = max(0, int((cx - 1.25 * fw) * w)), min(w, int((cx + 1.25 * fw) * w))
        y0, y1 = max(0, int((cy - 1.5 * fh) * h)), min(h, int((cy + 1.5 * fh) * h))
        mask[y0:y1, x0:x1] = True
    return mask, persistent


def _cut(a, b, content) -> bool:
    """A hard cut: the brightness distribution of the content changes at once (fast motion keeps it)."""
    import numpy as np

    ha = np.histogram(a[content], bins=32, range=(0, 256))[0].astype(np.float32)
    hb = np.histogram(b[content], bins=32, range=(0, 256))[0].astype(np.float32)
    return float(np.abs(ha / max(1.0, ha.sum()) - hb / max(1.0, hb.sum())).sum()) / 2 > 0.35


def features(F, times: list, detect: Callable | None = None, speech: list | None = None) -> list[dict]:
    """Per segment of about SEGMENT_S seconds: the signals above. F (n, h, w, 3) RGB, times in seconds. The
    streamer's camera is found per segment, so a camera that moves, appears or disappears is followed."""
    import numpy as np

    if detect is None:
        from . import faces

        detect = faces.detect_faces
    G = _grey(F)
    n, h, w = G.shape
    faces_all = [detect(f) for f in F]
    step = (times[1] - times[0]) if n > 1 else 0.5
    segs, start = [], 0
    while start < n:
        t0 = times[start]
        end = start
        while end + 1 < n and times[end + 1] - t0 < SEGMENT_S:
            end += 1
        idx = list(range(start, end + 1))
        g = G[idx]
        camera, persistent = _face_region([faces_all[i] for i in idx], h, w)
        content = ~camera
        share = float(content.mean())
        ok = share > 0.05 and len(idx) > 1
        diffs = [float(np.abs(g[i + 1] - g[i])[content].mean()) for i in range(len(idx) - 1)] if ok else []
        cuts = (
            sum(1 for i in range(len(idx) - 1) if diffs[i] > CUT and _cut(g[i], g[i + 1], content))
            if ok
            else 0
        )
        motion = float(np.median(diffs)) if diffs else 0.0
        together = [len(faces_all[i]) for i in idx]
        others = [
            sum(
                1
                for f in faces_all[i]
                if not any(
                    abs(f["x"] + f["w"] / 2 - p[0]) < 0.08 and abs(f["y"] + f["h"] / 2 - p[1]) < 0.08
                    for p in persistent
                )
            )
            for i in idx
        ]
        seg_end = times[end] + step / 2
        spoken = None
        if speech is not None:
            spoken = sum(max(0.0, min(b, seg_end) - max(a, t0)) for a, b in speech) / max(0.1, seg_end - t0)
        segs.append(
            {
                "start": round(t0, 2),
                "end": round(seg_end, 2),
                "frames": len(idx),
                "camera": round(1 - share, 3),
                "streamer_faces": len(persistent),
                "faces_together": float(np.median(together)) if together else 0.0,
                "big_face": round(max((p[3] for p in persistent), default=0.0), 3),
                "motion": round(motion, 2),
                "cuts": cuts,
                "cut_rate": round(cuts / max(0.5, seg_end - t0), 3),
                "other_people": round(float(np.mean(others)) if others else 0.0, 2),
                "speech": None if spoken is None else round(min(1.0, spoken), 2),
            }
        )
        start = end + 1
    return segs


NOT_GAMES = {
    "just chatting": "chat",
    "irl": "irl",
    "travel & outdoors": "irl",
    "sports": "irl",
    "food & drink": "irl",
    "pools, hot tubs, and beaches": "irl",
    "talk shows & podcasts": "chat",
    "podcasts & talk shows": "chat",
    "asmr": "chat",
    "special events": "irl",
}


def game_patterns() -> list[str]:
    """The configured games: the category patterns of the built-in game formats (not talk formats)."""
    from . import formats

    docs = [formats.builtin_doc(f) for f in formats.builtin_ids()]
    return [d["match"]["category_regex"] for d in docs
            if (d.get("editorial") or {}).get("content", "game") == "game"]


def category_kind(category: str | None, games: list[str] | None = None) -> str | None:
    """What the stream's category (recorded at capture) says: game (only for a configured game name), irl or
    chat; None for no category and for any category it does not know (never assumed to be a game)."""
    import re

    if not category or not str(category).strip():
        return None
    name = str(category).strip()
    if any(re.search(rx, name) for rx in (game_patterns() if games is None else games)):
        return "game"
    return NOT_GAMES.get(name.lower())


def frames_kind(s: dict) -> tuple[str, list[str]]:
    """What the frames show clearly. They do not tell a game from an IRL view (both move, both can carry
    overlays): that stays uncertain here. Talking on camera needs speech data that agrees; a watched video
    needs hard cuts AND the streamer on camera."""
    # a calm picture with the streamer on camera: a room camera filling the frame, a vertical camera crop or
    # a video call (motion is that of the picture outside the face: a moving game behind an inset is not calm)
    if s["streamer_faces"] and s["motion"] < 6:
        if s["speech"] is None:
            return "uncertain", ["the streamer is on camera in a calm picture, but there is no speech data"]
        if s["speech"] < 0.3:
            return "uncertain", ["the streamer is on camera in a calm picture, but there is little speech"]
        if s.get("faces_together", 0) >= 2:
            return "conversation", ["a calm picture", "two or more people on camera at once"]
        return "solo_chat", ["the streamer on camera in a calm picture", "one person talking"]
    if s["cut_rate"] >= 0.3:
        cuts = f"{s['cuts']} hard cuts in {round(s['end'] - s['start'], 1)} s"
        if s["streamer_faces"]:
            return "reaction", [f"{cuts}: a video", "with the streamer on camera watching it"]
        return "uncertain", [f"{cuts}, but no streamer on camera: an edited video, not clearly a reaction"]
    if s["other_people"] >= 0.5 and s["camera"] < 0.2:
        return "irl", ["other people in a moving live view"]
    return "uncertain", ["the frames alone do not tell a game from an IRL view"]


def classify(
    s: dict, category: str | None = None, games: list[str] | None = None
) -> tuple[str, list[str], str]:
    """One segment's kind, the reasons, and what it rests on: "frames", "category" or "frames and category".
    When the two disagree, clear frame evidence wins for chat, conversation and reactions; else uncertain."""
    seen, why = frames_kind(s)
    said = category_kind(category, games)
    if said is None:
        if category:
            why = why + [f'the stream category "{category}" is not a configured game or a known non-game']
        return seen, why, "frames"
    note = f'the stream category is "{category}"'
    if seen == "uncertain":
        if said == "chat":
            return (
                "uncertain",
                why + [f"{note} (chat), but the frames do not confirm talking on camera"],
                "category",
            )
        return said, why + [note], "category"
    if said == "game" and seen in ("solo_chat", "conversation"):
        return seen, why + [f"{note}, but this part shows only talking on camera"], "frames"
    if said == "chat" and seen in ("solo_chat", "conversation", "reaction"):
        return seen, why + [note], "frames and category"
    if said == "irl" and seen == "irl":
        return "irl", why + [note], "frames and category"
    if said == "game" and seen == "reaction":
        return (
            "uncertain",
            why + [f"{note}: a video in a game category could be a reaction to gameplay"],
            "frames",
        )
    return "uncertain", why + [f"{note}, which does not match what the frames show"], "frames"


def summarize(segs: list[dict], category: str | None = None, games: list[str] | None = None) -> dict:
    """The clip: each segment's kind, the main kind (at least 60 % of the time, else mixed), the proposal."""
    total = sum(s["end"] - s["start"] for s in segs) or 1.0
    out, time_by = [], {}
    for s in segs:
        kind, why, basis = classify(s, category, games)
        out.append({**s, "kind": kind, "reasons": why, "basis": basis})
        time_by[kind] = time_by.get(kind, 0.0) + s["end"] - s["start"]
    main, t = max(time_by.items(), key=lambda kv: kv[1]) if time_by else ("uncertain", 0.0)
    if t / total < 0.6 or main == "uncertain":
        main = "uncertain"
    fmt, preset = PROPOSAL[main]
    return {
        "kind": main,
        "label": LABELS[main],
        "share": {k: round(v / total, 2) for k, v in time_by.items()},
        "proposed_format": fmt,
        "proposed_preset": preset,
        "segments": out,
        "category": category,
        "limits": [
            "the frames do not tell a game from an IRL view, nor which game: the stream category does",
            "a reaction to gameplay can look like a game",
            "edited clips (titles, bars, cuts) are harder than the app's own clips",
            "nothing here changes a live decision",
        ],
    }
