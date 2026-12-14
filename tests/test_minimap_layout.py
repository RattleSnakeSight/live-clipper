"""League of Legends layout: automatic framing (camera on top, the game cropped to the action) with a copy of
the game's minimap beside the camera, opt-in through a preset's layout ("minimap"). The minimap stays inside
the camera panel and the platform safe area, never on the game, the headline or the captions at the seam; a
preset without it renders exactly as before. Synthetic data only."""

from __future__ import annotations

import shutil
import subprocess

import pytest

from live_clipper import formats, presets, render
from live_clipper.captions import subs

MINI = [0.878, 0.765, 0.122, 0.235]
FILL = {"mode": "fill", "camera": [0.70, 0.86, 0.12, 0.13], "game": [0.1681, 0.0, 0.4722, 1.0],
        "hide": None, "facecam_frac": 0.33, "source": [1920, 1080]}
DEC = {"version": 1, "status": "automatic", "layout": FILL, "camera": {"inset": [0.65, 0.77, 0.23, 0.23]},
       "game": {"note": "moved just left of the stream's camera"}}
LOL = presets.validate(presets.shipped("league-of-legends"))
needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg missing")


def _league(minimap=True, **extra) -> dict:
    lay = {**presets.EditSettings(LOL, "models").new_clip_layout(None), **extra}
    if not minimap:
        lay = {k: v for k, v in lay.items() if k not in render.MINIMAP_KEYS}
    return render.resolve_framing(lay, DEC, window={"w": 1})


def _ass(tmp_path, text="Two lines of words\nthat fill the width"):
    """A League caption file (two-line cues at 0 s and 6 s) moved to the seam, the first cue while a 3-line
    headline shows."""
    st = presets.EditSettings(LOL, "models").caption_style((1080, 1920))
    cues = [{"start": 0.0, "end": 1.0, "text": text}, {"start": 6.0, "end": 7.0, "text": text}]
    src = tmp_path / "en.ass"
    src.write_text(subs.to_ass(cues, st, (1080, 1920)), encoding="utf-8")
    return render.split_ass(src, tmp_path / "split.ass", _league(), hold=5.0, title_lines=3)


def test_the_league_format_uses_its_preset_and_only_that_preset_has_a_minimap():
    assert formats.builtin_doc("league-of-legends")["output"]["preset_id"] == "league-of-legends"
    assert LOL["layout"]["minimap"] == MINI and LOL["framing"]["posting"] is True
    for pid in ("default", "just-chatting"):
        assert not set(render.MINIMAP_KEYS) & set(presets.validate(presets.shipped(pid))["layout"])
    resolved = _league()
    assert resolved["framing_posting"] is True and resolved["minimap"] == MINI
    assert render.effective(resolved)["minimap"] == MINI and render.snapshot(resolved)["minimap"] == MINI
    assert "overlay" in render.layout_filter(resolved, 1920)


def test_a_layout_without_a_minimap_renders_exactly_as_before(tmp_path):
    plain = _league(minimap=False)
    assert "minimap" not in render.snapshot(plain)
    # the graph of automatic framing before the minimap option, byte for byte
    assert render.layout_filter(plain, 1920) == (
        "[0:v]split=2[fc][gp];[fc]crop=iw*0.12:ih*0.13:iw*0.7:ih*0.86,scale=1080:634:"
        "force_original_aspect_ratio=increase:flags=lanczos,crop=1080:634[top];[gp]crop=iw*0.4722:ih*1.0:"
        "iw*0.1681:ih*0.0,scale=1080:1286:force_original_aspect_ratio=increase:flags=lanczos,crop=1080:1286[bot];"
        "[top][bot]vstack=2,setsar=1[base];[base]null[v]")
    assert render.layout_filter(_league(), 1920).startswith("[0:v]split=3[fc][gp][mm];")
    for L in ({"mode": "fit"}, {"mode": "crop", "cx": 0.3}, {"mode": "auto", "resolved": {
            "mode": "split", "facecam": [0, 0.5, 0.3, 0.5], "facecam_frac": 0.32}}):
        same = render.layout_filter({**L, "minimap": MINI}, 1920) == render.layout_filter(L, 1920)
        assert same  # a fill or a pinned split only
    # a pinned split without a minimap, byte for byte as before
    assert render.layout_filter({"mode": "split", "facecam": [0, 0, 0.2, 0.3]}, 1920) == (
        "[0:v]split=3[fc][gp][bk];[fc]crop=iw*0.2966:ih*0.3:iw*0.0:ih*0.0,scale=1080:614:"
        "force_original_aspect_ratio=decrease:flags=lanczos,pad=1080:614:(ow-iw)/2:(oh-ih)/2[top];[bk]scale=135:163:"
        "force_original_aspect_ratio=increase,crop=135:163,boxblur=6:2,eq=brightness=-0.15:saturation=1.1,"
        "scale=1080:1306[bg];[gp]scale=1080:1306:force_original_aspect_ratio=decrease:flags=lanczos[fg];"
        "[bg][fg]overlay=x=(W-w)/2:y=(H-h)/2:shortest=1[bot];[top][bot]vstack=2,setsar=1[base];[base]null[v]")
    src = tmp_path / "en.ass"
    cue = [{"start": 0.0, "end": 1.0, "text": "x"}]
    src.write_text(subs.to_ass(cue, None, (1080, 1920)), encoding="utf-8")
    out = render.split_ass(src, tmp_path / "out.ass", plain, hold=5.0, title_lines=2)
    assert out == str(src)  # captions untouched


