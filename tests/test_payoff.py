"""A countdown still running at the clip end: detection (payoff.pending), the bounded, atomic source extension
from the ring (clipper.extend_source) and the tail that is decided before any caption, language check or final
uses the clip's audio (postprocess.payoff_tail / post_cut). Synthetic data."""
from __future__ import annotations

import asyncio
import json
import subprocess
import time
from pathlib import Path

import pytest

from live_clipper import postprocess
from live_clipper.buffer import BufferManager
from live_clipper.captions.subs import parse_srt
from live_clipper.clipper import _with_tail, extend_source
from live_clipper.payoff import pending
from live_clipper.postprocess import payoff_tail
from tests.edit_util import ff, make_clip, make_engine, needs_ffmpeg

T = 1_000_000.0


def seg(start, end, text, words=None):
    return {"start": start, "end": end, "text": text, **({"words": words} if words else {})}


# ---------------------------------------------------------------- detection
@pytest.mark.parametrize("segments", [
    [seg(0, 4, "Alright, I'm gonna time you."), seg(18, 20, "Three, two, one, go!"),
     seg(21, 29.7, "Go go go, come on, faster, faster!")],
    [seg(10, 12, "3, 2, 1"), seg(12.5, 29.9, "no way no way no way")],
    [seg(2, 6, "ten nine eight seven"), seg(6, 29.5, "six five four keep going")],
    [seg(25, 29.2, "okay wait for it, wait for it", words=[{"start": 25, "end": 25.5, "word": "okay"},
                                                          {"start": 28.5, "end": 29.2, "word": "it"}])],
])
def test_countdown_or_timer_cue_with_speech_to_the_end_is_pending(segments):
    assert pending({"segments": segments}, 30.0)


@pytest.mark.parametrize("segments", [
    # ordinary talk running to the end ("two ... one" is not a countdown)
    [seg(0, 15, "So two of my friends joined the lobby and then one of them left."),
     seg(15, 29.8, "Anyway this game is honestly so much better than the last one.")],
    # countdown early, silence at the end
    [seg(3, 5, "three, two, one, go"), seg(6, 20, "nice, that was quick")],
    # counting up is not a countdown
    [seg(20, 29.9, "one two three four, okay let's go")],
    [],
])
def test_ordinary_clips_are_not_pending(segments):
    assert pending({"segments": segments}, 30.0) is None


def test_word_times_decide_the_end_over_segment_padding():
    words = [{"start": 20, "end": 20.4, "word": "three"}, {"start": 20.5, "end": 21, "word": "two"},
             {"start": 21.1, "end": 21.5, "word": "one"}]
    assert pending({"segments": [seg(20, 29.9, "three two one", words)]}, 30.0) is None


# ---------------------------------------------------------------- atomic extension from the ring
def ring(tmp_path, n=10, jump_after=None):
    """Channel 1's ring: n contiguous 2 s segments whose files hold b"<i>"; a PTS jump (new epoch) after
    segment `jump_after`."""
    buffers = BufferManager(tmp_path / "ring", 90, 10**9)
    idx, d = buffers.index(1), buffers.channel_dir(1)
    for i in range(n):
        p0 = i * 2.0 + (500 if jump_after is not None and i > jump_after else 0)
        (d / f"{i}.ts").write_bytes(f"<{i}>".encode())
        idx.add(str(d / f"{i}.ts"), p0, p0 + 2.0, T + i * 2.0 + 2.3)
    return buffers, idx.all_segments()


def source(tmp_path, segs, upto=5):
    """source.ts as cut_clip leaves it: segments 0..upto-1."""
    p = tmp_path / "source.ts"
    p.write_bytes(b"".join(f"<{i}>".encode() for i in range(upto)))
    return p, segs[upto - 1].t_end


def test_appends_contiguous_segments_up_to_until_and_unpins(tmp_path):
    buffers, segs = ring(tmp_path)
    src, end = source(tmp_path, segs)
    got = asyncio.run(extend_source(buffers, 1, 7, src, end, 0, end + 5, segment_timeout=0.2))
    assert got == pytest.approx(end + 6)
    assert src.read_bytes() == b"<0><1><2><3><4><5><6><7>"
    assert all(s.pins == 0 for s in segs) and not buffers.leases
    assert not (tmp_path / "source.ts.tail").exists()


