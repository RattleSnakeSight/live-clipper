"""A gaming clip of an enrolled channel (its preset pins the camera area with a presence reference) whose
video lacks a confirmed camera split is repaired once automatically: rendered again with the pinned split, the
presence check deciding. Passed: handed off again, and only deliveries the framing rule held that never
reached a provider go out, with the repaired video. Failed, not enrolled or chosen by a person: it stays
held. Synthetic clips; the render is a fake recording what the real one would; the provider is the local
sandbox."""
import asyncio
import time

from fastapi.testclient import TestClient
from publish_util import make_clip as payload
from publish_util import no_keyring, sb, videos  # noqa: F401
from test_framing_review import rendered
from test_publish_storage_reject import Rig, qualify

from live_clipper import formats, layout_repair, postprocess, presence
from live_clipper import framing_review as FR
from live_clipper.edit_service import EditService
from live_clipper.paths import get_paths
from live_clipper.pipeline import channel_key
from live_clipper.publish.worker import FRAMING, REPAIRED
from live_clipper.select_service import SelectService
from live_clipper.server import create_app, ensure_token
from live_clipper.services import build_context
from tests.edit_util import make_clip, make_engine

BOX = [0.135, 0.68, 0.17, 0.32]
PINNED = {"mode": "split", "facecam": BOX, "presence": {"version": 1, "box": BOX, "refs": ["x"]}}
FIT = {"requested": "auto", "mode": "fit",
       "framing_skipped": "framing not used (no steady streamer face found)"}
AUTO = {"mode": "auto", "framing_posting": True}
SEEN = {"matched": 8, "of": 8, "ok": True, "reason": None, "version": presence.VERSION}
MISSED = {"matched": 1, "of": 8, "ok": False, "reason": "seen in 1 of 8 sampled moments",
          "version": presence.VERSION}


class Handoffs:
    def __init__(self):
        self.calls = []

    def on_language_ready(self, cid, lang, force=False):
        self.calls.append((cid, lang))
        return True


def rig(monkeypatch, check=SEEN, layout=PINNED, channel_layout=None, pid="avatar"):
    """An engine whose renders are faked (the presence check gives `check`); hand-offs are recorded."""
    eng = make_engine()
    eng.presets.create({"id": pid, "name": f"Camera {pid}", "layout": layout})
    eng.publisher = Handoffs()
    renders = []

    async def render_video(engine, clip, out, **kw):
        renders.append(dict(clip["layout"]))
        clip["layout"] = {**clip["layout"], "presence_check": check}   # as the real render records it
        out.write_bytes(b"repaired video")
        return 0, ""

    monkeypatch.setattr(postprocess, "render_video", render_video)
    ch = eng.store.add_channel("custom", f"streamer_alpha_{pid}", "rtmp://x/a",
                               settings={"layout": channel_layout} if channel_layout else None)
    return eng, ch, renders


def held_clip(eng, ch, pid="avatar"):
    """A finished English video made with the whole frame: held, as the gaming rule holds it."""
    cid = make_clip(eng, layout=AUTO, channel_id=ch, preset_id=pid)
    (eng.clip_dir(cid) / "source.ts").write_bytes(b"source")
    (eng.clip_dir(cid) / "final_en.mp4").write_bytes(b"whole frame video")
    eng.store.merge_json("clips", cid, "files", {"source": "source.ts", "trim_in": 0.0, "duration": 7.0})
    eng.store.merge_json("clips", cid, "captions", {"en": {"status": "ready", "final_status": "ready"}})
    rendered(eng.store, cid, FIT, AUTO)
    assert FR.repairable(eng.store.clip(cid), "en")
    return cid


def run(eng, fn, *a):
    async def go():
        out = fn(eng, *a)
        await asyncio.gather(*list(eng.repair_tasks.values()))
        return out
    return asyncio.run(go())


def record(eng, cid):
    return eng.store.clip(cid)["files"]["layout_repair"]["en"]


def test_an_enrolled_clip_is_repaired_once_and_handed_off_again(monkeypatch):
    eng, ch, renders = rig(monkeypatch)
    cid = held_clip(eng, ch)
    assert run(eng, layout_repair.maybe_start, cid, "en") is True
    assert len(renders) == 1 and renders[0]["mode"] == "split"
    assert renders[0]["presence"] == PINNED["presence"]          # the preset's pinned split, checked
    c = eng.store.clip(cid)
    assert FR.reason(c, "en") is None
    assert c["files"]["final_layout"]["en"]["2"]["presence"]["version"] == presence.VERSION
    rec = record(eng, cid)
    assert (rec["result"], rec["for"], rec["made"], rec["handed"]) == ("passed", 1, 2, True)
    assert eng.publisher.calls == [(cid, "en")]                  # selection decides again, as after a render
    assert run(eng, layout_repair.maybe_start, cid, "en") is False and run(eng, layout_repair.resume) == 0
    assert len(renders) == 1 and eng.publisher.calls == [(cid, "en")]


