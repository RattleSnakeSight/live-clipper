"""Just Chatting: an optional built-in talk format. It is identified only by the platform's official live
category, judged on people talking on camera (never on a game), and routed only when ticked."""
import pytest

from live_clipper import content_kind, editorial, formats, routing
from live_clipper.candidates import below_threshold

JC = formats.validate_format(formats.builtin_doc("just-chatting"))
OFFICIAL = {"state": JC.topic_states.category, "source": "official", "observed_at": 1000.0,
            "category": "Just Chatting", "title": "chill stream"}
SOLO = {"kind": "solo_chat", "share": {"solo_chat": 1.0}, "reasons": []}
SPEECH = {"words": 60, "greeting_share": 0.0}
CHAT = {"messages": 12, "reaction_share": 0.5, "greeting_share": 0.0, "greeting_surge": False}
VIS = {"pairs": 20, "face_dominant_frames": 18, "static_ratio": 0.9, "gameplay_ratio": 0.0}


def judge(topic=OFFICIAL, action=1015.0, scene=SOLO, speech=SPEECH, chat=CHAT, vis=VIS):
    clip = {"trigger": {"topic": topic, "format_id": "just-chatting"}, "action_time": action,
            "window_start": 1000.0, "window_end": 1030.0, "files": {"duration": 30.0}}
    return editorial.decide(clip, vis, speech, chat, now=2000.0, fmt=JC, scene=scene)


def test_only_the_official_just_chatting_or_irl_category_matches_and_the_title_never_does():
    for cat in ("Just Chatting", "just chatting", " Just  Chatting ", "IRL", "irl", " IRL "):
        assert formats.category_matches(cat, JC), cat
    for cat in ("Talk Shows & Podcasts", "IRL Games", "IRL Stream", "Fortnite", "Just Chatting 2", "ASMR",
                ""):
        assert not formats.category_matches(cat, JC), cat
    assert not formats.title_matches("just chatting with chat", JC)
    post = JC.posting.caption_template + " ".join(JC.posting.hashtags)
    assert "#JustChatting" in post and "GTA" not in post and "Gameplay" not in post
    assert JC.editorial.content == "talk" and JC.scoring.min_score == 2.6
    for gid in ("gta-vi", "fortnite", "marvel-rivals", "rainbow-six-siege", "league-of-legends"):
        assert formats.validate_format(formats.builtin_doc(gid)).editorial.content == "game"


def test_the_2_6_threshold_holds_at_2_59_and_passes_at_2_60():
    assert below_threshold({"trigger": {"score": 2.59}}, JC.scoring.min_score)
    assert below_threshold({"trigger": {"score": 2.6}}, JC.scoring.min_score) is None


def test_just_chatting_is_never_counted_as_a_game_by_the_content_observer():
    assert content_kind.category_kind("Just Chatting") == "chat"
    assert content_kind.category_kind("Fortnite") == "game"


def test_routing_takes_just_chatting_only_when_ticked_and_a_pinned_channel_wins():
    docs = {f: formats.builtin_doc(f) for f in routing.GAMES}
    live = {**OFFICIAL, "state": "live_off_topic"}

    def decide(chosen, channel=None):
        return routing.decide(True, chosen, channel, live, "unverified", docs, now=1001.0)

    assert decide(list(routing.GAMES)) == {"by": "category", "format_id": "just-chatting",
                                           "category": "Just Chatting"}
    held = decide(["gta-vi", "fortnite", "marvel-rivals"])  # the installed choice: not ticked
    assert held["format_id"] == routing.HELD and "not chosen for routing" in held["held"]
    assert decide(list(routing.GAMES), channel="gta-vi") == {"by": "channel", "format_id": "gta-vi"}


def test_a_confident_talking_scene_with_real_speech_qualifies():
    v = judge()
    assert v["state"] == "qualified" and v["kind"] == "talk", v["reason"]
    assert judge(scene={**SOLO, "kind": "conversation"})["kind"] == "talk"
    assert v["signals"]["scene"] == SOLO and v["evidence_s"] == 15.0


