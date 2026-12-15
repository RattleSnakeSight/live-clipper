"""HTTP API of the select service: formats and rules CRUD, import/export, reset, reorder, effective-value
preview."""
from __future__ import annotations

import json
import sys

import pytest
from fastapi.testclient import TestClient

from live_clipper import formats, registry
from live_clipper.paths import get_paths
from live_clipper.select_service import SelectService
from live_clipper.server import create_app, ensure_token
from live_clipper.services import build_context, load_services

BASE = "http://127.0.0.1:8765"


@pytest.fixture(autouse=True)
def no_keyring(monkeypatch):
    monkeypatch.setitem(sys.modules, "keyring", None)


@pytest.fixture
def client():
    paths = get_paths()
    ctx = build_context(paths, port=8765, token=ensure_token(paths, regenerate=True))
    svc = SelectService()
    ctx.services.append(svc)
    seen = []
    ctx.bus.subscribe("select.*", lambda topic, payload: seen.append((topic, payload)))
    with TestClient(create_app(ctx), base_url=BASE, headers={"Authorization": f"Bearer {ctx.token}"}) as c:
        c.seen = seen
        yield c
    formats.set_active(None)


def test_registered_in_registry():
    assert "live_clipper.select_service:SelectService" in registry.SERVICES
    assert [s.name for s in load_services(["live_clipper.select_service:SelectService"])] == ["select"]


def test_formats_crud_export_import_reset(client):
    r = client.get("/api/formats").json()
    assert r["active"] == "gta-vi"
    ids = ["fortnite", "gta-vi", "just-chatting", "league-of-legends", "marvel-rivals", "rainbow-six-siege"]
    assert sorted(f["id"] for f in r["formats"]) == ids
    assert client.get("/api/status").json()["services"]["select"]["active_format"] == "gta-vi"
    exp = client.get("/api/formats/gta-vi/export")
    assert exp.status_code == 200 and "attachment" in exp.headers["content-disposition"]
    doc = exp.json()
    doc.update(id="mine", name="Mine")
    doc["scoring"]["min_score"] = 1.5
    assert client.post("/api/formats/import", content=json.dumps(doc)).status_code == 201
    assert client.post("/api/formats/import", content=json.dumps(doc)).status_code == 409
    assert client.post("/api/formats/import?overwrite=true", content=json.dumps(doc)).status_code == 201
    assert client.get("/api/formats/mine").json()["scoring"]["min_score"] == 1.5
    r = client.put("/api/formats/mine", json={"name": "Mine v2", "window": {"pre": 20}})
    assert r.status_code == 200 and r.json()["window"] == {"pre": 20.0, "post": 12.0}
    assert client.post("/api/formats/mine/activate").json() == {"active": "mine"}
    assert formats.active().id == "mine"                                # the core follows the active format
    dup = client.post("/api/formats/mine/duplicate", json={"id": "mine-b"})
    assert dup.status_code == 201 and dup.json()["name"] == "Mine v2 (copy)"
    assert client.delete("/api/formats/mine").json() == {"deleted": "mine"}
    assert formats.active().id == "gta-vi"
    assert client.get("/api/formats/mine").status_code == 404
    client.put("/api/formats/gta-vi", json={"scoring": {"min_score": 9}})
    assert client.post("/api/formats/gta-vi/reset").json()["scoring"]["min_score"] == 3.0
    assert client.delete("/api/formats/gta-vi").status_code == 409
    assert ("select.formats_changed", {"what": "active", "id": "mine"}) in client.seen


def test_validation_errors_are_422_with_locations(client):
    r = client.post("/api/formats/import", content=b"{oops")
    assert r.status_code == 422 and "line 1" in r.json()["detail"]["message"]
    r = client.post("/api/formats", json={"id": "x", "name": "x", "keywords": {"strong": "("}, "bogus": 1})
    assert r.status_code == 422
    locs = {e["loc"] for e in r.json()["detail"]["errors"]}
    assert locs == {"keywords.strong", "bogus"}
    assert client.put("/api/formats/gta-vi", json={"id": "other"}).status_code == 422


def test_rules_crud_reorder_and_preview(client):
    a = {"id": "kick-five", "name": "Kick needs 5x", "conditions": {"platforms": ["kick"]},
         "actions": {"threshold": 5}}
    b = {"id": "beta-hold", "name": "Hold beta", "streamers": {"channels": ["streamer_beta"]},
         "actions": {"decision": "hold", "threshold": 8}}
    assert client.post("/api/rules", json=a).status_code == 201
    assert client.post("/api/rules", json=b).status_code == 201
    assert client.post("/api/rules", json=b).status_code == 409
    assert [x["id"] for x in client.get("/api/rules").json()["rules"]] == ["kick-five", "beta-hold"]
    body = {"channel": "streamer_beta", "context": {"platform": "kick"},
            "clip": {"override": {"window.pre": 30}}}
    eff = client.post("/api/formats/preview-effective", json=body).json()
    assert eff["values"]["scoring.min_score"] == 8.0 and eff["values"]["output.decision"] == "hold"
    assert eff["trail"]["window.pre"]["set_by"] == "override"
    assert client.post("/api/rules/reorder", json={"ids": ["beta-hold", "kick-five"]}).status_code == 200
    eff = client.post("/api/formats/preview-effective", json=body).json()
    assert eff["values"]["scoring.min_score"] == 5.0
    assert client.post("/api/rules/reorder", json={"ids": ["beta-hold"]}).status_code == 422
    r = client.put("/api/rules/kick-five", json={**a, "enabled": False})
    assert r.status_code == 200 and client.get("/api/rules/kick-five").json()["enabled"] is False
    assert client.delete("/api/rules/kick-five").json() == {"deleted": "kick-five"}
    assert client.get("/api/rules/kick-five").status_code == 404
    bad = client.post("/api/rules", json={"id": "r", "name": "r", "actions": {"window_post": -1}})
    assert bad.status_code == 422 and bad.json()["detail"]["errors"][0]["loc"] == "actions.window_post"
    r = client.post("/api/formats/preview-effective", json={"clip": {"override": {"nope": 1}}})
    assert r.status_code == 422


