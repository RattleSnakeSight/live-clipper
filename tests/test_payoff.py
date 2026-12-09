"""A countdown still running at the clip end: detection (payoff.pending), the bounded source extension from
the ring (clipper.extend_source) and its wiring before the final (postprocess.payoff_tail). Synthetic data,
no ffmpeg."""
from __future__ import annotations

import asyncio
import shutil
from collections import namedtuple

import pytest

from live_clipper.buffer import BufferManager
from live_clipper.clipper import extend_source
from live_clipper.payoff import pending
from live_clipper.postprocess import payoff_tail
from tests.edit_util import make_clip, make_engine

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


# ---------------------------------------------------------------- extension from the ring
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
    assert src.read_bytes().endswith(b"<4><5><6><7>")
    assert all(s.pins == 0 for s in segs) and not buffers.leases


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


# ---------------------------------------------------------------- wiring: only a pending payoff gets longer
COUNTDOWN = {"segments": [seg(2, 4, "I'm gonna time you, three, two, one, go"),
                          seg(4, 7.9, "come on come on")]}
TALK = {"segments": [seg(0, 7.9, "this map is so good, I really like the new update")]}
Usage = namedtuple("Usage", "total used free")


def clip_with_source(tmp_path, eng):
    buffers, segs = ring(tmp_path)
    t0, source_end = segs[0].t_start, segs[4].t_end
    cid = make_clip(eng, epoch=0, window_start=t0 + 1, window_end=source_end - 1)
    src = eng.clip_dir(cid) / "source.ts"
    src.write_bytes(b"".join(f"<{i}>".encode() for i in range(5)))
    eng.store.merge_json("clips", cid, "files", {"source": "source.ts", "source_t0": t0, "trim_in": 1.0,
                                                 "duration": 8.0, "source_end": source_end})
    return buffers, cid, src


@pytest.fixture
def free_disk(monkeypatch):
    def set_free(mb):
        monkeypatch.setattr(shutil, "disk_usage", lambda p: Usage(10**12, 0, mb * 1024**2))
    set_free(100_000)
    return set_free


def test_a_pending_payoff_gets_a_bounded_tail_and_an_ordinary_clip_keeps_its_duration(tmp_path, free_disk):
    eng = make_engine()
    buffers, cid, src = clip_with_source(tmp_path / "a", eng)
    asyncio.run(payoff_tail(eng, cid, buffers, COUNTDOWN))
    c = eng.store.clip(cid)
    assert c["files"]["duration"] == pytest.approx(16.0)          # 8 s clip + 8 s, never more
    assert c["files"]["payoff_tail"]["added_s"] == pytest.approx(8.0)
    assert c["window_end"] == pytest.approx(c["window_start"] + 16.0)
    assert src.read_bytes().endswith(b"<4><5><6><7><8>")

    buffers, cid2, src2 = clip_with_source(tmp_path / "b", eng)
    before = src2.read_bytes()
    asyncio.run(payoff_tail(eng, cid2, buffers, TALK))
    c2 = eng.store.clip(cid2)
    assert c2["files"]["duration"] == 8.0 and "payoff_tail" not in c2["files"] and src2.read_bytes() == before


def test_no_tail_on_low_disk_or_without_a_recorded_source_end(tmp_path, free_disk):
    eng = make_engine()
    free_disk(100)
    buffers, cid, _ = clip_with_source(tmp_path / "a", eng)
    asyncio.run(payoff_tail(eng, cid, buffers, COUNTDOWN))
    assert eng.store.clip(cid)["files"]["duration"] == 8.0
    free_disk(100_000)
    buffers, cid, _ = clip_with_source(tmp_path / "b", eng)
    eng.store.merge_json("clips", cid, "files", {"source_end": None})   # cut before this field existed
    asyncio.run(payoff_tail(eng, cid, buffers, COUNTDOWN))
    assert eng.store.clip(cid)["files"]["duration"] == 8.0
