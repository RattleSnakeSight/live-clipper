"""The adaptive layout planner on synthetic face tracks: a call participant who leaves never leaves an
empty panel, a moment of looking away does not flip the layout, no layout lasts less than the minimum
hold, nobody on camera gives the whole picture (flagged), subtitles never sit on a face and there is room
above the head."""

from live_clipper import adaptive_layout as A

FPS, W, H = 4, 1920, 1080
HOST = {"x": 0.40, "y": 0.30, "w": 0.10, "h": 0.18}
GUEST = {"x": 0.80, "y": 0.35, "w": 0.10, "h": 0.18}  # too far from the host for one 9:16 frame
SMALL = {"x": 0.12, "y": 0.10, "w": 0.04, "h": 0.07}  # a host in a small call window


def clip(seconds, who):
    """who(t) -> the face boxes on camera at time t."""
    return [list(who(i / FPS)) for i in range(int(seconds * FPS))]


def kinds(segs):
    return [(s["kind"], s["start"], s["end"]) for s in segs]


def test_a_participant_who_leaves_the_call_never_leaves_an_empty_panel():
    segs = A.plan(clip(10, lambda t: [HOST, GUEST] if t < 5 else [HOST]), FPS, W, H)
    assert [s["kind"] for s in segs] == ["stack", "follow"]
    assert abs(segs[1]["start"] - 5) <= 0.75  # switches as the guest leaves (judged over about a second)
    assert all(len(s["people"]) == 2 for s in segs if s["kind"] == "stack")


def test_when_the_host_leaves_the_remaining_person_is_followed_and_flagged():
    # on camera equally long, the host first: the host is the one who started the clip
    segs = A.plan(clip(10, lambda t: [HOST] if t < 4 else [HOST, GUEST] if t < 6 else [GUEST]), FPS, W, H)
    assert [s["kind"] for s in segs] == ["follow", "stack", "follow"]
    last = segs[-1]
    assert last["kind"] == "follow" and not last["people"][0]["host"]
    assert any("host is not on camera" in f for f in last["flags"])


def test_looking_away_for_a_moment_does_not_flip_the_layout():
    segs = A.plan(clip(8, lambda t: [] if 3.0 <= t < 3.5 else [HOST]), FPS, W, H)
    assert [s["kind"] for s in segs] == ["follow"]


def test_no_layout_is_shorter_than_the_minimum_hold():
    flicker = clip(12, lambda t: [HOST, GUEST] if int(t * 2) % 3 == 0 else [HOST])
    segs = A.plan(flicker, FPS, W, H)
    assert all(s["end"] - s["start"] >= A.MIN_HOLD - 1e-6 for s in segs[:-1])
    assert segs[0]["start"] == 0 and segs[-1]["end"] == 12  # the whole clip is covered


def test_nobody_on_camera_shows_the_whole_picture_and_says_so():
    segs = A.plan(clip(6, lambda t: []), FPS, W, H)
    assert [s["kind"] for s in segs] == ["wide"] and segs[0]["flags"]


def test_a_lone_host_in_a_small_call_window_gets_that_window_whole():
    segs = A.plan(clip(6, lambda t: [SMALL]), FPS, W, H)
    s = segs[0]
    x, y, w, h = s["cam"]
    assert s["kind"] == "camera" and x <= SMALL["x"] and x + w >= SMALL["x"] + SMALL["w"]
    assert y <= SMALL["y"] and y + h >= SMALL["y"] + SMALL["h"]  # the face is inside the window shown


def _face_rows(seg):
    """The face's rows in the 1920-high output for follow/group."""
    x, y, cw, ch = A.crop(seg, W, H)
    p = seg["people"][0]
    return ((p["top"] * H - y) / ch * A.OUT_H, (p["bottom"] * H - y) / ch * A.OUT_H)


