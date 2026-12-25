"""HTTP API of the edit service: presets, clips, clip media (with ranges) and operator re-renders."""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from live_clipper import registry
from live_clipper.edit_service import EditService
from live_clipper.paths import get_paths
from live_clipper.server import create_app, ensure_token
from live_clipper.services import build_context
from tests.edit_util import ff, make_clip, needs_ffmpeg, source_clip

BASE = "http://127.0.0.1:8765"


@pytest.fixture
def api():
    svc = EditService()
    paths = get_paths()
    ctx = build_context(paths, port=8765, token=ensure_token(paths, regenerate=True))
    ctx.services = [svc]
    topics = []
    ctx.bus.subscribe("edit.*", lambda t, p: topics.append((t, p)))
    with TestClient(create_app(ctx), base_url=BASE, headers={"Authorization": f"Bearer {ctx.token}"}) as c:
        yield c, svc.engine, topics


def wait_idle(c, cid, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        v = c.get(f"/api/clips/{cid}").json()
        if not v["rendering"] and not v["files"].get("editing"):
            return v
        time.sleep(0.1)
    raise AssertionError("render did not finish")


def test_registered_and_reports_status(api):
    c, eng, _ = api
    assert "live_clipper.edit_service:EditService" in registry.SERVICES
    st = c.get("/api/status").json()["services"]["edit"]
    assert st["running"] and st["asr"]["model"] == "small" and st["asr"]["device"] == "auto"
    assert "detail" in st["asr"]


def test_preset_endpoints(api):
    c, _, _ = api
    assert [p["id"] for p in c.get("/api/presets").json()] == ["default", "just-chatting",
                                                                 "league-of-legends"]
    r = c.post("/api/presets", json={"name": "Big Captions", "captions": {"size_frac": 0.08}})
    assert r.status_code == 201 and r.json()["id"] == "big-captions"
    refused = c.put("/api/presets/big-captions", json={"id": "renamed", "name": "Changed"})
    assert refused.status_code == 422 and "id" in refused.json()["detail"]["errors"]
    assert c.get("/api/presets/big-captions").json()["name"] == "Big Captions"
    assert c.post("/api/presets", json={"id": "big-captions", "name": "x"}).status_code == 409
    bad = c.post("/api/presets", json={"name": "x", "encode": {"render_crf": 77}})
    assert bad.status_code == 400 and bad.json()["detail"]["code"] == "invalid"
    assert (
        c.put("/api/presets/big-captions", json={"title": {"duration_s": 3.5}}).json()["title"]["duration_s"]
        == 3.5
    )
    assert c.put("/api/presets/nope", json={}).status_code == 404
    ex = c.get("/api/presets/big-captions/export")
    assert "attachment" in ex.headers["content-disposition"] and ex.json()["captions"]["size_frac"] == 0.08
    imp = c.post("/api/presets/import", json=[ex.json(), {"name": "Second"}])
    assert imp.status_code == 201 and [p["id"] for p in imp.json()] == ["big-captions-2", "second"]
    assert c.post("/api/presets/big-captions/duplicate", json={"name": "Mine"}).json()["id"] == "mine"
    assert (
        c.put("/api/presets/default", json={"encode": {"render_crf": 18}}).json()["encode"]["render_crf"]
        == 18
    )
    assert c.post("/api/presets/default/reset").json()["encode"]["render_crf"] == 21
    assert c.delete("/api/presets/default").status_code == 400
    assert c.delete("/api/presets/mine").json() == {"ok": True}
    assert c.get("/api/presets/mine").status_code == 404


def test_clip_list_get_and_media_with_ranges(api):
    c, eng, _ = api
    cid = make_clip(eng)
    (eng.clip_dir(cid) / "preview.mp4").write_bytes(bytes(range(256)) * 4)
    eng.store.merge_json("clips", cid, "files", {"preview": "preview.mp4", "final": {"en": "final_en.mp4"}})
    lst = c.get("/api/clips").json()
    assert [x["id"] for x in lst] == [cid] and lst[0]["media"]["preview"] == f"/api/clips/{cid}/media/preview"
    v = c.get(f"/api/clips/{cid}").json()
    assert v["values"]["encode"]["x264_preset"] == "ultrafast" and v["srt"] == {}
    assert c.get("/api/clips/999").status_code == 404
    full = c.get(f"/api/clips/{cid}/media/preview")
    assert full.status_code == 200 and len(full.content) == 1024 and full.headers["accept-ranges"] == "bytes"
    part = c.get(f"/api/clips/{cid}/media/preview", headers={"Range": "bytes=10-19"})
    assert part.status_code == 206 and part.content == bytes(range(10, 20))
    assert c.get(f"/api/clips/{cid}/media/final?lang=en").status_code == 404  # listed but not on disk
    assert c.get(f"/api/clips/{cid}/media/bogus").status_code == 422
    eng.store.merge_json("clips", cid, "files", {"preview": "../../outside.mp4"})
    assert c.get(f"/api/clips/{cid}/media/preview").status_code == 404  # never outside the clip dir


@needs_ffmpeg
def test_thumbnail_is_made_once_from_the_preview(api):
    c, eng, _ = api
    cid = make_clip(eng)
    ff(
        "-f",
        "lavfi",
        "-i",
        "testsrc2=s=360x640:r=30:d=2",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        str(eng.clip_dir(cid) / "preview.mp4"),
    )
    eng.store.merge_json("clips", cid, "files", {"preview": "preview.mp4"})
    r = c.get(f"/api/clips/{cid}/media/thumbnail")
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg" and r.content[:2] == b"\xff\xd8"


@needs_ffmpeg
def test_rerender_with_trim_title_and_preset(api):
    c, eng, topics = api
    eng.selection = None  # edit on its own; the selection gate has its own tests (test_pipeline.py)
    from live_clipper.captions.pipeline import regenerate_from_srt

    cid, d = source_clip(eng, seconds=6)
    (d / "en.in.srt").write_text("1\n00:00:00,500 --> 00:00:02,000\nhello chat\n", encoding="utf-8")
    regenerate_from_srt(d / "en.in.srt", d, "en", play_res=(1080, 1920))
    eng.store.update(
        "clips",
        cid,
        window_start=1000.0,
        window_end=1005.0,
        captions={
            "en": {
                "status": "ready",
                "title": "Old title",
                "srt": "captions/en.srt",
                "vtt": "captions/en.vtt",
                "ass": "captions/en.ass",
            }
        },
    )
    assert c.post(f"/api/clips/{cid}/render", json={"lang": "en"}).json()["status"] == "rendering"
    v = wait_idle(c, cid)
    assert v["captions"]["en"]["final_status"] == "ready" and (d / "final_en.mp4").exists()
    assert c.post(f"/api/clips/{cid}/render", json={"lang": "en"}).json()["status"] == "already_rendered"
    ready = [p for t, p in topics if t == "edit.clip_ready"]
    assert ready and ready[-1]["clip_id"] == cid and (ready[-1]["width"], ready[-1]["height"]) == (1080, 1920)

    r = c.post(f"/api/clips/{cid}/render", json={"trim": [0.5, 3.0], "title": {"en": "New title"}})
    assert r.json() == {"ok": True, "status": "rendering"}
    v = wait_idle(c, cid)
    assert v["files"]["trim_in"] == 0.5 and v["files"]["duration"] == 2.5 and v["window_start"] == 1000.5
    assert v["captions"]["en"]["title"] == "New title" and v["files"]["final_version"]["en"] == 2
    assert (d / "preview.mp4").exists()

    c.post("/api/presets", json={"id": "small", "name": "Small", "encode": {"final_height": 640}})
    assert c.post(f"/api/clips/{cid}/render", json={"preset_id": "small"}).status_code == 200
    v = wait_idle(c, cid)
    assert v["preset_id"] == "small" and v["files"]["final_version"]["en"] == 3
    assert [p for t, p in topics if t == "edit.clip_ready"][-1]["height"] == 640


@needs_ffmpeg
def test_render_requests_are_validated_before_scheduling(api):
    c, eng, _ = api
    cid, _ = source_clip(eng)
    for body, code in (
        ({}, 400),
        ({"trim": [0, 1]}, 400),
        ({"preset_id": "nope"}, 400),
        ({"lang": "fr"}, 400),
        ({"lang": "es"}, 400),
        ({"overrides": {"encode": {"render_crf": 99}}}, 400),
        ({"overrides": "x"}, 400),
    ):
        assert c.post(f"/api/clips/{cid}/render", json=body).status_code == code, body
    eng.store.update("clips", cid, status="cutting")
    assert c.post(f"/api/clips/{cid}/render", json={"preset_id": "default"}).status_code == 409
    assert c.post("/api/clips/999/render", json={"lang": "en"}).status_code == 404


@needs_ffmpeg
def test_an_approval_makes_the_finished_video_that_was_held_back(api):
    c, eng, topics = api
    eng.selection = None                                   # nothing else holds the clip once it is approved
    cid, d = source_clip(eng, seconds=3)
    eng.store.merge_json("clips", cid, "captions", {
        "policy": {"render_default": "en"}, "en": {"status": "no_speech", "final_status": "on_request"}})
    out = c.post(f"/api/clips/{cid}/review", json={"approved": True}).json()
    assert out["making"] == "en" and out["published"] == []
    v = wait_idle(c, cid)
    assert v["captions"]["en"]["final_status"] == "ready" and (d / "final_en.mp4").exists()
    assert [p["clip_id"] for t, p in topics if t == "edit.clip_ready"] == [cid]
    again = c.post(f"/api/clips/{cid}/review", json={"approved": True}).json()
    assert again["making"] is None and again["published"] == ["en"]      # it is there: handed over as before


def test_an_approved_video_cut_short_by_a_restart_or_update_is_made_at_the_next_start(tmp_path, monkeypatch):
    import asyncio

    from live_clipper import drain
    from live_clipper.config import Settings
    from live_clipper.engine import Engine
    from tests.edit_util import make_engine

    edit, made = make_engine(), []
    ids = [make_clip(edit) for _ in range(3)]
    for cid in ids:
        edit.store.merge_json("clips", cid, "captions", {
            "policy": {"render_default": "en"}, "en": {"status": "ready", "final_status": "on_request"}})
    edit.store.merge_json("clips", ids[0], "captions", {"es": {"final_status": "rendering"}})   # by hand

    async def rerender(cid, *a):
        made.append((cid, a[-1]))

    async def start():
        monkeypatch.setattr(drain, "active", lambda: True)
        for cid in ids[:2]:
            assert edit.make_approved(cid) == "en"
        assert not edit.clip_tasks                          # closing for an update: only marked
        monkeypatch.setattr(drain, "active", lambda: False)
        edit.store.merge_json("clips", ids[0], "trigger", {"review": {"gameplay": {"state": "approved"}}})
        Engine(Settings(tmp_path), edit.store, edit=edit)._reconcile_orphan_renders()
        await asyncio.gather(*edit.clip_tasks.values())

    monkeypatch.setattr(edit, "rerender", rerender)
    asyncio.run(start())
    assert made == [(ids[0], "en")]
    assert [edit.store.clip(i)["captions"]["en"]["final_status"] for i in ids[1:]] == ["failed", "on_request"]
    assert edit.store.clip(ids[0])["captions"]["es"]["final_status"] == "failed"


@needs_ffmpeg
def test_window_override_recuts_from_the_source_or_is_refused(api):
    import json
    import subprocess

    c, eng, _ = api
    cid, d = source_clip(eng, seconds=12)  # source covers 998..1010 s; the clip is 1000..1006 around 1003
    eng.store.update("clips", cid, window_start=1000.0, window_end=1006.0, action_time=1003.0)
    eng.store.merge_json("clips", cid, "files", {"trim_in": 2.0, "duration": 6.0})

    far = c.post(f"/api/clips/{cid}/render", json={"override": {"window.pre": 30, "window.post": 5}})
    assert far.status_code == 400 and "source" in far.json()["detail"]
    assert "override" not in eng.store.clip(cid)["trigger"]  # nothing applied, nothing claimed

    r = c.post(f"/api/clips/{cid}/render", json={"override": {"window.pre": 4, "window.post": 5}})
    assert r.status_code == 200, r.text
    v = wait_idle(c, cid)
    assert v["window_start"] == 999.0 and v["files"]["trim_in"] == 1.0 and v["files"]["duration"] == 9.0
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json",
                          str(d / "preview.mp4")], capture_output=True, text=True, check=True).stdout
    assert abs(float(json.loads(out)["format"]["duration"]) - 9.0) < 0.5
    eff = eng.selection.resolve(v["channel_id"], eng.store.clip(cid))
    assert eff["trail"]["window.pre"]["set_by"] == "override" and eff["values"]["window.pre"] == 4


