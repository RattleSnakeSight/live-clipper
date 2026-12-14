"""What a talking clip shows beside its people: a measured game board keeps the board and the people in the
picture together, and the streamer's own camera window is found by its edges whatever the size of the face in
it. All pictures here are drawn by the tests."""

import pytest

np = pytest.importorskip("numpy")

from live_clipper import shared_source as S  # noqa: E402
from live_clipper import talk_layout as T  # noqa: E402

H, W = 180, 320  # the analysis frames
SW, SH = 1920, 1080  # the source they stand for
N = 40
TIMES = [(i + 0.5) / T.FPS for i in range(N)]
GUEST = {"x": 0.773, "y": 0.289, "w": 0.077, "h": 0.174}  # in the bordered window, upper right
HOST = {"x": 0.80, "y": 0.667, "w": 0.083, "h": 0.182}  # below it, no border of its own


def board(x0=13, y0=2, s=22, pieces=()):
    """A grey picture with an 8 x 8 board at (x0, y0), squares of s pixels, black around it; a piece is a
    blob over the middle and lower part of its square."""
    g = np.zeros((H, W), np.float32)
    for i in range(8):
        for j in range(8):
            g[y0 + i * s : y0 + (i + 1) * s, x0 + j * s : x0 + (j + 1) * s] = 225 if (i + j) % 2 == 0 else 150
    for i, j, v in pieces:
        g[y0 + i * s + 6 : y0 + (i + 1) * s - 1, x0 + j * s + 4 : x0 + (j + 1) * s - 4] = v
    return g


def room(seed=1):
    """A camera's own picture: soft, uneven, no straight edges."""
    y, x = np.mgrid[0:H, 0:W].astype(np.float32)
    soft = 110 + 40 * np.sin(x / (23 + seed) + y / 31) + 30 * np.cos(y / (17 + seed) - x / 41)
    return soft.astype(np.float32)


def stream(mirrored=False):
    """A board on the left, two camera windows one above the other on the right: the upper one with a bright
    border, the lower one without."""
    g = board()
    g[32:110, 195:317] = room(2)[32:110, 195:317]
    g[32:110, [195, 316]] = g[[32, 109], 195:317] = 230
    g[114:180, 234:320] = room(3)[114:180, 234:320]
    return g[:, ::-1] if mirrored else g


def frames(grey, n=N, live=0):
    """n frames of the picture; live: a camera's grain, grey levels either way (a still picture has none)."""
    f = np.repeat(grey[None], n, axis=0) + np.random.default_rng(0).uniform(-live, live, (n, H, W))
    return np.repeat(f[..., None], 3, axis=3).clip(0, 255).astype(np.uint8)


def flip(f):
    return {**f, "x": 1 - f["x"] - f["w"]}


def plan(faces, grey, live=0):
    return T.plan(faces, TIMES, SW, SH, N / T.FPS, frames=frames(grey, live=live))


def holds(crop, f):
    """The face is whole inside the crop (source pixels)."""
    x, y, w, h = crop
    x0, y0, x1, y1 = f["x"] * SW, f["y"] * SH, (f["x"] + f["w"]) * SW, (f["y"] + f["h"]) * SH
    return x <= x0 and x1 <= x + w and y <= y0 and y1 <= y + h


def apart(a, b):
    return a[0] + a[2] <= b[0] or b[0] + b[2] <= a[0] or a[1] + a[3] <= b[1] or b[1] + b[3] <= a[1]


def test_a_board_is_measured_where_it_is_with_pieces_on_it_and_mirrored():
    opening = [(i, j, 30 if i < 2 else 245) for i in (0, 1, 6, 7) for j in range(8)]
    cases = ((board(), 13), (board(pieces=opening), 13), (board(120, 2), 120),
             (board()[:, ::-1], W - 13 - 176))
    for g, x in cases:
        found = S.board(g)
        assert found and found["parity"] > 0.8, found
        bx, by, bw, bh = found["rect"]
        assert abs(bx * W - x) <= 1 and abs(by * H - 2) <= 1, found  # to the pixel: no edge of it is cut
        assert abs(bw * W - 176) <= 2 and abs(bh * H - 176) <= 2, found


