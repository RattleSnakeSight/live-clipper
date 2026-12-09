"""Cut/render parity against results recorded with the original implementation (data/cutting_ref.json).

Generates the same synthetic sources as the original harness (testsrc2 + sine with a frame-number marker,
MPEG-TS),
segments them with the capture command, runs the public cut/render code through PublicAdapter and compares:
cut boundaries and stored reasons, epochs, ffprobe properties (codec, size, fps, pix_fmt, audio rate/channels,
durations, start offsets incl. the late video start of input-side seeks), ffmpeg command lines, filtergraphs,
caption files and pure render facts. Durations: +-1 output frame + 1 AAC frame."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
from adapter import PublicAdapter  # noqa: E402
from normalize import norm_args, norm_layout, props, summarize  # noqa: E402

pytestmark = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="needs ffmpeg"
)
INP = json.loads((HERE / "data" / "cutting_inputs.json").read_text(encoding="utf-8"))
REF = json.loads((HERE / "data" / "cutting_ref.json").read_text(encoding="utf-8"))
TOL = 0.034 + 0.022 + 0.005  # one output frame @30 + one AAC frame (+ rounding)
T0, LAT = INP["timeline"]["T0"], INP["timeline"]["latency_s"]


def make_source(spec: dict, out: Path) -> None:
    vf, dur = spec["video"], spec["duration_s"]
    rate = int(vf.split("r=")[1].split(":")[0])
    exprs = [
        f"16+40*floor(floor(N/{rate})/10)",
        f"16+20*mod(floor(N/{rate}),10)",
        f"16+30*floor(mod(N,{rate})/10)",
        f"16+20*mod(mod(N,{rate}),10)",
    ]
    graph = f"{vf}:d={dur}[bg];"
    for i, e in enumerate(exprs):
        graph += f"color=c=black:s=64x64:r={rate}:d={dur},format=yuv420p,geq=lum='{e}':cb=128:cr=128[p{i}];"
    graph += (
        "[bg][p0]overlay=0:0[o0];[o0][p1]overlay=64:0[o1];[o1][p2]overlay=128:0[o2];[o2][p3]overlay=192:0,"
        "format=yuv420p[v]"
    )
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"{spec['audio']}:d={dur}",
            "-filter_complex",
            graph,
            "-map",
            "[v]",
            "-map",
            "0:a",
            "-t",
            str(dur),
            *spec["encode"],
            str(out),
        ],
        check=True,
        timeout=600,
    )


def segment(src: Path, run_dir: Path, seconds: float) -> list:
    """The capture command (stream copy into 2 s MPEG-TS segments + a live CSV list)."""
    run_dir.mkdir(parents=True)
    csv = run_dir / "segments.csv"
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-fflags",
            "+genpts",
            "-i",
            str(src),
            "-map",
            "0:v:0",
            "-map",
            "0:a:0?",
            "-c",
            "copy",
            "-f",
            "segment",
            "-segment_time",
            str(seconds),
            "-segment_format",
            "mpegts",
            "-segment_list",
            str(csv),
            "-segment_list_type",
            "csv",
            "-segment_list_flags",
            "live",
            "-reset_timestamps",
            "0",
            str(run_dir / "s%06d.ts"),
        ],
        check=True,
        timeout=300,
    )
    segs = []
    for ln in csv.read_text().splitlines():
        p = ln.strip().split(",")
        if len(p) >= 3:
            segs.append(
                {"name": p[0], "path": str(run_dir / p[0]), "pts_start": float(p[1]), "pts_end": float(p[2])}
            )
    return segs


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    d = tmp_path_factory.mktemp("parity")
    segs = {}
    for k in ("src60", "src30"):
        spec = INP["sources"][k]
        make_source(spec, d / spec["file"])
        segs[k] = segment(d / spec["file"], d / f"seg_{k}", INP["segmenting"]["segment_seconds"])
    return d, segs


@pytest.fixture(scope="module")
def adapter():
    return PublicAdapter()


def close(got, exp, tol=0.02):
    if isinstance(exp, (int, float)) and not isinstance(exp, bool) and isinstance(got, (int, float)):
        return abs(got - exp) <= tol
    return got == exp


def assert_props(got: dict, exp: dict, where: str, keyframes: bool = True):
    assert got["exists"] == exp["exists"], where
    if not exp["exists"]:
        return
    assert close(got["format_duration"], exp["format_duration"], TOL), (where, got, exp)
    for kind in ("video", "audio"):
        assert (kind in got) == (kind in exp), (where, kind)
        for k, v in (exp.get(kind) or {}).items():
            tol = TOL if k == "duration" else 0.02
            assert close(got[kind][k], v, tol), (where, kind, k, got[kind][k], v)
    if "faststart" in exp:
        assert got["faststart"] == exp["faststart"], where
    if keyframes and "keyframes" in exp:
        assert got["keyframes"] == pytest.approx(exp["keyframes"], abs=0.02), where


def cut_record(res, rel0: float) -> dict:
    return {
        "ok": res.ok,
        "start_rel": round(res.start - rel0, 4),
        "end_rel": round(res.end - rel0, 4),
        "source_t0_rel": round(res.source_t0 - rel0, 4),
        "trim_in": round(res.trim_in, 4),
        "duration": round(res.duration, 4),
        "truncated": res.truncated,
        "epoch": res.epoch,
        "files": res.files,
        "layout": res.layout,
        "error": res.error,
    }


def test_segments_match_the_recorded_capture_split(media):
    _, segs = media
    for k, ss in segs.items():
        exp = REF["segments"][k]
        assert [s["name"] for s in ss] == [s["name"] for s in exp]
        for a, b in zip(ss, exp, strict=True):
            assert close(a["pts_start"], b["pts_start"], 0.001) and close(a["pts_end"], b["pts_end"], 0.001)


@pytest.mark.parametrize("case", INP["live_cuts"], ids=lambda c: c["id"])
def test_live_cut(media, adapter, tmp_path, case):
    d0, segsets = media
    segs = segsets[case["source"]]
    rel0 = segs[0]["pts_start"] + T0 + LAT
    pre, post = INP["roll"]["pre_roll_s"], INP["roll"]["post_roll_s"]
    (ws, we), _ = adapter.window_for(rel0 + case["action_rel"], pre, post)
    prefer = rel0 + case.get("prefer_rel", case["action_rel"])
    out = tmp_path / case["id"]
    res, events, epochs, _ = asyncio.run(
        adapter.cut(
            segs,
            case.get("index") or {},
            T0,
            LAT,
            ws,
            we,
            out,
            json.loads(json.dumps(case["layout"])),
            1280,
            "veryfast",
            30,
            prefer,
            case.get("segment_timeout_s", 20.0),
        )
    )
    rec, exp = cut_record(res, rel0), REF["live_cuts"][case["id"]]
    assert [round(ws - rel0, 4), round(we - rel0, 4)] == exp["window_rel"]
    for k in (
        "ok",
        "start_rel",
        "end_rel",
        "source_t0_rel",
        "trim_in",
        "duration",
        "truncated",
        "epoch",
        "files",
        "layout",
        "error",
    ):
        assert close(rec[k], exp[k]), (k, rec[k], exp[k])
    for k, v in case["expect"].items():  # the implementation-neutral expectations too
        if k != "note":
            assert close(rec[k], v), (k, rec[k], v)
    assert [{"id": e["id"], "reason": e["reason"], "n": e["n"]} for e in epochs] == exp["epochs"]
    for name in ("preview.mp4", "audio.wav", "source.ts"):
        assert_props(props(summarize(out / name)), exp["outputs"][name], f"{case['id']}/{name}")


@pytest.mark.parametrize("name", list(INP["layout_previews"]["layouts"]))
def test_layout_preview(media, adapter, tmp_path, name):
    _, segsets = media
    lp = INP["layout_previews"]
    lay = lp["layouts"][name]
    segs = segsets[lp["source"]]
    rel0 = segs[0]["pts_start"] + T0 + LAT
    exp = REF["layout_previews"][name]
    assert adapter.render.layout_filter(json.loads(json.dumps(lay)), 1280, fps=30) == pinned_window(
        exp["filter_complex"], lay)
    res, _, _, _ = asyncio.run(
        adapter.cut(
            segs,
            {},
            T0,
            LAT,
            rel0 + lp["start_rel"],
            rel0 + lp["end_rel"],
            tmp_path,
            json.loads(json.dumps(lay)),
            1280,
            "veryfast",
            30,
            rel0 + lp["start_rel"],
            20.0,
        )
    )
    rec = cut_record(res, rel0)
    for k, v in exp["cut"].items():
        if k not in ("window_rel", "prefer_rel", "first_frame_error_s"):
            assert close(rec[k], v), (k, rec[k], v)
    assert_props(props(summarize(tmp_path / "preview.mp4", kf=False)), exp["preview"], name)


@pytest.fixture(scope="module")
def base_cut(media, adapter, tmp_path_factory):
    """The mid_unaligned live cut whose source.ts every final render starts from."""
    _, segsets = media
    case = next(c for c in INP["live_cuts"] if c["id"] == INP["final_renders"]["from_live_cut"])
    segs = segsets[case["source"]]
    rel0 = segs[0]["pts_start"] + T0 + LAT
    (ws, we), _ = adapter.window_for(
        rel0 + case["action_rel"], INP["roll"]["pre_roll_s"], INP["roll"]["post_roll_s"]
    )
    out = tmp_path_factory.mktemp("base")
    res, _, _, _ = asyncio.run(
        adapter.cut(
            segs,
            {},
            T0,
            LAT,
            ws,
            we,
            out,
            {"mode": "fit"},
            1280,
            "veryfast",
            30,
            rel0 + case["action_rel"],
            20.0,
        )
    )
    return out, res


def words_uniform(seg: dict) -> dict:
    ws = seg["text"].split()
    step = (seg["end"] - seg["start"]) / max(1, len(ws))
    return {
        **seg,
        "words": [
            {"start": seg["start"] + i * step, "end": seg["start"] + (i + 1) * step - 0.02, "word": w}
            for i, w in enumerate(ws)
        ],
    }


def render_case(adapter, base_cut, tmp_path, case, settings=None):
    base_dir, res = base_cut
    fr = INP["final_renders"]
    shutil.copy2(base_dir / "source.ts", tmp_path / "source.ts")
    files = {"source": "source.ts", "trim_in": round(res.trim_in, 4), "duration": round(res.duration, 4)}
    if case.get("trim"):
        a, b = case["trim"]
        files = {**files, "trim_in": files["trim_in"] + a, "duration": b - a}
    caps = {}
    if case.get("captions") and case.get("lang"):
        tr = INP["caption_transcript"]
        adapter.captions_files(
            tmp_path,
            case["lang"],
            adapter.build_cues([words_uniform(s) for s in tr["segments"]]),
            tr["play_res_final"],
        )
        caps[case["lang"]] = {"ass": f"captions/{case['lang']}.ass", "status": "ready"}
    clip = {
        "id": 1,
        "files": files,
        "captions": caps,
        "layout": json.loads(json.dumps(case["layout"])),
        "title": "",
    }
    height = fr["settings"][case.get("height_key", "final_height")]
    out = tmp_path / (f"final_{case['lang']}.mp4" if case.get("lang") else "preview.mp4")
    rc, err, cmds, _, lay_after = asyncio.run(
        adapter.render_clip(
            tmp_path, clip, out, height, case.get("lang"), case.get("title"), settings or fr["settings"], None
        )
    )
    return rc, err, cmds, lay_after, out


def pinned_window(graph: str, lay: dict) -> str:
    """The original's split graph with the one deliberate change for a split with its own camera area (docs/
    DEVIATIONS.md, "Pinned split"): the top panel shows the panel-shaped window around the whole area, padded,
    instead of the area itself scaled to fill. Automatic splits keep the original graph."""
    from live_clipper import render

    if not render.pinned_split(lay):
        return graph
    W, fh = re.search(r"crop=(\d+):(\d+):\(iw-ow\)/2:\(ih-oh\)\*0\.3\[top\]", graph).groups()
    x, y, w, h = render.render_window(lay["facecam"], lay.get("facecam_frac", render.SPLIT_FRAC), lay.get("source"))
    top = (f"[fc]crop=iw*{w}:ih*{h}:iw*{x}:ih*{y},scale={W}:{fh}:force_original_aspect_ratio=decrease:"
           f"flags=lanczos,pad={W}:{fh}:(ow-iw)/2:(oh-ih)/2[top]")
    return re.sub(r"\[fc\][^\[]*\[top\]", lambda _: top, graph)


def exact_cut(args: list, lay: dict | None = None) -> list:
    """The original's final command with the one deliberate change (docs/DEVIATIONS.md, "Exact cut of
    MPEG-TS finals"): no input-side `-ss`, the same cut made inside the graph (trim + setpts before every
    filter, so subtitles and the headline run on the clip's clock) and on the audio (atrim + asetpts)."""
    i = args.index("-i")
    assert args[i - 2] == "-ss", args[:4]
    start, dur = args[i - 1], args[args.index("-t") + 1]
    cut = f"start={start}:duration={dur}"
    out = args[: i - 2] + args[i:]
    g = out.index("-filter_complex") + 1
    out[g] = pinned_window(out[g], lay or {}).replace("[0:v]", f"[0:v]trim={cut},setpts=PTS-STARTPTS,", 1)
    a = out.index("0:a:0?") + 1
    return out[:a] + ["-af", f"atrim={cut},asetpts=PTS-STARTPTS"] + out[a:]


