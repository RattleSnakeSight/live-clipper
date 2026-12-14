"""A new cut must reflect the current talk planner, including what the subtitle check sees."""

from pathlib import Path

from live_clipper import postprocess, render, talk_layout
from live_clipper.captions import fit


def test_rerender_rechecks_obsolete_talk_decision_even_on_same_window():
    win = {"duration": 5.0}
    decision = {"mode": "talk", "talk_version": talk_layout.VERSION, "parts": [{"kind": "follow"}]}
    layout = render.resolve_talk({"mode": "talk"}, decision, window=win)
    assert not render.needs_detection(layout, win)
    for version in (talk_layout.VERSION - 1, None):
        stale = {**layout, "resolved": {**layout["resolved"], "talk_version": version}}
        assert render.needs_detection(stale, win)
    assert render.needs_detection({"mode": "talk", "resolved": {"window": win}}, win)
    assert not render.needs_detection({"mode": "auto", "resolved": {"window": win}}, win)


def test_fit_checks_the_exact_talk_caption_placement_and_removes_its_copy(tmp_path, monkeypatch):
    src = tmp_path / "en.ass"
    src.write_text("original", encoding="utf-8")
    resolved = {"mode": "talk", "parts": [{"kind": "reaction"}]}
    clip = {"layout": {"mode": "talk", "resolved": resolved}, "captions": {"en": {"ass": src.name}}}
    checked = []

    def place(source, dest, geometry, *, title_hold):
        assert Path(source) == src and geometry == resolved
        assert title_hold == 0.0
        dest.write_text("placed", encoding="utf-8")
        return str(dest)

    def inspect(path, *, bands):
        assert not bands
        checked.append(Path(path))
        assert checked[-1].read_text(encoding="utf-8") == "placed"
        return []

    monkeypatch.setattr(talk_layout, "place_captions", place)
    monkeypatch.setattr(fit, "unfit", inspect)
    assert postprocess.subtitle_fit(tmp_path, clip, "en")["unfit"] == []
    assert len(checked) == 1 and not checked[0].exists()
    assert src.read_text(encoding="utf-8") == "original"


def test_same_caption_is_measured_again_when_the_activity_moves(tmp_path):
    from live_clipper.captions import subs

    src = tmp_path / "words.ass"
    words = [{"start": i, "end": i + 1, "text": "Hello"} for i in (0, 1)]
    src.write_text(subs.to_ass(words, play_res=(360, 640)), encoding="utf-8")
    assert fit.unfit(src) == []
    assert fit.unfit(src, bands=[(1, 2, .2, .4)]) == [{"start": 1, "phrase": "Hello"}]


def test_long_opening_cue_stays_above_the_board(tmp_path):
    from live_clipper.captions import subs

    src, dst = tmp_path / "words.ass", tmp_path / "placed.ass"
    text = "A long sentence here and there\nwill it all fit in this space"
    cues = [{"start": t, "end": t + 3, "text": text} for t in (0, 6)]
    src.write_text(subs.to_ass(cues, play_res=(1080, 1920)), encoding="utf-8")
    part = {"kind": "shared", "start": 0, "end": 10, "band": [.2727, .4927],
            "panels": [[640, 0, 640, 480], [0, 0, 640, 640]],
            "boxes": [[0, 0, 1, .2727], [0, .4927, 1, .5073]]}
    talk_layout.place_captions(src, dst, {"parts": [part]}, title_hold=5)
    lines = [s for s in dst.read_text(encoding="utf-8").splitlines() if s.startswith("Dialogue:")]
    assert r"\fscx80\fscy80" in lines[0] and r"\fscx" not in lines[-1]
    assert fit.unfit(dst, bands=[(0, 5, .3827, .4927), (5, 10, .2727, .4927)]) == []


def test_opening_title_stays_in_the_spare_band_only_until_the_composition_changes():
    part = {"kind": "shared", "start": 0, "end": 1.2, "band": [.32, .54]}
    shot = {"mode": "talk", "parts": [part, {**part, "start": 1.2, "end": 5}]}
    layout = {"mode": "talk", "resolved": shot}
    assert render.talk_title_secs(shot, 2.8) == 2.8
    assert render.title_y(layout, 1920) == "h*0.3750-text_h/2"
    shot["parts"][1]["band"] = [.25, .46]
    assert render.talk_title_secs(shot, 2.8) == 1.2
    for seam in ([.32, .42], [.01, .32], [.5, .85], [float("nan"), .54]):
        part["band"] = seam
        assert render.talk_title_secs(shot, 2.8) == 0.0
    shot["parts"] = [{"kind": "follow", "start": 0, "end": 1}, {**part, "start": 1}]
    assert render.talk_title_secs(shot, 2.8) == 1


def test_planner_cannot_extend_a_partial_sample_into_verification():
    face = {"x": .44, "y": .23, "w": .16, "h": .28}
    times = [(i + 0.5) / talk_layout.FPS for i in range(40)]

    def decide(ts):
        return talk_layout.plan([[face] for _ in ts], ts, 1280, 720, 10)

    assert decide(times)[0]["kind"] == "follow"
    for truncated in (times[:4], times[4:], times[:10] + times[19:], [*times[:-1], float("nan")]):
        result = decide(truncated)
        assert result[0]["kind"] == "wide" and result[0]["flags"]
        assert result[0]["start"] == 0 and result[-1]["end"] == 10


def test_one_caption_crossing_a_layout_cut_moves_with_the_band(tmp_path):
    src = tmp_path / "en.ass"
    src.write_text(
        "[Script Info]\nPlayResX: 1080\nPlayResY: 1920\n[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:00:01.00,0:00:04.00,Default,,0,0,0,,hello, there\n",
        encoding="utf-8",
    )
    panels = [[0, 0, 160, 90], [160, 0, 160, 90]]
    parts = [
        {"kind": "reaction", "start": 0, "end": 2, "boxes": [[0, 0, 1, .4], [0, .62, 1, .38]],
         "panels": panels, "band": [.4, .62]},
        {"kind": "shared", "start": 2, "end": 3, "boxes": [[0, 0, 1, .21], [0, .43, 1, .57]],
         "panels": panels, "band": [.21, .43]},
        {"kind": "follow", "start": 3, "end": 5},
    ]
    dest = tmp_path / "out.ass"
    talk_layout.place_captions(src, dest, {"parts": parts})
    lines = [line for line in dest.read_text(encoding="utf-8").splitlines() if line.startswith("Dialogue:")]
    assert len(lines) == 3
    for i, line in enumerate(lines, 1):
        assert f"0:00:0{i}.00,0:00:0{i+1}.00" in line
        assert line.endswith("hello, there")
    assert r"\pos(540,979)" in lines[0]
    assert r"\pos(540,614)" in lines[1]
    assert r"\pos" not in lines[2]


def test_identical_fitted_views_share_one_graph_without_combining_review_records():
    part = {"kind": "reaction", "start": 0.0, "end": 1.2, "flags": [talk_layout.RIGHTS],
            "panels": [[0, 0, 320, 180], [320, 0, 960, 720]],
            "boxes": [[0, 0, 1, .32], [0, .54, 1, .46]], "band": [.32, .54]}
    other = {**part, "start": 1.2, "end": 3.0, "flags": ["another warning"]}
    layout = {"parts": [part, other]}
    assert "concat=" not in talk_layout.graph(layout, 360, 640)
    assert part["end"] == 1.2 and len(talk_layout.summary(layout)["parts"]) == 2
    other["panels"] = [[0, 0, 240, 180], [240, 0, 1040, 720]]
    assert "concat=n=2" in talk_layout.graph(layout, 360, 640)
