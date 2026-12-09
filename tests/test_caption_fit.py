"""Subtitles of a vertical post stay clear of the platforms' own overlays: the margins keep every pixel
inside the safe area, and a phrase that still cannot fit (one word wider than the area) is found by drawing
it, not assumed safe."""

import shutil
import subprocess

import pytest

from live_clipper.captions import fit, subs


def _style(ass):
    return [ln for ln in ass.splitlines() if ln.startswith("Style:")][0].split(",")


def test_vertical_margins_are_raised_to_the_safe_area_and_never_lowered():
    st = _style(subs.to_ass([{"start": 0, "end": 1, "text": "x"}], None, (1080, 1920)))
    margin_l, margin_r, margin_v = int(st[-4]), int(st[-3]), int(st[-2])
    assert margin_l >= 150 + 8 and margin_r >= 150 + 8 and margin_v >= 520 + 8  # outline, shadow included
    style = subs.default_style((1080, 1920))
    ink = 150 + float(style["outline"]) + float(style["shadow"])
    assert margin_l >= ink + 2 and margin_r >= ink + 2  # and the outline's anti-aliased edge
    wide = _style(subs.to_ass([{"start": 0, "end": 1, "text": "x"}], None, (1920, 1080)))
    unchanged = [str(round(1920 * 0.06)), str(round(1920 * 0.06)), str(round(1080 * 0.27))]
    assert wide[-4:-1] == unchanged  # not vertical: as before
    custom = _style(subs.to_ass([{"start": 0, "end": 1, "text": "x"}], {"margin_v": 900}, (1080, 1920)))
    assert int(custom[-2]) == 900  # a larger custom margin is kept
    top_style = {**subs.default_style((1080, 1920)), "alignment": 8, "margin_v": 20}
    top = subs.safe_margins(top_style, (1080, 1920))
    assert top["margin_v"] >= 270 + 8  # top-aligned: clear of the top bar


ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg missing")


def _has_ass():
    p = subprocess.run(["ffmpeg", "-hide_banner", "-filters"], capture_output=True, text=True)
    return " ass " in p.stdout


@ffmpeg
def test_normal_phrases_fit_and_a_word_wider_than_the_safe_area_is_reported(tmp_path):
    if not _has_ass():
        pytest.skip("ffmpeg without the ass filter")
    cues = [
        {"start": 0.0, "end": 1.0, "text": "I don't like streaming\nfor like twelve hours"},
        {"start": 1.0, "end": 2.0, "text": "Can you both come in and help me grab this"},
        {"start": 2.0, "end": 3.0, "text": "Wooooooooooooooooooooooooooooooooooow"},
    ]
    path = tmp_path / "en.ass"
    path.write_text(subs.to_ass(cues, None, (540, 960)), encoding="utf-8")
    found = fit.unfit(path)
    assert [f["phrase"] for f in found] == ["Wooooooooooooooooooooooooooooooooooow"]
    assert found[0]["start"] == 2.0
    wide = tmp_path / "wide.ass"
    wide.write_text(subs.to_ass(cues, None, (960, 540)), encoding="utf-8")
    assert fit.unfit(wide) == []  # not a vertical post: nothing to check


def test_a_subtitle_that_does_not_fit_holds_the_clip_until_checked():
    from live_clipper import subtitle_review as SR

    clip = {"captions": {"en": {"fit": {"unfit": [{"start": 4.2, "phrase": "Wooooow"}]}}, "asr": {}},
            "files": {"final_version": {"en": 1}, "duration": 30}}
    assert SR.pending(clip) and SR.findings(clip)[0]["kind"] == "fit"
    assert SR.shown(clip)[0]["at"] == 4.2  # found on the finished video: its own clock
    clip["trigger"] = {"review": {"subtitles": {"token": SR.token(clip)}}}
    assert not SR.pending(clip)  # checked by a person
    clip["captions"]["en"]["fit"] = {"unfit": []}
    clip["trigger"] = {}
    assert not SR.pending(clip)  # nothing found: nothing to hold


