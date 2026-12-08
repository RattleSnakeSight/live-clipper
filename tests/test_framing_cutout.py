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
