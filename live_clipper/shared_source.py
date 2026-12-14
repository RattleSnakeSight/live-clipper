"""What a talking clip shows beside its people (live_clipper.talk_layout): a game board (board()), a video
player's controls over it (player()) and the streamer's own camera window (pane()), all measured on the small
analysis frames. Pure apart from numpy."""

from __future__ import annotations

MIN_BOARD = 0.45  # a board under this share of the picture height is not the main thing shown
PARITY = 0.6  # share of the squares' brightness differences that the light/dark alternation must explain
CONTRAST = 12.0  # grey levels (0-255) between the light and the dark squares, at least
PLAYER_LINE = 60.0  # how far a progress line's colour is from the picture just above and below it (0-765)
PANE_AREA = 0.13  # a camera window over this share of the picture is a call participant's, not an inset
PANE_SIDE = 0.4  # share of the frames in which each inner side of a camera window shows as an edge


def still(frames, most: int = 24):
    """The picture as it mostly is over these frames (n, h, w, 3): the median grey of up to `most` of them,
    spread over the cut, so a moving piece, a cursor or an alert does not count."""
    import numpy as np

    f = np.asarray(frames)
    return np.median(f[:: max(1, len(f) // most)].astype(np.float32).mean(axis=3), axis=0)


def board(grey) -> dict | None:
    """A board of 8 x 8 alternating squares in a grey picture (h, w): {"rect": [x, y, w, h] shares of the
    picture, "square": pixels, "parity", "contrast"}, or None. Every square size and place is tried; each
    square is read near its two upper corners, which a piece standing on it leaves free. That reading fits
    for a few pixels either way, so each side of the board is then put on the board's own outer edge."""
    import numpy as np

    g = np.asarray(grey, np.float32)
    h, w = g.shape
    if h < 24 or w < 24:
        return None
    m = g.copy()  # each point with its neighbours, so one odd pixel is not a square's colour
    m[1:-1, 1:-1] = sum(g[1 + a : h - 1 + a, 1 + b : w - 1 + b] for a in (-1, 0, 1) for b in (-1, 0, 1)) / 9
    mm = m * m
    alt = np.where(np.arange(8) % 2, -1.0, 1.0)

    def search(sizes):
        best = None
        for s in sizes:
            rows = np.rint((np.arange(8) + 0.2) * s).astype(int)
            cols = np.rint((np.arange(8)[:, None] + np.array([0.2, 0.8])) * s).astype(int).ravel()
            ny, nx = h - int(rows[-1]), w - int(cols[-1])
            if ny < 1 or nx < 1:
                continue

            def lattice(a, kr, kc, rows=rows, cols=cols, ny=ny, nx=nx):  # the 128 points, every place at once
                across = sum(k * a[:, o : o + nx] for o, k in zip(cols, kc, strict=True))
                return sum(k * across[o : o + ny] for o, k in zip(rows, kr, strict=True)) / 128

            d = lattice(m, alt, np.repeat(alt, 2))
            mean = lattice(m, np.ones(8), np.ones(16))
            var = lattice(mm, np.ones(8), np.ones(16)) - mean * mean
            r2 = np.where(2 * np.abs(d) >= CONTRAST, d * d / np.maximum(var, 1e-3), 0.0)
            y, x = np.unravel_index(int(np.argmax(r2)), r2.shape)
            if best is None or r2[y, x] > best[0]:
                best = (float(r2[y, x]), float(s), int(y), int(x), 2 * abs(float(d[y, x])))
        return best

    lo, hi = MIN_BOARD * h / 8, min(h, w) / 8
    rough = search(np.arange(lo, hi + 1e-6, 1.0))  # a board shows, weaker, a pixel off its square size
    if rough is None or rough[0] < PARITY / 3:
        return None
    best = search(np.arange(max(lo, rough[1] - 1), min(hi, rough[1] + 1) + 1e-6, 0.25))
    if best is None or best[0] < PARITY:
        return None
    r2, s, y, x, contrast = best

    def side(steps, at):  # the strongest step within a third of a square of where the lattice puts the side
        a, b = max(0, int(at - s / 3)), min(len(steps), int(at + s / 3) + 2)
        k = a + int(np.argmax(steps[a:b])) if b > a else 0
        return k + 1 if b > a and steps[k] >= CONTRAST / 2 else at  # steps[k]: from pixel k to k + 1

    y1, x1 = min(h, int(round(y + 8 * s))), min(w, int(round(x + 8 * s)))
    across = np.abs(g[y:y1, 1:] - g[y:y1, :-1]).mean(axis=0)
    down = np.abs(g[1:, x:x1] - g[:-1, x:x1]).mean(axis=1)
    left, right, top, bottom = side(across, x), side(across, x + 8 * s), side(down, y), side(down, y + 8 * s)
    return {
        "rect": [round(left / w, 4), round(top / h, 4), round((right - left) / w, 4),
                 round((bottom - top) / h, 4)],
        "square": round(s, 2),
        "parity": round(r2, 3),
        "contrast": round(contrast, 1),
    }


def pane(frames, face: dict, most: int = 32) -> list[float] | None:
    """The camera window around a face that stays put, [x, y, w, h] shares of the picture, when it is a small
    window with a lasting straight edge on each side that is not the picture's own border (at least two such
    sides): an inset over what the streamer shows. None for a face in a camera that fills the picture, and
    for a large window (a call participant's). The edges are looked for at the usual distance from a face
    and, failing that, nearer above and below: someone leaning in fills more of their window."""
    import numpy as np

    from . import faces

    f = np.asarray(frames)
    if len(f) < 2:
        return None
    lum = faces._lum(f[:: max(1, len(f) // most)])
    _, h, w = lum.shape
    cx, cy = face["x"] + face["w"] / 2, face["y"] + face["h"] / 2
    for near in (1.0, 0.6):
        rect = faces._snap(lum, cx, cy, face["w"], near * face["h"], w, h)
        if rect is None:
            continue
        x0, y0, x1, y1 = rect[0], rect[1], rect[0] + rect[2], rect[1] + rect[3]
        # a side that close to the picture's border is the border
        x0, y0 = 0.0 if x0 < 0.05 else x0, 0.0 if y0 < 0.05 else y0
        x1, y1 = 1.0 if x1 > 0.95 else x1, 1.0 if y1 > 0.95 else y1
        rect = [x0, y0, x1 - x0, y1 - y0]
        sides = faces.side_evidence(lum, rect)
        if rect[2] * rect[3] <= PANE_AREA and len(sides) >= 2 and min(sides.values()) >= PANE_SIDE:
            return [round(float(v), 4) for v in rect]
    return None


def player(frames, rect) -> int:
    """How many of these frames (n, h, w, 3) show a video player's progress line over the lower fifth of a
    board (rect, shares of the picture): a thin line of one strong colour, unlike what is just above and just
    below it, across a fifth of the board's width or more. A marked square or a drawn arrow is not thin; a
    board with such a line is a video being watched, not a game being played."""
    import numpy as np

    f = np.asarray(frames, np.float32)
    if f.ndim != 4 or not len(f):
        return 0
    _, h, w, _ = f.shape
    x0, x1 = int(rect[0] * w), int((rect[0] + rect[2]) * w)
    y0, y1 = max(2, int((rect[1] + 0.8 * rect[3]) * h)), min(h - 2, int((rect[1] + rect[3]) * h) + 2)
    if x1 - x0 < 8 or y1 <= y0:
        return 0
    colour = f[:, y0 - 2 : y1 + 2, x0:x1]
    colour = colour - colour.mean(axis=3, keepdims=True)  # without its brightness: the squares hardly differ
    mid, above, below = colour[:, 2:-2], colour[:, :-4], colour[:, 4:]
    line = (np.abs(mid - above).sum(axis=3) >= PLAYER_LINE) & (np.abs(mid - below).sum(axis=3) >= PLAYER_LINE)
    return int((line.mean(axis=2).max(axis=1) >= 0.2).sum())