@pytest.mark.parametrize("topic", [
    {**OFFICIAL, "state": JC.topic_states.title},           # the title alone
    {**OFFICIAL, "source": "probe"},                        # not the official status
    {**OFFICIAL, "category": "IRL Games"},                  # another category
    {**OFFICIAL, "category": "IRL", "source": "probe"},     # IRL, but not from the official status
    {**OFFICIAL, "category": None},
    {**OFFICIAL, "observed_at": None},
    {},
])
def test_without_the_matching_official_category_it_waits(topic):
    v = judge(topic=topic)
    assert v["state"] == "unknown" and "official live category" in v["reason"]


def test_the_official_irl_category_identifies_it_like_just_chatting():
    irl = {**OFFICIAL, "category": "IRL"}
    assert editorial.official_category(irl, JC) and editorial.official_category(OFFICIAL, JC)
    assert judge(topic=irl)["state"] == judge()["state"]


def test_what_it_cannot_judge_waits_for_a_person():
    assert judge(action=None)["state"] == "unknown"                      # no trigger time: setup unknown
    assert judge(scene=None)["state"] == "unknown"                       # the on-camera check did not run
    for kind in ("uncertain", "reaction", "irl", "game"):
        v = judge(scene={**SOLO, "kind": kind})
        assert v["state"] == "unknown" and kind in v["reason"]
    assert judge(vis={"pairs": 0})["state"] == "unknown"


def test_waiting_screens_greetings_and_too_little_speech_are_rejected():
    no_one = {**VIS, "face_dominant_frames": 0}
    assert "waiting screen" in judge(scene={**SOLO, "kind": "uncertain"}, vis=no_one)["reason"]
    surge = {**CHAT, "reaction_share": 0.0, "greeting_surge": True}
    for kw, why in ((dict(chat=surge), "greetings"), (dict(speech={"words": 5}), "too little speech"),
                    (dict(speech={"words": 60, "greeting_share": 0.5}), "greetings/logistics"),
                    (dict(action=1001.0), "setup"), (dict(action=1029.0), "setup")):
        v = judge(**kw)
        assert v["state"] == "rejected" and why in v["reason"], (kw, v["reason"])


def test_a_still_speaker_is_not_a_waiting_screen():
    still = {**VIS, "static_ratio": 1.0}  # a fixed camera barely changes outside the face
    assert judge(vis=still)["state"] == "qualified"


def test_the_scene_uses_the_cut_clock_so_speech_lines_up_with_the_frames():
    np = pytest.importorskip("numpy")
    F = np.zeros((8, 36, 64, 3), "uint8")
    face = [{"x": 0.4, "y": 0.2, "w": 0.2, "h": 0.5}]
    speech = {"segments": [{"start": 0.0, "end": 4.0, "text": "so here is the thing about today"}]}
    cut = [i * 0.5 for i in range(8)]                    # 0-3.5 s into the cut: the speech covers it
    assert editorial.talk_scene(F, cut, [face] * 8, speech, "Just Chatting")["kind"] == "solo_chat"
    source = [t + 10.0 for t in cut]                     # the same frames on the source clock miss it
    assert editorial.talk_scene(F, source, [face] * 8, speech, "Just Chatting")["kind"] == "uncertain"


def test_game_formats_still_reject_a_camera_only_view():
    gta = formats.validate_format(formats.builtin_doc("gta-vi"))
    clip = {"trigger": {"topic": {"state": gta.topic_states.category, "category": "Grand Theft Auto VI"}},
            "action_time": 1015.0, "window_start": 1000.0, "window_end": 1030.0, "files": {"duration": 30.0}}
    vis = {**VIS, "face_dominant_ratio": 0.9}
    v = editorial.decide(clip, vis, SPEECH, CHAT, now=2000.0, fmt=gta, scene=SOLO)
    assert v["state"] == "rejected" and "just-chatting view" in v["reason"]
