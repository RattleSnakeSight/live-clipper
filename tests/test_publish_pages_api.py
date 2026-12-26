"""Pages over HTTP: add, check, turn on, edit and remove a page; what each one says about itself."""
import json
import time

import pytest
from fastapi.testclient import TestClient
from publish_util import make_clip, make_ctx, no_keyring  # noqa: F401
from test_publish_social_route import heartbeat

from live_clipper import formats
from live_clipper.publish.sandbox_server import shutdown_sandbox
from live_clipper.publish.service import PublishService
from live_clipper.server import create_app
from live_clipper.store import Store

BASE = "http://127.0.0.1:8765"
MAIN = {"id": "b0", "name": "Main Clips", "main": True, "accounts": {"instagram": "main_clips"}}
ALPHA = {"id": "b1", "name": "Alpha Clips", "main": False, "accounts": {"instagram": "alpha_clips", "tiktok": "alpha"}}
EMPTY = {"id": "b2", "name": "Empty", "main": False, "accounts": {}}


@pytest.fixture
def app():
    ctx = make_ctx()
    ctx.channels = [Store(ctx.db).add_channel("twitch", n) for n in ("streamer_alpha", "streamer_beta")]
    formats.create_format(ctx.db, {"id": "example-game", "name": "Example game"})
    svc = PublishService()
    ctx.services[:] = [svc]
    with TestClient(create_app(ctx), base_url=BASE, headers={"Authorization": f"Bearer {ctx.token}"}) as c:
        heartbeat(ctx, brands=[MAIN, ALPHA, EMPTY])
        yield ctx, svc, c
    shutdown_sandbox()


def add(ctx, c, code=201, **kw):
    r = c.post("/api/publish/pages", json={"name": "Alpha page", "brand": "b1", "creators": [ctx.channels[0]],
                                           "formats": [], **kw})
    assert r.status_code == code, r.text
    return r.json()


def turn(c, pid, on=True, code=200, accounts=ALPHA["accounts"], ack=True):
    r = c.put(f"/api/publish/pages/{pid}/enabled", json={"enabled": on, "accounts": accounts, "acknowledged": ack})
    assert r.status_code == code, r.text
    return r.json()


def only(c):
    return c.get("/api/publish/pages").json()["pages"][0]


def test_a_page_is_added_off_then_turned_on_with_the_accounts_the_user_saw(app):
    ctx, svc, c = app
    before = c.get("/api/publish/pages").json()
    assert before["ready"] and before["pages"] == [] and before["mode"] == "auto"
    assert [b["used_by"] for b in before["brands"]] == [None, None, None]
    page = add(ctx, c)
    assert (page["enabled"], page["state"], page["accounts"]) == (False, "off", ALPHA["accounts"])
    assert c.get("/api/publish/pages").json()["brands"][1]["used_by"] == "Alpha page"
    turn(c, page["id"], ack=False, code=400)
    turn(c, page["id"], accounts={"instagram": "alpha_clips"}, code=409)
    assert only(c)["enabled"] is False
    assert turn(c, page["id"])["rights_ack_at"]
    assert only(c)["state"] == "waiting"                                   # the sender has not picked it up yet
    heartbeat(ctx, brands=[MAIN, ALPHA], pages={page["id"]: {"issue": None, "networks": ["instagram", "tiktok"]}})
    assert (only(c)["state"], only(c)["why"], only(c)["networks"]) == ("posting", "", ["instagram", "tiktok"])
    svc.pub.enqueue_clip({**make_clip(ctx, channel_id=ctx.channels[0]), "clip_id": 9})
    assert svc.store.clip(9)["page"]["id"] == page["id"]


@pytest.mark.parametrize("bad", [{"name": "  "}, {"name": "x" * 61}, {"creators": [], "formats": []},
                                 {"creators": [999]}, {"formats": ["no-such-format"]}, {"brand": "nope"},
                                 {"brand": "b2"}])
def test_a_page_that_makes_no_sense_is_refused(app, bad):
    ctx, _, c = app
    add(ctx, c, code=400, **bad)
    assert c.get("/api/publish/pages").json()["pages"] == []


def test_two_pages_cannot_share_a_brand_or_ask_for_the_same_clips(app):
    ctx, _, c = app
    heartbeat(ctx, brands=[MAIN, ALPHA, {**ALPHA, "id": "b3", "name": "Beta Clips"}])
    add(ctx, c, code=409, brand="b0")
    first = add(ctx, c)
    assert "Alpha page" in add(ctx, c, code=409, creators=[ctx.channels[1]])["detail"]
    assert "Alpha page" in add(ctx, c, code=409, brand="b3", creators=ctx.channels)["detail"]
    second = add(ctx, c, brand="b3", name="Beta page", creators=[ctx.channels[1]])
    url = f"/api/publish/pages/{second['id']}"
    assert c.put(url, json={"name": "Beta", "creators": ctx.channels, "formats": []}).status_code == 409
    r = c.put(url, json={"name": "Beta", "creators": ctx.channels, "formats": ["example-game"]})
    assert r.status_code == 200 and r.json()["formats"] == ["example-game"] and r.json()["brand"] == "b3"
    assert only(c)["id"] == first["id"]


