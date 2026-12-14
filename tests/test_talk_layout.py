"""The talk layout (preset layout mode "talk"): parts decided from who is on camera, drawn exactly as decided,
recorded per render, and a talking clip posts only with a verified record."""

import json
import shutil
import subprocess

import pytest

from live_clipper import formats, presets, render
from live_clipper import framing_review as FR
from live_clipper import talk_layout as T

W, H = 1280, 720


def face(x, y=0.2, h=0.3):
    return {"x": x, "y": y, "w": h * H / W, "h": h}


def frames(n, *people):
    return [list(people) for _ in range(n)]


def test_opening_title_uses_a_clear_band_between_speakers_only_when_measured():
    upper, lower = face(0.46, 0.10, 0.2), face(0.46, 0.6, 0.2)
    assert T._opening_gap(frames(4, lower, upper), 0, H, H) == 0.45
    assert T._opening_gap(frames(4, upper, face(0.6)), 0, H, H) is None
    assert T._opening_gap(frames(2, upper, lower), 0, H, H) is None
    parts = T.plan(frames(40, upper, lower), [(i + 0.5) / T.FPS for i in range(40)], W, H, 10.0)
    layout = {"mode": "talk", "resolved": {"mode": "talk", "parts": parts}}
    assert parts[0]["kind"] == "group"
    assert render.title_y(layout, 1920) == f"h*{parts[0]['title_center']:.4f}-text_h/2"
    assert render.title_y(layout, 1920, 5.0) == "h*0.06"
    parts[0]["end"] = 1.0
    assert render.title_y(layout, 1920) == "h*0.06"
    parts[0].pop("title_center")
    assert render.title_y(layout, 1920) == "h*0.06"


def test_speaker_crossing_the_title_band_in_the_fifth_second():
    upper, lower = face(0.46, 0.10, 0.2), face(0.46, 0.6, 0.2)
    people = frames(40, upper, lower)
    people[17:20] = frames(3, face(0.46, 0.33, 0.2), lower)
    times = [(i + 0.5) / T.FPS for i in range(40)]
    assert "title_center" in T.plan(people, times, W, H, 10.0, title_secs=3)[0]
    assert "title_center" not in T.plan(people, times, W, H, 10.0, title_secs=5)[0]


def test_one_person_is_followed_and_two_far_apart_are_stacked():
    one = T.plan(frames(40, face(0.45)), [(i + 0.5) / T.FPS for i in range(40)], W, H, 10.0)
    assert [p["kind"] for p in one] == ["follow"] and one[0]["start"] == 0.0 and one[0]["end"] == 10.0
    x, _y, cw, ch = one[0]["crop"]
    assert 0 < cw < W and abs(cw / ch - 9 / 16) < 0.01 and x <= 0.45 * W <= x + cw  # a 9:16 crop on the face
    two = T.plan(frames(40, face(0.05), face(0.8)), [(i + 0.5) / T.FPS for i in range(40)], W, H, 10.0)
    assert [p["kind"] for p in two] == ["stack"] and len(two[0]["panels"]) == 2
    none = T.plan(frames(40), [(i + 0.5) / T.FPS for i in range(40)], W, H, 10.0)
    assert [p["kind"] for p in none] == ["wide"]
    assert T.verified({**OK, "duration": 10.0, "parts": none}).startswith("a part (wide)")
    assert T.plan([], [], W, H, 10.0)[0]["kind"] == "wide"


FOLLOW = {"start": 0.0, "end": 20.0, "kind": "follow", "flags": []}
STACK = {"start": 20.0, "end": 30.0, "kind": "stack", "flags": []}
OK = {"mode": "talk", "talk_version": T.VERSION, "duration": 30.0, "parts": [FOLLOW, STACK]}