def test_never_more_than_max_s_past_the_source_end(tmp_path):
    buffers, segs = ring(tmp_path, n=20)
    src, end = source(tmp_path, segs)
    got = asyncio.run(extend_source(buffers, 1, 7, src, end, 0, end + 30, max_s=8.0, segment_timeout=0.2))
    assert got == pytest.approx(end + 8) and src.read_bytes().endswith(b"<8>")


def test_stops_at_an_epoch_change(tmp_path):
    buffers, segs = ring(tmp_path, jump_after=5)
    src, end = source(tmp_path, segs)
    got = asyncio.run(extend_source(buffers, 1, 7, src, end, 0, end + 8, segment_timeout=0.2))
    assert got == pytest.approx(end + 2) and src.read_bytes().endswith(b"<4><5>")


@pytest.mark.parametrize("how", ["evicted", "file_gone", "never_came"])
def test_nothing_is_appended_when_the_next_segment_is_gone(tmp_path, how):
    buffers, segs = ring(tmp_path, n=5 if how == "never_came" else 10)
    src, end = source(tmp_path, segs)
    if how == "evicted":
        buffers.index(1).remove(segs[5])          # the ring dropped it: segment 6 starts after a gap
    elif how == "file_gone":
        (tmp_path / "ring" / "1" / "5.ts").unlink()
    before = src.read_bytes()
    assert asyncio.run(extend_source(buffers, 1, 7, src, end, 0, end + 8, segment_timeout=0.2)) is None
    assert src.read_bytes() == before and not buffers.leases


def test_a_failure_part_way_through_the_append_leaves_source_ts_as_it_was(tmp_path, monkeypatch):
    src = tmp_path / "source.ts"
    src.write_bytes(b"<0><1>")
    with pytest.raises(TypeError):
        _with_tail(src, [b"<2>", None])           # the second write fails after the first went through
    assert src.read_bytes() == b"<0><1>" and not (tmp_path / "source.ts.tail").exists()

    buffers, segs = ring(tmp_path / "r")
    src, end = source(tmp_path / "r", segs)

    def no_swap(a, b):
        raise PermissionError("source.ts is open elsewhere")
    monkeypatch.setattr("live_clipper.clipper.os.replace", no_swap)
    with pytest.raises(PermissionError):
        asyncio.run(extend_source(buffers, 1, 7, src, end, 0, end + 8, segment_timeout=0.2))
    assert src.read_bytes() == b"<0><1><2><3><4>" and not (tmp_path / "r" / "source.ts.tail").exists()
    assert not buffers.leases


# ---------------------------------------------------------------- payoff_tail: once, the window grows last
def tail_clip(tmp_path, eng):
    buffers, segs = ring(tmp_path)
    t0, source_end = segs[0].t_start, segs[4].t_end
    cid = make_clip(eng, epoch=0, window_start=t0 + 1, window_end=source_end)
    d = eng.clip_dir(cid)
    (d / "source.ts").write_bytes(b"".join(f"<{i}>".encode() for i in range(5)))
    (d / "audio.wav").write_bytes(b"old wav")
    (d / "preview.mp4").write_bytes(b"old preview")
    eng.store.merge_json("clips", cid, "files", {"source": "source.ts", "audio": "audio.wav",
                                                 "preview": "preview.mp4", "source_t0": t0, "trim_in": 1.0,
                                                 "duration": 9.0, "source_end": source_end})
    return buffers, cid, d


@pytest.fixture
def fake_media(monkeypatch):
    """run_ffmpeg / render_video write their output file (no ffmpeg); `fail` makes the preview render fail."""
    state = {"fail": False}

    async def run_ffmpeg(args, cwd=None):
        from pathlib import Path
        Path(args[-1]).write_bytes(b"new wav")
        return 0, ""

    async def render_video(engine, clip, out, **kw):
        if state["fail"]:
            return 1, "encoder failed"
        out.write_bytes(f"preview {clip['files']['duration']:.1f}".encode())
        return 0, ""
    monkeypatch.setattr(postprocess, "run_ffmpeg", run_ffmpeg)
    monkeypatch.setattr(postprocess, "render_video", render_video)
    return state


