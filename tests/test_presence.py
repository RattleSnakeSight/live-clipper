"""The presence check of a pinned split (live_clipper.presence): a drawn avatar that bobs inside the pinned
area is found; the same area over a game picture, a black pause screen or a moved avatar is not, and such a
clip waits for a person. Without a reference nothing changes; a layout picked on the clip page is respected.
"""
from __future__ import annotations

import asyncio
import itertools
import math
import subprocess

import numpy as np
import pytest
from test_edit_service import api  # noqa: F401

from live_clipper import avatar_follow, postprocess, presence, render
from live_clipper import framing_review as FR
from tests.edit_util import needs_ffmpeg

BOX = [0.135, 0.68, 0.17, 0.32]
W, H = 640, 360
YY, XX = np.mgrid[0:H, 0:W]
SPLIT = {"mode": "split", "facecam": BOX}


def game(i: int):
    """A colourful picture that changes every moment (blocks of random colours)."""
    blocks = np.random.default_rng(i).integers(0, 256, (9, 16, 3), dtype=np.uint8)
    return np.repeat(np.repeat(blocks, 40, 0), 40, 1)


def avatar(f, dx: float = 0, dy: float = 0, s: float = 1.0):
    """A drawn avatar in the pinned area: a spotted tan body, a two-colour cap and a magenta mouth."""
    f = f.copy()
    cx, cy = (BOX[0] + BOX[2] / 2) * W + dx, (BOX[1] + BOX[3] * 0.6) * H + dy
    rx, ry = 0.06 * W * s, 0.13 * H * s
    body = ((XX - cx) / rx) ** 2 + ((YY - cy) / ry) ** 2 <= 1
    f[body] = (205, 160, 85)
    f[body & ((XX // 6 + YY // 6) % 5 == 0)] = (150, 105, 50)
    cap = (((XX - cx) / rx) ** 2 + ((YY - (cy - ry * 0.85)) / (ry * 0.35)) ** 2 <= 1) & (YY < cy - ry * 0.75)
    f[cap & (XX < cx)] = (120, 40, 170)
    f[cap & (XX >= cx)] = (240, 200, 30)
    f[((XX - cx) / (rx * 0.4)) ** 2 + ((YY - (cy - ry * 0.35)) / (ry * 0.1)) ** 2 <= 1] = (230, 60, 160)
    return f


MOVES = [(-8, -5, 0.9), (6, 4, 1.1), (0, -6, 1.0), (-4, 6, 0.95), (8, 0, 1.05), (-6, -3, 1.0), (3, 5, 0.9),
         (0, 0, 1.0)]


def test_the_avatar_is_found_when_it_bobs_and_moves_a_little():
    sig = presence.signature([avatar(game(i)) for i in range(3)], BOX)
    assert sig["box"] == BOX and len(sig["refs"]) == 3 and all(isinstance(r, str) for r in sig["refs"])
    frames = [avatar(game(10 + i), dx, dy, s) for i, (dx, dy, s) in enumerate(MOVES)]
    r = presence.check(frames, sig, BOX)
    assert r["ok"] and (r["matched"], r["of"]) == (8, 8) and r["reason"] is None


def test_the_same_area_over_other_content_is_not_matched():
    sig = presence.signature([avatar(game(i)) for i in range(3)], BOX)
    for frames in ([game(20 + i) for i in range(8)],                                 # the game picture
                   [np.zeros((H, W, 3), np.uint8)] * 8,                               # a black pause screen
                   [avatar(game(30 + i), dx=300) for i in range(8)]):                 # the avatar elsewhere
        r = presence.check(frames, sig, BOX)
        assert not r["ok"] and r["matched"] == 0 and r["reason"] == "seen in 0 of 8 sampled moments"
    gone = [avatar(game(40 + i)) if i < 4 else game(40 + i) for i in range(8)]    # gone for half the clip
    assert not presence.check(gone, sig, BOX)["ok"]
    assert "only 3 moments" in presence.check([avatar(game(1))] * 3, sig, BOX)["reason"]


def test_a_camera_picture_gone_for_a_while_fails_even_when_most_moments_match():
    sig = presence.signature([avatar(game(i)) for i in range(3)], BOX)

    def clip(gone):  # 8 moments ~4 s apart; `gone` are the ones where the avatar is not on screen
        return [game(50 + i) if i in gone else avatar(game(50 + i), dx, dy, s)
                for i, (dx, dy, s) in enumerate(MOVES)]

    for gone in ({0, 1}, {3, 4}, {6, 7}):  # ~8 s missing at the opening, the middle or the end: 6 of 8 seen
        r = presence.check(clip(gone), sig, BOX)
        assert r["matched"] == 6 and not r["ok"] and r["reason"] == "not seen in two sampled moments in a row"
    for gone in ({7}, {2, 5}):  # an isolated glance away (a scene cut) still passes
        assert presence.check(clip(gone), sig, BOX)["ok"]
    old = {"mode": "split", "presence": sig, "presence_check": {"window": {"w": 1}, "version": 1}}
    assert render.needs_presence(old, {"w": 1})  # a result from the older rule is checked again

def test_a_reference_that_does_not_fit_is_not_trusted():
    sig = presence.signature([avatar(game(i)) for i in range(3)], BOX)
    frames = [avatar(game(i)) for i in range(8)]
    assert "another camera area" in presence.check(frames, sig, [0.1, 0.68, 0.17, 0.32])["reason"]
    for bad in (None, {}, {**sig, "refs": ["not base64!"]}, {**sig, "refs": []}, {**sig, "refs": ["AAAA"]}):
        assert "cannot be read" in presence.check(frames, bad, BOX)["reason"]
    with pytest.raises(ValueError, match="colours of its own"):              # nothing tells the area apart
        presence.signature([np.full((H, W, 3), 90, np.uint8)] * 3, BOX)


def clip(snap, layout):
    return {"layout": layout, "trigger": {}, "files": {
        "final": {"en": "final_en.mp4"}, "final_version": {"en": 1}, "final_layout": {"en": {"1": snap}}}}


def test_the_render_record_and_the_hold():
    assert "presence" not in render.snapshot(SPLIT) and FR.reason(clip(render.snapshot(SPLIT), SPLIT)) is None
    pinned = {**SPLIT, "presence": {"version": 1, "box": BOX, "refs": ["x"]}}
    snap = render.snapshot(pinned)                                   # not checked: proves nothing
    assert snap["presence"] == {"matched": 0, "of": 0, "ok": False, "reason": "the check did not run",
                                "version": None}
    assert "the pinned camera's avatar was not seen in this clip (the check did not run)" in FR.reason(
        clip(snap, pinned))
    win = {"source": "source.ts", "size": 1, "trim_in": 0.0, "duration": 8.0}
    assert render.needs_presence(pinned, win) and not render.needs_presence(SPLIT, win)
    why = "seen in 1 of 8 sampled moments"
    failed = {**pinned, "presence_check": {"matched": 1, "of": 8, "ok": False, "reason": why, "window": win,
                                           "version": presence.VERSION, "follow": avatar_follow.VERSION}}
    assert not render.needs_presence(failed, win) and render.needs_presence(failed, {**win, "trim_in": 1.0})
    still = {**failed, "presence_check": {k: v for k, v in failed["presence_check"].items() if k != "follow"}}
    assert render.needs_presence(still, win)       # checked for the still window only: looked at again
    assert not render.needs_presence({**still, "follow": False}, win)   # unless the still window is asked for
    assert render.needs_presence({**failed, "follow": False}, win)      # and the other way round
    newer = {**failed, "presence_check": {**failed["presence_check"], "follow": avatar_follow.VERSION + 1}}
    assert render.needs_presence(newer, win)                            # followed by another version
    assert "(seen in 1 of 8 sampled moments)" in FR.reason(clip(render.snapshot(failed), failed), "en")
    seen = {**pinned, "presence_check": {"matched": 7, "of": 8, "ok": True, "reason": None, "window": win,
                                         "version": presence.VERSION}}
    assert render.snapshot(seen)["presence"]["ok"] and FR.reason(clip(render.snapshot(seen), seen)) is None
    for old in (None, presence.VERSION - 1):         # passed, but by an older check (or an unrecorded one)
        stale = {**seen, "presence_check": {**seen["presence_check"], "version": old}}
        held = clip(render.snapshot(stale), stale)
        assert FR.reason(held, "en").startswith(FR.STALE_HOLD.split("{")[0]) and FR.repairable(held, "en")
    assert not FR.repairable(clip(render.snapshot(failed), failed), "en")   # a failed check is not re-run
    auto = {"mode": "auto", "facecam": BOX, "presence": pinned["presence"]}   # only a pinned split is checked
    assert not render.needs_presence(auto, win) and "presence" not in render.snapshot(auto)


def write_video(path, frame, seconds: int = 8, fps: int = 10):
    """An MPEG-TS source made of numpy frames (frame(i) -> RGB) with a tone."""
    p = subprocess.Popen(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "rawvideo", "-pix_fmt",
                          "rgb24", "-s", f"{W}x{H}", "-r", str(fps), "-i", "-", "-f", "lavfi", "-i",
                          f"sine=d={seconds}", "-shortest", "-c:v", "libx264", "-preset", "ultrafast", "-g",
                          str(fps), "-pix_fmt", "yuv420p", "-c:a", "aac", "-f", "mpegts", str(path)],
                         stdin=subprocess.PIPE)
    for i in range(seconds * fps):
        p.stdin.write(frame(i).tobytes())
    p.stdin.close()
    assert p.wait(timeout=120) == 0


def bobbing(i):
    return avatar(game(i // 10), dx=6 * math.sin(i / 5), dy=4 * math.cos(i / 7))


@needs_ffmpeg
def test_a_preset_takes_its_reference_from_a_clip_and_its_clips_are_checked(api):  # noqa: F811
    c, eng, _ = api
    made = c.post("/api/presets", json={"id": "avatar", "name": "Avatar camera", "layout": SPLIT})
    assert made.status_code == 201

    keys = itertools.count()

    def new_clip(frame):
        cid = eng.create_clip(1, 0.0, 8.0, 4.0, preset_id="avatar", dedupe_key=f"presence:{next(keys)}")
        eng.clip_dir(cid).mkdir(parents=True, exist_ok=True)
        write_video(eng.clip_dir(cid) / "source.ts", frame)
        eng.store.update("clips", cid, status="ready",
                         files={"source": "source.ts", "trim_in": 0.0, "duration": 7.0})
        return cid

    ref = new_clip(bobbing)
    assert c.post("/api/presets/default/presence", json={"clip_id": ref}).status_code == 400   # not pinned
    assert c.post("/api/presets/avatar/presence", json={"clip_id": "x"}).status_code == 400
    blank = new_clip(lambda i: np.zeros((H, W, 3), np.uint8))
    assert c.post("/api/presets/avatar/presence", json={"clip_id": blank}).status_code == 400  # nothing own
    r = c.post("/api/presets/avatar/presence", json={"clip_id": ref})
    assert r.status_code == 200, r.text
    assert len(r.json()["layout"]["presence"]["refs"]) == 3

    def render_en(cid):
        asyncio.run(postprocess.render_final(eng.for_clip(cid), cid, "en", notify=False))
        return eng.store.clip(cid)

    here, brb = new_clip(lambda i: bobbing(i + 3)), new_clip(lambda i: np.zeros((H, W, 3), np.uint8))
    assert eng.store.clip(here)["layout"]["presence"] == r.json()["layout"]["presence"]   # new clips carry it
    done = render_en(here)
    assert done["files"]["final_layout"]["en"]["1"]["presence"]["ok"] and FR.reason(done) is None
    assert done["layout"]["presence_check"]["window"]["source"] == "source.ts"  # kept for later renders
    held = render_en(brb)
    rec = held["files"]["final_layout"]["en"]["1"]["presence"]
    assert (rec["ok"], rec["matched"]) == (False, 0) and "avatar was not seen" in FR.reason(held)
    view = eng.for_clip(brb)                             # a person picks the split on the clip page
    edit = postprocess.validate_edit(view, held, {"layout": SPLIT})
    asyncio.run(postprocess.apply_edit(view, brb, **edit))
    chosen = eng.store.clip(brb)
    assert "presence" not in chosen["layout"] and FR.reason(chosen) is None


MINI = [0.878, 0.765, 0.122, 0.235]


def with_minimap(f):
    """The frame with a cyan minimap in the bottom-right corner (MINI)."""
    f = f.copy()
    f[int(MINI[1] * H):, int(MINI[0] * W):] = (0, 255, 255)
    return f


@needs_ffmpeg
def test_a_pinned_camera_with_a_minimap_is_checked_then_shown_beside_the_minimap(api):  # noqa: F811
    """A League-style preset: the pinned camera with its presence reference and the game's minimap. The normal
    final checks the camera, then shows it beside the minimap copy; the clip is not held for its layout."""
    c, eng, _ = api
    made = c.post("/api/presets", json={"id": "map", "name": "Camera and minimap",
                                        "layout": {**SPLIT, "minimap": MINI}})
    assert made.status_code == 201

    def new_clip(key):
        cid = eng.create_clip(1, 0.0, 8.0, 4.0, preset_id="map", dedupe_key=f"presence:map{key}")
        eng.clip_dir(cid).mkdir(parents=True, exist_ok=True)
        write_video(eng.clip_dir(cid) / "source.ts", lambda i: with_minimap(bobbing(i + key)))
        eng.store.update("clips", cid, status="ready",
                         files={"source": "source.ts", "trim_in": 0.0, "duration": 7.0})
        return cid

    r = c.post("/api/presets/map/presence", json={"clip_id": new_clip(0)})
    assert r.status_code == 200, r.text
    cid = new_clip(3)
    asyncio.run(postprocess.render_final(eng.for_clip(cid), cid, "en", notify=False))
    done = eng.store.clip(cid)
    rec = done["files"]["final_layout"]["en"]["1"]
    assert (rec["mode"], rec["minimap"], rec["presence"]["ok"]) == ("split", MINI, True)
    assert FR.reason(done) is None
    x, y, w, h = render.minimap_box(done["layout"], 1080, 1920)
    px = subprocess.run(["ffmpeg", "-v", "error", "-ss", "1", "-i", str(eng.clip_dir(cid) / "final_en.mp4"),
                         "-frames:v", "1", "-vf", f"crop=2:2:{x + w // 2}:{y + h // 2}", "-f", "rawvideo",
                         "-pix_fmt", "rgb24", "-"], capture_output=True, check=True, timeout=120).stdout[:3]
    assert px[0] < 80 and px[1] > 180 and px[2] > 180, tuple(px)  # the minimap copy beside the camera