def test_only_a_complete_timeline_of_postable_parts_without_warnings_is_verified():
    assert T.verified(OK) is None
    assert T.verified({**OK, "parts": [{**FOLLOW, "end": 30.0, "kind": "group"}]}) is None
    for bad in (
        {**OK, "mode": "fit"},
        {**OK, "talk_version": 0},
        {**OK, "duration": None},
        {**OK, "duration": 0},
        {**OK, "duration": True},
        {**OK, "parts": []},
        {**OK, "parts": None},
        {**OK, "parts": ["x"]},
        {**OK, "parts": [{"kind": "follow", "flags": []}]},  # no times
        {**OK, "parts": [{**FOLLOW, "flags": None}, STACK]},  # no record of warnings
        {**OK, "parts": [{**FOLLOW, "flags": ["another person is partly in the frame"]}, STACK]},
        {**OK, "parts": [{**FOLLOW, "kind": "wide"}, STACK]},
        {**OK, "parts": [{**FOLLOW, "kind": "camera"}, STACK]},
        {**OK, "parts": [{**FOLLOW, "kind": "bogus"}, STACK]},
        {**OK, "parts": [{**FOLLOW, "start": 1.0}, STACK]},  # starts late
        {**OK, "parts": [FOLLOW, {**STACK, "start": 21.0}]},  # a gap
        {**OK, "parts": [FOLLOW, {**STACK, "start": 19.0}]},  # an overlap
        {**OK, "parts": [FOLLOW, {**STACK, "end": 25.0}]},  # truncated
        {**OK, "parts": [FOLLOW]},  # truncated
        {**OK, "parts": [FOLLOW, {**STACK, "end": 20.0}]},  # an empty part
        None,
    ):
        assert T.verified(bad), bad


def record(snap, trigger=None):
    return {
        "trigger": trigger or {"format_id": "just-chatting"},
        "files": {
            "final": {"en": "final_en.mp4"},
            "final_version": {"en": 2},
            "final_layout": {"en": {"1": OK, "2": snap}},
        },
    }


def test_a_talking_clip_posts_only_when_its_current_video_has_a_verified_talk_layout():
    good = {**OK, "requested": "talk"}
    assert FR.reason(record(good)) is None
    for snap in (
        {"requested": "auto", "mode": "fit"},
        {"requested": "bogus", "mode": "bogus"},
        {"requested": "fit", "mode": "fit"},
        {**good, "parts": [{"kind": "wide", "flags": []}]},
        None,
    ):
        why = FR.reason(record(snap))
        assert why and why.startswith("held for review: the talking-on-camera layout"), snap
    stale = record(good)
    stale["files"]["final_version"]["en"] = 3  # the record names an older video
    assert FR.reason(stale)
    outdated = record(good, {"editorial": {"version": -1, "kind": "talk"}})  # by an outdated verdict too
    outdated["files"]["final_layout"]["en"]["2"] = {"requested": "auto", "mode": "fit"}
    assert FR.reason(outdated)
    assert FR.reason({"trigger": {"format_id": "just-chatting"}, "files": {}}) is None  # no video yet


def test_the_preset_is_shipped_named_and_reaches_a_new_clip_and_its_render_record():
    p = presets.validate(presets.shipped("just-chatting"))
    assert p["layout"] == {"mode": "talk"} and p["name"].startswith("Just Chatting")
    assert formats.builtin_doc("just-chatting")["output"]["preset_id"] == "just-chatting"
    s = presets.EditSettings(p, models_dir=".")
    lay = s.new_clip_layout(None)
    assert lay == {"mode": "talk"} and render.needs_detection(lay)
    assert render.effective(lay) == {"mode": "fit"}  # undecided: a cut-time preview shows the whole frame
    assert render.snapshot(lay)["mode"] == "fit"
    parts = [
        {
            "start": 0.0,
            "end": 4.0,
            "kind": "follow",
            "flags": [],
            "crop": [400, 0, 404, 720],
            "pan": [[0.125, 400], [3.875, 500]],
        }
    ]
    lay = render.resolve_talk(
        lay,
        {"mode": "talk", "talk_version": T.VERSION, "source": [W, H], "parts": parts},
        window={"w": 1, "duration": 4.0},
    )
    assert not render.needs_detection(lay, {"w": 1, "duration": 4.0}) and render.needs_detection(
        lay, {"w": 2}
    )
    snap = render.snapshot(lay)
    assert snap["mode"] == "talk" and snap["requested"] == "talk" and T.verified(snap) is None
    assert snap["parts"] == [{"start": 0.0, "end": 4.0, "kind": "follow", "flags": []}]
    assert "talk" not in json.dumps(presets.validate(presets.shipped())["layout"])  # the default is unchanged


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_the_graph_renders_every_kind_of_part_into_one_continuous_vertical_video(tmp_path):
    src = tmp_path / "src.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"testsrc=size={W}x{H}:rate=30:duration=6",
            "-pix_fmt",
            "yuv420p",
            str(src),
        ],
        check=True,
    )
    parts = [
        {
            "start": 0.0,
            "end": 2.0,
            "kind": "follow",
            "flags": [],
            "crop": [400, 0, 404, 720],
            "pan": [[0.1, 400], [1.9, 600]],
        },
        {
            "start": 2.0,
            "end": 4.0,
            "kind": "stack",
            "flags": [],
            "panels": [[0, 0, 540, 480], [700, 100, 540, 480]],
        },
        {"start": 4.0, "end": 6.0, "kind": "wide", "flags": []},
    ]
    g = render.layout_filter(
        {"mode": "talk", "resolved": {"mode": "talk", "talk_version": T.VERSION, "parts": parts}}, 640
    )
    out = tmp_path / "out.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(src),
            "-filter_complex",
            g,
            "-map",
            "[v]",
            "-pix_fmt",
            "yuv420p",
            str(out),
        ],
        check=True,
    )
    st = json.loads(
        subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-count_frames",
                "-show_entries",
                "stream=width,height,nb_read_frames",
                "-of",
                "json",
                str(out),
            ],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )["streams"][0]
    assert (st["width"], st["height"]) == (360, 640) and int(st["nb_read_frames"]) == 180