def test_the_tail_is_added_once_and_a_second_call_does_nothing(tmp_path, fake_media):
    eng = make_engine()
    buffers, cid, d = tail_clip(tmp_path, eng)
    assert asyncio.run(payoff_tail(eng, cid, buffers, "countdown")) is True
    c = eng.store.clip(cid)
    assert c["files"]["duration"] == pytest.approx(17.0)          # 9 s clip + 8 s, never more
    assert c["files"]["payoff_tail"] == {"reason": "countdown", "added_s": pytest.approx(8.0)}
    assert c["window_end"] == pytest.approx(c["window_start"] + 17.0)
    assert (d / "audio.wav").read_bytes() == b"new wav"
    assert (d / "preview.mp4").read_bytes() == b"preview 17.0"
    grown = (d / "source.ts").read_bytes()
    assert grown == b"".join(f"<{i}>".encode() for i in range(9))

    assert asyncio.run(payoff_tail(eng, cid, buffers, "countdown")) is False
    assert (d / "source.ts").read_bytes() == grown and eng.store.clip(cid)["files"] == c["files"]


def test_a_failed_preview_keeps_the_old_window_and_its_audio(tmp_path, fake_media):
    eng = make_engine()
    buffers, cid, d = tail_clip(tmp_path, eng)
    fake_media["fail"] = True
    assert asyncio.run(payoff_tail(eng, cid, buffers, "countdown")) is False
    f = eng.store.clip(cid)["files"]
    assert f["duration"] == 9.0 and "added_s" not in f["payoff_tail"]   # recorded: never appended again
    assert (d / "audio.wav").read_bytes() == b"old wav" and (d / "preview.mp4").read_bytes() == b"old preview"
    assert not list(d.glob("*.tail.*"))


@pytest.mark.parametrize("fail", ["preview_held", "second_swap", "record"])
def test_a_failed_swap_leaves_the_old_window_audio_and_preview_whole(tmp_path, fake_media, monkeypatch, fail):
    """preview_held: Windows refuses to move a preview a reader has open; second_swap: placing the new preview
    fails after the new audio is in place; record: the store update fails after both files are in place."""
    eng = make_engine()
    buffers, cid, d = tail_clip(tmp_path, eng)
    before = eng.store.clip(cid)
    real = postprocess.os.replace

    live, aside = d / "preview.mp4", d / "preview.mp4.old"

    def replace(a, b):
        if (fail == "preview_held" and a == live) or (fail == "second_swap" and b == live and a != aside):
            raise PermissionError("the process cannot access the file because it is being used")
        return real(a, b)
    monkeypatch.setattr(postprocess.os, "replace", replace)
    if fail == "record":
        update = eng.store.update

        def broken(table, row_id, **kw):
            if "window_end" in kw:
                raise RuntimeError("database is locked")
            return update(table, row_id, **kw)
        monkeypatch.setattr(eng.store, "update", broken)
    assert asyncio.run(payoff_tail(eng, cid, buffers, "countdown")) is False
    c = eng.store.clip(cid)
    assert (c["window_start"], c["window_end"], c["layout"]) == (before["window_start"], before["window_end"],
                                                                 before["layout"])
    assert c["files"]["duration"] == 9.0 and "added_s" not in c["files"]["payoff_tail"]
    # the old audio is what post_cut's reused transcript was made from, and it goes with the old preview
    assert (d / "audio.wav").read_bytes() == b"old wav" and (d / "preview.mp4").read_bytes() == b"old preview"
    assert sorted(p.name for p in d.iterdir() if p.is_file()) == ["audio.wav", "preview.mp4", "source.ts"]


# ---------------------------------------------------------------- the whole path, real media
class Speech:
    """English speech running to the end of whatever audio it is given; `countdown` puts the cue in."""

    def __init__(self, countdown: bool):
        self.countdown, self.heard = countdown, []

    def transcribe(self, wav):
        dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
                                    "csv=p=0", wav], capture_output=True, text=True).stdout)
        self.heard.append(round(dur, 1))
        text = ("I'm gonna time you, three, two, one, go, come on" if self.countdown
                else "this map is so good, I really like the new update")
        words = text.split()
        step = (dur - 0.5) / len(words)
        seg_ = {"start": 0.2, "end": dur - 0.3, "text": text,
                "words": [{"start": 0.2 + i * step, "end": 0.2 + (i + 1) * step, "word": " " + w}
                          for i, w in enumerate(words)]}
        return {"language": "en", "language_probability": 0.99, "language_share_en_es": 0.99,
                "top_language": "en", "top_language_probability": 0.99, "speech_s": dur,
                "no_speech_prob": 0.01,
                "speech_status": "speech", "speech_note": "", "duration": dur, "segments": [seg_],
                "timing": {"transcribe_s": 0.01}}

    def window_languages(self, wav, segments):
        return {"windows": [{"start": s["start"], "end": s["end"], "lang": "en", "prob": 0.98}
                            for s in segments]}