def test_a_clip_of_a_channel_that_is_not_enrolled_is_not_repaired(monkeypatch):
    for pid, layout, own in (("plain", {"mode": "split", "facecam": BOX}, None),  # no presence reference
                             ("own", PINNED, {"mode": "auto", "facecam": BOX})):  # the channel's own layout
        eng, ch, renders = rig(monkeypatch, layout=layout, channel_layout=own, pid=pid)
        cid = held_clip(eng, ch, pid)
        assert run(eng, layout_repair.maybe_start, cid, "en") is False
        assert run(eng, layout_repair.resume) == 0
        c = eng.store.clip(cid)
        assert not renders and FR.repairable(c, "en") and "layout_repair" not in c["files"]


def test_a_failed_presence_check_stays_held_with_the_reason_and_is_not_tried_again(monkeypatch):
    eng, ch, renders = rig(monkeypatch, check=MISSED)
    cid = held_clip(eng, ch)
    run(eng, layout_repair.maybe_start, cid, "en")
    rec = record(eng, cid)
    assert (rec["result"], rec["made"], rec["why"]) == ("failed", 2, "seen in 1 of 8 sampled moments")
    why = FR.reason(eng.store.clip(cid), "en")
    assert why.startswith("held for review: automatic repair could not confirm the camera: seen in 1 of 8")
    assert FR.pending(eng.store.clip(cid), "en") and not eng.publisher.calls
    assert run(eng, layout_repair.maybe_start, cid, "en") is False and run(eng, layout_repair.resume) == 0
    assert len(renders) == 1


def test_a_restart_never_repeats_a_finished_attempt(monkeypatch):
    eng, ch, renders = rig(monkeypatch)
    done, fresh, twice = held_clip(eng, ch), held_clip(eng, ch), held_clip(eng, ch)
    pending = {"attempt": 1, "for": 1, "made": None, "result": "pending", "resumed": False}
    for cid in (done, fresh, twice):
        eng.store.merge_json("clips", cid, "files", {"layout_repair": {"en": pending}})
    snap = {"requested": "split", "mode": "split", "facecam": BOX, "presence": SEEN}
    rendered(eng.store, done, snap, {**PINNED, "presence_check": SEEN})   # rendered, then the app stopped
    eng.store.merge_json("clips", twice, "files", {"layout_repair": {"en": {**pending, "resumed": True}}})
    assert run(eng, layout_repair.resume) == 2                   # done is judged, fresh runs once more
    assert len(renders) == 1                                     # only fresh is rendered
    assert (record(eng, done)["result"], record(eng, done)["made"]) == ("passed", 2)
    assert record(eng, fresh)["result"] == "passed" and record(eng, fresh)["resumed"] is True
    assert record(eng, twice)["result"] == "failed" and "restart twice" in FR.reason(eng.store.clip(twice))
    assert sorted(eng.publisher.calls) == sorted([(done, "en"), (fresh, "en")])
    assert run(eng, layout_repair.resume) == 0 and len(renders) == 1


def test_a_layout_a_person_chose_is_never_replaced(monkeypatch):
    eng, ch, renders = rig(monkeypatch)
    cid = held_clip(eng, ch)
    view = eng.for_clip(cid)                         # "auto" picked on the clip page: rendered, still held
    asyncio.run(postprocess.apply_edit(view, cid, layout={"mode": "auto"}))
    c = eng.store.clip(cid)
    assert c["files"]["layout_chosen"] and FR.repairable(c, "en")
    renders.clear()
    assert run(eng, layout_repair.maybe_start, cid, "en") is False and run(eng, layout_repair.resume) == 0
    assert not renders and "layout_repair" not in eng.store.clip(cid)["files"]


