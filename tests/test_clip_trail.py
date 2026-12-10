"""The clip trail (live_clipper.clip_trail): what happened to a clip, read from stored fields only, counted
per platform, with a next step that never calls a released or ambiguous claim a post.
Synthetic clips and rows."""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from live_clipper.clip_trail import _hm, trail
from live_clipper.edit_service import EditService
from live_clipper.paths import get_paths
from live_clipper.server import create_app, ensure_token
from live_clipper.services import build_context
from tests.edit_util import make_clip

NOW = 1_800_000_000.0
QUAL = {"en": {"decision": "qualified", "reasons": []}}
# a finished English video whose pinned camera was not found: a framing hold
UNSEEN = {
    "final": {"en": "final_en.mp4"},
    "final_version": {"en": 1},
    "final_layout": {
        "en": {
            "1": {
                "requested": "auto",
                "mode": "split",
                "presence": {"ok": False, "matched": 0, "of": 6, "reason": "avatar not seen", "version": 2},
            }
        }
    },
}


def clip(status="ready", files=None, **trig):
    return {
        "id": 7,
        "status": status,
        "source_lang": "en",
        "files": files or {},
        "trigger": {
            "kind": "chat_spike",
            "score": 4.2,
            "unique_users": 31,
            "format_id": "fps",
            "topic": {"category": "Example Game"},
            "selection": QUAL,
            **trig,
        },
    }


def dv(provider, status, did=1, **kw):
    return {
        "id": did,
        "destination_id": did,
        "provider": provider,
        "label": provider.title(),
        "language": "en",
        "status": status,
        "attempts": 1,
        "last_error": "",
        "next_attempt_at": 0,
        "history": [],
        "provider_url": "",
        **kw,
    }


def claim(network, pending, occupies, **kw):
    return {
        "owner": f"metricool:7:{network}",
        "network": network,
        "pending": pending,
        "occupies": occupies,
        "post_time": NOW - 60,
        **kw,
    }


def stage(out, key):
    return next(s for s in out["stages"] if s["key"] == key)


def pub(provider, did=1):
    return dv(provider, "published", did=did, provider_url=f"https://example.com/{provider}")


def test_public_on_three_platforms_counts_three_and_leaves_audience_empty():
    out = trail(
        clip(),
        [pub("youtube"), pub("tiktok", 2), pub("instagram", 3), dv("test", "published", did=9)],
        [{"owner": "native:1", "network": "youtube"}],
        NOW,
    )
    assert set(out["platforms"]) == {"youtube", "tiktok", "instagram"}  # the test destination never counts
    assert out["next"] == "done: public on YouTube, TikTok and Instagram (3 of 3 platforms)"
    assert out["audience"] is None
    cap = stage(out, "capture")["reason"]
    assert (
        "score 4.2" in cap and "31 chatters" in cap and "category Example Game" in cap and "format fps" in cap
    )
    assert not any(s["key"] == "claim:native:1" for s in out["stages"])  # the app's own row is the delivery


def test_handed_claims_and_a_published_row_without_a_link_are_not_public():
    out = trail(clip(), [pub("youtube")], [claim("tiktok", 0, 1), claim("instagram", 0, 1)], NOW)
    assert out["next"] == (
        "public on YouTube; TikTok and Instagram handed to the companion sender, not confirmed here"
    )
    assert all(not s.get("url") for s in out["stages"] if s["key"].startswith("claim:"))
    bare = trail(clip(), [dv("youtube", "published")], [], NOW)
    assert bare["platforms"]["youtube"]["state"] == "unlinked" and not bare["next"].startswith("done")


def test_held_clip_with_a_framing_hold_and_a_failed_repair():
    files = {**UNSEEN, "layout_repair": {"en": {"attempt": 1, "result": "failed", "why": "avatar not seen"}}}
    out = trail(clip(files=files), [], [], NOW)
    assert stage(out, "repair:en")["status"] == "failed"
    assert stage(out, "presence:en") == {
        "key": "presence:en",
        "title": "Camera presence check (en)",
        "status": "failed",
        "reason": "found in 0 of 6 frames (avatar not seen)",
    }
    assert stage(out, "framing")["status"] == "held"
    assert out["next"].startswith("held for a person: held for review: automatic repair could not confirm")


def test_payoff_tail_is_listed_with_what_it_added():
    out = trail(
        clip(files={"payoff_tail": {"reason": "the payoff came after the cut", "added_s": 4.5}}), [], [], NOW
    )
    assert stage(out, "payoff_tail") == {
        "key": "payoff_tail",
        "title": "Payoff tail",
        "status": "done",
        "reason": "the payoff came after the cut; added 4.5 s",
    }