def test_a_steady_small_camera_window_makes_a_reaction_that_waits_for_a_person():
    cam = face(0.12, y=0.12, h=0.08)
    watched = face(0.35, y=0.45, h=0.25)
    host = face(0.5, y=0.35, h=0.3)
    faces = frames(40, cam, watched) + frames(40, host)  # watching for 10 s, then the host alone
    times = [(i + 0.5) / T.FPS for i in range(80)]
    found = T.inset(faces)
    assert found and found[0]["h"] < T.SMALL and len(found[1]) == 40
    parts = T.plan(faces, times, W, H, 20.0)
    assert [p["kind"] for p in parts] == ["reaction", "follow"], parts
    r = parts[0]
    assert r["flags"] == [T.RIGHTS] and parts[1]["flags"] == []
    (cx, cy, cw, ch), scene = r["panels"]  # the camera window, what it sits over
    assert scene == [0, 0, W, H]  # the window is only estimated from its face: the whole picture
    assert cx <= cam["x"] * W and (cam["x"] + cam["w"]) * W <= cx + cw  # the streamer is in it
    assert cw > 0 and ch > 0 and cx + cw <= W and cy + ch <= H
    assert len(r["boxes"]) == 2 and r["band"][1] - r["band"][0] >= T.BAND - 0.001
    rec = {
        **OK,
        "duration": 20.0,
        "parts": [{k: p[k] for k in ("start", "end", "kind", "flags")} for p in parts],
    }
    assert "another person's video" in T.verified(rec)
    assert T.inset(frames(40, watched)) is None  # one big face is a person, not a camera window


def test_a_change_of_part_inside_a_dissolve_moves_to_the_first_settled_frame():
    import numpy as np

    times = [(i + 0.5) / T.FPS for i in range(40)]
    F = np.zeros((40, 18, 32, 3), "uint8")
    F[20:] = 200
    for k, v in ((20, 60), (21, 120), (22, 170)):  # a gradual change over three frames
        F[k] = v
    parts = [{"start": 0.0, "end": 5.0}, {"start": 5.0, "end": 10.0}]
    T._after_dissolves(parts, F, times)
    assert parts[0]["end"] == parts[1]["start"] == 6.0  # after the last changing frame (5.875 s)
    still = [{"start": 0.0, "end": 5.0}, {"start": 5.0, "end": 10.0}]
    T._after_dissolves(still, np.zeros((40, 18, 32, 3), "uint8"), times)
    assert still[1]["start"] == 5.0


def test_numbers_that_are_not_finite_are_not_a_record():
    for v in (float("nan"), float("inf"), -float("inf")):
        assert T.verified({**OK, "duration": v})
        assert T.verified({**OK, "parts": [{**FOLLOW, "end": v}, STACK]})
        assert T.verified({**OK, "parts": [FOLLOW, {**STACK, "start": v}]})


def test_the_bell_names_the_talking_clip_reason_not_a_camera_split():
    from live_clipper import attention

    why = FR.TALK_HOLD.format(why="a part (reaction) needs a person: " + T.RIGHTS)
    item = attention.build([], [], {}, None, None, 0, [], [{"clip_id": 7, "why": why, "title": "x"}])[0]
    assert "talking on camera" in item["what"] and "camera split" not in item["what"]
    assert "another person" in item["why"] and item["action"]["label"] == "Open the clip"
    game = attention.build(
        [], [], {}, None, None, 0, [], [{"clip_id": 8, "why": "held for review: the camera split"}]
    )
    assert "camera split" in game[0]["what"] and game[0]["action"]["label"] == "Pick the layout"