@pytest.mark.parametrize("out_h", [1280, 1920])
@pytest.mark.parametrize("at", [None, "left"])
@pytest.mark.parametrize("box", [MINI, [0.80, 0.70, 0.20, 0.30], [0.0, 0.6, 0.4, 0.4]])  # larger maps too
def test_the_minimap_stays_in_the_camera_panel_inside_the_safe_area(out_h, at, box):
    W, H = render.size_for(out_h)
    x, y, w, h = render.minimap_box({**FILL, "minimap": box, **({"minimap_at": at} if at else {})}, W, H)
    fh = round(H * 0.33 / 2) * 2
    assert w > 0 and h > 0 and w <= W * render.MINIMAP_W + 1
    assert y >= H * subs.SAFE_TOP and y + h < fh  # below the platform's top bar, above the seam: off the game
    assert x >= W * subs.SAFE_SIDE and x + w <= W * (1 - subs.SAFE_SIDE)
    assert (x < W / 2) is (at == "left")
    assert abs(w / h - box[2] * 1920 / (box[3] * 1080)) < 0.05  # the map's own shape


def test_captions_sit_at_the_seam_and_below_a_headline_while_it_shows(tmp_path):
    lines = open(_ass(tmp_path), encoding="utf-8").read().splitlines()
    style = next(ln for ln in lines if ln.startswith("Style:")).split(",")
    first = next(ln for ln in lines if ln.startswith("Dialogue:")).split(",")
    seam = round(1920 * 0.33)
    assert style[-5] == "8" and seam < int(style[-2]) < seam + 40  # top centre, just under the seam
    cards = seam + int(1920 * render.CARD_TOP) + 3 * int(1920 * render.CARD_SIZE * render.CARD_LINE)
    assert int(first[7]) >= cards  # under the 3-line headline while it shows


def _ff(*args):
    return subprocess.run(["ffmpeg", "-v", "error", "-y", *args], capture_output=True, check=True,
                          timeout=120).stdout