def test_what_is_not_a_board_is_not_one():
    stripes = np.zeros((H, W), np.float32)
    stripes[:, (np.arange(W) // 22) % 2 == 0] = 225  # alternates one way only
    coarse = np.kron(np.indices((4, 4)).sum(axis=0) % 2, np.ones((44, 44)))[:H, :176] * 200  # 4 x 4 squares
    small = board(s=9)  # a board under MIN_BOARD of the height: a thumbnail, not the main thing
    faint = 100 + (board() > 200) * 6  # squares that differ by less than CONTRAST
    for g in (stripes, np.pad(coarse, ((0, 0), (0, W - 176))), small, faint, room(), np.full((H, W), 90.0)):
        assert S.board(g) is None
    assert S.board(np.zeros((10, 10))) is None


def test_a_board_and_two_cameras_show_the_whole_board_and_both_people_and_may_post():
    for mirrored in (False, True):
        guest, host = (flip(GUEST), flip(HOST)) if mirrored else (GUEST, HOST)
        parts = plan([[guest, host]] * N, stream(mirrored))  # nothing moves: a still board is kept too
        assert [p["kind"] for p in parts] == ["shared"] and parts[0]["flags"] == [], parts
        p = parts[0]
        a, b = sorted(p["panels"][:2], key=lambda c: c[1])  # the upper window's person, then the lower
        whole = p["panels"][2]
        left = 13 * 6 if not mirrored else (W - 13 - 176) * 6
        assert whole[0] <= left and left + 176 * 6 <= whole[0] + whole[2]
        assert whole[1] <= 12 and whole[1] + whole[3] >= 178 * 6
        assert holds(a, guest) and holds(b, host) and not holds(a, host) and not holds(b, guest)
        assert apart(a, whole) and apart(b, whole) and apart(a, b)
        assert 32 * 6 <= a[1] and a[1] + a[3] <= 110 * 6  # the upper crop stays inside its own window
        assert p["band"][1] - p["band"][0] == pytest.approx(T.BAND, abs=0.002)
        assert T.SAFE[0] <= p["band"][0] and p["band"][1] <= T.SAFE[1]
        assert [bx[0] for bx in p["boxes"]] == [0.0, 0.5, 0.0] and p["proof"]["people"] == "close"
        rec = {"mode": "talk", "talk_version": T.VERSION, "source": [SW, SH], "parts": parts,
               "window": {"duration": N / T.FPS}}
        assert T.verified({**T.summary(rec), "mode": "talk"}) is None
        assert "overlay" in T.graph(rec, 1080, 1920)


def test_one_person_beside_a_board_gets_the_same_size_in_the_middle_and_a_face_on_the_board_is_no_one():
    portrait = {"x": 0.25, "y": 0.4, "w": 0.05, "h": 0.1}  # a result card's picture on the board
    parts = plan([[HOST, portrait]] * N, stream())
    assert [p["kind"] for p in parts] == ["shared"] and len(parts[0]["panels"]) == 2
    assert parts[0]["boxes"][0][0] == 0.25 and parts[0]["boxes"][0][2] == 0.5
    assert holds(parts[0]["panels"][0], HOST)


def test_a_face_missed_for_a_moment_beside_a_board_does_not_change_the_layout():
    both = plan([[GUEST, HOST]] * N, stream())
    for faces in ([[GUEST, HOST]] * 37 + [[HOST]] * 3, [[HOST]] * 3 + [[GUEST, HOST]] * 37):  # 0.75 s
        parts = plan(faces, stream())
        assert len(parts) == 1 and parts[0]["panels"] == both[0]["panels"] and parts[0]["flags"] == []
        assert (parts[0]["start"], parts[0]["end"]) == (0.0, 10.0)
    gone = plan([[GUEST, HOST]] * 20 + [[HOST]] * 20, stream())  # for 5 s: the other person is alone
    assert [len(p["panels"]) for p in gone] == [3, 2] and gone[1]["start"] == 5.0


def test_people_all_round_a_board_or_more_than_two_keep_everyone_and_wait_for_a_person():
    g = board(72, 2)  # the board in the middle
    around = plan([[{**HOST, "x": 0.03}, HOST]] * N, g)
    assert [p["kind"] for p in around] == ["wide"] and around[0]["flags"] == [T.AROUND]
    third = {"x": 0.65, "y": 0.05, "w": 0.05, "h": 0.1}
    crowd = plan([[GUEST, HOST, third]] * N, stream())
    assert [p["kind"] for p in crowd] == ["shared"] and crowd[0]["flags"] == [T.CROWD]
    strip, whole = crowd[0]["panels"]
    assert all(holds(strip, f) for f in (GUEST, HOST, third)) and apart(strip, whole)
    nobody = plan([[]] * N, stream())
    assert [p["kind"] for p in nobody] == ["shared"] and nobody[0]["flags"] == [T.NOBODY]
    # a square picture that is all board: no strip beside it to show (once a division by zero)
    squares = np.kron((np.indices((8, 8)).sum(axis=0) % 2 == 0) * 75 + 150, np.ones((40, 40)))
    full = np.repeat(np.repeat(squares[None, :, :, None], 3, axis=3), N, axis=0).astype(np.uint8)
    filled = T.plan([[]] * N, TIMES, 1080, 1080, N / T.FPS, frames=full)
    assert [(p["kind"], p["flags"]) for p in filled] == [("wide", [T.NOBODY])] and "panels" not in filled[0]
    for parts in (around, crowd, nobody):
        rec = {"mode": "talk", "talk_version": T.VERSION, "source": [SW, SH], "parts": parts,
               "window": {"duration": N / T.FPS}}
        assert T.verified({**T.summary(rec), "mode": "talk"})


def test_a_camera_that_fills_the_picture_is_framed_as_before():
    two = [[GUEST, HOST]] * N
    with_frames = plan(two, room(), live=8)
    before = T.plan(two, TIMES, SW, SH, N / T.FPS)
    assert [p["kind"] for p in with_frames] == [p["kind"] for p in before] == ["group"]
    assert with_frames[0]["crop"] == before[0]["crop"]
    one = plan([[{"x": 0.4, "y": 0.2, "w": 0.1, "h": 0.25}]] * N, room(), live=8)
    assert [p["kind"] for p in one] == ["follow"] and one[0]["flags"] == []


def watching(window, n=N):
    """A camera window (x0, y0, x1, y1 in analysis pixels) over a picture that keeps changing."""
    x0, y0, x1, y1 = window
    f = np.zeros((n, H, W), np.float32)
    for i in range(n):
        f[i] = 60 + 50 * np.sin(np.arange(W) / 40 + i / 3)[None, :]
        f[i, y0:y1, x0:x1] = 200 + 20 * np.sin(np.arange(x1 - x0) / 9)[None, :]
    return np.repeat(f[..., None], 3, axis=3).astype(np.uint8)


def test_a_camera_window_is_found_by_its_edges_whatever_the_size_of_the_face_in_it():
    big = {"x": 0.08, "y": 0.08, "w": 0.06, "h": 0.14}  # over SMALL: not a "small face"
    assert T.inset([[big]] * N) is None
    F = watching((0, 0, 73, 57))
    window = S.pane(F, big)
    assert window and window[:2] == [0.0, 0.0]
    assert abs(window[2] - 73 / W) < 0.02 and abs(window[3] - 57 / H) < 0.02
    assert S.pane(frames(room(), live=8), big) is None  # the same face in a camera that fills the picture
    wide = {"x": 0.3, "y": 0.2, "w": 0.1, "h": 0.2}
    assert S.pane(watching((64, 9, 192, 126)), wide) is None  # a call participant's large window
    leaning = {"x": 0.1, "y": 0.1, "w": 0.07, "h": 0.17}  # the same person closer: still the streamer
    watched = {"x": 0.6, "y": 0.4, "w": 0.1, "h": 0.25}
    faces = [[big, watched] if i % 2 else [leaning, watched] for i in range(N)]
    parts = T.plan(faces, TIMES, SW, SH, N / T.FPS, frames=F)
    assert {p["kind"] for p in parts} == {"reaction"} and all(p["flags"] == [T.RIGHTS] for p in parts)
    away = [[big, watched]] * 12 + [[watched]] * 28  # the streamer out of their window: it is still a window
    for p in T.plan(away, TIMES, SW, SH, N / T.FPS, frames=F):
        assert p["kind"] == "reaction" and p["flags"] == [T.RIGHTS], p
    # the window on screen for 2.5 s of a cut whose picture never changes as a whole: that part waits
    none = watching((0, 0, 0, 0), 15)
    brief = np.concatenate([none, watching((0, 0, 73, 57), 10), none])
    host = {"x": 0.45, "y": 0.2, "w": 0.1, "h": 0.25}
    short = T.plan([[host]] * 15 + [[big, host]] * 10 + [[host]] * 15, TIMES, SW, SH, N / T.FPS, frames=brief)
    kinds = [(p["kind"], p["flags"]) for p in short]
    assert kinds == [("follow", []), ("reaction", [T.RIGHTS]), ("follow", [])]
    assert (short[1]["start"], short[1]["end"]) == (3.75, 6.25)
    cam, scene = parts[0]["panels"]
    assert cam[:2] == [0, 0] and holds(cam, big) and holds(cam, leaning)
    assert scene[0] >= cam[0] + cam[2] and scene[1] == 0 and scene[3] == SH and holds(scene, watched)
    assert parts[0]["proof"]["measured"] is True


def test_a_camera_window_in_any_corner_leaves_a_scene_to_show():
    corner = {"x": 0.86, "y": 0.76, "w": 0.06, "h": 0.14}
    parts = T.plan([[corner]] * N, TIMES, SW, SH, N / T.FPS, frames=watching((246, 122, W, H)))
    assert {p["kind"] for p in parts} == {"reaction"}
    cam, scene = parts[0]["panels"]
    assert min(cam[2], cam[3], scene[2], scene[3]) > 100 and apart(cam, scene) and holds(cam, corner)
    small = {"x": 0.88, "y": 0.86, "w": 0.045, "h": 0.08}  # a small face, no frames: the window is estimated
    for p in T.plan([[small]] * N, TIMES, SW, SH, N / T.FPS):
        assert p["kind"] == "reaction" and p["panels"][1] == [0, 0, SW, SH]  # no edges known: all of it
        assert all(v > 0 for r in p["panels"] for v in r[2:])
        assert T._drawable(p, [SW, SH]) and p["proof"]["measured"] is False


def test_each_scene_of_a_cut_is_judged_on_its_own_and_a_watched_video_always_waits():
    cam = {"x": 0.08, "y": 0.08, "w": 0.06, "h": 0.14}
    both = [[GUEST, HOST]]
    for board_frames in (24, 15):  # a board for 6 s, or only 3.75 s, then the streamer watching something
        F = np.concatenate([frames(stream(), board_frames), watching((0, 0, 73, 57), N - board_frames)])
        parts = T.plan(both * board_frames + [[cam]] * (N - board_frames), TIMES, SW, SH, N / T.FPS, frames=F)
        cut = board_frames / T.FPS
        assert [p["kind"] for p in parts] == ["shared", "reaction"], parts
        assert parts[0]["flags"] == [] and parts[0]["end"] == parts[1]["start"] == cut
        assert parts[1]["flags"] == [T.RIGHTS] and len(parts[0]["panels"]) == 3
    # another scene for under a second, too short to be judged on its own: the part it falls in waits
    F = np.concatenate([frames(stream(), 30), frames(room(), 3, live=8), frames(stream(), 7)])
    mixed = T.plan(both * N, TIMES, SW, SH, N / T.FPS, frames=F)
    assert [(p["kind"], p["flags"]) for p in mixed] == [("shared", [T.MIXED])], mixed
    # a board for 3.75 s in the middle of a call whose cameras stay as they are: found, both ways out of it
    call = stream()
    call[:, :190] = 0
    F = np.concatenate([frames(call, 12), frames(stream(), 15), frames(call, 13)])
    middle = T.plan(both * N, TIMES, SW, SH, N / T.FPS, frames=F)
    assert [(p["start"], p["end"]) for p in middle] == [(0.0, 3.0), (3.0, 6.75), (6.75, 10.0)], middle
    assert [p["kind"] == "shared" for p in middle] == [False, True, False] and middle[1]["flags"] == []


def test_any_stream_overlay_in_a_panel_of_a_shared_part_waits_for_a_person(monkeypatch):
    from live_clipper import adaptive_layout as A

    chat = {"x": 0.62, "y": 0.02, "w": 0.1, "h": 0.1}  # beside the board, in no close crop
    monkeypatch.setattr(A, "overlay_boxes", lambda *a, **k: [chat])
    assert plan([[GUEST, HOST]] * N, stream())[0]["flags"] == []  # not shown: nothing to wait for
    for shown in ({"x": 0.78, "y": 0.3, "w": 0.05, "h": 0.05},  # whole inside a person's crop
                  {"x": 0.2, "y": 0.4, "w": 0.1, "h": 0.1},  # whole inside the board
                  {"x": 0.55, "y": 0.4, "w": 0.2, "h": 0.1}):  # across the board's edge
        monkeypatch.setattr(A, "overlay_boxes", lambda *a, shown=shown, **k: [shown])
        assert plan([[GUEST, HOST]] * N, stream())[0]["flags"] == [T.OVERLAY_SHOWN], shown
    monkeypatch.setattr(A, "overlay_boxes", lambda *a, **k: [chat])
    third = {"x": 0.65, "y": 0.2, "w": 0.05, "h": 0.1}  # everyone shown in the whole strip: the chat too
    assert plan([[GUEST, HOST, third]] * N, stream())[0]["flags"] == [T.CROWD, T.OVERLAY_SHOWN]


def test_the_scene_beside_a_camera_window_is_where_the_picture_is_not_the_chat(monkeypatch):
    from live_clipper import adaptive_layout as A

    cam = {"x": 0.08, "y": 0.08, "w": 0.06, "h": 0.14}
    F = watching((0, 0, 73, 57))
    window = [0, 0, 438, 342]

    def scene(overlays):
        monkeypatch.setattr(A, "overlay_boxes", lambda *a, **k: overlays)
        parts = T.plan([[cam]] * N, TIMES, SW, SH, N / T.FPS, frames=F)
        assert {p["kind"] for p in parts} == {"reaction"} and abs(parts[0]["panels"][0][2] - window[2]) <= 12
        return parts[0]["panels"][1]

    right = scene([])
    assert right[0] >= 426 and right[1] == 0 and right[3] == SH  # the strip beside the window, full height
    below_chat = scene([{"x": 0.0, "y": 0.33, "w": 0.22, "h": 0.6}])  # chat under the window: same strip
    assert below_chat == right
    chat_right = [{"x": 0.24, "y": 0.0, "w": 0.76, "h": 1.0}]  # the strip beside the window is all chat:
    assert scene(chat_right) == [0, 0, SW, SH]  # the picture may be under the window: all of it, nothing lost


def test_a_board_inside_a_video_player_is_a_watched_video_and_waits_for_a_person():
    clean = frames(stream())
    bar = clean.copy()
    bar[30:, 170, 13:150] = (255, 0, 0)  # the played part of a progress line, shown for the last 2.5 s
    marked = clean.copy()
    marked[:, 156:178, 13:57] = (245, 245, 100)  # two squares marked after a move, side by side
    arrow = clean.copy()
    arrow[:, 162:168, 30:160] = (255, 170, 0)  # an arrow drawn along the first rank
    rect = S.board(S.still(clean))["rect"]
    assert [S.player(f, rect) for f in (clean, bar, marked, arrow)] == [0, 10, 0, 0]
    assert S.player(bar[:0], rect) == 0
    two = [[GUEST, HOST]] * N
    played = T.plan(two, TIMES, SW, SH, N / T.FPS, frames=bar)
    assert [p["kind"] for p in played] == ["shared"] and played[0]["flags"] == [T.RIGHTS]
    assert played[0]["proof"]["player_frames"] == 10
    for f in (clean, marked, arrow):
        assert T.plan(two, TIMES, SW, SH, N / T.FPS, frames=f)[0]["flags"] == []