def test_only_the_caption_lines_of_a_reaction_move_below_the_seam(tmp_path):
    src = tmp_path / "en.ass"
    src.write_text(
        "[Script Info]\nPlayResX: 1080\nPlayResY: 1920\n\n[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:00:02.00,0:00:03.00,Default,,0,0,0,,hello, there\n"
        "Dialogue: 0,0:00:25.00,0:00:26.00,Default,,0,0,0,,later\n",
        encoding="utf-8",
    )
    resolved = {
        "parts": [
            {"start": 0.0, "end": 20.5, "kind": "reaction"},
            {"start": 20.5, "end": 30.0, "kind": "follow"},
        ]
    }
    out = T.place_captions(src, tmp_path / "placed.ass", resolved).replace("\\", "/")
    lines = (tmp_path / "placed.ass").read_text(encoding="utf-8").splitlines()
    assert out.endswith("placed.ass")
    y = int(1920 * (T.TOP + 0.02))
    assert lines[-2].endswith(f"{{\\an8\\pos(540,{y})}}hello, there")  # commas inside the text are kept
    assert lines[-1].endswith(",,later")
    solo = {"parts": [{"start": 0.0, "end": 30.0, "kind": "follow"}]}
    assert T.place_captions(src, tmp_path / "x.ass", solo) == str(src)

def test_a_stack_panel_showing_a_chat_box_needs_a_person(monkeypatch):
    np = pytest.importorskip("numpy")
    from live_clipper import adaptive_layout as A

    times = [(i + 0.5) / T.FPS for i in range(40)]
    small = np.zeros((40, 72, 128, 3), np.uint8)          # analysis frames: no overlay found in them
    clean = T.plan(frames(40, face(0.05), face(0.8)), times, W, H, 10.0, frames=small)
    assert [p["kind"] for p in clean] == ["stack"] and T.OVERLAY_SHOWN not in clean[0]["flags"]
    monkeypatch.setattr(A, "overlay_boxes", lambda *a, **k: [{"x": 0.0, "y": 0.0, "w": 0.3, "h": 0.6}])
    chat = T.plan(frames(40, face(0.05), face(0.8)), times, W, H, 10.0, frames=small)
    assert T.OVERLAY_SHOWN in chat[0]["flags"]           # a chat box beside the host: held for a person


def part(kind, **values):
    return {"start": 0.0, "end": 10.0, "kind": kind, "flags": [], **values}


def test_a_part_without_the_numbers_it_is_drawn_from_cannot_verify():
    panels, boxes = [[0, 0, 400, 300], [400, 0, 880, 720]], [[0.1, 0.0, 0.8, 0.3], [0.0, 0.52, 1.0, 0.48]]
    fitted = {"panels": panels, "boxes": boxes, "band": [0.3, 0.52]}

    def why(p, source=(W, H)):
        rec = {"mode": "talk", "talk_version": T.VERSION, "source": list(source), "parts": [p],
               "window": {"duration": 10.0}}
        return T.verified({**T.summary(rec), "mode": "talk"})

    for good in (part("follow", crop=[400, 0, 404, 720]), part("group", crop=[0, 0, 404, 720]),
                 part("stack", panels=[[0, 0, 540, 480], [700, 100, 540, 480]]), part("shared", **fitted)):
        assert why(good) is None, good
        assert why(good, ()) is None  # the source's size unknown: the numbers themselves are still checked
    for bad in (
        part("follow"),  # drawn as the whole picture: not a follow
        part("group", crop=[0, 0, 0, 720]),
        part("follow", crop=[1000, 0, 404, 720]),  # outside the picture
        part("follow", crop=[400, 0, 404, float("nan")]),
        part("stack", panels=[[0, 0, 540, 480]]),
        part("stack"),
        part("shared"),
        part("shared", panels=panels, boxes=boxes[:1], band=[0.3, 0.52]),
        part("shared", panels=panels, boxes=[[0.1, 0.0, 0.8, 0.3], [0.0, 0.6, 1.0, 0.48]], band=[0.3, 0.52]),
        part("shared", panels=panels, boxes=boxes),  # no band
        part("shared", panels=[[0, 0, 400, 300], [400, 0, 900, 720]], boxes=boxes, band=[0.3, 0.52]),
        part("follow", crop=[400, 0, 404, 720], boxes=boxes),  # boxes without their panels
    ):
        assert T.INVALID in why(bad), bad
    assert T.summary({"parts": [{**part("follow"), "flags": None}]})["parts"][0]["flags"] is None


