"""Thread limits on synthetic media only. No models or capture processes are needed."""

import asyncio
import os
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

from live_clipper import clipper, postprocess, render
from live_clipper.buffer import BufferManager
from live_clipper.captions import asr


@pytest.mark.parametrize(("cpus", "filters", "encoder", "speech"), [
    (None, 1, 1, 1), (1, 1, 1, 1), (4, 1, 1, 1), (8, 1, 2, 2), (12, 2, 3, 3),
    (16, 2, 3, 4), (64, 2, 3, 4),
])
def test_render_and_cpu_caption_budgets(monkeypatch, tmp_path, cpus, filters, encoder, speech):
    monkeypatch.setattr(os, "cpu_count", lambda: cpus)
    source = ["-ss", "0.5", "-i", "source.mp4", "-filter_complex", "[0:v]null[v]", "-map", "[v]"]
    output = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "final.mp4"]
    assert render.thread_limited_args(source + output) == [
        "-threads", "1", "-filter_threads", "1", "-filter_complex_threads", str(filters),
        *source, "-threads:v", str(encoder), *output,
    ]
    audio = ["-i", "source.ts", "-vn", "-ac", "1", "-ar", "16000", "audio.wav"]
    assert render.thread_limited_args(audio) == ["-threads", "1", "-filter_threads", "1", *audio]

    monkeypatch.setitem(sys.modules, "ctranslate2", SimpleNamespace(get_cuda_device_count=lambda: 0))
    settings = SimpleNamespace(whisper_model="small", whisper_device="auto", asr_threads=63,
                               models_dir=tmp_path)
    tr, mt = postprocess._get_captioner(SimpleNamespace(captioner=None, settings=settings))
    assert (tr.device, tr.threads, mt.threads) == ("cpu", speech, speech)
    assert settings.asr_threads == 63
    assert asr.Transcriber(device="cpu", threads=1).threads == 1


def test_cpu_limit_follows_the_resolved_device(monkeypatch):
    monkeypatch.setattr(os, "cpu_count", lambda: 16)
    monkeypatch.setitem(sys.modules, "ctranslate2", SimpleNamespace(get_cuda_device_count=lambda: 0))
    fallback = asr.Transcriber(device="cuda", threads=15, compute_type="float16")
    assert (fallback.device, fallback.compute_type, fallback.threads) == ("cpu", "int8", 4)
    monkeypatch.setitem(sys.modules, "ctranslate2", SimpleNamespace(get_cuda_device_count=lambda: 1))
    gpu = asr.Transcriber(device="auto", threads=15)
    assert (gpu.device, gpu.compute_type, gpu.threads) == ("cuda", "float16", 15)


