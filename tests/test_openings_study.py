"""The opt-in openings study on synthetic clips: verified questions, frozen arms, renders recorded by
digest, receipts apart from outcomes, blind stored pairs, the cap, and the pre-registered verdict. Nothing is
posted."""

from __future__ import annotations

import asyncio
import hashlib
import json

import pytest
from monitor_env import env

from live_clipper import openings_study as S
from live_clipper import postprocess
from live_clipper.post_metrics import import_file
from tests.edit_util import make_engine, needs_ffmpeg, source_clip

T0 = 1_800_000_000.0
DAY = 86400.0


def ts(x: float) -> str:
    return f"00:00:{int(x):02d},{round((x % 1) * 1000):03d}"


class Engine:
    def __init__(self, tmp_path):
        self.settings, self.store, _ = env(tmp_path)
        self.db = self.store.db
        self.ch = self.store.add_channel("twitch", "streamer_alpha")
        self.tmp = tmp_path
        self.n = 0

    def clip_dir(self, cid):
        return self.settings.clips_dir / str(cid)

    def clip(self, cues, title="what a play", duration=30.0, **files):
        self.n += 1
        cid = self.store.create_clip(self.ch, f"k{self.n}", "chat_spike", {
            "kind": "chat_spike", "moment_id": f"m{self.n}", "moment_creator": f"channel:{self.ch}",
            "format_id": "fmt"})
        d = self.settings.clips_dir / str(cid)
        d.mkdir(parents=True, exist_ok=True)
        (d / "en.srt").write_text("".join(f"{i}\n{ts(a)} --> {ts(b)}\n{t}\n\n"
                                          for i, (a, b, t) in enumerate(cues, 1)), encoding="utf-8")
        self.store.update("clips", cid, title=title, source_lang="en", status="ready",
                          captions={"en": {"srt": "en.srt"}}, files={"duration": duration, **files})
        return self.store.clip(cid)


@pytest.fixture
def e(tmp_path):
    return Engine(tmp_path)


Q = [(0.5, 2.0, "Okay here we go."), (2.5, 4.0, "Did you really just do that?"), (5.0, 6.0, "No way.")]


def test_off_by_default_touches_nothing(e):
    clip = e.clip(Q)
    assert S.before(e, clip, "en", "what a play") == (None, None)
    assert e.store.q1("SELECT COUNT(*) AS n FROM learn_study")["n"] == 0


@pytest.mark.parametrize("cues, ok", [
    (Q, True),
    ([(0.5, 2.0, "Okay here we go"), (2.1, 4.0, "did you really just do that?")], False),   # fragment
    ([(0.5, 2.0, "So then he said"), (2.1, 4.0, "Did you really do that?")], False),        # continues a line
    ([(1.0, 3.0, "Did you really do that?"), (3.1, 5.0, "right in front of me")], False),   # continued after
    ([(1.0, 3.0, "Wait. Did you really do that?")], False),                                 # two sentences
    ([(16.0, 18.0, "Did you really do that?")], False),                                     # after 15 s
    ([(1.0, 3.0, "Did anybody else notice the incredibly unbelievable comeback?")], False), # does not fit
    ([(1.0, 3.0, "Why?")], False),                                                          # under 3 words
])
def test_only_whole_verified_questions_that_fit_qualify(e, cues, ok):
    assert (S.question(e.settings, e.clip(cues), "en") is not None) is ok


def test_eligibility_guards(e):
    cfg = {"language": "en"}
    assert S.why_not(e.settings, e.clip(Q), "en", "what a play", cfg) is None
    assert S.why_not(e.settings, e.clip(Q, edit_count=1), "en", "x", cfg) == \
        "edited by a person or an edit is open"
    assert S.why_not(e.settings, e.clip(Q), "en", "", cfg) == "no usual headline shown for 2 s"
    assert S.why_not(e.settings, e.clip(Q), "en", "did you really just do that?", cfg) == \
        "the question is already the headline"
    assert S.why_not(e.settings, e.clip(Q, duration=None), "en", "x", cfg) == "unknown length"


def fixed_seed(e, seed="fixed-test-seed"):
    """The real arm function with a known seed, so a test never depends on the run's own random seed."""
    from live_clipper.db import KV
    KV(e.db, "settings_kv").set(S.KEY, {**S.config(e.db), "seed": seed})