def test_a_part_decided_before_version_3_is_drawn_as_it_was_and_a_fitted_one_whole():
    old = part("reaction", cam=[0.0, 0.0, 0.25, 0.3], content=[320, 0, 596, 720])
    assert T._part(old, 1080, 1920, 0) == (
        "split=2[a0][b0];[a0]crop=iw*0.25:ih*0.3:iw*0.0:ih*0.0,"
        "scale=1080:614:force_original_aspect_ratio=increase,crop=1080:614,setsar=1[a20];"
        "[b0]crop=596:720:320:0,scale=1080:1306,setsar=1[b20];[a20][b20]vstack=2"
    )
    new = part("shared", panels=[[0, 0, 400, 300], [400, 0, 880, 720]],
               boxes=[[0.0, 0.0, 1.0, 0.3], [0.0, 0.5, 1.0, 0.5]], band=[0.3, 0.5])
    g = T._part(new, 1080, 1920, 3)
    assert "crop=400:300:0:0,scale=768:576" in g  # fitted to the box's height: nothing cut, nothing stretched
    assert "crop=880:720:400:0,scale=1080:882" in g and g.endswith("overlay=0:998")
    assert "vstack" not in g and "pad=1080:1920:156:0:black" in g


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_fitted_parts_render_into_the_same_continuous_vertical_video(tmp_path):
    src = tmp_path / "src.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"testsrc=size={W}x{H}:rate=30:duration=4",
                    "-pix_fmt", "yuv420p", str(src)], check=True)
    parts = [
        {**part("shared", panels=[[700, 100, 240, 200], [960, 300, 240, 200], [20, 0, 660, 700]],
                boxes=[[0.0, 0.0, 0.5, 0.2], [0.5, 0.0, 0.5, 0.2], [0.0, 0.42, 1.0, 0.58]], band=[0.2, 0.42]),
         "end": 2.0},
        {**part("reaction", panels=[[0, 0, 300, 230], [300, 0, 980, 720]],
                boxes=[[0.1, 0.0, 0.8, 0.35], [0.0, 0.59, 1.0, 0.41]], band=[0.35, 0.59]),
         "start": 2.0, "end": 4.0},
    ]
    g = render.layout_filter(
        {"mode": "talk", "resolved": {"mode": "talk", "talk_version": T.VERSION, "parts": parts}}, 640
    )
    out = tmp_path / "out.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-i", str(src), "-filter_complex", g, "-map", "[v]", "-pix_fmt",
                    "yuv420p", str(out)], check=True)
    st = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_frames", "-show_entries",
         "stream=width,height,nb_read_frames", "-of", "json", str(out)],
        capture_output=True, text=True, check=True).stdout)["streams"][0]
    assert (st["width"], st["height"]) == (360, 640) and int(st["nb_read_frames"]) == 120


def test_the_analysis_frames_are_read_on_the_worker_budget_without_a_window(monkeypatch):
    np = pytest.importorskip("numpy")
    from live_clipper import proc
    from live_clipper import render as R

    seen = {}

    def run(cmd, **kw):
        seen.update(cmd=cmd, kw=kw)
        return subprocess.CompletedProcess(cmd, 0, stdout=bytes(320 * 180 * 3 * 2))

    monkeypatch.setattr(subprocess, "run", run)
    F, times = T.read_frames("x.ts", 1.0, 0.5, 1920, 1080)
    cmd = seen["cmd"]
    assert F.shape == (2, 180, 320, 3) and F.dtype == np.uint8 and times == [0.125, 0.375]
    assert cmd[cmd.index("-i") - len(R.INPUT_THREADS) : cmd.index("-i")] == list(R.INPUT_THREADS)
    assert cmd[-3:] == ["-threads", "1", "-"]  # one thread for the raw frames too
    assert all(seen["kw"].get(k) == v for k, v in proc.BACKGROUND.items()) and seen["kw"]["check"] is True
