"""Automatic framing (live_clipper.framing): the decision from synthetic frames, the private "fill" render
checked with pixel samples at preview and final size, full-window frame coverage, the HTTP flow, and that
nothing a sender reads changes. Synthetic media only."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import time

import numpy as np
import pytest
from fastapi.testclient import TestClient

from live_clipper import framing, maintenance, presets, render
from live_clipper.edit_service import EditService
from live_clipper.paths import get_paths
from live_clipper.server import create_app, ensure_token
from live_clipper.services import build_context
from tests.edit_util import make_engine, needs_ffmpeg, source_clip

W, H = 640, 360
CAM = (0, 120, 180, 180)  # x, y, w, h of the synthetic camera inset (2 px white border)


def frames_with_camera(n=16, cam=CAM, change_at=None, cam2=None, seed=1):
    """Moving 'game' noise everywhere, a bordered camera inset whose inside also changes."""
    rng = np.random.default_rng(seed)
    out = []
    for i in range(n):
        f = rng.integers(0, 255, (H, W, 3), dtype=np.uint8)
        x, y, w, h = cam2 if change_at is not None and i >= change_at else cam
        f[y : y + h, x : x + w] = 40 + (i * 7) % 60  # the room behind the streamer
        f[y : y + h, x : x + 2] = f[y : y + h, x + w - 2 : x + w] = 255  # border
        f[y : y + 2, x : x + w] = f[y + h - 2 : y + h, x : x + w] = 255
        out.append(f)
    return np.stack(out)


def face_in(cam, change_at=None, cam2=None):
    """A fake face detector: one face in the middle of the camera inset (normalised)."""
    calls = {"i": 0}

    def detect(_frame):
        i = calls["i"]
        calls["i"] += 1
        x, y, w, h = cam2 if change_at is not None and i >= change_at else cam
        fw, fh = w * 0.3, h * 0.35
        return [
            {
                "x": (x + w / 2 - fw / 2) / W,
                "y": (y + h / 2 - fh / 2) / H,
                "w": fw / W,
                "h": fh / H,
                "score": 0.9,
            }
        ]

    return detect


def test_a_bordered_camera_gives_a_filled_layout_clear_of_it():
    d = framing.analyze(frames_with_camera(), 1920, 1080, detect=face_in(CAM))
    assert d["status"] == "automatic", d
    x, y, w, h = d["camera"]["inset"]
    assert x < 0.01 and abs(w - 180 / W) < 0.02 and abs(y - 120 / H) < 0.02 and abs(h - 180 / H) < 0.02
    assert d["layout"]["mode"] == "fill"
    gx, _, gw, _ = d["layout"]["game"]
    assert gx >= x + w and "right of the stream's camera" in d["game"]["note"]
    assert abs(gw - 1080 * 1080 / (1920 * 0.67) / 1920) < 0.01  # the game panel is filled
    cx, cy, cw, ch = d["layout"]["camera"]
    assert x <= cx and cx + cw <= x + w + 1e-3 and y <= cy and cy + ch <= y + h + 1e-3  # inside the camera


def test_a_camera_on_the_right_moves_the_crop_left():
    cam = (W - 180, 120, 180, 180)
    d = framing.analyze(frames_with_camera(cam=cam), 1920, 1080, detect=face_in(cam))
    assert d["status"] == "automatic" and "left of the stream's camera" in d["game"]["note"]
    assert d["game"]["framing_percent"] < 50


def test_a_second_border_further_out_is_reported_and_kept_clear_of():
    F = frames_with_camera()
    F[:, 120:300, 200:203] = 255  # an outer frame 20 px right of the camera
    d = framing.analyze(F, 1920, 1080, detect=face_in(CAM))
    assert d["status"] == "review" and "second border" in " ".join(d["uncertain"])
    assert d["camera"]["outer"][2] > d["camera"]["inset"][2]
    assert d["layout"]["game"][0] >= d["camera"]["outer"][0] + d["camera"]["outer"][2]


@pytest.mark.parametrize("case", ["no face", "camera moves", "too large"])
def test_unusable_cameras_keep_the_whole_frame_need_review_and_hide_nothing(case):
    if case == "no face":
        F, det = frames_with_camera(), (lambda _f: [])
    elif case == "camera moves":
        cam2 = (W - 180, 120, 180, 180)
        F, det = frames_with_camera(change_at=8, cam2=cam2), face_in(CAM, change_at=8, cam2=cam2)
    else:
        big = (0, 20, 500, 320)
        F, det = frames_with_camera(cam=big), face_in(big)
    d = framing.analyze(F, 1920, 1080, detect=det)
    assert d["status"] == "review" and d["layout"] == {"mode": "fit"} and d["game"] is None
    assert d["fallbacks"]


def test_fill_is_only_built_for_private_renders():
    L = {
        "mode": "fill",
        "camera": [0.0, 0.3, 0.2, 0.3],
        "game": [0.3, 0.0, 0.47, 1.0],
        "hide": None,
        "facecam_frac": 0.33,
        "source": [1920, 1080],
    }
    private = render.layout_filter(L, 1280, private=True)
    assert "vstack" in private and "boxblur" not in private and "crop=iw*0.47" in private
    normal = render.layout_filter(L, 1280)  # a final: never the fill layout
    assert "vstack" not in normal and "boxblur" in normal
    cards = render.layout_filter(L, 1280, private=True, title_file=["hook_ena_1_2.txt", "hook_enb_1_2.txt"])
    assert cards.count("drawtext=textfile=hook_en") == 2 and "boxcolor=white" in cards
    with pytest.raises(ValueError):
        render.layout_filter(L, 1280, private=True, title_file=["../x.txt"])
    # whole-frame fallback: the cards sit in the empty band above the picture, not across the game
    fit = render.layout_filter(
        {"mode": "fit"}, 1280, private=True, title_file=["hook_ena_1_2.txt", "hook_enb_1_2.txt"]
    )
    ys = [int(m) for m in re.findall(r"drawtext=textfile=hook_[^;]*?:y=(\d+):", fit)]
    band = (1280 - 720 * 9 / 16) / 2 + render.DEFAULT_LAYOUT["dy"] * 1280
    assert all(y + int(1280 * 0.032 * 1.6) <= band for y in ys), (ys, band)


def _ff(*args):
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True, timeout=120)


def _pixel(path, t, x, y):
    raw = subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-ss",
            str(t),
            "-i",
            str(path),
            "-frames:v",
            "1",
            "-vf",
            f"crop=2:2:{x // 2 * 2}:{y // 2 * 2}",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-",
        ],
        capture_output=True,
        check=True,
    ).stdout
    return tuple(raw[:3])


@needs_ffmpeg
@pytest.mark.parametrize("out_h", [1280, 1920])
def test_the_private_render_is_filled_at_both_sizes(tmp_path, out_h):
    src = tmp_path / "src.mp4"
    # 1280x720: blue game, a green column in the middle, a red camera box on the left
    _ff(
        "-f",
        "lavfi",
        "-i",
        "color=c=0x0000ff:s=1280x720:r=30:d=2",
        "-vf",
        "drawbox=x=600:y=0:w=80:h=720:color=0x00ff00:t=fill,drawbox=x=0:y=240:w=320:h=240:color=0xff0000:t=fill",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv444p",
        "-qp",
        "0",
        str(src),
    )
    L = {
        "mode": "fill",
        "camera": [0.0, 240 / 720, 0.25, 240 / 720],
        "game": [0.3, 0.0, 0.4, 1.0],
        "hide": None,
        "facecam_frac": 0.33,
        "source": [1280, 720],
    }
    for private, name in ((True, "fill.mp4"), (False, "final.mp4")):
        _ff(
            "-i",
            str(src),
            "-filter_complex",
            render.layout_filter(L, out_h, private=private),
            "-map",
            "[v]",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-qp",
            "0",
            "-pix_fmt",
            "yuv444p",
            str(tmp_path / name),
        )
    w = render.size_for(out_h)[0]
    fh = round(out_h * 0.33 / 2) * 2
    top = _pixel(tmp_path / "fill.mp4", 1, w // 2, fh // 2)
    assert top[0] > 200 and top[1] < 60 and top[2] < 60  # camera panel: the red box
    mid = _pixel(tmp_path / "fill.mp4", 1, w // 2, fh + (out_h - fh) // 2)
    assert mid[1] > 200 and mid[0] < 60  # game panel centre: the green column
    edge = _pixel(tmp_path / "fill.mp4", 1, 4, out_h - 10)
    assert edge[2] > 200 and edge[0] < 60 and edge[1] < 60  # filled to the edge: blue, not blur
    plain = _pixel(tmp_path / "final.mp4", 1, w // 2, fh // 2)
    assert not (plain[0] > 200 and plain[1] < 60)  # a normal render ignores fill


@needs_ffmpeg
def test_frames_cover_the_whole_window_and_a_short_read_is_refused(tmp_path):
    src = tmp_path / "late.mp4"
    # grey for 16 s, then white: a late scene change must be among the sampled frames
    _ff(
        "-f",
        "lavfi",
        "-i",
        "color=c=0x808080:s=320x180:r=30:d=16",
        "-f",
        "lavfi",
        "-i",
        "color=c=0xffffff:s=320x180:r=30:d=4",
        "-filter_complex",
        "[0:v][1:v]concat=n=2:v=1[v]",
        "-map",
        "[v]",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        str(src),
    )
    F, times = asyncio.run(framing.frames(src, 0.0, 20.0, 320, 180, n=24))
    assert len(F) >= 23 and times[0] < 1.0 and times[-1] > 19.0
    assert F[-1].mean() > 230 and F[0].mean() < 150
    with pytest.raises(RuntimeError):  # asks past the end: missing tail
        asyncio.run(framing.frames(src, 0.0, 30.0, 320, 180, n=24))


def test_cleanup_owns_the_framing_files_only():
    for name in ("decision.json", "decision.json.tmp", "preview.mp4", "full.mp4", "preview.123.456.part.mp4"):
        assert maintenance.own_name(f"framing/{name}"), name
    for name in ("framing/notes.txt", "framing/sub/preview.mp4", "framing/preview.part.mp4"):
        assert not maintenance.own_name(name), name


def test_the_preset_switch_is_off_by_default_and_fill_is_not_an_edit_layout():
    v = presets.validate({})
    assert v["framing"] == {"auto_preview": False, "posting": False, "headline_s": 5.0}
    assert presets.validate({"framing": {"auto_preview": True}})["framing"]["auto_preview"] is True
    from live_clipper.postprocess import LAYOUT_MODES

    assert "fill" not in LAYOUT_MODES


def test_auto_preview_starts_only_when_the_preset_asks(monkeypatch):
    started = []
    monkeypatch.setattr(framing, "start", lambda eng, cid, size="preview": started.append((cid, size)))

    class Eng:
        def __init__(self, on):
            self.settings = type("S", (), {"values": {"framing": {"auto_preview": on}}})()

    framing.maybe_auto(Eng(False), 7)
    framing.maybe_auto(Eng(True), 8)
    assert started == [(8, "preview")]


@pytest.fixture
def api():
    svc = EditService()
    paths = get_paths()
    ctx = build_context(paths, port=8765, token=ensure_token(paths, regenerate=True))
    ctx.services = [svc]
    with TestClient(
        create_app(ctx), base_url="http://127.0.0.1:8765", headers={"Authorization": f"Bearer {ctx.token}"}
    ) as c:
        yield c, svc.engine


def _wait(c, cid, timeout=90):
    end = time.time() + timeout
    while time.time() < end:
        s = c.get(f"/api/clips/{cid}/framing").json()
        if s["state"] != "running":
            return s
        time.sleep(0.2)
    raise AssertionError("framing did not finish")


@needs_ffmpeg
def test_a_framing_preview_is_private_and_leaves_the_clip_alone(api):
    c, eng = api
    cid, d = source_clip(eng, seconds=4, size="1280x720")
    before = eng.store.clip(cid)
    assert c.get(f"/api/clips/{cid}/framing").json()["state"] == "none"
    assert c.post(f"/api/clips/{cid}/framing", json={"size": "huge"}).status_code == 400
    r = c.post(f"/api/clips/{cid}/framing", json={"size": "preview"})
    assert r.status_code == 200, r.text
    s = _wait(c, cid)
    assert s["state"] == "ready", s
    assert s["decision"]["status"] == "review" and s["decision"]["layout"] == {"mode": "fit"}  # no face here
    assert s["posting_layout"]["mode"]  # what posting still uses is shown
    assert (d / "framing" / "preview.mp4").is_file() and (d / "framing" / "decision.json").is_file()
    assert not any(p.name.startswith("hook_") for p in d.iterdir())  # headline files cleaned up
    m = c.get(s["outputs"]["preview"]["url"])
    assert m.status_code == 200 and m.headers["cache-control"] == "no-store"
    assert c.get(f"/api/clips/{cid}/framing/media/..%2Fsource.ts").status_code in (404, 422)
    after = eng.store.clip(cid)
    for k in ("files", "layout", "captions", "status", "trigger"):  # nothing a sender reads changed
        assert after[k] == before[k], k
    assert "framing" not in json.dumps({k: after[k] for k in ("files", "layout", "trigger")})
    # a changed source makes the preview out of date
    os.utime(d / "source.ts", ns=(time.time_ns(), time.time_ns() + 5_000_000_000))
    assert c.get(f"/api/clips/{cid}/framing").json()["state"] == "stale"
    assert c.get(s["outputs"]["preview"]["url"]).status_code == 404  # an out-of-date output is not served
    (d / "framing" / "full.mp4").write_bytes(b"not tracked")
    assert c.get(f"/api/clips/{cid}/framing/media/full").status_code == 404  # nor an untracked file
    # a fresh preview, then the clip is removed while its bytes are still on disk: nothing is served
    assert c.post(f"/api/clips/{cid}/framing", json={"size": "preview"}).status_code == 200
    s = _wait(c, cid)
    assert c.get(s["outputs"]["preview"]["url"]).status_code == 200
    eng.store.update("clips", cid, status="expired")
    assert c.get(s["outputs"]["preview"]["url"]).status_code == 404


@needs_ffmpeg
def test_a_removed_clip_folder_is_never_recreated(api):
    _, eng = api
    cid, d = source_clip(eng, seconds=3)
    shutil.rmtree(d)
    assert asyncio.run(framing.make(eng.for_clip(cid), cid, "preview")) == {}
    assert not d.exists()


def test_a_still_line_inside_the_streamers_room_is_not_taken_for_the_border():
    F = frames_with_camera()
    F[:, 130:290, 120:123] = 250  # a shelf edge inside the camera: persistent, the room around it still
    d = framing.analyze(F, 1920, 1080, detect=face_in((0, 120, 180, 180)))
    assert d["status"] == "automatic", d
    assert abs(d["camera"]["inset"][2] - 180 / W) < 0.02  # the real border at 180 px, not the shelf at 120


def test_still_gameplay_keeps_the_whole_frame_and_asks_for_review():
    F = frames_with_camera()
    F[:, :, 180:] = F[0, :, 180:]  # a menu or paused game: nothing beyond the camera moves
    d = framing.analyze(F, 1920, 1080, detect=face_in(CAM))
    assert d["status"] == "review" and d["layout"] == {"mode": "fit"}


@pytest.mark.parametrize("first", ["framing", "parent"])
def test_a_framing_job_never_displaces_the_clips_own_task(monkeypatch, first):
    eng = make_engine()
    gates = {}

    async def fake_run(engine, cid, size):
        await gates["framing"].wait()

    monkeypatch.setattr(framing, "_run", fake_run)

    async def main():
        gates["framing"], gates["parent"] = asyncio.Event(), asyncio.Event()

        async def parent():
            await gates["parent"].wait()

        eng.spawn(5, parent())
        framing.start(eng, 5, "preview")
        await asyncio.sleep(0)
        assert eng.busy(5) and 5 in eng.clip_tasks and 5 in eng.framing_tasks
        gates[first].set()
        await asyncio.sleep(0.05)
        assert eng.busy(5), "the other task is still running"
        gates["parent" if first == "framing" else "framing"].set()
        await asyncio.sleep(0.05)
        assert not eng.busy(5) and 5 not in eng.clip_tasks and 5 not in eng.framing_tasks

    asyncio.run(main())


def test_shutdown_cancels_framing_jobs(monkeypatch):
    svc = EditService()
    svc.engine = make_engine()

    async def fake_run(engine, cid, size):
        await asyncio.Event().wait()

    monkeypatch.setattr(framing, "_run", fake_run)

    async def main():
        t = framing.start(svc.engine, 9, "preview")
        await asyncio.sleep(0)
        assert 9 in svc.status()["rendering"]
        await svc.stop()
        await asyncio.sleep(0)
        assert t.cancelled()

    asyncio.run(main())


# ---- automatic framing for POSTED gaming clips (preset framing.posting) ----


def _decision():
    d = framing.analyze(frames_with_camera(), 1280, 720, detect=face_in(CAM))
    assert d["status"] == "automatic"
    return d


def _qualify(eng, cid):
    from live_clipper import editorial

    c = eng.store.clip(cid)
    v = {
        "state": "qualified",
        "kind": "gameplay",
        "reason": "synthetic",
        "version": editorial.VERSION,
        "window": editorial.window_of(c),
    }
    eng.store.merge_json("clips", cid, "trigger", {"editorial": v})


def test_new_clips_record_posting_framing_only_when_the_preset_has_it():
    off = presets.EditSettings(presets.validate({}), models_dir=".")
    on = presets.EditSettings(presets.validate({"framing": {"posting": True}}), models_dir=".")
    assert "framing_posting" not in off.new_clip_layout(None)
    assert on.new_clip_layout(None).get("framing_posting") is True
    assert "framing_posting" not in on.new_clip_layout({"mode": "split", "facecam": [0, 0, 0.2, 0.3]})


@needs_ffmpeg
def test_the_posting_decision_holds_every_gate(monkeypatch):
    eng = make_engine()
    cid, d = source_clip(eng, seconds=3, size="1280x720", layout={"mode": "auto", "framing_posting": True})
    src = d / "source.ts"
    info = {"w": 1280, "h": 720}
    run = lambda c: asyncio.run(framing.posting_decision(eng, c, src, info))  # noqa: E731
    # never asked for
    eng.store.update("clips", cid, layout={"mode": "auto"})
    assert run(eng.store.clip(cid)) == (None, None)
    eng.store.update("clips", cid, layout={"mode": "auto", "framing_posting": True})
    # the gameplay check has not qualified this cut
    dec, why = run(eng.store.clip(cid))
    assert dec is None and "gameplay check" in why
    _qualify(eng, cid)
    good = _decision()
    monkeypatch.setattr(framing, "analyze", lambda F, w, h: good)
    dec, why = run(eng.store.clip(cid))
    assert dec and dec["layout"]["mode"] == "fill" and why is None
    # an uncertain decision, or a failed analysis, keeps the standard layout with the reason
    monkeypatch.setattr(framing, "analyze", lambda F, w, h: {**good, "status": "review", "uncertain": ["x"]})
    dec, why = run(eng.store.clip(cid))
    assert dec is None and "not used" in why
    monkeypatch.setattr(framing, "analyze", lambda F, w, h: (_ for _ in ()).throw(RuntimeError("boom")))
    dec, why = run(eng.store.clip(cid))
    assert dec is None and "could not finish" in why
    # a clip already decided with the standard layout is never switched over
    eng.store.update(
        "clips", cid, layout={"mode": "auto", "framing_posting": True, "resolved": {"mode": "split"}}
    )
    assert run(eng.store.clip(cid)) == (None, None)
    # a trim makes the gameplay verdict stale: no framing until it is checked again
    eng.store.update("clips", cid, layout={"mode": "auto", "framing_posting": True})
    eng.store.merge_json("clips", cid, "files", {"trim_in": 0.5})
    dec, why = run(eng.store.clip(cid))
    assert dec is None and "gameplay check" in why


def test_finals_render_fill_only_as_the_clips_own_framing_decision():
    dec = _decision()
    resolved = render.resolve_framing({"mode": "auto", "framing_posting": True}, dec, window={"w": 1})
    assert render.framing_decided(resolved) and render.snapshot(resolved)["mode"] == "fill"
    assert "vstack" in render.layout_filter(resolved, 1920) and "boxblur" not in render.layout_filter(
        resolved, 1920
    )
    raw = {"mode": "fill", **{k: dec["layout"][k] for k in ("camera", "game")}}
    assert not render.framing_decided(raw) and render.snapshot(raw)["mode"] == "fit"
    assert "boxblur" in render.layout_filter(raw, 1920)  # a raw fill layout renders as the whole frame


@needs_ffmpeg
def test_a_decided_framing_reaches_both_finals_and_is_decided_once(monkeypatch):
    from live_clipper import facecam, postprocess

    eng = make_engine()
    cid, d = source_clip(eng, seconds=3, size="1280x720", layout={"mode": "auto", "framing_posting": True})
    _qualify(eng, cid)
    calls = []

    async def decide(engine, clip, src, info):
        calls.append(clip["id"])
        return _decision(), None

    async def no_detect(*a, **k):
        raise AssertionError("standard detection must not run when the framing decided")

    monkeypatch.setattr(framing, "posting_decision", decide)
    monkeypatch.setattr(facecam, "detect_async", no_detect)
    view = eng.for_clip(cid)
    for lang in ("en", "es"):
        clip = eng.store.clip(cid)
        rc, err = asyncio.run(
            postprocess.render_video(view, clip, d / f"final_{lang}.mp4", height=640, lang=None)
        )
        assert rc == 0, err
    assert calls == [cid]  # the second language reuses the stored decision
    lay = eng.store.clip(cid)["layout"]
    assert lay["resolved"]["mode"] == "fill" and render.framing_decided(lay)
    assert not any(p.name.startswith("hook_") for p in d.iterdir())


@needs_ffmpeg
def test_a_clip_cut_before_the_switch_keeps_the_standard_layout(monkeypatch):
    from live_clipper import facecam, postprocess

    eng = make_engine()
    cid, d = source_clip(eng, seconds=3, size="1280x720", layout={"mode": "auto"})  # no framing_posting
    _qualify(eng, cid)

    async def must_not(*a, **k):
        raise AssertionError("framing must not run for a clip cut before the switch")

    async def detect(*a, **k):
        return {"facecam": None, "reason": "synthetic: no camera", "source": [1280, 720]}

    monkeypatch.setattr(framing, "frames", must_not)
    monkeypatch.setattr(facecam, "detect_async", detect)
    rc, err = asyncio.run(
        postprocess.render_video(eng.for_clip(cid), eng.store.clip(cid), d / "final_en.mp4", height=640)
    )
    assert rc == 0, err
    lay = eng.store.clip(cid)["layout"]
    assert lay["resolved"]["mode"] == "fit" and "framing_skipped" not in lay["resolved"]


@needs_ffmpeg
@pytest.mark.parametrize("duration", [2.8, 0])
def test_a_framed_final_shows_the_headline_for_5_s_only_when_the_title_is_on(monkeypatch, duration):
    from live_clipper import postprocess

    eng = make_engine()
    cid, d = source_clip(
        eng,
        seconds=3,
        size="1280x720",
        layout={"mode": "auto", "framing_posting": True},
        overrides={"encode": {"x264_preset": "ultrafast"}, "title": {"duration_s": duration}},
    )
    _qualify(eng, cid)

    async def decide(engine, clip, src, info):
        return _decision(), None

    monkeypatch.setattr(framing, "posting_decision", decide)
    out = d / "final_en.mp4"
    rc, err = asyncio.run(
        postprocess.render_video(
            eng.for_clip(cid), eng.store.clip(cid), out, height=640, title="A synthetic headline"
        )
    )
    assert rc == 0, err
    fh = round(640 * 0.33 / 2) * 2
    card = _pixel(out, 1.0, render.size_for(640)[0] // 2, fh + int(640 * 0.012) + int(640 * 0.032) // 2)
    white = all(v > 235 for v in card)
    assert white is (duration > 0), card  # on: the white card under the seam; off: none


def test_the_page_reports_what_each_finished_video_actually_used(tmp_path):
    eng = make_engine()
    from tests.edit_util import make_clip

    cid = make_clip(eng, layout={"mode": "auto", "framing_posting": True})
    d = eng.clip_dir(cid)
    (d / "final_en.mp4").write_bytes(b"x")
    dec = render.resolve_framing({"mode": "auto"}, _decision(), window={"w": 1})
    eng.store.merge_json(
        "clips",
        cid,
        "files",
        {
            "final": {"en": "final_en.mp4", "es": "final_es.mp4"},
            "final_version": {"en": 1, "es": 1},
            "final_layout": {
                "en": {"1": render.snapshot(dec)},
                "es": {"1": render.snapshot({"mode": "fit"})},
            },
        },
    )
    s = framing.state(eng, eng.store.clip(cid))
    assert s["finals"] == {"en": {"mode": "fill", "framing_skipped": None}}  # es has no file: not reported
    assert s["posting_layout"]["asked"] is True
