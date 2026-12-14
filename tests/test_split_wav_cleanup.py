"""Only the pass that still needs a temporary WAV may keep it."""

import asyncio
import subprocess
import time
from concurrent.futures import CancelledError, Future
from pathlib import Path
from types import SimpleNamespace

import pytest

from live_clipper import postprocess as pp


@pytest.fixture
def split(tmp_path, monkeypatch):
    full = tmp_path / "audio.wav"
    full.write_bytes(b"complete")
    pre = tmp_path / "audio_pre.wav"
    future = Future()
    engine = SimpleNamespace(early_asr={}, asr_pool=SimpleNamespace(submit=lambda *args: future),
                             store=SimpleNamespace(clip=lambda cid: {}))
    monkeypatch.setattr(pp, "get_captioner", lambda engine: (None, None))

    async def extract(args):
        assert Path(args[-1]) == pre
        pre.write_bytes(b"pre")
        return 0, ""

    monkeypatch.setattr(pp, "run_ffmpeg", extract)
    now = time.time()
    yield engine, {"clip_start": now - 15, "fed_until": now}, pre, full
    assert full.read_bytes() == b"complete"
    assert not pre.exists() and not (tmp_path / "audio_tail.wav").exists()


@pytest.mark.parametrize("outcome", ["partial", "cancel", "late", "shutdown"])
def test_pre_roll_cleanup_before_submission(split, monkeypatch, tmp_path, outcome):
    engine, progress, pre, _ = split

    async def extract(args):
        pre.write_bytes(b"partial")
        if outcome == "cancel":
            raise asyncio.CancelledError
        if outcome == "partial":
            return 1, "decode failed"
        if outcome == "late":
            engine.early_asr.pop(1)
        return 0, ""

    def reject(*args):
        raise RuntimeError("shutdown")

    monkeypatch.setattr(pp, "run_ffmpeg", extract)
    engine.asr_pool.submit = reject
    task = pp.early_transcribe(engine, 1, tmp_path, progress)
    if outcome == "late":
        asyncio.run(task)
    elif outcome == "cancel":
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(task)
    else:
        with pytest.raises(RuntimeError, match="decode failed" if outcome == "partial" else "shutdown"):
            asyncio.run(task)
    assert not engine.early_asr


@pytest.mark.parametrize("outcome", ["abandoned", "failed", "cancelled", "pending"])
def test_pre_roll_lives_until_worker_finishes_even_if_clip_is_abandoned(split, tmp_path, outcome):
    engine, progress, pre, full = split
    asyncio.run(pp.early_transcribe(engine, 1, tmp_path, progress))
    early = engine.early_asr.pop(1)
    future = early["future"]
    assert pre.is_file()
    if outcome == "abandoned":
        future.set_result({})
        return
    if outcome == "failed":
        future.set_exception(RuntimeError("worker error"))
    if outcome == "cancelled":
        assert future.cancel()
        with pytest.raises(CancelledError):
            pp.split_transcribe(None, full, early, tmp_path)
        return
    tr = SimpleNamespace(transcribe=lambda wav: Path(wav).read_bytes())
    assert pp.split_transcribe(tr, full, early, tmp_path) == b"complete"
    if outcome == "pending":
        assert pre.is_file()
        future.set_result({})


@pytest.mark.parametrize("outcome", ["success", "extract", "recognition", "cancel"])
def test_tail_cleanup_even_on_partial_output_or_worker_failure(split, tmp_path, monkeypatch, outcome):
    engine, progress, pre, full = split
    asyncio.run(pp.early_transcribe(engine, 1, tmp_path, progress))
    early = engine.early_asr.pop(1)
    transcript = {"language": "en", "segments": [], "timing": {"transcribe_s": 0.1}}
    early["future"].set_result(transcript)
    assert not pre.exists()
    tail = tmp_path / "audio_tail.wav"

    def extract(cmd, **kwargs):
        assert Path(cmd[-1]) == tail and kwargs["check"]
        tail.write_bytes(b"tail")
        if outcome == "extract":
            raise subprocess.CalledProcessError(7, cmd)

    def read(wav, language):
        assert language == "en" and Path(wav).read_bytes() == b"tail"
        if outcome == "recognition":
            raise RuntimeError("worker failed")
        if outcome == "cancel":
            raise asyncio.CancelledError
        return transcript

    monkeypatch.setattr(subprocess, "run", extract)
    tr = SimpleNamespace(transcribe=read)
    if outcome == "success":
        assert pp.split_transcribe(tr, full, early, tmp_path)["language"] == "en"
    else:
        errors = {"extract": subprocess.CalledProcessError, "recognition": RuntimeError,
                  "cancel": asyncio.CancelledError}
        with pytest.raises(errors[outcome]):
            pp.split_transcribe(tr, full, early, tmp_path)
