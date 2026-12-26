"""Finding the avatar of a streamer nobody pinned a camera area for. The answer is a proposal for a person,
never a decision: nothing is framed for posting from it until someone confirms it once.

An avatar drawn over a game is a part of the picture that keeps its own colours while the game behind it
changes, and that is animated: it bobs, leans and talks. From the cut's analysis frames
(avatar_follow.read_frames) the parts are taken where each pixel has its usual colour most of the time and
still changes a little from frame to frame. Frozen artwork does not change and the game does not keep its
colours. A part of a plausible size and shape then gets a reference (presence.signature) and is followed
through the cut (avatar_follow.track): an avatar is seen nearly all the time and moves a little as a whole
without ever jumping, which a HUD block does not do. The proposed area is that part with room for its head.

One figure, and only one, is proposed: there is no best guess. A game character or a weapon that stays on
screen, or a camera picture the app did not recognise, can look the same to this module, which is why a
person confirms; nothing here knows a streamer, a game or a name. A figure that only swaps pictures and never
moves is not found: a person can give its area by hand.

It is looked for by itself only where the clip waits for a person for its layout, or would post with the
stream's camera cut off (wanted), in at most AUTO_LOOKS
clips of a channel, or when a person asks on the clip's page. The proposal is stored with the clip
(files.avatar) and holds nothing, except gameplay whose camera the stream cuts off: that would post with the
whole frame (framing_review) and waits while it has a proposal. The answer belongs to
the channel (settings.avatar = {"clip_id", "state": "confirmed" | "rejected", "at", "wrote", "before"}):
confirmed, the area with a presence reference becomes the channel's own layout, so its new clips are checked
for the avatar and follow it (live_clipper.avatar_follow), and the clip it was confirmed on is rendered once
more the same way (layout_repair). Either answer ends the looking for that channel until it is undone, which
any clip of the channel can do. Every answer names the state it was given for (view's "token") and is
written in one transaction (decide), so two answers at once or an answer to an old page change nothing.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import time

import numpy as np

from . import avatar_follow, presence

log = logging.getLogger(__name__)
VERSION = 1
STABLE = 0.6                 # share of the frames in which a pixel has its usual colour: drawn over the game
MOVING = 1.5                 # mean change (0-255) between two such frames: animated, not frozen artwork
AREA = (0.004, 0.15)         # shares of the frame a part may cover
MIN_HEIGHT = 0.1             # and how tall it is at least, as a share of the frame
SHAPE = (0.3, 1.6)           # width / height: a figure, not a bar or a line of text
CANDIDATES = 4               # figure-shaped parts that get a reference and are followed, the largest first
EVERY = 4                    # they are followed in every 4th analysis frame
SEEN = 0.9                   # share of those frames it must be seen in
JUMP = 1.0                   # box sizes it may move from one of those frames to the next (a second later)
MOVED = (0.02, 1.0)          # box sizes it moves as a whole over the cut: not nailed down, not all over
MIN_FRAMES = 24
AUTO_LOOKS = 8               # clips of one channel the app looks at by itself before it leaves it to a person
# The part found is the figure's still part, usually its body: a head, a cap or hair sways too much to keep
# its colours in one place (measured on real clips: neither in the picture nor moved onto the figure). So
# the proposed area leaves room for them, generously: too much room shows a little more game above the
# figure, too little would cut its head off. A person sees the picture and can change the area.
ROOM = (0.65, 0.35, 0.1)     # above, beside and below the still part, in its own height and width


def wanted(store, clip: dict, layout: dict) -> bool:
    """Whether to look for an avatar after this automatic layout decision: only in a gaming clip without a
    camera split (the whole frame, or a guessed camera that floats in the picture: framing_review), not in an
    edit, and only until someone answered for its channel or gave the channel a
    layout of its own."""
    from . import framing_review, render

    r = layout.get("resolved") or {}
    floating = r.get("mode") == "split" and r.get("framing_skipped") and not framing_review._at_edge(
        r.get("facecam"))
    if clip.get("_staged") or not (r.get("mode") == "fit" or floating):
        return False
    if framing_review._talk_stamp(clip) or not framing_review.gaming(clip):
        return False
    ch = store.channel(clip["channel_id"]) if clip.get("channel_id") else None
    s = (ch or {}).get("settings") or {}
    return (bool(ch) and not s.get("avatar") and render.is_legacy_default(s.get("layout"))
            and int(s.get("avatar_looks") or 0) < AUTO_LOOKS)


def looked(store, channel_id: int) -> None:
    """Count one look the app took by itself: after AUTO_LOOKS of them without an answer it stops, so a
    channel without an avatar does not pay for a look on every clip. A person can still ask on a clip."""
    s = (store.channel(channel_id) or {}).get("settings") or {}
    n = int(s.get("avatar_looks") or 0) + 1
    store.merge_json("channels", channel_id, "settings", {"avatar_looks": n})


def _mark(v) -> str:
    """A fingerprint of a value, to know it again exactly."""
    return hashlib.sha256(json.dumps(v, sort_keys=True).encode()).hexdigest()[:16]


def _cut(clip: dict) -> dict:
    """The part of its source the clip shows now (as render.window_key, without the file's size)."""
    f = clip.get("files") or {}
    return {"source": str(f.get("source") or ""), "trim_in": round(float(f.get("trim_in") or 0), 3),
            "duration": round(float(f.get("duration") or 0), 3)}


def ready(clip: dict | None) -> bool:
    """Whether the clip's files can be read for an answer now: finished, on this computer, not in an edit."""
    f, t = (clip or {}).get("files") or {}, (clip or {}).get("trigger") or {}
    return ((clip or {}).get("status") in ("ready", "preview_ready") and not t.get("media_removed")
            and not f.get("editing") and not f.get("edit_incomplete"))


def view(clip: dict, channel: dict | None) -> dict | None:
    """What the clip's page shows, with the "token" an answer must name. {"state": "confirmed" | "rejected",
    "clip_id"} on every clip of a channel that has an answer (any of them can undo it); else {"state":
    "proposed", "box", "seen"} for this clip's proposal, or {"state": "none"}: nothing proposed, a person can
    ask for a look or give the area. None: no channel, or the channel has another layout of its own. The
    token names the clip, its channel and the cut the state is for: a proposal made for another trim of the
    clip is out of date and reads as none."""
    from . import render

    s = (channel or {}).get("settings") or {}
    ans = s.get("avatar") if isinstance(s.get("avatar"), dict) else {}
    if ans.get("state") in ("confirmed", "rejected"):
        return {"state": ans["state"], "clip_id": ans.get("clip_id"),
                "token": _mark([ans["state"], ans.get("clip_id"), channel["id"], ans.get("at")])}
    if not channel or not render.is_legacy_default(s.get("layout")):
        return None
    cut, p = _cut(clip), (clip.get("files") or {}).get("avatar")
    here = [clip["id"], channel["id"], cut]
    if (not isinstance(p, dict) or p.get("version") != VERSION or not isinstance(p.get("for"), dict)
            or {k: p["for"].get(k) for k in cut} != cut):
        return {"state": "none", "token": _mark(["none", *here])}
    return {"state": "proposed", "box": p["box"], "seen": p["seen"],
            "token": _mark(["proposed", *here, p["box"], p["for"].get("size")])}


def suggest(store, clip_id: int, token: str, found: dict | None, window: dict) -> dict | None:
    """Store what a look found (or that it found nothing) as the clip's proposal for this window, only
    while the clip is still the one that was looked at. The new view, or None: it changed since."""
    with store.tx():
        clip = store.clip(clip_id) or {}
        ch = store.channel(clip["channel_id"]) if clip.get("channel_id") else None
        if not ch or (view(clip, ch) or {}).get("token") != token or not ready(clip):
            return None
        store.merge_json("clips", clip_id, "files", {"avatar": {**found, "for": window} if found else None})
        return view(store.clip(clip_id), ch)


def decide(store, clip_id: int, token: str, change, reads_clip: bool = False) -> dict | None:
    """Write change(settings) -> whole values into the settings of the clip's channel, in one transaction and
    only while the clip's state is still the one `token` names (and, for an answer made from the clip's
    files, while they can still be read). The new view, or None: it changed since."""
    with store.tx():
        clip = store.clip(clip_id) or {}
        ch = store.channel(clip["channel_id"]) if clip.get("channel_id") else None
        if not ch or (view(clip, ch) or {}).get("token") != token or (reads_clip and not ready(clip)):
            return None
        s = ch.get("settings") or {}
        new = change(s)                                # a value it clears is removed, not kept as null
        store.update("channels", ch["id"],
                     settings={k: v for k, v in {**s, **new}.items() if not (k in new and v is None)})
        return view(clip, store.channel(ch["id"]))


def kept_as_it_is(engine, clip_id: int) -> str | None:
    """Why the clip an avatar was confirmed on is not rendered again: its media is evidence (the owner's
    no-repost list; a damaged list keeps every clip), or a post of it already reached a provider."""
    ids = engine.kv.get("publish.no_repost_clips", [])
    if (not isinstance(ids, list) or any(isinstance(c, bool) or not isinstance(c, (int, str)) for c in ids)
            or str(clip_id) in {str(c) for c in ids}):
        return "it is on the no-repost list"
    sent = engine.store.q1("SELECT id FROM deliveries WHERE clip_id=? AND (reconcile=1 OR outcome<>'' OR "
                           "provider_post_id<>'' OR provider_ref NOT IN ('', '{}') OR status IN "
                           "('uploading', 'processing', 'uncertain', 'needs_confirmation', 'published', "
                           "'private', 'draft'))", clip_id)
    return "a post of it was already sent" if sent else None


def confirmed(clip_id: int, box, sig: dict):
    """The change that makes the area, with its reference, the channel's layout."""
    def change(s: dict) -> dict:
        layout = {"mode": "split", "facecam": box, "presence": sig}
        return {"layout": layout,
                "avatar": {"clip_id": clip_id, "state": "confirmed", "at": round(time.time(), 3),
                           "wrote": _mark(layout), "before": s.get("layout")}}
    return change


def rejected(clip_id: int):
    return lambda s: {"avatar": {"clip_id": clip_id, "state": "rejected", "at": round(time.time(), 3)}}


def undone(s: dict) -> dict:
    """The change that takes the answer back, and lets the app look by itself again. The earlier layout
    returns only while the channel's layout is exactly the one the confirmation wrote: a layout changed
    since (another area, a new reference, Follow turned off) is not this answer's to remove."""
    ans = s.get("avatar") or {}
    mine = ans.get("state") == "confirmed" and _mark(s.get("layout")) == ans.get("wrote")
    return {"avatar": None, "avatar_looks": 0, **({"layout": ans.get("before")} if mine else {})}


def area(v) -> list[float] | None:
    """An area given by hand as [left, top, width, height] in shares of the picture, or None: not usable."""
    if not isinstance(v, list) or len(v) != 4:
        return None
    if not all(isinstance(n, (int, float)) and not isinstance(n, bool) and math.isfinite(n) for n in v):
        return None
    x, y, w, h = (round(float(n), 4) for n in v)
    ok = x >= 0 and y >= 0 and min(w, h) >= avatar_follow.MIN_BOX and x + w <= 1.0001 and y + h <= 1.0001
    return [x, y, w, h] if ok else None


def split(box, layout: dict | None = None) -> dict:
    """The split on the proposed area, as a person's layout choice for the clip (its panel share kept)."""
    keep = {k: (layout or {})[k] for k in ("facecam_frac", "source") if (layout or {}).get(k) is not None}
    return {**keep, "mode": "split", "facecam": [float(v) for v in box]}


def still(src, at: float, layout: dict, out_h: int = 640) -> bytes | None:
    """A JPEG of one moment of the source framed with `layout`: what confirming renders. None: not made."""
    import subprocess

    from .proc import LOW_PRIO
    from .render import INPUT_THREADS, layout_filter

    r = subprocess.run(["ffmpeg", "-v", "error", *INPUT_THREADS, "-ss", f"{at:.3f}", "-i", str(src),
                        "-filter_complex", layout_filter(layout, out_h), "-map", "[v]", "-frames:v", "1",
                        "-f", "image2pipe", "-c:v", "mjpeg", "-q:v", "4", "-"], capture_output=True,
                       timeout=60, **LOW_PRIO)
    return r.stdout if r.returncode == 0 and r.stdout else None


def _fill(todo, y0: int, x0: int) -> tuple:
    """Take the part of `todo` joined to (y0, x0) out of it: (pixels, left, top, right, bottom)."""
    H, W = todo.shape
    todo[y0, x0] = False
    stack, n, left, top, right, low = [(y0, x0)], 0, x0, y0, x0, y0
    while stack:
        y, x = stack.pop()
        n, left, top, right, low = n + 1, min(left, x), min(top, y), max(right, x), max(low, y)
        for yy, xx in ((y + 1, x), (y - 1, x), (y, x + 1), (y, x - 1)):
            if 0 <= yy < H and 0 <= xx < W and todo[yy, xx]:
                todo[yy, xx] = False
                stack.append((yy, xx))
    return n, int(left), int(top), int(right) + 1, int(low) + 1


def _parts(mask) -> list[tuple]:
    """Connected parts of a mask, the largest first: (pixels, left, top, right, bottom)."""
    todo = mask.copy()
    return sorted((_fill(todo, y, x) for y, x in zip(*np.nonzero(mask), strict=True) if todo[y, x]),
                  reverse=True)


def _maps(F) -> tuple:
    """(the share of the frames in which each pixel has its usual colour, its mean change between two such
    frames), one frame at a time: no array the size of the whole cut is made."""
    n = len(F)
    usual = np.median(F[:: max(1, n // 30)], axis=0).astype(np.int16)
    kept = np.zeros(F.shape[1:3], np.int32)
    pairs = np.zeros(F.shape[1:3], np.int32)
    change = np.zeros(F.shape[1:3], np.float64)
    before = was = None
    for f in F:
        cur = f.astype(np.int16)
        now = np.abs(cur - usual).max(-1) < presence.TOLERANCE
        kept += now
        if before is not None:
            both = now & was
            pairs += both
            change += np.where(both, np.abs(cur - before).max(-1), 0)
        before, was = cur, now
    return kept / n, change / np.maximum(1, pairs)


def drawn_and_animated(stable, change):
    """The mask of pixels that keep their usual colour and still change a little."""
    mask = (stable >= STABLE) & (change >= MOVING)
    p = np.pad(mask.astype(np.int8), 1)                # a 3 x 3 majority closes pinholes and drops specks
    H, W = mask.shape
    return sum(p[1 + dy:1 + dy + H, 1 + dx:1 + dx + W] for dy in (-1, 0, 1) for dx in (-1, 0, 1)) >= 5


def _followed(F, times, box) -> tuple:
    """(looks it was seen in, looks, the farthest it went from one look to the next, how far it moved in all;
    the last two in box sizes, between the looks it was seen in): a reference of this area, followed where it
    is only (never looked for elsewhere: a part that has to be searched for is not what is asked about).
    Raises ValueError without a reference."""
    sig = presence.signature(list(F[:: max(1, len(F) // 6)][:6]), box)
    S = avatar_follow.track(F[::EVERY], times[::EVERY], avatar_follow._refs(sig), box, full=0)
    at = [i for i, s in enumerate(S) if s["seen"]]
    if not at:
        return 0, len(S), 0.0, 0.0
    xs, ys = (np.array([S[i][k] for i in at]) / box[j] for k, j in (("x", 2), ("y", 3)))
    jump = float((np.hypot(np.diff(xs), np.diff(ys)) / np.diff(at)).max()) if len(at) > 1 else 0.0
    return len(at), len(S), jump, float(max(np.ptp(xs), np.ptp(ys)))


def _with_room(x0: float, y0: float, x1: float, y1: float) -> list[float]:
    """[left, top, width, height] of a still part with ROOM around it, inside the picture."""
    w, h = x1 - x0, y1 - y0
    left, top = max(0.0, x0 - ROOM[1] * w), max(0.0, y0 - ROOM[0] * h)
    return [round(left, 4), round(top, 4), round(min(1.0, x1 + ROOM[1] * w) - left, 4),
            round(min(1.0, y1 + ROOM[2] * h) - top, 4)]


def candidates(F, times) -> list[dict]:
    """The parts of these frames with the size and shape of a figure, the largest first: {"box", "seen": [k,
    n], "moved", "why"}; "why" is None for one that behaves like an avatar, else what it lacks."""
    F = np.asarray(F)
    H, W = F.shape[1:3]
    figures = [p for p in _parts(drawn_and_animated(*_maps(F)))
               if AREA[0] <= p[0] / (H * W) <= AREA[1] and (p[4] - p[2]) / H >= MIN_HEIGHT
               and SHAPE[0] <= (p[3] - p[1]) / (p[4] - p[2]) <= SHAPE[1]]
    out = []
    for _area, x0, y0, x1, y1 in figures[:CANDIDATES]:
        c = {"box": _with_room(x0 / W, y0 / H, x1 / W, y1 / H), "seen": [0, 0], "moved": 0.0, "why": None}
        out.append(c)
        if min(c["box"][2:]) < avatar_follow.MIN_BOX:
            c["why"] = "too small to follow"
            continue
        try:
            k, n, jump, moved = _followed(F, times, c["box"])
        except ValueError:                             # too few colours of its own: nothing to follow it by
            c["why"] = "too few colours of its own"
            continue
        c.update(seen=[k, n], moved=round(moved, 3))
        if k < SEEN * n or jump > JUMP or not MOVED[0] <= moved <= MOVED[1]:
            c["why"] = ("not there all the time" if k < SEEN * n else "it jumps about" if jump > JUMP
                        else "it never moves" if moved < MOVED[0] else "it moves all over the picture")
    return out


def _same(a, b) -> bool:
    """Two areas on one figure: the middle of either lies in the other."""
    def inside(p, q):
        return q[0] <= p[0] + p[2] / 2 <= q[0] + q[2] and q[1] <= p[1] + p[3] / 2 <= q[1] + q[3]

    return inside(a, b) or inside(b, a)


def propose(F, times) -> dict | None:
    """{"version", "box", "seen": [k, n], "moved": box sizes}: the one figure in these frames that looks like
    an avatar, whole in its box; None when there is none, or two in different places (no best guess)."""
    if len(F) < MIN_FRAMES:
        return None
    looked = candidates(F, times)
    log.info("avatar candidates: %s", [(c["box"], c["seen"], c["why"] or "a figure") for c in looked])
    found = [c for c in looked if c["why"] is None]
    if not found or not all(_same(found[0]["box"], c["box"]) for c in found[1:]):
        return None
    best = max(found, key=lambda c: c["seen"][0] / c["seen"][1])       # two parts of one figure: one answer
    return {"version": VERSION, **{k: best[k] for k in ("box", "seen", "moved")}}


def propose_clip(path, trim_in: float, duration: float, info) -> dict | None:
    """The proposal from the cut's own frames. Callers hold the media slot."""
    if not info:
        return None
    F, times = avatar_follow.read_frames(str(path), trim_in, duration, int(info["w"]), int(info["h"]))
    return propose(F, times)