def test_the_page_says_why_its_clips_wait(app):
    ctx, svc, c = app
    pid = add(ctx, c)["id"]
    turn(c, pid)
    live = {pid: {"issue": None, "networks": ["instagram"]}}

    def why(**kw):
        heartbeat(ctx, **{"brands": [MAIN, ALPHA], "pages": live, **kw})
        got = only(c)
        assert got["state"] == "waiting", got
        return got["why"]

    assert "problem with this page" in why(pages={pid: {"issue": "tiktok_handle_mismatch"}})
    assert "changed" in why(brands=[MAIN, {**ALPHA, "accounts": {"instagram": "someone_else"}}])
    assert "changed" in why(brands=[MAIN])
    assert "cannot read the accounts" in why(brands=[])
    assert "not running" in why(at=time.time() - 3600)
    svc.pub.set_mode("manual")
    assert "Manual" in why()
    svc.pub.set_mode("auto")
    ctx.settings.set("publish.test_mode", True)
    assert "test destination" in why()
    ctx.settings.set("publish.test_mode", False)
    svc.social.set_route("direct")
    assert "skipped" in why()


def test_a_problem_of_the_main_accounts_hides_nothing_about_the_pages(app):
    ctx, svc, c = app
    pid = add(ctx, c)["id"]
    heartbeat(ctx, verified=False, networks=[], issue="tiktok_handle_mismatch", brands=[MAIN, ALPHA],
              pages={pid: {"issue": None, "networks": ["instagram", "tiktok"]}})
    turn(c, pid)
    assert (only(c)["state"], only(c)["why"]) == ("posting", "")
    assert svc.social.state()["networks"] == []                            # the main accounts stay unverified
    heartbeat(ctx, verified=False, networks=[], issue="identity_check_failed", brands=[], pages={})
    assert "cannot read the accounts" in only(c)["why"]


def test_an_account_added_in_metricool_does_not_stop_the_page(app):
    ctx, _, c = app
    pid = add(ctx, c)["id"]
    turn(c, pid)
    more = {**ALPHA, "accounts": {**ALPHA["accounts"], "youtube": "UCexample"}}
    heartbeat(ctx, brands=[MAIN, more], pages={pid: {"issue": None, "networks": ["instagram", "tiktok"]}})
    got = only(c)
    assert got["state"] == "posting" and "added in Metricool" in got["why"]
    turn(c, pid, accounts=more["accounts"])
    assert (only(c)["state"], only(c)["why"]) == ("posting", "")


def test_removing_a_page_frees_its_brand_and_leaves_its_clips(app):
    ctx, svc, c = app
    pid = add(ctx, c)["id"]
    turn(c, pid)
    svc.pub.enqueue_clip({**make_clip(ctx, channel_id=ctx.channels[0]), "clip_id": 9})
    assert c.delete(f"/api/publish/pages/{pid}").status_code == 200
    assert c.delete(f"/api/publish/pages/{pid}").status_code == 404
    assert svc.store.clip(9)["page"]["id"] == pid
    assert add(ctx, c)["id"] != pid


def test_the_preview_counts_recent_clips_the_page_would_have_got(app):
    ctx, svc, c = app
    for i in range(12):
        svc.pub.enqueue_clip({**make_clip(ctx, channel_id=ctx.channels[0]), "clip_id": 100 + i, "title": f"T{i}"})
    svc.pub.enqueue_clip({**make_clip(ctx, channel_id=ctx.channels[1]), "clip_id": 200})
    svc.pub.enqueue_clip({**make_clip(ctx, channel_id=ctx.channels[0], language="es"), "clip_id": 201})
    svc.pub.enqueue_clip({**make_clip(ctx, channel_id=ctx.channels[0]), "clip_id": 202})
    ctx.db.execute("UPDATE publish_clips SET created_at=? WHERE clip_id=202", (time.time() - 15 * 86400,))
    ask = {"creators": [ctx.channels[0]], "formats": []}
    got = c.post("/api/publish/pages/preview", json=ask).json()
    assert (got["days"], got["total"], len(got["clips"])) == (14, 12, 10)
    assert got["clips"][0] == {"clip_id": 111, "title": "T11"}
    pid = add(ctx, c)["id"]
    turn(c, pid)
    assert c.post("/api/publish/pages/preview", json={**ask, "id": pid}).json()["total"] == 12


def test_a_damaged_setting_shows_no_pages_and_is_not_overwritten_by_reading(app):
    ctx, _, c = app
    ctx.settings.set("publish.pages", "broken")
    assert c.get("/api/publish/pages").json()["pages"] == [] and ctx.settings.get("publish.pages") == "broken"


@pytest.mark.parametrize("method,path", [("get", ""), ("post", ""), ("put", "/p1"), ("put", "/p1/enabled"),
                                         ("delete", "/p1"), ("post", "/preview")])
def test_every_route_needs_the_token(app, method, path):
    _, _, c = app
    kw = {} if method in ("get", "delete") else {"content": json.dumps({})}
    assert getattr(c, method)(f"/api/publish/pages{path}", headers={"Authorization": ""}, **kw).status_code == 401