def test_subtitles_never_sit_on_a_face_and_there_is_room_above_the_head():
    for face in (HOST, {**HOST, "y": 0.60}, {**HOST, "y": 0.05}):
        seg = A.plan(clip(6, lambda t, f=face: [f]), FPS, W, H)[0]
        top, bottom = _face_rows(seg)
        cy = A.caption_y(seg, W, H)
        assert not (top - 80 <= cy <= bottom + 80), (
            face,
            cy,
            top,
            bottom,
        )  # two lines of text clear the face
        if face["y"] >= 0.2:
            assert top >= 0.15 * A.OUT_H  # room above the head when the source has it
    stack = A.plan(clip(6, lambda t: [HOST, GUEST]), FPS, W, H)[0]
    assert stack["kind"] == "stack" and A.caption_y(stack, W, H) == A.OUT_H // 2  # on the seam


# Codex's reproductions (10 frames a second, two small call windows far apart)
A10 = {"x": 0.1, "y": 0.3, "w": 0.04, "h": 0.07}
B10 = {**A10, "x": 0.8}


def frames(*parts):
    return [list(who) for who, n in parts for _ in range(n)]


def test_a_sustained_absence_at_the_end_or_start_is_shown_not_held():
    for tail, kind in (([A10], "camera"), ([], "wide")):
        segs = A.plan(frames(([A10, B10], 40), (tail, 14)), 10, W, H)
        # no stack with an empty panel (judged over about a second, so the change may come a little early)
        assert segs[-1]["kind"] == kind and segs[-1]["start"] >= 3.5, segs
        assert kind != "wide" or segs[-1]["flags"]
    start = A.plan(frames(([A10], 14), ([A10, B10], 40)), 10, W, H)
    assert start[0]["kind"] == "camera" and start[0]["end"] <= 1.6  # the clip does not open on an empty panel


def test_two_faces_in_the_same_frame_are_two_people():
    near = {**A10, "x": 0.17}  # close to A10, but on camera at the same time
    segs = A.plan(
        frames(
            ([A10, near], 40),
        ),
        10,
        W,
        H,
    )
    assert len(segs[0]["people"]) == 2 and segs[0]["kind"] in ("group", "stack")
    assert (
        len(
            A.tracks(
                frames(
                    ([A10, near], 40),
                ),
                10,
            )
        )
        == 2
    )


def test_a_sustained_loss_in_the_middle_is_shown_and_a_missed_moment_is_not():
    gap = A.plan(frames(([A10, B10], 40), ([], 14), ([A10, B10], 40)), 10, W, H)
    assert [s["kind"] for s in gap] == ["stack", "wide", "stack"] and gap[1]["flags"]
    guest_gone = A.plan(frames(([A10, B10], 40), ([A10], 14), ([A10, B10], 40)), 10, W, H)
    assert [s["kind"] for s in guest_gone] == ["stack", "camera", "stack"]  # no panel for the absent guest
    blink = A.plan(frames(([A10, B10], 40), ([A10], 5), ([A10, B10], 40)), 10, W, H)
    assert [s["kind"] for s in blink] == ["stack"]  # half a second unseen: a missed detection, kept stable


def test_each_phrase_is_placed_from_the_faces_around_it_not_the_whole_segment():
    def at(t):  # the person slowly moves down the picture during one long segment
        return {**HOST, "y": 0.25 + 0.3 * t / 20}

    segs = A.plan(clip(20, lambda t: [at(t)]), FPS, W, H)
    assert len(segs) == 1
    seg = segs[0]
    x, y, cw, ch = A.crop(seg, W, H)
    for t in (2.0, 16.0):
        cy = A.caption_y(seg, W, H, at=t)
        for k in range(int((t - 1.5) * FPS), int((t + 3.0) * FPS)):  # every face position around the phrase
            face = at(k / FPS)
            top = (face["y"] * H - y) / ch * A.OUT_H
            bottom = ((face["y"] + face["h"]) * H - y) / ch * A.OUT_H
            assert not (top - 80 <= cy <= bottom + 80), (t, cy, top, bottom)