def test_a_delivery_waiting_on_a_provider_limit_says_when_it_tries_again():
    at = NOW + 600
    d = dv(
        "youtube",
        "queued",
        next_attempt_at=at,
        history=[
            {
                "t": NOW,
                "from": "uploading",
                "to": "queued",
                "detail": "rate limited by provider; retrying in 600s",
            }
        ],
    )
    out = trail(clip(), [d], [], NOW)
    assert (
        out["next"] == f"waiting: Youtube: rate limited by provider; retrying in 600s; next try at {_hm(at)}"
    )
    assert stage(out, "delivery:1")["next_attempt_at"] == at


def test_a_claim_stuck_in_error_is_held_for_a_person():
    out = trail(clip(), [], [claim("tiktok", 1, 1, state="ERROR")], NOW)
    assert out["platforms"]["tiktok"]["state"] == "error"
    assert out["next"] == "held for a person: the companion sender reports ERROR for TikTok"


def test_a_language_without_a_selection_record_says_so():
    out = trail(
        clip(files={"final": {"en": "f.mp4"}}, selection={"es": {"decision": "held", "reasons": ["x"]}}),
        [],
        [],
        NOW,
    )
    en = stage(out, "selection:en")
    assert en["status"] == "none" and en["reason"] == "no selection decision is recorded for this language"
    bare = trail(clip(selection={}), [], [], NOW)
    assert stage(bare, "selection:en")["status"] == "none"
    assert bare["next"] == "nothing sent yet: no delivery is recorded"


def test_a_failed_delivery_is_not_done():
    out = trail(
        clip(), [pub("youtube"), dv("tiktok", "failed", did=2, last_error="refused")], [], NOW
    )
    assert out["next"] == "public on YouTube; TikTok failed (refused)"


def test_a_released_claim_is_neither_done_nor_proof():
    out = trail(clip(), [pub("youtube")], [claim("instagram", 0, 1), claim("tiktok", 0, 0)], NOW)
    assert out["platforms"]["tiktok"]["state"] == "released"
    assert not out["next"].startswith("done")
    assert out["next"] == (
        "public on YouTube; TikTok released by the companion sender, no confirmed post (reason with "
        "the sender); Instagram handed to the companion sender, not confirmed here"
    )
    told = trail(clip(), [], [claim("tiktok", 0, 0, reason="daily limit reached")], NOW)
    assert told["platforms"]["tiktok"]["label"].endswith("no confirmed post (daily limit reached)")


def test_published_then_held_leads_with_the_publication_and_restricts_further_sending():
    out = trail(clip(files=UNSEEN), [pub("youtube")], [], NOW)
    assert out["next"].startswith(
        "done: public on YouTube (1 of 1 platforms); any further sending is restricted: held for review"
    )
    assert "held for a person" not in out["next"]


def test_terminal_clips_read_as_such():
    gone = trail(clip(status="expired"), [pub("youtube")], [], NOW)
    assert gone["next"] == "files removed after posting: public on YouTube"
    assert (
        trail(clip(status="expired"), [], [], NOW)["next"]
        == "expired: the files were removed; no public record"
    )
    assert trail(clip(status="discarded"), [], [], NOW)["next"] == "discarded before it was finished"
    assert trail(clip(media_removed={"at": NOW}), [pub("youtube")], [], NOW)["next"].startswith(
        "files removed after posting"
    )
    assert trail(clip(status="rendering"), [], [], NOW)["next"] == "being made (rendering)"


@pytest.fixture
def api():
    svc = EditService()
    paths = get_paths()
    ctx = build_context(paths, port=8765, token=ensure_token(paths, regenerate=True))
    ctx.services = [svc]
    with TestClient(
        create_app(ctx), base_url="http://127.0.0.1:8765", headers={"Authorization": f"Bearer {ctx.token}"}
    ) as c:
        yield c, svc.engine


def test_endpoint_reads_the_clip_and_the_claims_table_only_when_it_exists(api):
    c, eng = api
    cid = make_clip(eng)
    got = c.get(f"/api/clips/{cid}/trail").json()
    assert got["audience"] is None and got["stages"][0]["key"] == "capture" and got["platforms"] == {}
    eng.store.db.execute(
        "CREATE TABLE local_english_claims(owner TEXT PRIMARY KEY, network TEXT, creator TEXT, "
        "moment TEXT, clip_id INTEGER, digest TEXT, post_time REAL, occupies INTEGER, "
        "pending INTEGER)"
    )
    eng.store.db.execute(
        "INSERT INTO local_english_claims VALUES(?, 'tiktok', 'c', 'm', ?, 'ab', ?, 1, 1)",
        (f"metricool:{cid}:tiktok", cid, time.time()),
    )
    got = c.get(f"/api/clips/{cid}/trail").json()
    assert got["platforms"]["tiktok"]["state"] == "moving" and "digest" not in str(got)
    assert c.get("/api/clips/999/trail").status_code == 404
