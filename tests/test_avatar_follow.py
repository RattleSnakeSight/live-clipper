"""Following a pinned camera's avatar (live_clipper.avatar_follow): the window stays still while a drawn
avatar bobs, goes after it when it leans out of the pinned area, cuts to it when it is found elsewhere after a
gap, and the clip waits for a person when the avatar is gone too long, never appears or cannot be told from
another place. A look-alike elsewhere is not followed. Synthetic pictures only."""
from __future__ import annotations

import asyncio
import subprocess

import numpy as np
import pytest
from test_edit_service import api  # noqa: F401
from test_presence import BOX, H, W, avatar, bobbing, game, write_video

from live_clipper import avatar_follow as AF
from live_clipper import framing_review, postprocess, presence, render
from tests.edit_util import needs_ffmpeg

WINDOW = render.render_window(BOX, render.SPLIT_FRAC, [W, H])[2:]
PIN_X = render.render_window(BOX, render.SPLIT_FRAC, [W, H])[0]
CX = BOX[0] + BOX[2] / 2
TIMES = [round((i + 0.5) / 4, 3) for i in range(32)]                  # 8 s at the analysis rate
SIG = presence.signature([avatar(game(100 + i), dx=2 * (i % 3)) for i in range(6)], BOX)


def run(frame):
    """The check over 8 s of frames: frame(i) -> RGB, or None for a picture without the avatar."""
    F = [game(i) if (f := frame(i)) is None else f for i in range(len(TIMES))]
    return AF.check(F, TIMES, SIG, BOX, WINDOW)


def at(path, t):
    """The window's left edge at time t along a path."""
    return float(np.interp(t, [k[0] for k in path], [k[1] for k in path]))


def test_a_bobbing_avatar_keeps_the_pins_own_window():
    got = run(lambda i: avatar(game(i), dx=5 * np.sin(i / 2), dy=3 * np.cos(i / 3)))
    assert got["ok"] and got["matched"] == got["of"] == 32 and got["version"] == presence.VERSION
    assert got["size"] == [round(v, 4) for v in WINDOW]
    assert {(k[1], k[2]) for k in got["path"]} == {(PIN_X, BOX[1])}     # one place: the still window


def test_an_avatar_that_leans_out_of_the_area_is_followed_at_a_camera_pace():
    lean = 0.14 * W                                                     # farther than the window has room for

    def frame(i):
        return avatar(game(i), dx=lean * min(1.0, max(0.0, (i - 8) / 6)))   # from 2 s on, over 1.5 s

    got = run(frame)
    path = got["path"]
    assert got["ok"] and got["matched"] == 32
    assert at(path, 1.0) == PIN_X                                       # still before the lean
    assert abs(at(path, 7.5) + WINDOW[0] / 2 - (CX + 0.14)) < 0.02      # and on the avatar after it
    for i, t in enumerate(TIMES):                                       # the body stays inside the window
        body = CX + 0.14 * min(1.0, max(0.0, (i - 8) / 6))
        assert at(path, t) + 0.03 < body < at(path, t) + WINDOW[0] - 0.03, t
    pairs = [(a, b) for a, b in zip(path, path[1:], strict=False) if b[0] - a[0] > 0.01]
    assert max(abs(b[1] - a[1]) / (b[0] - a[0]) for a, b in pairs) <= AF.SPEED + 1e-6   # eased, never a jump
    assert len(path) <= AF.MAX_KEYS


def test_a_lean_the_window_still_shows_moves_nothing_and_a_farther_one_stops_at_the_edge():
    small = run(lambda i: avatar(game(i), dx=-0.1 * W * min(1.0, max(0.0, (i - 8) / 6))))
    assert small["ok"] and {k[1] for k in small["path"]} == {PIN_X}     # the body is still inside: no move
    far = run(lambda i: avatar(game(i), dx=-0.15 * W * min(1.0, max(0.0, (i - 8) / 6))))
    assert far["ok"] and min(k[1] for k in far["path"]) == 0.0 and far["path"][0][1] == PIN_X