def test_with_faces_near_the_top_and_low_the_phrase_goes_to_the_bottom_not_on_a_face():
    standing = {"x": 0.45, "y": 0.02, "w": 0.08, "h": 0.15}  # a friend standing, head at the top edge
    seated = {"x": 0.44, "y": 0.42, "w": 0.09, "h": 0.17}
    seg = A.plan(clip(6, lambda t: [seated, standing]), FPS, W, H)[0]
    assert seg["kind"] == "group"
    x, y, cw, ch = A.crop(seg, W, H)
    cy = A.caption_y(seg, W, H, at=2.0)
    for face in (standing, seated):
        top = (face["y"] * H - y) / ch * A.OUT_H
        bottom = ((face["y"] + face["h"]) * H - y) / ch * A.OUT_H
        assert not (top - 80 <= cy <= bottom + 80), (face, cy, top, bottom)


# ---------------------------------------------------------------- transitions, extra people, overlays
def test_fades_only_between_long_segments_and_never_across_a_scene_change():
    segs = [
        {"start": 0, "end": 5},
        {"start": 5, "end": 22.75},
        {"start": 22.75, "end": 23.5},
        {"start": 23.5, "end": 30},
    ]
    assert A.transitions(segs, []) == ["fade", "cut", "cut"]  # no two fades 0.75 s apart around a short part
    assert A.transitions(segs[:2], [5.1]) == ["cut"]  # the source itself cuts there: a clean cut


def test_a_third_person_partly_in_the_frame_is_moved_out_or_flagged():
    third = {
        "x": 0.30,
        "y": 0.10,
        "w": 0.08,
        "h": 0.15,
    }  # beside the streamer, would be cut at the frame edge
    seg = A.plan(clip(6, lambda t: [HOST, third]), FPS, W, H)[0]
    seg = {**seg, "kind": "follow", "people": seg["people"][:1], "others": [third]}
    x, y, cw, ch = A.crop(seg, W, H)
    ol, orr = third["x"] * W, (third["x"] + third["w"]) * W
    assert orr <= x or ol >= x + cw or (ol >= x and orr <= x + cw)  # fully out or fully in, never cut
    host_l, host_r = HOST["x"] * W, (HOST["x"] + HOST["w"]) * W
    assert x <= host_l and x + cw >= host_r  # the person shown stays in
    squeezed = {
        **seg,
        "others": [{"x": 0.30, "y": 0.1, "w": 0.32, "h": 0.15}],
    }  # overlaps the host, too wide to take in
    assert "another person is partly in the frame" in A._crop(squeezed, W, H)[1]
    # the host leans toward a wide extra person at some point: moving them out would cut the host, and they
    # do not fit in beside the host
    leaning = {
        **seg,
        "people": [{**seg["people"][0], "left": 0.36}],
        "others": [{**third, "x": 0.22, "w": 0.16}],
    }
    assert "another person is partly in the frame" in A._crop(leaning, W, H)[1]


def test_a_stream_overlay_along_the_bottom_is_kept_out_when_the_face_allows():
    import numpy as np

    rng = np.random.default_rng(1)
    F = rng.integers(0, 255, (8, 90, 160, 3)).astype(np.uint8)  # a moving picture
    F[:, 78:, 56:104] = rng.integers(0, 255, (12, 48, 3)).astype(np.uint8)  # the same centred scoreboard
    top = A.overlay_top(F)
    assert top is not None and 0.8 <= top <= 0.88
    assert A.overlay_top(rng.integers(0, 255, (8, 90, 160, 3)).astype(np.uint8)) is None
    seg = A.plan(clip(6, lambda t: [{**HOST, "y": 0.35}]), FPS, W, H, overlay_top=top)[0]
    x, y, cw, ch = A.crop(seg, W, H)
    assert y + ch <= top * H + 1 and y <= HOST["y"] * H  # overlay out, head still in
    close = {**HOST, "y": 0.12, "h": 0.32}  # a streamer close to the camera: the crop is already full height
    seg = A.plan(clip(6, lambda t: [close]), FPS, W, H, overlay_top=top)[0]
    x, y, cw, ch = A.crop(seg, W, H)
    assert y + ch <= top * H + 1 and y <= close["y"] * H and not seg["flags"]


