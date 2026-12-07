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
