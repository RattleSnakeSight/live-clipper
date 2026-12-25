"""The League on-screen signature and the 'on_screen' decision, on synthetic frames (no real game frames):
the HUD present across the clip passes; a menu, another game, a switched ending, a covered minimap, a
different frame size and any game without a signature hold."""

from __future__ import annotations

import numpy as np
import pytest

from live_clipper import formats, game_signature

H, W = 180, 320
TEAL, DARK, GREY = (20, 90, 110), (10, 20, 15), (80, 80, 80)


def box(frame, b, fill):
    x0, x1, y0, y1 = b
    frame[int(y0 * H):int(y1 * H), int(x0 * W):int(x1 * W)] = fill(int(y1 * H) - int(y0 * H),
                                                                  int(x1 * W) - int(x0 * W))


def minimap(h, w):
    cols = np.array([TEAL, DARK, GREY, DARK], "uint8")
    return np.broadcast_to(cols[np.arange(w) % 4], (h, w, 3))


def stripes(h, w):
    cols = np.array([(10, 10, 10), (200, 180, 60)], "uint8")
    return np.broadcast_to(cols[np.arange(w) % 2], (h, w, 3))


def league(seed=1):
    rng = np.random.default_rng(seed)
    f = rng.integers(40, 120, (H, W, 3), dtype="uint8")                 # a game scene that changes per seed
    box(f, game_signature.LOL_MAP, minimap)
    box(f, game_signature.LOL_BAR, stripes)
    box(f, game_signature.LOL_TOP, lambda h, w: np.full((h, w, 3), (20, 60, 140), "uint8"))
    return f


def other_game():
    return np.random.default_rng(2).integers(40, 200, (H, W, 3), dtype="uint8")


def clip_frames(*frames):
    return np.stack(frames)


def run(frames, tail=None, start=0.0, dur=30.0, times=None):
    """The signature over frames spread evenly over [start, start + dur - 3] (the last sample ending early,
    as real reads do) unless times are given."""
    n = len(frames)
    times = times or [start + 0.2 + (dur - 3.2) * i / (n - 1) for i in range(n)]
    return game_signature.check("league-of-legends", frames, times, start, dur, tail=tail)


def test_the_hud_across_the_clip_passes():
    r = run(clip_frames(*[league() for _ in range(8)]), tail=league())
    assert r == {"game": "league-of-legends", "frames": 8, "hits": 8, "last": True, "ok": True, "why": None}
    near_end = [0.2 + 29.0 * i / 7 for i in range(8)]                 # the last sample reached the end
    assert run(clip_frames(*[league() for _ in range(8)]), times=near_end)["ok"]


@pytest.mark.parametrize("make, why", [
    (lambda: np.full((H, W, 3), 200, "uint8"), "menu or loading screen"),
    (other_game, "another game under a stale category"),
])
def test_other_screens_fail(make, why):
    assert not game_signature.league_frame(make()), why


def test_a_covered_minimap_fails():
    f = league()
    box(f, game_signature.LOL_MAP, lambda h, w: np.full((h, w, 3), (190, 140, 120), "uint8"))   # a camera
    assert not game_signature.league_frame(f)


def test_a_switched_ending_or_too_few_frames_fail():
    frames = clip_frames(*[league() for _ in range(8)])
    switched = run(frames, tail=other_game())                          # the game changes at the very end
    assert switched["hits"] == 8 and not switched["last"] and not switched["ok"]
    unread = run(frames)                                                # the end could not be read
    assert not unread["ok"] and unread["why"] == game_signature.UNREAD_END
    mostly = clip_frames(league(), other_game(), other_game(), league(), league(), league(), other_game())
    assert not run(mostly, tail=league())["ok"]


def test_frames_must_cover_the_window():
    few = clip_frames(*[league() for _ in range(5)])
    assert not run(few, tail=league())["ok"]                            # fewer than six frames
    early = [0.2 + i for i in range(8)]            # all in the first third, as after a read deadline
    r = run(clip_frames(*[league() for _ in range(8)]), tail=league(), times=early)
    assert not r["ok"] and "third" in r["why"]


def test_other_sizes_and_games_have_no_signature():
    big = np.repeat(np.repeat(clip_frames(*[league() for _ in range(8)]), 2, axis=1), 2, axis=2)
    assert run(big, tail=league())["ok"] is False
    assert game_signature.check("fortnite", clip_frames(league(), league()), [0.0, 1.0], 0.0, 2.0) is None


def fmt(decision, fid="league-of-legends"):
    doc = formats._dump(formats._builtin_model("league-of-legends"))
    doc["id"], doc["output"]["decision"] = fid, decision
    return formats.SelectionFormat.model_validate(doc)


def clip(kind="gameplay", sig=True, game="league-of-legends"):
    s = {"game": game, "frames": 8, "hits": 8 if sig else 3, "last": sig, "ok": sig}
    return {"trigger": {"editorial": {"kind": kind, "signals": {"visual": {"signature": s}}}}}


def partial(**sig):
    c = clip()
    c["trigger"]["editorial"]["signals"]["visual"]["signature"] = {"game": "league-of-legends", "frames": 8,
                                                                   "hits": 8, "last": True, **sig}
    return c