# ---------------------------------------------------------------- the crop following people smoothly
def _pan(who, seconds=8, fps=8):
    seg = A.plan(clip_at(seconds, who, fps), fps, W, H)[0]
    x0, _, cw, _ = A.crop(seg, W, H)
    return seg, cw, A.pan(seg, W, H)


def clip_at(seconds, who, fps):
    return [list(who(i / fps)) for i in range(int(seconds * fps))]


def test_the_crop_keeps_still_while_the_person_only_shifts_a_little():
    jitter = 0.004  # detection noise of a person sitting still
    _, cw, xs = _pan(lambda t: [{**HOST, "x": HOST["x"] + jitter * ((int(t * 8) % 3) - 1)}])
    assert max(x for _, x in xs) - min(x for _, x in xs) <= 1


def test_a_single_odd_sighting_does_not_move_the_crop():
    _, cw, xs = _pan(lambda t: [{**HOST, "x": 0.6} if abs(t - 4) < 0.06 else HOST])
    assert max(x for _, x in xs) - min(x for _, x in xs) <= 1


def test_the_crop_follows_a_move_at_once_and_smoothly_and_keeps_the_person_whole():
    def at(t):  # sits still, walks right over one second from 3 s, then sits still again
        return {**HOST, "x": 0.30 + 0.25 * min(max(t - 3, 0), 1)}

    seg, cw, xs = _pan(lambda t: [at(t)])
    for t, x in xs:
        f = at(t)
        assert x <= f["x"] * W and x + cw >= (f["x"] + f["w"]) * W, (t, x)  # whole at every moment
        if 3.4 <= t <= 3.6:  # mid-move: the crop is already moving with them, not waiting for the end
            assert abs(x + cw / 2 - (f["x"] + f["w"] / 2) * W) <= A.DEADBAND * cw + 0.06 * W
    steps = [abs(b - a) for (_, a), (_, b) in zip(xs, xs[1:], strict=False)]
    assert max(steps) <= 0.25 * W / 8 * 1.6  # never a jump bigger than the walk itself covers per sample
    assert xs[0][1] == xs[5][1] and xs[-1][1] == xs[-6][1]  # still before and after


def test_samples_are_timed_at_the_moment_they_show():
    seg, _, xs = _pan(lambda t: [HOST], seconds=2, fps=4)
    assert xs[0][0] == 0.125 and seg["extents"][0][0] == 0.125  # sample i shows (i + 0.5) / fps
    exact = A.plan(clip_at(2, lambda t: [HOST], 4), 4, W, H, times=[i / 4 for i in range(8)])[0]
    assert A.pan(exact, W, H)[1][0] == 0.25 and exact["extents"][1][0] == 0.25  # or the times given


# ---------------------------------------------------------------- subtitles clear of platform overlays
def _inside_safe(y, height):
    return A.SAFE_TOP <= y - height / 2 and y + height / 2 <= A.SAFE_BOTTOM


def test_every_phrase_stays_inside_the_platform_safe_area_in_every_layout():
    cases = [
        clip(6, lambda t: [HOST]),
        clip(6, lambda t: [{**HOST, "y": 0.05}]),
        clip(6, lambda t: [{**HOST, "y": 0.60}]),
        clip(6, lambda t: [HOST, GUEST]),
        clip(6, lambda t: [SMALL]),
        clip(6, lambda t: []),
    ]
    for faces in cases:
        seg = A.plan(faces, FPS, W, H)[0]
        for height in (110, 200, 300):
            y, clear = A.caption_place(seg, W, H, at=2.0, height=height)
            assert _inside_safe(y, height), (seg["kind"], y, height)
            if clear:
                assert all(y + height / 2 <= t or y - height / 2 >= b for t, b in A.face_rows(seg, W, H, 2.0))


def test_faces_from_top_to_bottom_give_a_flag_not_a_place_under_the_platform_captions():
    tall = {"x": 0.42, "y": 0.02, "w": 0.16, "h": 0.6}  # a face filling the frame from top to bottom
    seg = A.plan(clip(6, lambda t: [tall]), FPS, W, H)[0]
    y, clear = A.caption_place(seg, W, H, at=2.0, height=200)
    assert not clear and _inside_safe(y, 200)  # marked for review, never moved into the bottom overlay (0.92)