@pytest.fixture
def segment(tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("needs FFmpeg")
    segment = tmp_path / "segment.ts"
    subprocess.run([
        "ffmpeg", "-loglevel", "error", "-filter_threads", "1",
        "-f", "lavfi", "-i", "testsrc2=s=320x180:r=12:d=1.5",
        "-f", "lavfi", "-i", "sine=f=440:d=1.5", "-c:v", "libx264", "-threads:v", "1",
        "-preset", "ultrafast", "-c:a", "aac", str(segment),
    ], check=True, timeout=20)
    return segment


@pytest.mark.skipif(not shutil.which("ffprobe"), reason="needs ffprobe")
def test_preview_and_final_scope_threads_to_the_correct_streams(tmp_path, monkeypatch, segment):
    buffers = BufferManager(tmp_path, 60, 1 << 24)
    buffers.index(1).add(str(segment), 0, 1.5, 1.5, segment.stat().st_size)
    commands = []
    spawn = asyncio.create_subprocess_exec

    async def record(*cmd, **kwargs):
        commands.append(cmd)
        return await spawn(*cmd, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", record)
    layout = {"mode": "fit"}
    cut = asyncio.run(clipper.cut_clip(buffers, 1, 1, 0, 1, tmp_path, layout=layout, out_h=480,
                                       preset="ultrafast", crf=24, segment_timeout=1))
    assert cut.ok, cut.error
    assert (tmp_path / "source.ts").read_bytes() == segment.read_bytes()
    assert len(asr.load_audio(tmp_path / "audio.wav")) > 14000
    settings = SimpleNamespace(x264_preset="veryfast", output_fps=12, render_crf=20)
    engine = SimpleNamespace(settings=settings, clip_dir=lambda cid: tmp_path)
    clip = {"id": 1, "files": {**cut.files, "trim_in": 0.0, "duration": 1.0}, "layout": layout}
    final = tmp_path / "final.mp4"
    rc, err = asyncio.run(postprocess.render_video(engine, clip, final, height=480))
    assert rc == 0, err
    assert len(commands) == 2
    for cmd, preset, crf in zip(commands, ("ultrafast", "veryfast"), ("24", "20"), strict=True):
        assert cmd.index("-threads") < cmd.index("-i") < cmd.index("-threads:v") < cmd.index("-c:v")
        assert cmd[cmd.index("-threads") + 1] == cmd[cmd.index("-filter_threads") + 1] == "1"
        assert 1 <= int(cmd[cmd.index("-filter_complex_threads") + 1]) <= 2
        assert 1 <= int(cmd[cmd.index("-threads:v") + 1]) <= 3
        assert cmd[cmd.index("-preset") + 1] == preset and cmd[cmd.index("-crf") + 1] == crf
    assert "-threads:v" not in commands[0][commands[0].index(str(tmp_path / "preview.mp4")) + 1:]
    for path in (tmp_path / "preview.mp4", final):
        assert postprocess.av_gap(path) <= postprocess.SYNC_TOLERANCE_S


def test_analysis_limits_and_output(monkeypatch, tmp_path, segment):
    from live_clipper import edit_service, framing, loudness, proc

    def check(cmd, kwargs, stream="v"):
        i = cmd.index("-i")
        assert cmd.index("-threads") < i and cmd.index("-filter_threads") < i
        assert cmd[cmd.index("-threads") + 1] == cmd[cmd.index("-filter_threads") + 1] == "1"
        output = cmd.index(f"-threads:{stream}")
        assert i < output and cmd[output + 1] == "1"
        assert proc.LOW_PRIO.items() <= kwargs.items()

    spawn = asyncio.create_subprocess_exec
    run = subprocess.run

    async def record(*cmd, **kwargs):
        check(cmd, kwargs, "a" if "-af" in cmd else "v")
        return await spawn(*cmd, **kwargs)

    def thumbnail(cmd, **kwargs):
        check(cmd, kwargs)
        return run(cmd, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", record)
    frames, times = asyncio.run(framing.frames(segment, 0, 1, 320, 180, n=3))
    assert len(times) == len(frames) == 3
    level = asyncio.run(loudness.measure(str(segment)))
    assert level.has_audio and level.mean_db < level.max_db
    preview = tmp_path / "preview.mp4"
    run(["ffmpeg", "-loglevel", "error", "-i", str(segment), "-c", "copy", str(preview)],
        check=True, timeout=10)
    monkeypatch.setattr(subprocess, "run", thumbnail)
    assert edit_service._thumbnail(tmp_path, {"preview": preview.name}) == "thumbnail.jpg"


def test_subtitle_fit_limits_and_reaps_the_child(monkeypatch, tmp_path):
    from io import BytesIO

    from live_clipper import proc
    from live_clipper.captions import fit, subs

    sheet = tmp_path / "test.ass"
    sheet.write_text(subs.to_ass([{"start": 0, "end": 1, "text": "Test"}], None, (90, 160)), encoding="utf-8")
    frame = BytesIO(bytes([fit.GREY]) * (90 * 160))

    def draw(cmd, **kwargs):
        assert proc.BACKGROUND.items() <= kwargs.items()
        assert cmd.index("-threads") < cmd.index("-i") < cmd.index("-threads:v")
        for option in ("-threads", "-filter_threads", "-threads:v"):
            assert cmd[cmd.index(option) + 1] == "1"
        return SimpleNamespace(stdout=frame, wait=lambda: 0, poll=lambda: 0)

    monkeypatch.setattr(subprocess, "Popen", draw)
    assert fit.unfit(sheet) == []
    assert frame.closed