APPROVED = {"state": "approved", "source": "editorial", "detail": "League gameplay on screen"}


@pytest.mark.parametrize("c, state", [
    (clip(), "approved"),
    (clip(kind="reaction"), "approved"),
    (clip(kind="opinion"), "unknown"),                 # speech alone
    (clip(sig=False), "unknown"),                      # the HUD was not seen across the clip
    (clip(game="fortnite"), "unknown"),                # a signature of another game
    ({"trigger": {}}, "unknown"),                      # no editorial verdict: fail closed
    (partial(ok="false"), "unknown"),                  # malformed: a truthy string is not a pass
    (partial(ok=True, last=None), "unknown"),          # incomplete record
    (partial(ok=True, frames=4), "unknown"),           # too few frames recorded
    (partial(ok=True, hits=3), "unknown"),             # a pass with too few hits
    (partial(ok=True, hits=9), "unknown"),             # more hits than frames
    (partial(ok=True, hits=7.0), "unknown"),           # not a whole number
])
def test_on_screen_keeps_only_verified_gameplay(c, state):
    assert formats.apply_decision(APPROVED, fmt("on_screen"), c)["state"] == state


def test_on_screen_respects_people_and_other_verdicts():
    person = {"state": "approved", "source": "operator", "detail": "approved by a person"}
    assert formats.apply_decision(person, fmt("on_screen"), clip(sig=False)) == person
    for ev in ({"state": "unknown", "source": "editorial", "detail": "x"},
               {"state": "rejected", "source": "editorial", "detail": "x"}):
        assert formats.apply_decision(ev, fmt("on_screen"), clip()) == ev
    held = formats.apply_decision(APPROVED, fmt("on_screen", fid="my-league-copy"), clip())
    assert held["state"] == "unknown" and "no on-screen signature" in held["detail"]


def test_the_shipped_league_format_still_holds_and_other_decisions_are_unchanged():
    shipped = formats._builtin_model("league-of-legends")
    assert shipped.output.decision == "hold" and shipped.version == 1
    assert formats.apply_decision(APPROVED, fmt("hold"), clip())["state"] == "unknown"
    assert formats.apply_decision(APPROVED, fmt("skip"), clip())["state"] == "rejected"
    assert formats.apply_decision(APPROVED, fmt(None), clip()) == APPROVED


def test_the_editorial_check_records_the_signature_and_the_gate_reads_it(tmp_path, monkeypatch):
    """editorial.assess -> gameplay.evidence -> apply_decision('on_screen'), with the frame reads replaced by
    synthetic frames: the HUD clip posts; the same clip whose ending switched games is held."""
    from live_clipper import editorial, facecam, faces, gameplay

    league_fmt = fmt("on_screen")
    (tmp_path / "source.ts").write_bytes(b"")
    monkeypatch.setattr(facecam, "probe", lambda p: {"w": 1920, "h": 1080, "fps": 60, "start": 0.0})
    monkeypatch.setattr(faces, "available", lambda: False)

    def verdict(tail):
        frames = clip_frames(*[league(i) for i in range(8)])
        times = [0.2 + 26.8 * i / 7 for i in range(8)]
        monkeypatch.setattr(facecam, "frames_timed", lambda *a, **k: (frames, times, {}))
        monkeypatch.setattr(facecam, "read_at", lambda *a, **k: tail)
        t0 = 1_900_000_000.0
        c = {"id": 1, "status": "ready", "action_time": t0 + 15, "window_start": t0, "window_end": t0 + 30,
             "timings": {"source_available": t0 - 900},
             "files": {"source": "source.ts", "source_t0": t0, "trim_in": 0.0, "duration": 30.0},
             "trigger": {"kind": "chat_spike", "score": 4.0, "unique_users": 40, "reason": "spike",
                         "topic": {"state": league_fmt.topic_states.category, "category": "League of Legends",
                                   "title": "ranked"}}}
        v = editorial.assess(c, tmp_path, transcript={"segments": []}, now=t0 + 60, fmt=league_fmt)
        c["trigger"]["editorial"] = v
        return v, formats.apply_decision(gameplay.evidence(c, league_fmt), league_fmt, c)

    v, ev = verdict(league(9))
    assert v["state"] == "qualified" and v["kind"] == "gameplay"
    assert v["signals"]["visual"]["signature"]["ok"] is True and ev["state"] == "approved"
    v, ev = verdict(other_game())
    assert v["signals"]["visual"]["signature"]["ok"] is False and ev["state"] != "approved"


def test_a_failed_decode_is_never_a_tail_frame(monkeypatch):
    import subprocess

    from live_clipper import facecam
    good = bytes(320 * 180 * 3)
    for code, out, want in ((0, good, True), (1, good, False), (0, b"short", False)):
        monkeypatch.setattr(subprocess, "run", lambda *a, code=code, out=out, **k:
                            subprocess.CompletedProcess(a, code, out, b""))
        assert (facecam.read_at("source.ts", 29.5, 1920, 1080, aw=320) is not None) is want