def test_found_elsewhere_after_a_short_gap_the_window_cuts_to_it():
    def frame(i):
        if i < 8:
            return avatar(game(i))
        return None if i < 13 else avatar(game(i), dx=0.5 * W, dy=-0.3 * H)   # 1.25 s away, then top right

    got = run(frame)
    path = got["path"]
    assert got["ok"], got
    jump = [(a, b) for a, b in zip(path, path[1:], strict=False) if b[0] - a[0] < 0.01]
    assert len(jump) == 1 and jump[0][1][1] - jump[0][0][1] > 0.3       # one cut, far to the right
    assert abs(path[-1][1] + WINDOW[0] / 2 - (CX + 0.5)) < 0.03
    assert got["matched"] <= 32 - 5 - (AF.CONFIRM - 1)                  # a new place counts once it has held


def test_gone_too_long_or_never_there_waits_for_a_person():
    gone = run(lambda i: avatar(game(i)) if i < 8 or i >= 24 else None)   # 4 s out of sight
    assert not gone["ok"] and gone["reason"] == "out of sight for 4 s in a row"
    never = run(lambda i: None)
    assert not never["ok"] and never["matched"] == 0 and never["reason"] == "not seen in this clip"
    assert "path" not in never
    few = run(lambda i: avatar(game(i)) if i % 4 < 2 else None)           # there, away, there, away
    assert not few["ok"] and few["reason"] == "seen in 16 of 32 sampled moments"


def test_missing_at_the_start_or_unclear_after_a_gap_waits_for_a_person():
    late = run(lambda i: avatar(game(i)) if i >= 14 else None)            # 3.5 s before it first shows
    assert not late["ok"] and late["reason"] == "out of sight for 4 s in a row"

    def split_up(i):                                                      # there, away, then two alike
        if i < 8:
            return avatar(game(i))
        if i < 12:
            return None
        return avatar(avatar(game(i), dx=0.5 * W, dy=-0.3 * H), dx=0.25 * W, dy=-0.3 * H)

    unclear = run(split_up)
    assert not unclear["ok"] and unclear["matched"] == 8
    assert unclear["reason"] == "out of sight for 6 s in a row; two places in the picture look like it"
    assert {k[1] for k in unclear["path"]} == {PIN_X}                      # the window never went to either


def test_a_search_stays_small_whatever_the_size_of_the_box():
    import tracemalloc

    refs = AF._refs(SIG)
    tiny = [0.4, 0.4, 0.012, 0.02]                                         # a whole frame of such boxes
    tracemalloc.start()
    scores, cx, cy = AF._scores(game(1), refs, tiny, 1.0, (0.0, 0.0, 1.0, 1.0))
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    assert scores.size <= AF.MAX_PLACES * 1.1 and len(cx) * len(cy) == scores.size
    assert peak < 150e6                                                    # blocks, not one array of them all