@pytest.mark.parametrize("case", INP["final_renders"]["cases"], ids=lambda c: c["id"])
def test_final_render(adapter, base_cut, tmp_path, case):
    exp = REF["final_renders"][case["id"]]
    rc, err, cmds, lay_after, out = render_case(adapter, base_cut, tmp_path, case)
    assert rc == exp["rc"] == 0, err
    assert [norm_args(c["args"]) for c in cmds] == [exact_cut(a, case["layout"]) for a in exp["ffmpeg_args"]]
    got_lay, exp_lay = norm_layout(lay_after), exp["layout_after"]
    assert got_lay == exp_lay
    # the original's video started at the next keyframe after the cut; the exact cut starts it at 0, with the
    # audio, for the whole duration (docs/DEVIATIONS.md)
    want = json.loads(json.dumps(exp["output"]))
    if want.get("video"):
        want["video"].update(start_time=0.0, duration=want["audio"]["duration"])
    assert_props(props(summarize(out)), want, case["id"], keyframes=False)


def test_accurate_seek_setting_gives_the_same_exact_cut(adapter, base_cut, tmp_path):
    case = INP["final_renders"]["cases"][0]
    settings = {**INP["final_renders"]["settings"], "accurate_seek": True}
    rc, err, cmds, _, out = render_case(adapter, base_cut, tmp_path, case, settings)
    assert rc == 0, err
    args = cmds[0]["args"]
    assert "-ss" not in args and "trim=start=" in args[args.index("-filter_complex") + 1]
    p = props(summarize(out, kf=False))
    assert p["video"]["start_time"] <= 0.05 and abs(p["video"]["duration"] - 30.0) <= TOL