class Translator:
    glossary = None

    def translate_segments(self, segments, src, tgt):
        return [{**s, "text": f"[{tgt}] {s['text']}", "words": []} for s in segments]


def media_ring(tmp_path):
    """Ten real 2 s MPEG-TS segments (colour + tone), received in the future so no early pass runs."""
    buffers = BufferManager(tmp_path / "ring", 90, 10**9)
    d = buffers.channel_dir(1)
    ff("-f", "lavfi", "-i", "color=c=0x406080:s=320x180:r=30:d=20", "-f", "lavfi", "-i", "sine=f=440:d=20",
       "-c:v", "libx264", "-preset", "ultrafast", "-g", "30", "-c:a", "aac", "-shortest",
       "-f", "segment", "-segment_time", "2", "-reset_timestamps", "0", str(d / "%d.ts"))
    base = time.time() + 10_000
    for i in range(10):
        buffers.index(1).add(str(d / f"{i}.ts"), i * 2.0, i * 2.0 + 2.0, base + i * 2.0 + 2.3)
    return buffers, buffers.index(1).all_segments()


def duration(p) -> float:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json",
                          str(p)],
                         capture_output=True, text=True).stdout
    return float(json.loads(out)["format"]["duration"])


@needs_ffmpeg
@pytest.mark.parametrize(("countdown", "room", "longer"), [(True, "", True),
                                                          (True, "storage cap reached", False),
                                                          (False, "", False)])
def test_a_pending_clip_is_captioned_and_rendered_over_its_tail(tmp_path, monkeypatch, countdown, room,
                                                               longer):
    async def judged(*a):
        return True
    monkeypatch.setattr(postprocess, "editorial_gate", judged)
    eng = make_engine()
    speech = Speech(countdown)
    eng.captioner = (speech, Translator())
    buffers, segs = media_ring(tmp_path)
    cid = make_clip(eng, status="detected")
    asked = []
    asyncio.run(eng.process(buffers, 1, cid, segs[1].t_start + 0.5, segs[4].t_end,
                            room=lambda need: asked.append(need) or room))
    c = eng.store.clip(cid)
    d = eng.clip_dir(cid)
    want = 15.5 if longer else 7.5
    # asked with the bytes the tail would hold: at least the new 15.5 s of 16 kHz audio and a source.ts copy
    least = 32000 * 15.5 + (d / "source.ts").stat().st_size // 2
    assert bool(asked) is countdown and all(n > least for n in asked)
    assert c["status"] == "ready" and c["files"]["duration"] == pytest.approx(want, abs=0.05)
    assert bool(c["files"].get("payoff_tail")) is longer
    assert speech.heard == ([7.5, 15.5] if longer else [7.5])           # the longer audio was heard whole
    last_cue = parse_srt((d / c["captions"]["en"]["srt"]).read_text(encoding="utf-8"))[-1]
    assert last_cue["end"] > want - 1.5                     # the captions run over the added seconds
    assert c["captions"]["asr"]["original_check"]                       # checked on that same audio
    assert duration(d / "preview.mp4") == pytest.approx(want, abs=0.3)
    assert duration(d / c["files"]["final"]["en"]) == pytest.approx(want, abs=0.3)
    logged = eng.store.q("SELECT level, channel_id, clip_id FROM log WHERE message LIKE ?",
                         f"clip {cid} playable%")
    assert [(r["level"], r["channel_id"], r["clip_id"]) for r in logged] == [("info", 1, cid)]  # own columns

def test_a_backup_left_after_the_switch_does_not_undo_the_tail(tmp_path, fake_media, monkeypatch):
    eng = make_engine()
    buffers, cid, d = tail_clip(tmp_path, eng)
    real = Path.unlink

    def held(self, *a, **k):
        if self.name.endswith(".old"):
            raise PermissionError("the process cannot access the file because it is being used")
        return real(self, *a, **k)
    monkeypatch.setattr(Path, "unlink", held)
    assert asyncio.run(payoff_tail(eng, cid, buffers, "countdown")) is True  # the new window is committed
    f = eng.store.clip(cid)["files"]
    assert f["duration"] > 9.0 and f["payoff_tail"]["added_s"] > 0
    assert (d / "audio.wav").read_bytes() != b"old wav"  # so the speech pass reruns on the longer audio
