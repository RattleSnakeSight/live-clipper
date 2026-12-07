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
