"""A capture routed to Fortnite or Marvel Rivals goes through the real selection gate and reaches the local
sandbox YouTube destination with its own game's labels; a held routing never reaches a provider. Synthetic
clips, local sandbox provider, no network. (The Metricool sender is a separate private program; its candidate
choice is verified in its own tests.)"""

import json

import publish_util
from test_pipeline import ASR_EN
from test_publish_storage_reject import Rig

from live_clipper.pipeline import Selection

sb, no_keyring = publish_util.sb, publish_util.no_keyring

APPROVED = {
    "state": "qualified",
    "kind": "gameplay",
    "reason": "a clear play",
    "evidence_s": 3.0,
    "signals": {},
    "window": None,
    "version": 1,
}


def routed_clip(r, fmt, category, held=None):
    cid = r.clip()
    stamp = (
        {"by": "category", "held": held, "format_id": "unrouted", "category": category}
        if held
        else {"by": "category", "format_id": fmt, "category": category}
    )
    r.clips.merge_json(
        "clips",
        cid,
        "trigger",
        {
            "kind": "chat_spike",
            "score": 4.0,
            "reason": "Chat spike",
            "sample_messages": ["no way"],
            "editorial": APPROVED,
            "format_id": stamp["format_id"],
            "routing": stamp,
            "topic": {
                "state": "held_unrouted" if held else f"live_{fmt.replace('-', '_')}_category",
                "category": category,
                "title": "late night",
                "observed_at": 1.0,
                "source": "official",
            },
        },
    )
    r.clips.update(
        "clips", cid, captions={"asr": ASR_EN, "en": {"title": "A big play", "title_base": "A big play"}}
    )
    return cid


def test_routed_game_clips_reach_youtube_and_a_held_one_never_does(sb, tmp_path):
    r = Rig(sb, tmp_path)
    sel = Selection(r.db, r.clips)
    results = {}
    for fmt, cat in (("fortnite", "Fortnite"), ("marvel-rivals", "Marvel Rivals")):
        cid = routed_clip(r, fmt, cat)
        g = sel.gate(cid, "en")
        assert g["decision"] == "qualified", (fmt, g["reasons"])
        fields = sel.publish_fields(r.clips.clip(cid), "en")
        assert "GTA" not in json.dumps(fields) and cat.split()[0] in json.dumps(
            fields
        )  # its own game's labels
        results[fmt] = r.deliver(cid)
    held = routed_clip(
        r, None, "Just Chatting", held="no chosen format matches the live category 'Just Chatting'"
    )
    g = sel.gate(held, "en")
    assert g["decision"] == "held" and g["reasons"][0].startswith("held for review")
    held_delivery = r.deliver(held)
    r.w.drain()
    for fmt, did in results.items():
        assert r.w.row(did)["status"] == "published", fmt
    assert r.w.row(held_delivery)["status"] != "published"  # a held routing never reaches a provider


def test_the_real_handoff_sends_a_routed_clip_and_never_a_held_one(sb):
    from fastapi.testclient import TestClient
    from publish_util import World
    from test_pipeline import clip as ready_clip

    from live_clipper.edit_service import EditService
    from live_clipper.server import create_app

    world = World(sb)
    edit = EditService()
    world.ctx.services[:] = [edit]
    world.dest(provider="youtube")
    with TestClient(
        create_app(world.ctx),
        base_url="http://127.0.0.1:8765",
        headers={"Authorization": f"Bearer {world.ctx.token}"},
    ):
        engine = edit.engine
        engine.bus.subscribe("edit.clip_ready", lambda _, p: world.pub.enqueue_clip(p))  # as the app wires it
        ch = engine.store.add_channel("custom", "streamer_alpha", "")
        ids = {}
        for name, routing in (
            ("routed", {"by": "category", "format_id": "fortnite", "category": "Fortnite"}),
            (
                "held",
                {
                    "by": "category",
                    "held": "the stream has no live category",
                    "format_id": "unrouted",
                    "category": "",
                },
            ),
        ):
            fmt = routing["format_id"]
            cid = ready_clip(
                engine.store,
                ch,
                editorial=APPROVED,
                routing=routing,
                format_id=fmt,
                topic={
                    "state": "live_fortnite_category" if fmt == "fortnite" else "held_unrouted",
                    "category": routing["category"],
                    "title": "late night",
                },
            )
            folder = engine.clip_dir(cid)
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "final_en.mp4").write_bytes(b"synthetic final")
            ids[name] = cid
        assert engine.publisher.on_language_ready(
            ids["routed"], "en"
        )  # qualified by the real gate, handed over
        assert not engine.publisher.on_language_ready(ids["held"], "en")  # held: nothing handed over
        rows = {r["clip_id"]: r["id"] for r in world.store.q("SELECT id, clip_id FROM publish_deliveries")}
        assert ids["held"] not in rows
        world.drain()
        assert world.row(rows[ids["routed"]])["status"] == "published"
        sel = engine.store.clip(ids["held"])["trigger"]["selection"]["en"]
        assert sel["decision"] == "held" and sel["reasons"][0].startswith("held for review")