@needs_ffmpeg
def test_title_template_override_skips_languages_without_captions(api):
    c, eng, _ = api
    cid, d = source_clip(eng, seconds=4)
    eng.store.update("clips", cid, captions={
        "en": {"status": "ready", "title": "Big play", "title_base": "Big play"},
        "es": {"status": "failed", "title": "Gran jugada", "title_base": "Gran jugada"}})
    r = c.post(f"/api/clips/{cid}/render", json={"override": {"output.title_template": "[{title}]"}})
    assert r.status_code == 200, r.text
    v = wait_idle(c, cid)
    assert v["captions"]["en"]["title"] == "[Big play]"      # edited (and re-rendered if it has a final)
    assert v["captions"]["es"]["title"] == "[Gran jugada]"   # no captions: title kept in step


def test_preset_schema_endpoint_describes_every_field(api):
    c, _, _ = api
    schema = c.get("/api/presets/schema").json()
    assert schema["$defs"]["Encode"]["properties"]["render_crf"]["description"]
    assert all(p.get("description") for d in schema["$defs"].values() for p in d["properties"].values())


def test_a_clip_whose_files_were_removed_leaves_the_list_and_refuses_what_needs_them(api):
    c, eng, _ = api
    here, gone = make_clip(eng), make_clip(eng)                # the removed one is the newer of the two
    eng.store.merge_json("clips", gone, "files", {"preview": "preview.mp4", "final": {"en": "final_en.mp4"}})
    eng.store.merge_json("clips", gone, "trigger", {"media_removed": {
        "at": 1.0, "why": "posted more than 7 days ago", "bytes": 5}})
    eng.store.update("clips", gone, status="expired")
    assert [x["id"] for x in c.get("/api/clips").json()] == [here]
    assert [x["id"] for x in c.get("/api/clips?limit=1").json()] == [here]   # left out before the page is cut
    assert [x["id"] for x in c.get("/api/clips?status=expired").json()] == [gone]
    v = c.get(f"/api/clips/{gone}").json()                  # a link to it still opens, and says what happened
    assert v["status"] == "expired" and v["media"] == {"preview": None, "thumbnail": None, "final": {}}
    assert v["trigger"]["media_removed"]["why"] == "posted more than 7 days ago"
    for path, body in ((f"/api/clips/{gone}/render", {"lang": "en"}), (f"/api/clips/{gone}/publish", {}),
                       (f"/api/clips/{gone}/review", {"approved": True})):
        r = c.post(path, json=body)                            # a page left open can still ask
        assert r.status_code == 409 and "removed from this computer" in r.json()["detail"], path
    assert eng.store.clip(gone)["status"] == "expired"