def test_the_check_after_a_finished_video_never_treats_unknown_as_fitting(tmp_path):
    from live_clipper import postprocess

    (tmp_path / "captions").mkdir()
    (tmp_path / "captions" / "en.ass").write_text("not a subtitle file", encoding="utf-8")
    clip = {"captions": {"en": {"ass": "captions/en.ass"}}, "layout": {}}
    got = postprocess.subtitle_fit(tmp_path, clip, "en")
    assert got["unfit"] and "could not be checked" in got["unfit"][0]["phrase"]
    assert postprocess.subtitle_fit(tmp_path, {"captions": {}, "layout": {}}, "en") is None  # no subtitles


@ffmpeg
def test_a_subtitle_shown_for_a_moment_is_still_checked(tmp_path):
    if not _has_ass():
        pytest.skip("ffmpeg without the ass filter")
    path = tmp_path / "en.ass"
    flash = [{"start": 0.01, "end": 0.09, "text": "W" * 35}]
    path.write_text(subs.to_ass(flash, None, (1080, 1920)), encoding="utf-8")
    assert [f["phrase"] for f in fit.unfit(path)] == ["W" * 35]  # on screen for 0.08 s, between two samples


@ffmpeg
def test_a_split_layout_is_checked_where_its_render_draws_the_subtitles(tmp_path):
    from live_clipper import postprocess, render

    if not _has_ass():
        pytest.skip("ffmpeg without the ass filter")
    (tmp_path / "captions").mkdir()
    ass = tmp_path / "captions" / "en.ass"
    cues = [{"start": 0.0, "end": 1.0, "text": "Nice shot\nright there"},
            {"start": 1.0, "end": 2.0, "text": "Wooooooooooooooooooooooooooooooooooow"}]
    ass.write_text(subs.to_ass(cues, None, (1080, 1920)), encoding="utf-8")
    split = {"mode": "split", "facecam": [0.7, 0.0, 0.3, 0.35]}
    assert render.effective(split)["mode"] == "split" and render.effective(split).get("facecam")
    clip = {"captions": {"en": {"ass": "captions/en.ass"}}, "layout": split}
    got = postprocess.subtitle_fit(tmp_path, clip, "en")
    assert [f["phrase"] for f in got["unfit"]] == ["Wooooooooooooooooooooooooooooooooooow"]
    # the copy that is checked is the one the split render draws: captions top-centred below the seam
    moved = render.split_ass(ass, tmp_path / "s.ass", split)
    assert ",8," in [ln for ln in open(moved, encoding="utf-8") if ln.startswith("Style:")][0]
    low_seam = {**split, "facecam_frac": 0.66}  # a tall camera band: the captions start low
    ass.write_text(subs.to_ass([{"start": 0.0, "end": 1.0, "text": "one two three\nfour five six"}], None,
                               (1080, 1920)), encoding="utf-8")
    low = postprocess.subtitle_fit(tmp_path, {**clip, "layout": low_seam}, "en")
    assert [f["phrase"] for f in low["unfit"]] == ["one two three four five six"]  # into the bottom band


def test_a_stalled_drawing_is_ended_in_time_and_holds_the_clip(tmp_path, monkeypatch):
    import sys
    import time

    from live_clipper import postprocess

    (tmp_path / "captions").mkdir()
    one = [{"start": 0.0, "end": 1.0, "text": "hello there"}]
    (tmp_path / "captions" / "en.ass").write_text(subs.to_ass(one, None, (1080, 1920)), encoding="utf-8")
    real_popen = fit.subprocess.Popen

    def stalled(cmd, **kw):  # a child that never draws anything and never exits
        return real_popen([sys.executable, "-c", "import time; time.sleep(60)"], **kw)

    monkeypatch.setattr(fit.subprocess, "Popen", stalled)
    t0 = time.monotonic()
    with pytest.raises(TimeoutError):
        fit.unfit(tmp_path / "captions" / "en.ass", timeout=0.5)
    assert time.monotonic() - t0 < 10  # ended, not waited out
    real_unfit = fit.unfit
    monkeypatch.setattr(fit, "unfit", lambda p, **kw: real_unfit(p, timeout=0.5))
    clip = {"captions": {"en": {"ass": "captions/en.ass"}}, "layout": {}}
    got = postprocess.subtitle_fit(tmp_path, clip, "en")
    assert "could not be checked: TimeoutError" in got["unfit"][0]["phrase"]  # held for a person, not safe