@needs_ffmpeg
@pytest.mark.parametrize("at", [None, "left"])
def test_the_minimap_is_shown_beside_the_camera_and_the_game_stays_whole(tmp_path, at):
    src, out = tmp_path / "src.mp4", tmp_path / "out.mp4"
    enc = ["-c:v", "libx264", "-preset", "ultrafast", "-qp", "0", "-pix_fmt", "yuv444p"]
    # 1920x1080: blue game, a red camera, a yellow minimap in the bottom-right corner
    _ff("-f", "lavfi", "-i", "color=c=0x0000ff:s=1920x1080:r=10:d=1", "-vf",
        "drawbox=x=1344:y=929:w=230:h=140:color=0xff0000:t=fill,"
        "drawbox=x=1686:y=826:w=234:h=254:color=0xffff00:t=fill", *enc, str(src))
    lay = _league(**({"minimap_at": at} if at else {}))
    _ff("-i", str(src), "-filter_complex", render.layout_filter(lay, 1920), "-map", "[v]", *enc, str(out))
    x, y, w, h = render.minimap_box(render.effective(lay), 1080, 1920)

    def px(at_x, at_y):
        crop = f"crop=2:2:{at_x // 2 * 2}:{at_y // 2 * 2}"
        return tuple(_ff("-i", str(out), "-frames:v", "1", "-vf", crop, "-f", "rawvideo", "-pix_fmt", "rgb24",
                         "-")[:3])

    mini, cam = px(x + w // 2, y + h // 2), px(x // 2 if at is None else (x + w + 1080) // 2, 317)
    assert mini[0] > 200 and mini[1] > 200 and mini[2] < 60, mini  # the minimap's yellow
    assert cam[0] > 200 and cam[1] < 60 and cam[2] < 60, cam  # the camera beside it
    for gx, gy in ((540, 1277), (x + w // 2, 640), (x + w // 2, 1500)):
        game = px(gx, gy)
        assert game[2] > 200 and game[0] < 60, (gx, gy, game)  # the game panel: nothing over it


CAM = [0.65, 0.77, 0.23, 0.23]  # a streamer's camera inset beside the minimap, as a preset pins it
PINNED = {"mode": "split", "facecam": CAM, "minimap": MINI}


def test_automatic_posting_split_keeps_title_below_camera_and_captions_clear(tmp_path):
    resolved = {"mode": "split", "facecam": CAM}
    auto = {"mode": "auto", "framing_posting": True, "resolved": resolved}
    assert not render.pinned_split(auto)
    assert render.title_y(auto, 1920) == render.title_y(resolved, 1920)
    assert int(render.title_y(auto, 1920)) > 1920 * render.SPLIT_FRAC
    _ass(tmp_path)
    for i, layout in enumerate((auto, resolved)):
        render.split_ass(tmp_path / "en.ass", tmp_path / f"test{i}.ass", layout, hold=2.8)
    assert (tmp_path / "test0.ass").read_bytes() == (tmp_path / "test1.ass").read_bytes()
    lines = [ln for ln in (tmp_path / "test0.ass").read_text().splitlines() if ln.startswith("Dialogue:")]
    assert r"{\an" in lines[0] and r"{\an" not in lines[-1]


def test_a_pinned_camera_with_a_minimap_fills_its_part_beside_it_and_the_game_fills_the_rest():
    W, H = render.size_for(1920)
    g = render.layout_filter(PINNED, 1920, title_file="hook.txt")
    x, y, w, h = render.minimap_box(PINNED, W, H)
    assert g.startswith("[0:v]split=3[fc][gp][mm];[fc]crop=iw*0.23:ih*0.23:iw*0.65:ih*0.77,")  # its area only
    assert f"[cam][mini]overlay=x={x}:y={y}[top]" in g and "delogo" not in g
    game = render.pinned_fill(PINNED, W, H)["game"]
    assert game[0] + game[2] <= CAM[0] and game[2] > 0.4  # the game panel keeps clear of the stream's camera
    assert f"fontsize={int(H * render.PINNED_HOOK_SIZE)}" in g and f"y={render.title_y(PINNED, 1920)}" in g
    snap = render.snapshot({**PINNED, "presence": {"version": 2, "box": CAM, "refs": []}})
    assert snap["mode"] == "split" and snap["minimap"] == MINI and "render_window" not in snap
    assert snap["presence"]["ok"] is False  # the presence check still decides, as for any pinned split
    middle = render.layout_filter({**PINNED, "facecam": [0.4, 0.3, 0.2, 0.3]}, 1920)
    assert "delogo" in middle  # a camera the crop cannot avoid is hidden in the game picture


@needs_ffmpeg
def test_a_pinned_camera_is_shown_beside_the_minimap_and_not_in_the_game(tmp_path):
    src, out = tmp_path / "src.mp4", tmp_path / "out.mp4"
    enc = ["-c:v", "libx264", "-preset", "ultrafast", "-qp", "0", "-pix_fmt", "yuv444p"]
    # 1920x1080: blue game, the red camera inset at CAM, a yellow minimap in the bottom-right corner
    _ff("-f", "lavfi", "-i", "color=c=0x0000ff:s=1920x1080:r=10:d=1", "-vf",
        "drawbox=x=1248:y=832:w=440:h=248:color=0xff0000:t=fill,"
        "drawbox=x=1688:y=826:w=232:h=254:color=0xffff00:t=fill", *enc, str(src))
    _ff("-i", str(src), "-filter_complex", render.layout_filter(PINNED, 1920), "-map", "[v]", *enc, str(out))
    x, y, w, h = render.minimap_box(PINNED, 1080, 1920)

    def px(at_x, at_y):
        crop = f"crop=2:2:{at_x // 2 * 2}:{at_y // 2 * 2}"
        return tuple(_ff("-i", str(out), "-frames:v", "1", "-vf", crop, "-f", "rawvideo", "-pix_fmt", "rgb24",
                         "-")[:3])

    mini = px(x + w // 2, y + h // 2)
    assert mini[0] > 200 and mini[1] > 200 and mini[2] < 60, mini  # the minimap's yellow
    for cx, cy in ((20, 20), (x // 2, 307), (x - 30, 600)):
        cam = px(cx, cy)
        assert cam[0] > 200 and cam[1] < 60 and cam[2] < 60, (cx, cy, cam)  # the camera fills its part
    for gx in range(10, 1080, 120):
        for gy in (640, 1200, 1900):
            game = px(gx, gy)
            assert game[2] > 200 and game[0] < 60, (gx, gy, game)  # the game panel: no camera, no minimap