def test_schema_endpoints_describe_every_field(client):
    for path in ("/api/formats/schema", "/api/rules/schema"):
        schema = client.get(path).json()
        assert schema["properties"] and schema["$defs"]
    fmt = client.get("/api/formats/schema").json()
    assert fmt["properties"]["scoring"]["description"]
    assert fmt["$defs"]["Scoring"]["properties"]["min_score"]["description"]


def test_routing_by_the_streams_game_is_on_until_turned_off_and_only_takes_supported_games(client):
    got = client.get("/api/formats/routing").json()
    games = ["gta-vi", "fortnite", "marvel-rivals", "rainbow-six-siege", "league-of-legends", "just-chatting"]
    assert got["on"] is True and sorted(got["ids"]) == sorted(games)  # never saved: every built-in game
    assert [g["id"] for g in got["games"]] == games  # never the hidden one
    bad = client.put("/api/formats/routing", json={"on": True, "ids": ["unrouted"]})
    assert bad.status_code >= 400
    assert client.get("/api/formats/routing").json() == got  # nothing saved
    off = client.put("/api/formats/routing", json={"on": False, "ids": []})
    assert off.status_code == 200 and client.get("/api/formats/routing").json()["on"] is False  # kept
    empty = client.put("/api/formats/routing", json={"on": True, "ids": []})
    assert empty.status_code >= 400 and "tick at least one game" in empty.text
    ids = ["fortnite", "fortnite", "marvel-rivals"]
    ok = client.put("/api/formats/routing", json={"on": True, "ids": ids})
    assert ok.status_code == 200 and ok.json()["on"] is True
    assert ok.json()["ids"] == ["fortnite", "marvel-rivals"]  # each game once


def test_the_preview_answers_with_the_format_a_new_clip_would_get(client):
    def run(**body):
        return client.post("/api/formats/preview-effective", json=body).json()

    live = {"platform": "twitch", "category": "Fortnite", "title": "late night wins"}
    got = run(context=live)  # routing is on (never saved): the live category decides, not the active format
    assert got["format_id"] == "fortnite"
    assert got["routing"] == {"by": "category", "format_id": "fortnite", "category": "Fortnite"}
    assert got["values"]["posting.hashtags"] == ["#Fortnite", "#GamingClips"]
    # the same channel: its saved format decides only when it is locked
    locked = run(context=live, channel_format="gta-vi", format_locked=True)
    assert locked["format_id"] == "gta-vi" and locked["routing"] == {"by": "channel", "format_id": "gta-vi"}
    assert run(context=live, channel_format="gta-vi")["format_id"] == "fortnite"
    assert run(context=live, channel_format="gta-vi", format_locked="yes")["format_id"] == "fortnite"
    # a format picked in the preview itself is a what-if: used as given, with no routing answer
    picked = run(context=live, format_id="marvel-rivals", channel_format="gta-vi", format_locked=True)
    assert picked["format_id"] == "marvel-rivals" and "routing" not in picked
    # nothing to go by, an unknown game, a game that is left out, two games at once: held on the neutral
    # format with the reason, never judged by the active format
    client.put("/api/formats/routing", json={"on": True, "ids": ["gta-vi", "fortnite", "just-chatting"]})
    for context, why in (
        ({"platform": "twitch"}, "no live category"),
        ({**live, "category": "Chess"}, "no chosen format matches the live category 'Chess'"),
        ({**live, "category": "Marvel Rivals"}, "is Marvel Rivals, which is not chosen for routing"),
        ({**live, "title": "GTA 6 trailer reaction"}, "point to different games"),
    ):
        held = run(context=context)
        assert held["format_id"] == "unrouted" and why in held["routing"]["held"], context
        assert held["values"]["posting.hashtags"] == []
    # a held Chess capture: only its picture changes, and the listed settings say the same as the stamp
    board = {**live, "category": "Chess", "channels": ["streamer_beta"]}
    chess = run(context=board)
    assert chess["format_id"] == "unrouted" and chess["routing"]["preset_id"] == "just-chatting"
    assert chess["values"]["output.preset_id"] == "just-chatting"
    own = run(context=board, channel_layout=True)  # the channel has a layout of its own: that is its picture
    assert "preset_id" not in own["routing"] and own["values"]["output.preset_id"] is None
    rule = {"id": "own-look", "name": "Own look", "streamers": {"channels": ["streamer_beta"]},
            "actions": {"preset_id": "default"}}
    assert client.post("/api/rules", json=rule).status_code == 201
    ruled = run(channel="streamer_beta", context=board)  # a rule for this streamer still decides
    assert ruled["values"]["output.preset_id"] == "default"
    assert ruled["trail"]["output.preset_id"]["set_by"] == "rule"
    # routing off: as before, the channel's format, else the active one
    client.put("/api/formats/routing", json={"on": False, "ids": []})
    off = run(context=live)
    assert off["format_id"] == formats.DEFAULT_ID and "routing" not in off
    assert run(context=live, channel_format="fortnite")["format_id"] == "fortnite"
    assert run(context="oops", channel_format=7)["format_id"] == formats.DEFAULT_ID  # junk is ignored