def test_a_phrase_keeps_the_previous_place_while_it_is_clear():
    seg = A.plan(clip(6, lambda t: [HOST]), FPS, W, H)[0]
    first, _ = A.caption_place(seg, W, H, at=1.0)
    nearby = first - 60
    assert A.caption_place(seg, W, H, at=2.0, prev=nearby) == (nearby, True)  # no jump back to the usual
    assert A.caption_place(seg, W, H, at=2.0, height=A.SAFE_BOTTOM)[1] is False  # too tall to fit: for review


# ---------------------------------------------------------- overlays on the top or sides (chat box, alerts)
def _frames_with_chat_box(n=12, seed=3):
    import numpy as np

    rng = np.random.default_rng(seed)
    base = rng.integers(60, 90, (90, 160, 3)).astype(np.uint8)  # a calm room
    frames = []
    for i in range(n):
        f = base.copy()
        f[0:30, 0:60] = 20  # a dark chat box at the top left whose text changes every frame
        for r in range(2, 28, 4):
            cols = rng.choice(np.arange(2, 58), 20, replace=False)
            f[r : r + 2, cols] = 240
        f[40:70, 70:90] = 120 + (i % 3) * 20  # the streamer moving in the middle
        frames.append(f)
    return np.stack(frames)


def test_a_changing_chat_box_is_found_and_the_moving_streamer_is_not():
    F = _frames_with_chat_box()
    face = {"x": 70 / 160, "y": 40 / 90, "w": 20 / 160, "h": 15 / 90}
    boxes = A.overlay_boxes(F, [[face]] * len(F))
    assert len(boxes) == 1
    b = boxes[0]
    assert b["x"] == 0 and b["y"] == 0 and b["x"] + b["w"] >= 60 / 160 and b["y"] + b["h"] >= 30 / 90
    calm = F.copy()
    calm[:, 0:30, 0:60] = 20  # the same box, nothing changing in it: not an overlay that moves
    assert A.overlay_boxes(calm, [[face]] * len(F)) == []


def test_an_overlay_is_kept_fully_out_or_fully_in_otherwise_the_part_is_flagged():
    person = {**HOST, "x": 0.45, "y": 0.42, "h": 0.14}
    seg = A.plan(
        clip(6, lambda t: [person]), FPS, W, H, overlays=[{"x": 0.0, "y": 0.0, "w": 0.48, "h": 0.33}]
    )[0]
    x, y, cw, ch = A.crop(seg, W, H)
    ox1, oy1 = 0.48 * W, 0.33 * H
    out = x >= ox1 or y >= oy1  # beside it or below it
    assert out and A.OVERLAY_CUT not in seg["flags"]
    assert x <= person["x"] * W and x + cw >= (person["x"] + person["w"]) * W  # the person stays whole
    wide = A.plan(
        clip(6, lambda t: [{**person, "y": 0.2, "h": 0.3}]),
        FPS,
        W,
        H,
        overlays=[{"x": 0.0, "y": 0.0, "w": 0.5, "h": 0.33}],
    )[0]
    assert A.OVERLAY_CUT in wide["flags"]  # a big face under the box: no clean crop, held for a person


def test_a_long_phrase_avoids_a_face_that_moves_into_its_place_while_it_is_shown():
    def at(t):  # sits high, then from 8 s leans far down the picture
        return {**HOST, "y": 0.2 if t < 8 else 0.55}

    seg = A.plan(clip(12, lambda t: [at(t)]), FPS, W, H)[0]
    y, clear = A.caption_place(seg, W, H, at=4.0, height=160, until=10.0)  # shown from 4 s to 10 s
    assert clear
    for t, top, bottom in seg["extents"]:
        if 4.0 <= t <= 10.0:
            rows = A.face_rows({**seg, "extents": [(t, top, bottom)]}, W, H, at=t, until=t)
            assert all(y + 80 <= a or y - 80 >= b for a, b in rows), (t, y, rows)
