"""Whether each subtitle of a vertical post, as actually drawn, stays inside the area TikTok, Reels and Shorts
overlays leave free (subs.SAFE_*): the finished subtitle file is drawn alone on a grey picture, ten frames a
second, and every phrase with a pixel (outline and shadow included) outside that box is reported, so a person
checks it before the clip is posted instead of it being treated as safe."""
from __future__ import annotations

import re
import subprocess
import threading
from pathlib import Path

from ..proc import BACKGROUND
from ..render import INPUT_THREADS
from . import subs

FPS = 10
GREY = 128
TAG = re.compile(r"\{[^}]*\}")


def _t(s: str) -> float:
    h, m, x = s.split(":")
    return int(h) * 3600 + int(m) * 60 + float(x)


def _events(ass: str) -> tuple[tuple[int, int], list[str], list[tuple[float, str, str]]]:
    """(play_res, the file's lines before the events, [(start, phrase, drawn text)] of each Dialogue)."""
    w = int(re.search(r"PlayResX:\s*(\d+)", ass).group(1))
    h = int(re.search(r"PlayResY:\s*(\d+)", ass).group(1))
    head, events = [], []
    for line in ass.splitlines():
        if line.startswith("Dialogue:"):
            f = line.split(",", 9)
            words = [TAG.sub("", x) for x in re.split(r"\\N| ", f[9])]
            events.append((_t(f[1]), " ".join(x for x in words if x), ",".join(f[3:])))
        else:
            head.append(line)
    return (w, h), head, events


def unfit(ass_path, fontsdir=None, timeout: float = 300, *, bands=()) -> list[dict]:
    """[{"start", "phrase"}] of the phrases drawn partly outside the safe area of a vertical picture; [] for a
    picture that is not vertical. Every distinct state of the subtitles (each word reveal step, however short)
    is drawn once, so nothing on screen for a moment is skipped. Raises when they cannot be drawn (unknown is
    not safe)."""
    import tempfile

    import numpy as np

    (w, h), head, events = _events(Path(ass_path).read_text(encoding="utf-8"))
    if h <= w or not events:
        return []
    # A repeated phrase in another shot can have the same position but less room.
    # The caller splits cues at the shot boundaries used to place them.
    states: dict[tuple[str, float, float], tuple[float, str]] = {}
    for start, phrase, drawn in events:
        top, bottom = next(((lo, hi) for a, b, lo, hi in bands if a <= start < b), (0, 1))
        states.setdefault((drawn, top, bottom), (start, phrase))
    box = (w * subs.SAFE_SIDE, h * subs.SAFE_TOP, w * (1 - subs.SAFE_SIDE), h * (1 - subs.SAFE_BOTTOM))
    slot = 1 / FPS
    lines = head + [f"Dialogue: 0,{_ts(i * slot)},{_ts((i + 1) * slot)},{d}"
                    for i, (d, _, _) in enumerate(states)]
    with tempfile.TemporaryDirectory() as tmp:
        sheet = Path(tmp) / "states.ass"
        sheet.write_text("\n".join(lines) + "\n", encoding="utf-8")
        vf = "ass='" + sheet.as_posix().replace(":", "\\:") + "'"
        if fontsdir:
            vf += ":fontsdir='" + Path(fontsdir).as_posix().replace(":", "\\:") + "'"
        found: dict[str, float] = {}
        order = [(start, phrase, max(box[1], lo * h), min(box[3], hi * h))
                 for (_, lo, hi), (start, phrase) in states.items()]
        k = 0
        expired = threading.Event()
        with open(Path(tmp) / "ffmpeg.err", "w+b") as err:  # a file, not a pipe: a chatty FFmpeg cannot block
            p = subprocess.Popen(["ffmpeg", "-v", "error", *INPUT_THREADS, "-f", "lavfi", "-i",
                                  f"color=0x808080:s={w}x{h}:r={FPS}:d={len(states) * slot:.2f}", "-vf", vf,
                                  "-frames:v", str(len(states)), "-threads:v", "1", "-f", "rawvideo", "-pix_fmt", "gray", "-"],
                                 stdout=subprocess.PIPE, stderr=err, **BACKGROUND)

            def stop():  # the whole drawing, reads included, is bounded: a stalled FFmpeg is ended
                expired.set()
                p.kill()

            watchdog = threading.Timer(timeout, stop)
            watchdog.start()
            try:  # one frame at a time: many states at full size do not fit in memory at once
                while len(buf := p.stdout.read(w * h)) == w * h:
                    g = np.frombuffer(buf, np.uint8).reshape(h, w)
                    start, phrase, top, bottom = order[k] if k < len(order) else (0.0, "", 0, h)
                    k += 1
                    ys, xs = np.nonzero(np.abs(g.astype(np.int16) - GREY) > 6)
                    if len(xs) and not (xs.min() >= box[0] and ys.min() >= top and xs.max() < box[2]
                                        and ys.max() < bottom):
                        found.setdefault(phrase, round(start, 2))
                rc = p.wait()
            finally:
                watchdog.cancel()
                if p.poll() is None:
                    p.kill()
                p.wait()
                p.stdout.close()
            err.seek(0)
            why = err.read()[-200:].decode(errors="replace")
    if expired.is_set():
        raise TimeoutError(f"drawing the subtitles to check them took longer than {timeout:g} s")
    if rc != 0 or k < len(states):
        raise RuntimeError(f"the subtitles could not be drawn to check them: {why}")
    return [{"start": s, "phrase": text} for text, s in sorted(found.items(), key=lambda kv: kv[1])]


def _ts(t: float) -> str:
    return f"{int(t // 3600)}:{int(t % 3600 // 60):02d}:{t % 60:05.2f}"