def test_a_long_cut_gives_no_more_frames_and_a_tiny_area_is_only_checked(monkeypatch):
    fps, w, h = AF.sampling(30.0, 1920, 1080)
    assert (fps, w, h) == (AF.FPS, 320, 180)                               # a usual clip: four a second
    fps, w, h = AF.sampling(250.0, 1920, 1080)
    assert fps * 250.0 <= AF.MAX_FRAMES and fps == pytest.approx(0.96)     # fewer a second, the whole cut
    cmd = AF.read_command("x.ts", 1.5, 250.0, fps, w, h)
    assert cmd[cmd.index("-frames:v") + 1] == str(AF.MAX_FRAMES)           # bounded before anything is read
    assert cmd[cmd.index("-vf") + 1] == "fps=0.96000,scale=320:180"
    assert cmd[cmd.index("-ss") + 1] == "1.500"
    assert cmd.index("-i") < cmd.index("-ss")                              # cut after decoding: exact
    tall = AF.sampling(30.0, 1080, 1920)                                   # a portrait source: no more pixels
    assert tall[1] * tall[2] <= 320 * 180 and abs(tall[1] / tall[2] - 1080 / 1920) < 0.02
    seen = {}

    def output(cmd, **kw):
        fps_ = float(cmd[cmd.index("-vf") + 1].split(",")[0][4:])
        seen["n"] = n = min(int(cmd[cmd.index("-frames:v") + 1]), int(250.0 * fps_))
        return type("R", (), {"stdout": bytes(n * 320 * 180 * 3)})()

    monkeypatch.setattr("subprocess.run", output)
    F, times = AF.read_frames("x.ts", 0.0, 250.0, 1920, 1080)
    assert len(F) == seen["n"] <= AF.MAX_FRAMES and times[0] < 1 and times[-1] > 248   # to the cut's end
    monkeypatch.setattr(presence, "check_clip", lambda *a: {"ok": True, "matched": 7, "of": 7})
    small = {"mode": "split", "facecam": [0.5, 0.5, 0.03, 0.1], "presence": SIG}
    got = AF.check_clip("x.ts", 0.0, 30.0, {"w": W, "h": H}, small)
    assert got == {"ok": True, "matched": 7, "of": 7, "follow": AF.VERSION}   # checked in place, no path
    assert render.followed({**small, "presence_check": got}) is None


def test_frames_far_apart_do_not_count_as_out_of_sight_when_none_is_missed():
    F = [avatar(game(i)) for i in range(8)]
    slow = [4.0 * i + 2 for i in range(8)]                                 # a very long cut: one look in 4 s
    got = AF.check(F, slow, SIG, BOX, WINDOW)
    assert got["ok"] and got["matched"] == 8
    F[3] = game(3)
    got = AF.check(F, slow, SIG, BOX, WINDOW)                              # one miss there is 4 s unseen
    assert not got["ok"] and got["reason"] == "out of sight for 4 s in a row"


def test_a_look_alike_elsewhere_is_not_followed():
    def twin(i, here=True):
        f = avatar(game(i)) if here else game(i)
        return avatar(f, dx=0.5 * W, dy=-0.3 * H)

    both = run(twin)                                                     # the pinned one is the avatar
    assert both["ok"] and {k[1] for k in both["path"]} == {PIN_X}
    flash = run(lambda i: avatar(game(i)) if i < 8 else (twin(i, False) if i == 12 else None))
    assert not flash["ok"] and flash["matched"] == 8                     # seen once elsewhere: not confirmed
    two = run(lambda i: avatar(twin(i, False), dx=0.25 * W, dy=-0.3 * H))  # two alike, none at the pin
    assert not two["ok"] and two["reason"] == "two places in the picture look like the avatar"


def test_a_game_character_in_the_avatars_colours_is_not_the_avatar():
    def character(i):                                                    # tan and purple, another shape
        f = game(i)
        f[40:200, 330:400] = (205, 160, 85)
        f[40:70, 330:400] = (120, 40, 170)
        return f

    got = run(lambda i: avatar(game(i)) if i < 8 else character(i))
    assert not got["ok"] and got["matched"] == 8


def test_the_render_follows_the_path_and_a_still_override_keeps_the_area():
    got = run(lambda i: avatar(game(i), dx=0.14 * W * min(1.0, max(0.0, (i - 8) / 6))))
    lay = {"mode": "split", "facecam": BOX, "presence": SIG, "presence_check": got}
    graph = render.layout_filter(lay, 1920)
    assert f"crop=iw*{WINDOW[0]}:ih*{WINDOW[1]}:x='iw*(if(lt(t," in graph
    assert render.snapshot(lay)["follow"] == {"version": AF.VERSION, "size": got["size"], "path": got["path"]}
    older = {**lay, "presence_check": {**got, "follow": AF.VERSION + 1}}    # a path of another version
    for off in ({**lay, "follow": False}, {**lay, "presence_check": {**got, "ok": False}}, older,
                {"mode": "split", "facecam": BOX}):
        assert render.followed(off) is None and "follow" not in render.snapshot(off)
        assert f"crop=iw*{WINDOW[0]}:ih*{WINDOW[1]}:iw*{PIN_X}:ih*{BOX[1]}" in render.layout_filter(off, 1920)
    x, y = render.follow_position([[1.0, 0.1, 0.5], [3.0, 0.3, 0.5]])
    assert x == "if(lt(t,1.000),0.1000,if(lt(t,3.000),0.1000+(0.2000)*(t-1.000)/2.000,0.3000))"
    assert y == "if(lt(t,1.000),0.5000,if(lt(t,3.000),0.5000,0.5000))"