def test_captions_and_render_facts(adapter, tmp_path):
    tr = INP["caption_transcript"]
    cues = adapter.build_cues([words_uniform(s) for s in tr["segments"]])
    exp = REF["captions"]
    # Changed on purpose (docs/DEVIATIONS.md, "Word-timed captions"): cues end at every sentence end and hold at
    # most 8 words / 3 s, and the burned-in ASS reveals each word at its onset. What stays the same is compared
    # with the original exactly: the words and their order, the cue line format, the ASS header and styles, the
    # split layout's style rewrite.
    words = lambda cs: " ".join(c["text"] for c in cs).split()  # noqa: E731
    assert words(cues) == words(exp["cues"])
    assert all(len(c["text"].split()) <= 8 and len(c["text"].split("\n")) <= 2 for c in cues)
    assert all(a["end"] <= b["start"] for a, b in zip(cues, cues[1:], strict=False))
    fp = adapter.captions_files(tmp_path / "preview", "en", cues, tr["play_res_preview"])
    ff = adapter.captions_files(tmp_path / "final", "en", cues, tr["play_res_final"])
    srt = Path(fp["srt"]).read_text(encoding="utf-8")
    assert re.sub(r"[\d:,]+ --> [\d:,]+", "T", srt).split("\n")[:2] == re.sub(
        r"[\d:,]+ --> [\d:,]+", "T", exp["srt"]).split("\n")[:2]  # same block format
    assert Path(fp["vtt"]).read_text(encoding="utf-8").startswith(exp["vtt"].split("\n\n")[0])
    # Changed on purpose (docs/DEVIATIONS.md, "subtitles inside the platform-safe area"): a vertical style's
    # margins are raised to the safe area; everything else in the header matches the original exactly.
    from live_clipper.captions import subs

    margins = re.compile(r"^(Style: .*),(\d+),(\d+),(\d+),(\d+)$", re.M)

    def head(s, keep=False):
        h = s.split("[Events]")[0]
        return h if keep else margins.sub(r"\1,ML,MR,MV,\5", h)

    def style_margins(s):
        return [tuple(int(v) for v in m.groups()[1:4]) for m in margins.finditer(head(s, True))]

    for files, key, res in ((fp, "ass_720x1280", (720, 1280)), (ff, "ass_1080x1920", (1080, 1920))):
        ours = Path(files["ass"]).read_text(encoding="utf-8")
        assert head(ours) == head(exp[key])
        safe = subs.safe_margins(subs.default_style(res), res)
        assert style_margins(ours) == [(safe["margin_l"], safe["margin_r"], safe["margin_v"])]
        assert all(a >= b for a, b in zip(style_margins(ours)[0], style_margins(exp[key])[0], strict=True))
    sp = adapter.split_ass(
        Path(ff["ass"]), tmp_path / "split_en.ass", {"mode": "split", "facecam": [0, 0, 0.25, 0.3]}
    )
    split = Path(sp).read_text(encoding="utf-8")
    assert head(split) == head(exp["split_ass_1080x1920"])
    assert style_margins(split)[0][2] == style_margins(exp["split_ass_1080x1920"])[0][2]  # the seam: unchanged
    R, facts = adapter.render, REF["render_facts"]
    assert {str(h): list(R.size_for(h)) for h in (1280, 1920, 640)} == facts["size_for"]
    assert {
        f"{c}/{s}": R.fps_cap(c, s)
        for c, s in ((30, 60.0), (30, 30.0), (30, 29.97), (60, 30.0), (30, None), (0, 60.0), (30, 30.02))
    } == facts["fps_cap"]
    cam = {"mode": "split", "facecam": [0, 0, 0.25, 0.3]}
    assert {
        m: R.title_y({"mode": "auto", "resolved": cam} if m == "split" else {"mode": m}, 1920)
        for m in ("fit", "split", "crop", "stack")
    } == facts["title_y"]
    # Changed on purpose (docs/DEVIATIONS.md, "Pinned split"): with its own camera area the headline sits just
    # below the seam (614 + gap 23 + half its 61 px size), never over the camera panel.
    assert R.title_y(cam, 1920) == "667"
    assert (
        R.wrap_title("Zentorno slams into the gas station — chat loses it badly today", 20)
        == facts["wrap_title_20"]
    )
    assert {
        "none": R.channel_layout(None),
        "legacy_fit": R.channel_layout({"mode": "fit"}),
        "pinned_fit": R.channel_layout({"mode": "fit", "pin": True}),
        "crop": R.channel_layout({"mode": "crop", "cx": 0.3}),
    } == facts["channel_layout"]
    g = R.layout_filter(
        {"mode": "fit"},
        1920,
        ass="captions/en.ass",
        title_file="hook_en_1_2.txt",
        font="/usr/share/fonts/opentype/inter/Inter-ExtraBold.otf",
        fps=30,
    )
    assert norm_args([g])[0] == facts["filter_final_fit_ass_title"]
