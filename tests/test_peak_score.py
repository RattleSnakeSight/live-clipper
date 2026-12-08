"""A chat spike's clip keeps the peak of its own reaction, not the ratio at the moment it first crossed the
threshold; a later spike after the clip's window never changes it; scores are shown without rounding up."""
import asyncio
import time

import pytest
import test_detector as td
from monitor_env import env

from live_clipper.candidates import below_threshold
from live_clipper.capture import Capture
from live_clipper.engine import Engine


def test_the_shown_score_never_rounds_up_to_the_threshold():
    msg = below_threshold({"trigger": {"score": 2.599}}, 2.6)
    assert msg == "chat spike 2.59x is below this auto-post rule's threshold (2.6x)"
    assert below_threshold({"trigger": {"score": 2.6}}, 2.6) is None
    assert below_threshold({"trigger": {"score": 2.9}}, 3).startswith("chat spike 2.9x")
    assert below_threshold({"trigger": {"score": 0}}, 0.5).startswith("chat spike 0.0x")


@pytest.fixture
def no_media(monkeypatch):
    def start(self):
        self._task = asyncio.get_running_loop().create_future()
        self.health.state = "live"

    async def stop(self):
        self._task = None

    async def no_process(self, *a, **k):
        return None

    monkeypatch.setattr(Capture, "start", start)
    monkeypatch.setattr(Capture, "stop", stop)
    monkeypatch.setattr(Engine, "_process", no_process)


def replay(tmp_path, monkeypatch, events):
    monkeypatch.setattr(td, "T0", time.time() - 300)
    s, store, sec = env(tmp_path, topic_observe_seconds=0)
    eng = Engine(s, store, sec)
    cid = store.add_channel("custom", "streamer_alpha", "srt://example.invalid:9000")

    async def go():
        eng.arm(cid)
        m = eng.monitors[cid]
        for e in sorted(events(), key=lambda e: e.received_at):
            m.on_chat(e)
        await eng.stop()
        return m

    m = asyncio.run(go())
    rows = store.q("SELECT id, trigger FROM clips WHERE channel_id=? ORDER BY id", cid)
    return m, rows


def test_the_clip_stores_the_peak_of_its_own_reaction(tmp_path, monkeypatch, no_media):
    _, rows = replay(tmp_path, monkeypatch,
                     lambda: td.chatter(180, rate=3, users=70) + td.burst(180, n_users=100))
    assert len(rows) == 1
    t = rows[0]["trigger"]
    assert t["onset_score"] < 3 < t["score"]  # crossed the threshold low, peaked well above it
    assert t["score"] > 5 and t["peak_at"] > 0
    assert below_threshold({"trigger": t}, 2.6) is None
    assert t["peak_rate"] >= t["score"] and t["unique_users"] > 30


def test_a_later_spike_after_the_window_does_not_raise_an_earlier_clip(tmp_path, monkeypatch, no_media):
    def events():  # a small first reaction, then a big one long after the first clip's window
        return (td.chatter(400, rate=3, users=70) + td.burst(120, n_users=25, seed=3)
                + td.burst(330, n_users=100, seed=4, prefix="late"))

    _, rows = replay(tmp_path, monkeypatch, events)
    first = rows[0]["trigger"]
    assert first["score"] < 5  # the later, bigger spike is its own moment
    assert len(rows) == 2 and rows[1]["trigger"]["score"] > first["score"]


def test_peak_writes_are_coalesced_and_the_last_in_window_peak_is_kept(tmp_path, monkeypatch, no_media):
    from live_clipper.store import Store

    writes = []
    real = Store.merge_json

    def counting(self, table, row_id, col, patch):
        if table == "clips" and col == "trigger" and "peak_at" in patch:
            writes.append(patch)
        return real(self, table, row_id, col, patch)

    monkeypatch.setattr(Store, "merge_json", counting)
    _, rows = replay(tmp_path, monkeypatch,
                     lambda: td.chatter(180, rate=3, users=70) + td.burst(180, n_users=300, spread=11))
    t = rows[0]["trigger"]
    assert 1 <= len(writes) <= 10  # one per 2 s of chat at most, plus the final one
    assert t["score"] == max(w["score"] for w in writes) and t["score"] > 5
    assert t["reason"].startswith(f"Chat spike: peak {t['score']:.2f}× the baseline")
    assert "it started at" in t["reason"]


def test_an_orderly_stop_right_after_the_peak_keeps_it(tmp_path, monkeypatch, no_media):
    # a short sharp burst, then the app stops at once: the pending peak is written by the stop, not lost
    _, rows = replay(tmp_path, monkeypatch,
                     lambda: td.chatter(180, rate=3, users=70) + td.burst(180, n_users=38, spread=1))
    t = rows[0]["trigger"]
    assert t["score"] > t.get("onset_score", t["score"]) or "peak_at" in t
    assert t["score"] >= 3
