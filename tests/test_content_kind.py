"""The content-kind observer on synthetic frames: changes within a clip are followed per segment (a camera
that moves or disappears), two people on camera at once read as a conversation, hard cuts as a watched video,
the stream category decides what the frames cannot tell, conflicts stay uncertain, and the frames alone never
call anything a game. An observer only: nothing here touches a live decision."""

import numpy as np

from live_clipper import content_kind as K

H, W = 72, 128


def frames(n, kind, seed=0):
    """Synthetic RGB frames: 'busy' changes a little every frame (a live view), 'cuts' jumps between scenes,
    'still' stays the same."""
    rng = np.random.default_rng(seed)
    base = rng.integers(0, 255, (H, W, 3), dtype=np.uint8)
    out = []
    for i in range(n):
        if kind == "busy":
            f = np.roll(base, i * 7, axis=1)
        elif kind == "cuts":
            f = np.full((H, W, 3), 30 if i % 2 else 220, np.uint8)
            f[:, : W // 4] = rng.integers(0, 255, (H, W // 4, 3), dtype=np.uint8)
        else:
            f = base
        out.append(f)
    return np.stack(out)


def faces_at(*boxes):
    return lambda f: [{"x": x, "y": y, "w": w, "h": h, "score": 0.9} for x, y, w, h in boxes]


def run(F, detect, speech=None, category=None):
    times = [0.25 + 0.5 * i for i in range(len(F))]
    return K.summarize(K.features(F, times, detect=detect, speech=speech), category)


def test_one_person_filling_the_picture_and_talking_is_solo_chat():
    big = faces_at((0.3, 0.1, 0.4, 0.8))
    res = run(frames(16, "still"), big, speech=[(0, 8)])
    assert res["kind"] == "solo_chat" and "one person talking" in res["segments"][0]["reasons"]


def test_two_people_on_camera_at_once_is_a_conversation():
    two = faces_at((0.05, 0.1, 0.35, 0.8), (0.55, 0.1, 0.35, 0.8))
    assert run(frames(16, "still"), two, speech=[(0, 8)])["kind"] == "conversation"


def test_hard_cuts_with_the_streamer_watching_read_as_a_reaction_and_cuts_alone_do_not():
    cam = faces_at((0.8, 0.05, 0.12, 0.2))  # a small camera inset over the video
    res = run(frames(16, "cuts"), cam)
    assert res["kind"] == "reaction" and "hard cuts" in res["segments"][0]["reasons"][0]
    alone = run(frames(16, "cuts"), faces_at())
    assert alone["kind"] == "uncertain" and "not clearly a reaction" in alone["segments"][0]["reasons"][0]


def test_the_frames_alone_never_call_a_moving_view_a_game_but_the_category_does():
    F = frames(16, "busy")
    assert run(F, faces_at())["kind"] == "uncertain"
    res = run(F, faces_at(), category="Fortnite")
    assert res["kind"] == "game" and 'stream category is "Fortnite"' in res["segments"][0]["reasons"][-1]
    assert res["segments"][0]["basis"] == "category" and "a gaming format" in res["proposed_format"]


def test_a_camera_that_disappears_is_followed_per_segment():
    F = frames(32, "still")
    calls = {"n": 0}

    def detect(_f):  # the streamer on camera for the first half, then the camera is gone
        calls["n"] += 1
        return [{"x": 0.3, "y": 0.1, "w": 0.4, "h": 0.8, "score": 0.9}] if calls["n"] <= 16 else []

    res = run(F, detect, speech=[(0, 16)], category="Just Chatting")
    kinds = [s["kind"] for s in res["segments"]]
    assert kinds[0] == "solo_chat" and kinds[-1] == "uncertain"  # no one on camera any more: not called chat
    assert res["segments"][-1]["camera"] == 0.0


def test_conflicts_stay_uncertain_and_clear_chat_wins_over_a_game_category():
    F = frames(16, "cuts")
    # a video under a game category: maybe a reaction to gameplay
    res = run(F, faces_at((0.8, 0.05, 0.12, 0.2)), category="Fortnite")
    assert res["kind"] == "uncertain" and "reaction to gameplay" in res["segments"][0]["reasons"][-1]
    talk = run(frames(16, "still"), faces_at((0.3, 0.1, 0.4, 0.8)), speech=[(0, 8)], category="Fortnite")
    assert talk["kind"] == "solo_chat" and "only talking on camera" in talk["segments"][0]["reasons"][-1]


def test_a_category_names_the_kind_only_when_it_is_known():
    assert K.category_kind("Just Chatting") == "chat" and K.category_kind("IRL") == "irl"
    assert K.category_kind("Marvel Rivals") == "game" and K.category_kind("Grand Theft Auto VI") == "game"
    assert K.category_kind("Podcasts & Talk Shows") == "chat"
    for unknown in ("", "unknown", "Science & Technology", "Valorant"):  # not configured: not a game
        assert K.category_kind(unknown) is None, unknown
    assert K.category_kind("Valorant", games=[r"(?i)valorant"]) == "game"
    assert K.category_kind("League of Legends") == "game"  # a built-in game format
    assert K.category_kind("League of Legends: Wild Rift") is None
    res = run(frames(16, "busy"), faces_at(), category="Science & Technology")
    assert res["kind"] == "uncertain" and "not a configured game" in res["segments"][0]["reasons"][-1]


def test_talking_on_camera_is_not_claimed_without_speech_data():
    big = faces_at((0.3, 0.1, 0.4, 0.8))
    res = run(frames(16, "still"), big)  # no speech data
    assert res["kind"] == "uncertain" and "no speech data" in res["segments"][0]["reasons"][0]
    assert run(frames(16, "still"), big, speech=[])["kind"] == "uncertain"  # speech data says silence


def test_a_room_camera_filling_the_frame_with_the_streamer_talking_is_solo_chat():
    small = faces_at(
        (0.45, 0.35, 0.1, 0.15)
    )  # a full-frame room shot: the face is small, the picture is calm
    res = run(frames(16, "still"), small, speech=[(0, 8)], category="Just Chatting")
    assert res["kind"] == "solo_chat" and res["segments"][0]["basis"] == "frames and category"