@pytest.mark.parametrize("bad", [{}, {"box": BOX, "refs": ["x"]}, {**SIG, "box": [0.1, 0.1, 0.2, 0.2]}])
def test_a_reference_that_cannot_be_used_waits(bad):
    got = AF.check([game(i) for i in range(8)], TIMES[:8], bad, BOX, WINDOW)
    assert not got["ok"] and "take it again" in got["reason"]


@needs_ffmpeg
def test_the_finished_video_shows_the_avatar_where_the_path_says(api):  # noqa: F811
    c, eng, _ = api
    made = c.post("/api/presets", json={"id": "avatar", "name": "Avatar camera",
                                        "layout": {"mode": "split", "facecam": BOX}})
    assert made.status_code == 201

    def new_clip(frame):
        cid = eng.create_clip(1, 0.0, 8.0, 4.0, preset_id="avatar", dedupe_key=f"follow:{frame.__name__}")
        eng.clip_dir(cid).mkdir(parents=True, exist_ok=True)
        write_video(eng.clip_dir(cid) / "source.ts", frame)
        eng.store.update("clips", cid, status="ready",
                         files={"source": "source.ts", "trim_in": 0.0, "duration": 7.0})
        return cid

    def leaning(i):                                    # 10 frames a second: to the right from 2 s to 3.5 s
        return avatar(game(i // 10), dx=0.14 * W * min(1.0, max(0.0, (i - 20) / 15)))

    assert c.post("/api/presets/avatar/presence", json={"clip_id": new_clip(bobbing)}).status_code == 200
    cid = new_clip(leaning)
    asyncio.run(postprocess.render_final(eng.for_clip(cid), cid, "en", notify=False))
    done = eng.store.clip(cid)
    rec = done["files"]["final_layout"]["en"]["1"]
    assert rec["presence"]["ok"] and framing_review.reason(done) is None
    path = rec["follow"]["path"]
    assert path == done["layout"]["presence_check"]["path"] and path[0][1] < path[-1][1]  # it went right

    def body_at(t):
        """Where the avatar's body is across the finished video's top panel at time t, from 0 to 1."""
        raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(t), "-i",
                              str(eng.clip_dir(cid) / done["files"]["final"]["en"]), "-frames:v", "1", "-vf",
                              "scale=270:480", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                             capture_output=True, check=True).stdout
        top = np.frombuffer(raw, np.uint8).reshape(480, 270, 3)[: int(480 * render.SPLIT_FRAC)].astype(int)
        tan = (np.abs(top - (205, 160, 85)).max(-1) < 45)
        assert tan.sum() > 200, "the avatar's body is not in the top panel"
        return float(np.nonzero(tan)[1].mean()) / 270

    # the panel shows the window of the path: the body is where the avatar was in that window, before the
    # lean and after it (a still window would have it at the right edge, cut off)
    for t, lean in ((1.0, 0.0), (6.0, 0.14)):
        left = float(np.interp(t, [k[0] for k in path], [k[1] for k in path]))
        expected = (BOX[0] + BOX[2] / 2 + lean - left) / rec["follow"]["size"][0]
        assert abs(body_at(t) - expected) < 0.06, (t, body_at(t), expected)
    assert abs(body_at(6.0) - 0.5) < 0.1