def test_arms_are_frozen_per_moment_and_renders_are_recorded_by_digest(e, tmp_path):
    S.switch(e.db, True, "ig-main")
    fixed_seed(e)
    assert {S.arm("fixed-test-seed", f"m{i}") for i in range(1, 13)} == {"variant", "control"}
    with pytest.raises(ValueError):
        S.switch(e.db, True, "ig-other")                      # profile cannot change once started
    seen = {}
    for _ in range(12):
        clip = e.clip(Q)
        swap, note = S.before(e, clip, "en", "what a play")
        assert note["arm"] in ("variant", "control") and (swap == "Did you really just do that?") == \
            (note["arm"] == "variant")
        f = tmp_path / f"final{clip['id']}.mp4"
        f.write_bytes(f"video {clip['id']}".encode())
        S.after(e.store, note, f, 1)
        seen[note["moment"]] = note["arm"]
        _, note2 = S.before(e, clip, "en", "what a play")      # a second render keeps the arm
        assert note2["arm"] == note["arm"]
    assert set(seen.values()) == {"variant", "control"}
    row = e.store.q1("SELECT * FROM learn_study_renders LIMIT 1")
    assert len(row["sha256"]) == 64 and "?" not in row["headline"] and row["version"] == 1


def study_world(e, tmp_path, n, arms_hold, monkeypatch, cap=3, arms=None):
    """n eligible clips rendered and posted 1 h apart on one profile; arms_hold(arm) gives the 72 h hold.
    Arms alternate by moment (or follow `arms`), and every post falls in one band, so pairing does not depend
    on the run's random seed or the machine's time zone."""
    monkeypatch.setattr(S, "CAP", cap)
    monkeypatch.setattr(S, "SIGN_FLIPS", 999)
    monkeypatch.setattr(S, "BOOTSTRAP", 499)
    monkeypatch.setattr(S, "BAND_H", 10 ** 6)
    order = arms or (lambda i: ("variant", "control")[i % 2])
    monkeypatch.setattr(S, "arm", lambda seed, moment: order(int(moment.lstrip("m"))))
    S.switch(e.db, True, "ig-main")
    receipts, readings = [], []
    for i in range(n):
        clip = e.clip(Q)
        _, note = S.before(e, clip, "en", "what a play")
        f = tmp_path / f"final{clip['id']}.mp4"
        f.write_bytes(f"video {clip['id']}".encode())
        S.after(e.store, note, f, 1)
        digest = hashlib.sha256(f.read_bytes()).hexdigest()
        made = e.store.q1("SELECT created_at FROM learn_study_renders WHERE sha256=?", digest)["created_at"]
        at = made + 60
        at += i * 3600
        receipts.append({"platform": "instagram", "post_id": f"ig{i}", "clip_id": clip["id"],
                         "account_key": "ig-main", "language": "en", "media_version": 1, "digest": digest,
                         "published_at": at})
        readings.append({"platform": "instagram", "post_id": f"ig{i}", "observed_at": at + 72 * 3600,
                         "hold_3s": arms_hold(note["arm"]), "views": 1000, "shares": 10, "saves": 5})
    (tmp_path / "rc.jsonl").write_text("\n".join(json.dumps(r) for r in receipts), encoding="utf-8")
    (tmp_path / "rd.jsonl").write_text("\n".join(json.dumps(r) for r in readings), encoding="utf-8")
    assert import_file(e.db, tmp_path / "rc.jsonl", receipt=True)["added"] == n
    import_file(e.db, tmp_path / "rd.jsonl")


def test_pairs_are_blind_stored_and_the_cap_closes_the_study(e, tmp_path, monkeypatch):
    study_world(e, tmp_path, 16, lambda arm: 0.6 if arm == "variant" else 0.5, monkeypatch, cap=3)
    rep = S.report(e.store)
    assert rep["discordant_pairs"] == 3 and rep["closed"] and S.config(e.db)["closed"]
    assert rep["state"] == "decided" and rep["mean_pt"] == pytest.approx(10.0)
    stored = e.store.q("SELECT * FROM learn_study_pairs")
    assert S.report(e.store)["pairs_formed"] == len(stored)          # never re-formed
    assert S.before(e, e.clip(Q), "en", "what a play") == (None, None)   # closed: no variants


