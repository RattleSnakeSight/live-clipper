"""Border-less (cut-out) stream cameras: the streamer keyed onto the game at one side, no box around them. The
camera box is set from the steady face only when every check holds; otherwise the whole frame is kept."""
import numpy as np

from live_clipper import framing

W, H = 640, 360


def frames(n=16, seed=1, still_game=False):
    """Moving game noise, the streamer's cut-out down the left side (x 0-150, the full height), no border."""
    rng = np.random.default_rng(seed)
    first = rng.integers(0, 255, (H, W, 3), dtype=np.uint8)
    out = []
    for i in range(n):
        f = first.copy() if still_game else rng.integers(0, 255, (H, W, 3), dtype=np.uint8)
        f[:, :150] = 60 + (i * 5) % 40
        out.append(f)
    return np.stack(out)


def faces(cx=0.11, cy=0.35, fw=0.08, fh=0.2, extra=None):
    def detect(_frame):
        out = [{"x": cx - fw / 2, "y": cy - fh / 2, "w": fw, "h": fh, "score": 0.9}]
        return out + ([extra] if extra else [])

    return detect


def test_a_steady_whole_face_at_the_side_is_framed_as_a_cut_out():
    d = framing.analyze(frames(), 1920, 1080, detect=faces())
    assert d["status"] == "automatic", d
    assert d["camera_kind"].startswith("cut-out")
    box = d["camera"]["inset"]
    assert box[0] == 0.0 and d["game"]["crop"][0] >= box[0] + box[2]  # the game crop keeps clear of it
    assert d["layout"]["mode"] == "fill"


def test_a_face_cut_by_the_cameras_edge_is_not_framed():
    d = framing.analyze(frames(), 1920, 1080, detect=faces(fh=0.16))  # 1.13 x as tall as wide
    assert d["status"] == "review" and d["layout"] == {"mode": "fit"}
    assert "cut off by the edge of the stream's camera" in d["fallbacks"][0]


def test_a_cut_off_face_that_is_often_missed_is_still_named_as_cut_off():
    def why(k, fh, spread=2):
        found, turn = faces(fh=fh), iter(range(16))
        there = [i % spread == 0 and i < k * spread for i in range(16)]
        d = framing.analyze(frames(), 1920, 1080, detect=lambda f: found(f) if there[next(turn)] else [])
        assert d["status"] == "review" and d["layout"] == {"mode": "fit"}
        return d["fallbacks"][0]

    assert framing.CUT_OFF in why(7, 0.16)          # in 44 % of the frames, and cut where it is seen
    assert "no steady streamer face" in why(7, 0.2)  # whole, but not steady
    assert "no steady streamer face" in why(3, 0.16)  # a stray find proves nothing
    assert "no steady streamer face" in why(7, 0.16, spread=1)  # gone for half of the clip


def test_only_a_camera_at_the_side_all_through_the_clip_is_named_as_cut_off():
    """This name lets a gameplay clip post by itself (framing_review), so every other doubt keeps its own."""
    def why(detect):
        return framing.analyze(frames(), 1920, 1080, detect=detect)["fallbacks"][0]

    assert framing.CUT_OFF in why(faces(fh=0.16))
    assert framing.CUT_OFF not in why(faces(cx=0.5, fh=0.16))    # a face in the middle, e.g. a game character
    assert framing.CUT_OFF not in why(faces(cx=0.06, fw=0.03, fh=0.06))  # a portrait in the game
    assert framing.CUT_OFF not in why(faces(cx=0.35, fw=0.17, fh=0.3))   # large, but nearer the middle
    left, right = faces(fh=0.16), faces(cx=0.89, fh=0.16)
    turn = iter(range(16))
    assert framing.CUT_OFF not in why(lambda f: left(f) if next(turn) < 9 else [])  # one stray find later
    turn = iter(range(16))
    assert framing.CUT_OFF in why(lambda f: left(f) if next(turn) not in range(2, 8) else [])  # leaning out
    turn = iter(range(16))
    assert framing.CUT_OFF not in why(lambda f: (left if next(turn) < 8 else right)(f))  # it changes sides


def test_a_menu_or_paused_game_beside_the_camera_is_not_framed():
    d = framing.analyze(frames(still_game=True), 1920, 1080, detect=faces())
    assert d["status"] == "review" and "does not move" in d["fallbacks"][0]


def test_two_faces_in_the_camera_area_are_not_framed():
    other = {"x": 0.07, "y": 0.6, "w": 0.08, "h": 0.2, "score": 0.9}
    d = framing.analyze(frames(), 1920, 1080, detect=faces(extra=other))
    assert d["status"] == "review" and "more than one face" in d["fallbacks"][0]


def test_a_face_away_from_the_sides_is_not_taken_for_a_cut_out():
    d = framing.analyze(frames(), 1920, 1080, detect=faces(cx=0.5))
    assert d["status"] == "review" and d["layout"] == {"mode": "fit"}
