"""Finding an avatar nobody pinned (live_clipper.avatar_find): a drawn figure that keeps its colours and bobs
over a changing game is proposed with its area; frozen artwork, an animated block that never moves, a camera
picture and two figures at once are not. The proposal holds nothing: it is looked for only in a gaming clip
that waits for a person anyway, shown with a picture, and one answer for the channel ends the looking.
Confirmed, the channel's new clips are checked for the avatar and follow it. Synthetic pictures only."""
from __future__ import annotations

import asyncio
import itertools
import math
from types import SimpleNamespace

import numpy as np
from test_edit_service import api, wait_idle  # noqa: F401
from test_presence import XX, YY, H, W, game, write_video

from live_clipper import avatar_find as AV
from live_clipper import editorial, postprocess, presence, render
from live_clipper import framing_review as FR
from tests.edit_util import needs_ffmpeg

TIMES = [round((i + 0.5) / 4, 3) for i in range(32)]                  # 8 s at the analysis rate
HOME = (0.3 * W, 0.7 * H)


def puppet(f, i: int, at=HOME, tones=((205, 160, 85), (185, 145, 75))):
    """A drawn figure that bobs: a striped body and a two-colour cap, both moving with it."""
    f = f.copy()
    cx, cy = at[0] + 6 * math.sin(i / 2), at[1] + 4 * math.cos(i / 3)
    rx, ry = 0.06 * W, 0.13 * H
    body = ((XX - cx) / rx) ** 2 + ((YY - cy) / ry) ** 2 <= 1
    f[body] = tones[0]
    f[body & (((XX - cx) // 6 + (YY - cy) // 6) % 2 == 0)] = tones[1]
    cap = body & (YY < cy - ry * 0.55)
    f[cap & (XX < cx)] = (120, 40, 170)
    f[cap & (XX >= cx)] = (240, 200, 30)
    return f


def hud(f, i: int):
    """What a game draws on top: a frozen emblem, and a portrait-shaped block that flickers in its place."""
    f = f.copy()
    f[20:80, 560:620] = (30, 90, 200)
    f[30:70, 575:605] = (250, 250, 250)
    f[60:150, 40:110] = (90, 200, 120) if i % 2 else (100, 215, 130)
    f[80:130, 55:95] = (20, 60, 30) if i % 3 else (30, 75, 40)
    return f


def frames(make):
    return np.stack([make(game(i), i) for i in range(len(TIMES))])


def test_a_bobbing_drawn_figure_is_proposed_with_its_area():
    got = AV.propose(frames(lambda f, i: puppet(hud(f, i), i)), TIMES)
    x, y, w, h = got["box"]
    assert x < HOME[0] / W < x + w and y < HOME[1] / H < y + h          # the figure, not the HUD beside it
    assert w < 0.25 and h < 0.45 and got["seen"][0] >= 0.9 * got["seen"][1]
    assert set(got) == {"version", "box", "seen", "moved"} and got["version"] == AV.VERSION


def test_a_hud_a_camera_picture_and_plain_gameplay_propose_nothing():
    assert AV.propose(frames(hud), TIMES) is None                       # frozen, or animated but nailed down
    assert AV.propose(frames(lambda f, i: f), TIMES) is None

    def camera(f, i):                                                   # a live picture: it keeps no colours
        f = f.copy()
        f[200:340, 20:200] = np.random.default_rng(1000 + i).integers(0, 256, (140, 180, 3), dtype=np.uint8)
        return f

    assert AV.propose(frames(camera), TIMES) is None


def test_two_figures_or_too_few_frames_propose_nothing():
    two = frames(lambda f, i: puppet(puppet(f, i), i + 5, at=(0.75 * W, 0.4 * H),
                                     tones=((60, 180, 200), (75, 165, 185))))
    assert AV.propose(two, TIMES) is None                               # which one is the streamer?
    one = frames(lambda f, i: puppet(f, i))
    assert AV.propose(one[:AV.MIN_FRAMES - 1], TIMES[:AV.MIN_FRAMES - 1]) is None
    assert AV.propose(one, TIMES) is not None


class Channels:
    def __init__(self, settings):
        self.settings = settings

    def channel(self, cid):
        return None if self.settings is None else {"id": cid, "settings": self.settings}


PLAYED = {"editorial": {"version": editorial.VERSION, "kind": "gameplay", "state": "qualified",
                        "reason": "a played moment"}}
WHOLE = {"mode": "auto", "resolved": {"mode": "fit"}}
PINNED = {"mode": "split", "facecam": [0.1, 0.6, 0.2, 0.3]}
CUT = {"source": "source.ts", "trim_in": 0.0, "duration": 7.0}
FOUND = {"version": AV.VERSION, "box": [0.2, 0.5, 0.2, 0.4], "seen": [8, 8], "moved": 0.1,
         "for": {**CUT, "size": 10}}


def a_clip(cid: int = 5, **files) -> dict:
    return {"id": cid, "channel_id": 1, "status": "ready", "files": {**CUT, **files}}


def test_it_is_looked_for_only_where_the_clip_waits_for_a_person_anyway():
    clip = {"id": 5, "channel_id": 1, "trigger": PLAYED, "layout": WHOLE}
    assert AV.wanted(Channels({}), clip, WHOLE)
    assert AV.wanted(Channels({"layout": {"mode": "fit"}}), clip, WHOLE)       # the old built-in default
    guessed = {"mode": "split", "facecam": [0.4, 0.3, 0.2, 0.3], "framing_skipped": "no camera was found"}
    assert AV.wanted(Channels({}), clip, {"mode": "auto", "resolved": guessed})   # floats: held as well
    at_edge = {**guessed, "facecam": [0.0, 0.6, 0.2, 0.4]}
    for camera in (at_edge, {"mode": "split", "facecam": guessed["facecam"]}):    # a camera: not held
        assert not AV.wanted(Channels({}), clip, {"mode": "auto", "resolved": camera})
    assert not AV.wanted(Channels({}), {**clip, "_staged": True}, WHOLE)       # a person's edit
    talk = {"editorial": {"version": editorial.VERSION, "kind": "talk"}}
    assert not AV.wanted(Channels({}), {**clip, "trigger": talk}, WHOLE)       # not held for its layout
    assert not AV.wanted(Channels(None), clip, WHOLE)                          # no channel to answer for
    assert not AV.wanted(Channels({}), {**clip, "channel_id": None}, WHOLE)
    assert not AV.wanted(Channels({"layout": PINNED}), clip, WHOLE)            # the channel frames its clips
    for state in ("confirmed", "rejected"):                                    # answered: no more looking
        assert not AV.wanted(Channels({"avatar": {"clip_id": 2, "state": state}}), clip, WHOLE)
    assert AV.wanted(Channels({"avatar_looks": AV.AUTO_LOOKS - 1}), clip, WHOLE)
    assert not AV.wanted(Channels({"avatar_looks": AV.AUTO_LOOKS}), clip, WHOLE)   # looked often enough


def test_what_the_clip_page_is_told():
    clip, ch = a_clip(avatar=FOUND), {"id": 1, "settings": {}}
    got = AV.view(clip, ch)
    assert (got["state"], got["box"], got["seen"]) == ("proposed", FOUND["box"], [8, 8])
    nothing = AV.view(a_clip(), ch)                                     # a person can ask, or give the area
    assert nothing["state"] == "none" and set(nothing) == {"state", "token"}
    for old in ({**FOUND, "version": 0}, {k: v for k, v in FOUND.items() if k != "for"},
                {**FOUND, "for": {**FOUND["for"], "trim_in": 1.0}}):    # an older finder, another trim
        assert AV.view(a_clip(avatar=old), ch) == nothing
    tokens = [got["token"], nothing["token"], AV.view(a_clip(6, avatar=FOUND), ch)["token"],
              AV.view(clip, {"id": 2, "settings": {}})["token"], AV.view(a_clip(trim_in=1.0), ch)["token"],
              AV.view(a_clip(avatar={**FOUND, "box": [0.3, 0.5, 0.2, 0.4]}), ch)["token"],
              AV.view(a_clip(avatar={**FOUND, "for": {**FOUND["for"], "size": 11}}), ch)["token"]]
    assert len(set(tokens)) == 7                    # the clip, its channel, its cut and what is proposed
    assert AV.view(clip, None) is None
    assert AV.view(clip, {"id": 1, "settings": {"layout": PINNED}}) is None    # another layout of its own
    for state in ("confirmed", "rejected"):                             # any clip of the channel can undo it
        answer = {"clip_id": 5, "state": state, "at": 7}
        answered = {"id": 1, "settings": {"layout": PINNED, "avatar": answer}}
        one, other = AV.view(clip, answered), AV.view(a_clip(9), answered)
        assert one == other and (one["state"], one["clip_id"]) == (state, 5)
        later = {"id": 1, "settings": {"avatar": {**answer, "at": 8}}}
        assert AV.view(clip, later)["token"] != one["token"]           # an answer given again is another one


def test_only_a_finished_clip_on_this_computer_that_is_not_being_edited_is_read():
    assert AV.ready(a_clip()) and AV.ready({**a_clip(), "status": "preview_ready"})
    for not_now in ({**a_clip(), "status": "expired"}, {**a_clip(), "trigger": {"media_removed": {"at": 1}}},
                    a_clip(editing=True), a_clip(edit_incomplete=True), None):
        assert not AV.ready(not_now)


def test_a_clip_kept_as_evidence_or_already_posted_is_not_rendered_again():
    class Store:
        sent = None

        def q1(self, sql, *args):
            assert args == (5,) and "FROM deliveries" in sql
            return self.sent

    def engine(listed, sent=None):
        e = SimpleNamespace(kv={"publish.no_repost_clips": listed}, store=Store())
        e.store.sent = sent
        return e

    assert AV.kept_as_it_is(engine([]), 5) is None and AV.kept_as_it_is(engine([4, "6"]), 5) is None
    for listed in ([5], ["5"], "5", [True], [5.0], None):               # listed, or a list nobody can read
        assert AV.kept_as_it_is(engine(listed), 5) == "it is on the no-repost list"
    assert AV.kept_as_it_is(engine([], {"id": 9}), 5) == "a post of it was already sent"


def test_an_area_given_by_hand_must_lie_in_the_picture_and_be_large_enough_to_follow():
    assert AV.area([0.1, 0.6, 0.2, 0.4]) == [0.1, 0.6, 0.2, 0.4] and AV.area([0, 0, 1, 1]) == [0, 0, 1, 1]
    for bad in (None, "0.1,0.6,0.2,0.4", [0.1, 0.6, 0.2], [0.1, 0.6, 0.2, 0.5], [-0.1, 0.6, 0.2, 0.3],
                [0.1, 0.6, 0.03, 0.3], [0.1, 0.6, True, 0.3], [0.1, 0.6, float("nan"), 0.3],
                [0.9, 0.6, 0.2, 0.3], [0.1, 0.6, "0.2", 0.3]):
        assert AV.area(bad) is None, bad


def test_an_undo_gives_the_earlier_layout_back_only_while_the_layout_is_still_its_own():
    sig, old = {"refs": ["r"]}, {"mode": "fit"}
    made = AV.confirmed(5, FOUND["box"], sig)({"layout": old, "topic_gate": {"enabled": False}})
    assert made["layout"] == {"mode": "split", "facecam": FOUND["box"], "presence": sig}
    assert made["avatar"]["before"] == old and made["avatar"]["state"] == "confirmed"
    assert made["avatar"]["wrote"] and "topic_gate" not in made         # only its own two values
    again = {"avatar": None, "avatar_looks": 0}                         # and the app may look again
    assert AV.undone(made) == {**again, "layout": old}
    for since in (PINNED, {**made["layout"], "follow": False},          # changed since: left alone
                  {**made["layout"], "presence": {"refs": ["another"]}}):
        assert AV.undone({**made, "layout": since}) == again
    assert AV.undone({"avatar": AV.rejected(5)({})["avatar"], "layout": old}) == again


@needs_ffmpeg
def test_found_shown_and_confirmed_once_then_followed_until_undone(api, monkeypatch):  # noqa: F811
    c, eng, _ = api
    ch = eng.store.add_channel("custom", "rtmp://x/a", "rtmp://x/a")
    keys = itertools.count()

    def new_clip(frame, layout=None):
        cid = eng.create_clip(ch, 0.0, 8.0, 4.0, trigger=PLAYED, layout=layout or {"mode": "auto"},
                              dedupe_key=f"avatar:{next(keys)}")
        eng.clip_dir(cid).mkdir(parents=True, exist_ok=True)
        write_video(eng.clip_dir(cid) / "source.ts", frame)
        eng.store.update("clips", cid, status="ready",
                         files={"source": "source.ts", "trim_in": 0.0, "duration": 7.0})
        asyncio.run(postprocess.render_final(eng.for_clip(cid), cid, "en", notify=False))
        return cid

    def state(cid):
        return c.get(f"/api/clips/{cid}").json()["avatar"]

    def answer(cid, what, token=None, **more):
        token = state(cid)["token"] if token is None else token
        return c.post(f"/api/clips/{cid}/avatar", json={"answer": what, "token": token, **more})

    def figure(i):
        return puppet(game(i // 3), i / 2.5)                                # 10 frames a second

    def settings():
        return eng.store.channel(ch)["settings"]

    plain = new_clip(lambda i: game(i // 3))                                # gameplay, nothing drawn on it
    assert "avatar" not in eng.store.clip(plain)["files"] and settings()["avatar_looks"] == 1   # counted
    assert state(plain)["state"] == "none"
    looked = answer(plain, "look")                                          # a person asks: still nothing
    assert looked.status_code == 200 and looked.json()["found"] is False and state(plain)["state"] == "none"
    assert c.get(f"/api/clips/{plain}/avatar/preview").status_code == 404   # nothing to show
    by_hand = c.get(f"/api/clips/{plain}/avatar/preview?box=0.2,0.4,0.2,0.5")
    assert by_hand.status_code == 200 and by_hand.content[:2] == b"\xff\xd8"    # an area tried by hand
    assert c.get(f"/api/clips/{plain}/avatar/preview?box=0.2,0.4,0.9,0.5").status_code == 400
    assert answer(plain, "confirm").status_code == 400                      # no area named
    assert answer(plain, "confirm", box=[0.2, 0.4, 0.2, 0.5]).status_code == 400   # nothing of its own there
    assert answer(plain, "reject").status_code == 409 and not settings().get("avatar")

    first = new_clip(figure)
    held = eng.store.clip(first)
    why = FR.reason(held)
    assert held["layout"]["resolved"]["mode"] == "fit" and why and "avatar" not in why   # the hold as before
    av = state(first)
    x, y, w, h = av["box"]
    assert av["state"] == "proposed" and x < HOME[0] / W < x + w and y < HOME[1] / H < y + h
    assert y * H < HOME[1] - 0.13 * H - 10                                  # with room above its head
    asks = {i["key"]: i["action"]["label"] for i in c.get("/api/attention").json()["items"]}
    assert asks[f"framing:{first}"] == "Check the avatar" and asks[f"framing:{plain}"] == "Pick the layout"
    pic = c.get(f"/api/clips/{first}/avatar/preview")
    assert pic.status_code == 200 and pic.content[:2] == b"\xff\xd8"
    assert pic.headers["cache-control"] == "no-store"
    assert c.get(f"/api/clips/{first}/avatar/preview").content == pic.content
    assert answer(first, "yes").status_code == 400 and answer(first, "undo").status_code == 409
    assert answer(first, "confirm", token=state(plain)["token"]).status_code == 409   # another clip's page
    eng.store.merge_json("clips", first, "files", {"trim_in": 0.5, "duration": 6.0})  # the clip is trimmed
    assert state(first)["state"] == "none"                                  # found for another cut
    assert answer(first, "confirm", token=av["token"]).status_code == 409
    eng.store.merge_json("clips", first, "files", {"trim_in": 0.0, "duration": 7.0})
    real = presence.capture

    def changed_meanwhile(*a):                                              # trimmed during the capture
        eng.store.merge_json("clips", first, "files", {"trim_in": 0.5})
        return real(*a)

    monkeypatch.setattr(presence, "capture", changed_meanwhile)
    assert answer(first, "confirm", token=av["token"]).status_code == 409
    monkeypatch.setattr(presence, "capture", real)
    eng.store.merge_json("clips", first, "files", {"trim_in": 0.0})
    assert not settings().get("avatar") and not settings().get("layout")    # nothing was installed

    seen = av["token"]
    assert state(first)["token"] == seen
    done = answer(first, "confirm", token=seen)
    assert done.status_code == 200 and done.json()["avatar"]["state"] == "confirmed"
    assert done.json()["rendering"] is True                                 # it waited for its layout
    assert answer(first, "confirm", token=seen).status_code == 409          # the same answer twice
    assert answer(first, "reject", token=seen).status_code == 409
    wait_idle(c, first)
    shown = eng.store.clip(first)
    own = settings()["layout"]
    assert render.pinned_split(own) and own["facecam"] == av["box"] and own["presence"]["refs"]
    rec = shown["files"]["final_layout"]["en"]["2"]                         # rendered with the check
    assert shown["layout"]["presence"] == own["presence"] and rec["presence"]["ok"] and rec["follow"]["path"]
    assert shown["files"]["layout_repair"]["en"]["result"] == "passed" and FR.reason(shown) is None
    assert state(plain)["state"] == "confirmed" and eng.store.clip(plain)["files"]["final_version"]["en"] == 1

    here = new_clip(lambda i: figure(i + 7), layout=own)                    # as Engine.on_trigger gives it
    rec = eng.store.clip(here)["files"]["final_layout"]["en"]["1"]
    assert rec["presence"]["ok"] and rec["follow"]["path"] and FR.reason(eng.store.clip(here)) is None
    gone = new_clip(lambda i: game(i // 3), layout=own)                     # the avatar is not in this one
    assert "avatar was not seen" in FR.reason(eng.store.clip(gone))
    assert "avatar" not in eng.store.clip(gone)["files"]                    # and nothing new is suggested

    assert answer(gone, "look").status_code == 409                          # answered: undo first
    assert answer(gone, "undo").status_code == 200                          # from any clip of the channel
    assert "layout" not in settings() and "avatar" not in settings()        # removed, not left empty
    assert state(first)["state"] == "proposed" and state(gone)["state"] == "none"   # open again
    assert eng.store.clip(first)["files"]["final_version"]["en"] == 2       # videos stay as they are
    assert answer(first, "reject").json()["avatar"]["state"] == "rejected" and not settings().get("layout")
    again = new_clip(lambda i: figure(i + 3))                               # rejected: no more suggestions
    assert "avatar" not in eng.store.clip(again)["files"] and FR.reason(eng.store.clip(again))
    assert state(again)["state"] == "rejected" and answer(again, "undo").status_code == 200

    asked = answer(again, "look")                                           # a person asks for this clip
    assert asked.status_code == 200 and asked.json()["found"]
    assert asked.json()["avatar"]["state"] == "proposed"
    wider = [round(v, 4) for v in (x - 0.02, y - 0.02, w + 0.04, h + 0.02)]
    mine = answer(first, "confirm", box=wider)                              # the area changed by hand
    assert mine.status_code == 200 and settings()["layout"]["facecam"] == wider
    assert mine.json()["rendering"] is False                                # its video was made already

    # a clip kept as evidence: the answer counts for the channel, its video stays
    assert answer(first, "undo").status_code == 200
    kept = new_clip(lambda i: figure(i + 5))
    assert state(kept)["state"] == "proposed" and FR.reason(eng.store.clip(kept))
    eng.kv.set("publish.no_repost_clips", [kept])
    saved = answer(kept, "confirm")
    assert saved.status_code == 200 and saved.json()["rendering"] is False  # its video is not made again
    assert eng.store.clip(kept)["files"]["final_version"]["en"] == 1 and FR.reason(eng.store.clip(kept))
    assert settings()["avatar"]["clip_id"] == kept  # the answer itself is saved
