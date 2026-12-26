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


def cropped(n=16, line=219, w=188, right=False, jump=0):
    """A moving game without straight lines, and a camera in the bottom corner whose top edge is at row `line`
    (from the middle of the clip on, `jump` rows lower)."""
    rng = np.random.default_rng(3)
    out = []
    for i in range(n):
        f = np.repeat(rng.integers(120, 255, (1, W, 3), dtype=np.uint8), H, axis=0)
        f[line + (jump if i >= n // 2 else 0):, :w] = 40 + (i * 5) % 40
        out.append(f[:, ::-1] if right else f)
    return np.stack(out)


CUT_FACE = {"cx": 0.166, "cy": 0.707, "fw": 0.107, "fh": 0.23}  # 1.21 x as tall as wide, cut at the forehead


def test_a_camera_that_cuts_the_head_off_is_framed_from_its_own_top_edge():
    for right in (False, True):
        face = {**CUT_FACE, "cx": 1 - CUT_FACE["cx"] if right else CUT_FACE["cx"]}
        d = framing.analyze(cropped(right=right), 1920, 1080, detect=faces(**face))
        assert d["status"] == "automatic" and d["layout"]["mode"] == "fill", d
        x, y, w, h = d["camera"]["crop"]
        assert abs(y - 219 / H) < 0.005 and y + h <= 1.0001  # starts at the edge: no game above the head
        assert (x + w > 0.99 and x > 0.65) if right else (x < 0.01 and w < 0.35)
        g = d["game"]["crop"]
        assert d["game"]["hide"] is None and (g[0] + g[2] <= x if right else g[0] >= x + w)
        assert g[0] < 0.5 < g[0] + g[2]                      # the middle of the game stays in view


def test_a_cut_off_streamer_who_leans_out_of_the_camera_is_still_framed():
    turn = iter(range(16))
    found = faces(**CUT_FACE)
    d = framing.analyze(cropped(), 1920, 1080, detect=lambda f: found(f) if next(turn) % 4 == 0 else [])
    assert d["status"] == "automatic", d                   # the edge proves the camera, not the face


def test_a_whole_face_above_a_straight_line_is_not_taken_for_a_cut_off_camera():
    """E.g. a portrait or a panel in the game under a face that is only there now and then."""
    turn = iter(range(16))
    found = faces(**{**CUT_FACE, "fh": 0.27})
    d = framing.analyze(cropped(), 1920, 1080, detect=lambda f: found(f) if next(turn) % 4 == 0 else [])
    assert d["layout"] == {"mode": "fit"}


def test_a_cut_off_camera_whose_box_is_refused_keeps_the_reason_it_may_post_with():
    other = {"x": 0.02, "y": 0.75, "w": 0.1, "h": 0.2, "score": 0.5}
    both, turn = faces(**CUT_FACE, extra=other), iter(range(16))
    for detect in (both, lambda f: both(f) if next(turn) % 4 == 0 else []):    # steady, and often missed
        d = framing.analyze(cropped(), 1920, 1080, detect=detect)
        assert d["status"] == "review" and framing.CUT_OFF in d["fallbacks"][0], d


def test_a_wide_cut_off_camera_does_not_show_again_beside_the_game():
    for right in (False, True):
        face = {**CUT_FACE, "cx": 1 - CUT_FACE["cx"] if right else CUT_FACE["cx"]}
        d = framing.analyze(cropped(w=240, right=right), 1920, 1080, detect=faces(**face))
        assert d["status"] == "automatic", d
        x, _, w, _ = d["game"]["crop"]
        assert x + w <= 1 - 240 / W if right else x >= 240 / W


def test_without_one_steady_edge_above_the_head_a_cut_off_face_keeps_the_whole_frame():
    for F in (cropped(jump=12), cropped(line=H), frames()):  # it moves, there is none, or a busy picture
        d = framing.analyze(F, 1920, 1080, detect=faces(**CUT_FACE))
        assert d["status"] == "review" and framing.CUT_OFF in d["fallbacks"][0], d
    d = framing.analyze(cropped(), 1920, 1080, detect=faces(**{**CUT_FACE, "cx": 0.5}))
    assert d["layout"] == {"mode": "fit"}                  # a face in the middle is no corner camera
