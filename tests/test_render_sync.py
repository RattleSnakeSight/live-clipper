"""A final cut from an MPEG-TS recording starts exactly at trim_in: video and audio together, and the
burned-in subtitles on the clip's own clock. An input seek in a .ts lands on the next keyframe, which made the
video start up to ~2 s after the audio on real clips."""
import asyncio
import json
import subprocess
from pathlib import Path

import pytest

from live_clipper import postprocess
from tests.edit_util import ff, make_clip, make_engine, needs_ffmpeg

ASS = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, \
Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, \
MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,400,&H00FFFFFF,&H00FFFFFF,&H00FFFFFF,&H00FFFFFF,0,0,0,0,100,100,0,0,3,40,0,5,0,0,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,WWWW
"""


def mean(path, t, box=None):
    """Mean grey level of the frame at t (optionally of a crop x:y:w:h)."""
    vf = ["-vf", f"crop={box}"] if box else []
    raw = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-ss", str(t), "-i", str(path),
                          *vf, "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "gray", "-"],
                         capture_output=True, check=True).stdout
    return sum(raw) / max(1, len(raw))


def grey(path, t):
    raw = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-ss", str(t), "-i", str(path),
                          "-frames:v", "1", "-vf", "scale=270:480", "-f", "rawvideo", "-pix_fmt", "gray",
                          "-"],
                         capture_output=True, check=True).stdout
    return raw


def differ(a, b) -> float:
    return sum(abs(x - y) for x, y in zip(a, b, strict=True)) / max(1, len(a))


def render(captioned: bool):
    """A 4 s final cut at 2 s from an 8 s .ts (keyframes every 5 s; white at 3-4 s of the recording)."""
    eng = make_engine()
    cid = make_clip(eng, layout={"mode": "fit"})
    d = eng.clip_dir(cid)
    ff("-f", "lavfi", "-i", "color=c=0x303030:s=640x360:r=30:d=8", "-f", "lavfi", "-i", "sine=f=440:d=8",
       "-vf", "drawbox=x=0:y=0:w=640:h=360:color=white:t=fill:enable='between(t,3,4)'",
       "-c:v", "libx264", "-preset", "ultrafast", "-g", "150", "-keyint_min", "150", "-sc_threshold", "0",
       "-c:a", "aac", "-f", "mpegts", str(d / "source.ts"))
    caps = {"status": "ready"}
    if captioned:
        (d / "captions").mkdir()
        (d / "captions" / "en.ass").write_text(ASS, encoding="utf-8")
        caps["ass"] = "captions/en.ass"
    eng.store.update("clips", cid, files={"source": "source.ts", "trim_in": 2.0, "duration": 4.0},
                     captions={"en": caps})
    asyncio.run(postprocess.render_final(eng.for_clip(cid), cid, "en", notify=False))
    out = d / "final_en.mp4"
    assert out.is_file(), eng.store.clip(cid)["captions"]["en"]
    return out


@needs_ffmpeg
def test_a_ts_final_starts_at_trim_in_with_video_audio_and_subtitles_together():
    out, plain = render(True), render(False)
    assert postprocess.av_gap(out) < 0.05  # video and audio start together
    probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                            "stream=start_time", "-of", "csv=p=0", str(out)], capture_output=True, text=True)
    assert float(probe.stdout.strip()) < 0.05  # the first frame is the frame at trim_in
    # the picture's clock: the recording's white second (3-4 s) is clip time 1-2 s
    assert mean(plain, 0.5) < mean(plain, 1.5) - 60 and mean(plain, 2.5) < mean(plain, 1.5) - 60
    # the subtitles' clock: the same frame with and without the caption differs only while it is shown (1-2 s)
    shown = [differ(grey(out, t), grey(plain, t)) for t in (0.5, 1.5, 2.5)]
    assert shown[0] < 0.1 and shown[2] < 0.1 and shown[1] > 0.5, shown  # white text on the white second


def test_a_large_gap_is_reported(monkeypatch, tmp_path):
    class P:
        returncode = 0
        stderr = ""
        stdout = '{"streams": [{"codec_type": "video", "start_time": "1.933"}, ' \
                 '{"codec_type": "audio", "start_time": "0.0"}]}'

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: P())
    assert abs(postprocess.av_gap(tmp_path / "x.mp4") - 1.933) < 1e-6
    assert postprocess.av_gap(tmp_path / "x.mp4") > postprocess.SYNC_TOLERANCE_S


VIDEO = {"codec_type": "video", "start_time": "0.000000"}
AUDIO = {"codec_type": "audio", "start_time": "0.000000"}


@pytest.mark.parametrize("streams", [
    [], None, [None], [VIDEO], [AUDIO], [VIDEO, {"codec_type": "audio"}],
    *[[VIDEO, {**AUDIO, "start_time": bad}] for bad in (None, "", "N/A", True, "nan", "-inf", [], {})],
    [{**VIDEO, "start_time": "Infinity"}, AUDIO],
])
def test_missing_or_bad_stream_starts_are_unknown(monkeypatch, streams):
    probe = subprocess.CompletedProcess([], 0, json.dumps({"streams": streams}))
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: probe)
    assert postprocess.av_gap("final.mp4") is None


@pytest.mark.parametrize("source", [[], [VIDEO, AUDIO], [VIDEO, {"codec_type": None}]])
def test_no_audio_label_is_insufficient_without_a_verified_video_only_source(monkeypatch, source):
    def probe(args, **kwargs):
        streams = source if args[-1] == "source.ts" else [VIDEO]
        return subprocess.CompletedProcess([], 0, json.dumps({"streams": streams}))

    monkeypatch.setattr(subprocess, "run", probe)
    assert postprocess.av_gap("final.mp4", silent_source=Path("source.ts")) is None


@pytest.mark.parametrize("failure", ["timeout", "exit", "stderr", "json", "missing_audio", "skew"])
def test_failed_sync_check_preserves_previous_final_until_verified_retry(monkeypatch, failure):
    from live_clipper import facecam

    eng = make_engine()
    cid = make_clip(eng, layout={"mode": "fit"})
    d = eng.clip_dir(cid)
    out = d / "final_en.mp4"
    out.write_bytes(b"previous")
    files = {"source": "source.ts", "trim_in": 0.0, "duration": 2.0,
             "final": {"en": out.name}, "final_version": {"en": 1}}
    eng.store.update("clips", cid, files=files, captions={"en": {"status": "ready", "title": "Test"}})

    async def encode(args, cwd):
        Path(args[-1]).write_bytes(b"replacement")
        return 0, ""

    def probe(*args, **kwargs):
        if failure == "timeout":
            raise subprocess.TimeoutExpired("ffprobe", 30)
        streams = [VIDEO, AUDIO]
        if failure == "missing_audio":
            streams = [VIDEO]
        if failure == "skew":
            streams = [{**VIDEO, "start_time": "0.955"}, AUDIO]
        stdout = "{" if failure == "json" else json.dumps({"streams": streams})
        return subprocess.CompletedProcess([], int(failure == "exit"), stdout,
                                           "invalid data" if failure == "stderr" else "")

    monkeypatch.setattr(facecam, "probe", lambda path: None)
    monkeypatch.setattr(postprocess, "run_ffmpeg", encode)
    monkeypatch.setattr(subprocess, "run", probe)
    asyncio.run(postprocess.render_final(eng.for_clip(cid), cid, "en", notify=False))
    clip = eng.store.clip(cid)
    cap = clip["captions"]["en"]
    assert cap["final_status"] == "failed" and cap["final_failed_at"]
    assert ("apart" if failure == "skew" else "verify") in cap["final_error"]
    assert clip["files"] == files and out.read_bytes() == b"previous"
    assert not list(d.glob("*.part.mp4")) and not list(d.glob("hook_*.txt"))

    failure = None
    asyncio.run(postprocess.render_final(eng.for_clip(cid), cid, "en", notify=False))
    clip = eng.store.clip(cid)
    cap = clip["captions"]["en"]
    assert cap["final_status"] == "ready" and "final_error" not in cap and "final_failed_at" not in cap
    assert clip["files"]["final_version"]["en"] == 2 and out.read_bytes() == b"replacement"


@needs_ffmpeg
def test_only_a_known_no_audio_draft_can_request_a_video_only_final():
    eng = make_engine()
    cid = make_clip(eng, layout={"mode": "fit"})
    d = eng.clip_dir(cid)
    ff("-f", "lavfi", "-i", "color=s=320x180:d=2", "-an", "-c:v", "libx264", str(d / "source.ts"))
    eng.store.update("clips", cid, files={"source": "source.ts", "trim_in": 0.0, "duration": 1.0},
                     captions={"en": {"status": "no_speech"}})
    asyncio.run(postprocess.render_final(eng.for_clip(cid), cid, "en", notify=False))
    out = d / "final_en.mp4"
    assert not out.exists()
    asyncio.run(postprocess.post_cut(eng.for_clip(cid), cid))
    assert eng.store.clip(cid)["captions"]["en"]["status"] == "no_audio"
    asyncio.run(postprocess.render_final(eng.for_clip(cid), cid, "en", notify=False))
    assert out.exists() and eng.store.clip(cid)["captions"]["en"]["final_status"] == "ready"
    assert postprocess.av_gap(out) is None