def test_same_arm_pairs_are_concordant_and_never_analysed(e, tmp_path, monkeypatch):
    study_world(e, tmp_path, 8, lambda arm: 0.5, monkeypatch, cap=3, arms=lambda i: "control")
    rep = S.report(e.store)
    assert rep["discordant_pairs"] == 0 and rep["concordant_pairs"] == 4 and rep["state"] == "awaiting"
    assert not rep["closed"]


def test_success_needs_the_goal_and_the_guards(e, tmp_path, monkeypatch):
    study_world(e, tmp_path, 16, lambda arm: 0.53 if arm == "variant" else 0.5, monkeypatch, cap=3)
    rep = S.report(e.store)
    assert rep["state"] == "decided" and rep["mean_pt"] == pytest.approx(3.0) and rep["success"] is False


def test_awaiting_counts_and_receipts_stay_apart_from_outcomes(e, tmp_path):
    S.switch(e.db, True, "ig-main")
    rep = S.report(e.store)
    assert rep["state"] == "awaiting" and rep["measured_pairs"] == 0
    (tmp_path / "bad.jsonl").write_text("\n".join(json.dumps(r) for r in [
        {"platform": "instagram", "post_id": "x", "clip_id": 1, "account_key": "ig-main", "language": "en",
         "media_version": 1, "digest": "a" * 64, "published_at": T0, "views": 5},
        {"platform": "instagram", "post_id": "y", "clip_id": 1, "account_key": "ig-main", "language": "en",
         "digest": "a" * 64, "published_at": T0}]), encoding="utf-8")
    out = import_file(e.db, tmp_path / "bad.jsonl", receipt=True)
    assert out["added"] == 0 and "no metrics" in out["rejected"][0]["why"]
    assert "media_version" in out["rejected"][1]["why"]


def test_the_command_refuses_mixed_state_changes(e, tmp_path, monkeypatch, capsys):
    from live_clipper import cli
    monkeypatch.setenv("LIVE_CLIPPER_HOME", str(tmp_path / "home"))
    assert cli.main(["learn", "study", "--on", "--off", "--profile", "ig"]) == 2
    assert cli.main(["learn", "study", "--on", "--dry-run", "--profile", "ig"]) == 2
    assert cli.main(["learn", "study", "--on"]) == 2                        # needs a profile
    assert cli.main(["learn", "study", "--on", "--profile", "ig-main"]) == 0
    assert json.loads(capsys.readouterr().out)["on"] is True
    assert cli.main(["learn", "study", "--on", "--profile", "ig-other"]) == 2
    assert cli.main(["learn", "study", "--off"]) == 0
    assert json.loads(capsys.readouterr().out)["on"] is False


def test_the_study_never_blocks_a_render():
    class Broken:
        store = None
    assert postprocess._study_before(Broken(), {"id": 1}, "en", "x") == (None, None)


@needs_ffmpeg
def test_a_real_final_render_enrolls_and_keeps_numeric_facts():
    eng = make_engine()
    cid, d = source_clip(eng, seconds=4)
    (d / "en.srt").write_text(f"1\n{ts(0.2)} --> {ts(1.0)}\nOkay here we go.\n\n"
                              f"2\n{ts(1.2)} --> {ts(2.5)}\nDid you really just do that?\n\n",
                              encoding="utf-8")
    eng.store.merge_json("clips", cid, "trigger", {"kind": "chat_spike", "moment_id": "m-real",
                                                   "moment_creator": "channel:1", "format_id": "fmt"})
    eng.store.merge_json("clips", cid, "captions", {"en": {"srt": "en.srt", "status": "ready"}})
    eng.store.update("clips", cid, title="what a play", source_lang="en")
    S.switch(eng.store.db, True, "ig-main")
    asyncio.run(postprocess.render_final(eng.for_clip(cid), cid, "en", notify=False))
    clip = eng.store.clip(cid)
    row = eng.store.q1("SELECT * FROM learn_study_renders WHERE clip_id=?", cid)
    assert row and row["sha256"] == hashlib.sha256((d / "final_en.mp4").read_bytes()).hexdigest()
    assert row["version"] == clip["files"]["final_version"]["en"]
    facts = clip["files"]["final_layout"]["en"][str(row["version"])]["facts"]
    assert facts["duration_s"] and facts["opening_question"] is True and facts["spoken_question"] is True