def test_only_a_never_sent_delivery_held_by_the_framing_rule_goes_out_with_the_repaired_video(sb, tmp_path):  # noqa: F811
    r = Rig(sb, tmp_path)
    cid = r.clip()
    qualify(r, cid)
    final = r.folder(cid) / "final_en.mp4"

    def handoff():                                   # edit.clip_ready for the video as it is now
        c = payload(r.w.ctx, channel_id=str(r.channel))
        c.update(clip_id=cid, path=str(final))
        return r.w.pub.enqueue_clip(c)

    (sent,) = handoff()
    r.w.drain()
    assert r.w.row(sent)["status"] == "published"
    before = dict(r.w.row(sent))
    r.w.dest()                                       # a second account, connected later
    rendered(r.clips, cid)                           # the whole frame: held
    held = [d for d in handoff() if d != sent][0]
    r.w.drain()
    assert r.w.row(held)["status"] == "held" and r.w.row(held)["history"][-1]["detail"] == FRAMING
    final.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"repaired" * 4000)         # the repair's new video
    snap = {"requested": "split", "mode": "split", "facecam": BOX, "presence": SEEN}
    rendered(r.clips, cid, snap, {**PINNED, "presence_check": SEEN})
    handoff()                                        # confirmed, but not by the repair: a person decides
    assert r.w.row(held)["status"] == "held"
    made = r.clips.clip(cid)["files"]["final_version"]["en"]
    r.clips.merge_json("clips", cid, "files", {"layout_repair": {"en": {"result": "passed", "for": made - 1,
                                                                        "made": made}}})
    handoff()
    row = r.w.row(held)
    assert row["status"] == "queued" and row["history"][-1]["detail"] == REPAIRED
    assert row["approved_fp"] == r.w.pub.media_fp({"path": str(final)}) and not row["post_approved"]
    r.w.drain()
    assert r.w.row(held)["status"] == "published"
    handoff()                                        # a later hand-off sends nothing twice
    r.w.drain()
    assert r.w.row(sent) == before                   # the published delivery is never touched
    assert len(videos(sb)) == 2

def test_a_clip_captured_before_its_channel_was_enrolled_is_repaired_with_the_current_preset(monkeypatch):
    eng, ch, renders = rig(monkeypatch)
    cid = held_clip(eng, ch, pid="default")                 # captured with the default preset (no pin)

    class Now:  # the channel's format now names the enrolled preset
        def resolve(self, channel_id, clip):
            return {"values": {"output.preset_id": "avatar" if channel_id == ch else "default"}}

        def preset_id(self, values, presets):
            return values["output.preset_id"]

    assert layout_repair.pinned(eng, eng.store.clip(cid)) is None   # without a current answer: not enrolled
    eng.selection = Now()
    assert layout_repair.pinned(eng, eng.store.clip(cid))["facecam"] == BOX
    other = eng.store.add_channel("custom", "streamer_beta", "rtmp://x/b")
    stranger = held_clip(eng, other, pid="default")
    assert layout_repair.pinned(eng, eng.store.clip(stranger)) is None  # another channel's format: untouched


def until(cond, timeout=20):
    end = time.time() + timeout
    while not cond():
        assert time.time() < end, "timed out"
        time.sleep(0.05)


def alpha_rule(eng, ch, pid="avatar"):
    return {"id": "alpha-camera", "name": "Alpha camera", "actions": {"preset_id": pid},
            "streamers": {"channels": [channel_key(eng.store.channel(ch))]}}


def test_enrolling_a_channel_while_the_app_runs_repairs_its_held_clips_one_at_a_time(monkeypatch):
    monkeypatch.setattr(layout_repair, "SWEEP_DELAY", 0.5)
    sweeps, renders, running = [], [], {"now": 0, "most": 0}
    sweep = layout_repair._sweep

    async def counted(engine):
        sweeps.append(1)
        await sweep(engine)

    async def render_video(engine, clip, out, **kw):
        running["now"] += 1
        running["most"] = max(running["most"], running["now"])
        renders.append(clip["channel_id"])
        await asyncio.sleep(0.05)
        clip["layout"] = {**clip["layout"], "presence_check": SEEN}
        out.write_bytes(b"repaired video")
        running["now"] -= 1
        return 0, ""

    monkeypatch.setattr(layout_repair, "_sweep", counted)
    monkeypatch.setattr(postprocess, "render_video", render_video)
    edit, paths = EditService(), get_paths()
    ctx = build_context(paths, port=8765, token=ensure_token(paths, regenerate=True))
    ctx.services = [edit, SelectService()]
    with TestClient(create_app(ctx), base_url="http://127.0.0.1:8765",
                    headers={"Authorization": f"Bearer {ctx.token}"}) as c:
        eng = edit.engine
        eng.publisher = Handoffs()
        alpha = eng.store.add_channel("custom", "streamer_alpha", "rtmp://x/a")
        beta = eng.store.add_channel("custom", "streamer_beta", "rtmp://x/b")
        held = [held_clip(eng, alpha, "default") for _ in range(3)]
        tried = held_clip(eng, alpha, "default")               # its one attempt was made before
        earlier = {"attempt": 1, "for": 1, "made": None, "result": "failed", "why": "synthetic"}
        eng.store.merge_json("clips", tried, "files", {"layout_repair": {"en": earlier}})
        other = held_clip(eng, beta, "default")

        avatar = {"id": "avatar", "name": "Camera", "layout": PINNED}
        assert c.post("/api/presets", json=avatar).status_code == 201
        until(lambda: len(sweeps) == 1 and eng.repair_sweep.done())   # a new enrolling preset: its own clips
        assert c.put("/api/presets/avatar", json={"name": "Camera, renamed"}).status_code == 200
        beta_rule = {"id": "beta-five", "name": "Beta 5x", "actions": {"threshold": 5},
                     "streamers": {"channels": ["streamer_beta"]}}
        assert c.post("/api/rules", json=beta_rule).status_code == 201
        time.sleep(1)                                           # neither enrolls anything: no sweep
        assert len(sweeps) == 1 and not renders

        assert c.post("/api/rules", json=alpha_rule(eng, alpha)).status_code == 201   # enrolls streamer_alpha
        moved = {**PINNED, "facecam": [0.1, 0.6, 0.2, 0.3]}
        assert c.put("/api/presets/avatar", json={"layout": moved}).status_code == 200  # while it waits
        until(lambda: all(eng.store.clip(cid)["files"].get("layout_repair", {}).get("en", {}).get("result")
                          == "passed" for cid in held))
        assert len(sweeps) == 2                                 # the second change joined the waiting sweep
        assert renders == [alpha] * 3 and running["most"] == 1  # one repair render at a time
        assert record(eng, tried) == earlier                    # attempted before: not again
        assert "layout_repair" not in eng.store.clip(other)["files"]   # another channel: untouched
        assert sorted(eng.publisher.calls) == sorted((cid, "en") for cid in held)


def test_only_the_enrolled_channels_clips_are_visited_and_unenrolling_stops_what_has_not_started(monkeypatch):
    monkeypatch.setattr(layout_repair, "SWEEP_DELAY", 0)
    eng, ch, renders = rig(monkeypatch)
    other = eng.store.add_channel("custom", "streamer_beta", "rtmp://x/b")
    eng.repair_enrolled = layout_repair.enrolled(eng)          # as at start: nothing enrolled
    held = [held_clip(eng, ch, "default") for _ in range(3)]
    stranger = held_clip(eng, other, "default")
    visited, start, render = [], layout_repair.maybe_start, postprocess.render_video

    def spy(engine, cid, lang):
        visited.append(cid)
        return start(engine, cid, lang)

    async def unenroll_during_the_first(*a, **k):
        formats.delete_rule(eng.store.db, "alpha-camera")     # the rule goes while the first repair renders
        return await render(*a, **k)

    monkeypatch.setattr(layout_repair, "maybe_start", spy)
    monkeypatch.setattr(postprocess, "render_video", unenroll_during_the_first)

    async def go():
        assert not layout_repair.wake(eng)                      # nothing enrolled: no sweep
        formats.create_rule(eng.store.db, alpha_rule(eng, ch))
        assert layout_repair.wake(eng)
        await eng.repair_sweep
        await asyncio.gather(*list(eng.repair_tasks.values()))
        assert not layout_repair.wake(eng)                      # un-enrolled: nothing more is scheduled

    asyncio.run(go())
    assert set(visited) == set(held)                            # the other channel's clip is not visited
    assert [record(eng, cid)["result"] for cid in held] == ["passed", "skipped", "skipped"]
    assert "presence reference" in record(eng, held[1])["why"] and len(renders) == 1
    assert "layout_repair" not in eng.store.clip(stranger)["files"]


def test_queued_repairs_a_restart_drops_are_not_counted_as_interrupted(monkeypatch):
    eng, ch, renders = rig(monkeypatch)
    first, *queued = held = [held_clip(eng, ch) for _ in range(3)]
    render = postprocess.render_video

    def shut_down_while_the_first_renders(start):
        async def go():
            entered = []

            async def slow(*a, **k):
                entered.append(1)
                await asyncio.sleep(3600)

            monkeypatch.setattr(postprocess, "render_video", slow)
            start()
            while not entered:
                await asyncio.sleep(0.01)
            tasks = list(eng.repair_tasks.values())
            assert len(tasks) == 3
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        eng.repair_slot = asyncio.Semaphore(1)                  # each run is a new process
        asyncio.run(go())

    shut_down_while_the_first_renders(lambda: [layout_repair.maybe_start(eng, cid, "en") for cid in held])
    assert record(eng, first)["result"] == "pending"            # begun: a restart counts
    assert eng.store.clip(first)["layout"] == AUTO              # stopped mid-render: its layout is back
    assert all("layout_repair" not in eng.store.clip(cid)["files"] for cid in queued)   # queued: nothing
    shut_down_while_the_first_renders(lambda: layout_repair.resume(eng))
    assert record(eng, first)["resumed"] is True
    assert all("layout_repair" not in eng.store.clip(cid)["files"] for cid in queued)
    monkeypatch.setattr(postprocess, "render_video", render)
    eng.repair_slot = asyncio.Semaphore(1)
    assert run(eng, layout_repair.resume) == 2
    assert "restart twice" in record(eng, first)["why"]        # begun twice: failed, as before
    assert [record(eng, cid)["result"] for cid in queued] == ["passed", "passed"] and len(renders) == 2
