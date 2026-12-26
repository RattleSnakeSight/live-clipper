"""The clip trail (live_clipper.clip_trail): what happened to a clip, read from stored fields only, counted
per platform, with a next step that never calls a released or ambiguous claim a post.
Synthetic clips and rows."""

from __future__ import annotations

import json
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


# the companion sender's receipts (publish.social.clip_receipts): synthetic files in the sender's shape
def rcpt(network, **kw):
    return {"state": "accepted", "clipId": "7", "network": network, "plannedFor": "2027-01-15T08:00:00+00:00",
            "draft": False, "caption": "synthetic", "metricool": {"id": 1, "uuid": "u"}, **kw}


QUOTA = "This creator has made too many posts via OpenAPI in the last 24 hours"


def write_receipts(folder, **by_network):
    folder.mkdir(parents=True, exist_ok=True)
    for net, body in by_network.items():
        text = body if isinstance(body, str) else json.dumps(body)
        (folder / f"clip-7.{net}.json").write_text(text, encoding="utf-8")


def test_the_reader_keeps_display_fields_filters_links_and_never_writes(tmp_path):
    from live_clipper.publish.social import clip_receipts

    folder = tmp_path / "receipts"
    write_receipts(
        folder,
        tiktok=rcpt("tiktok", plannerStatus="ERROR", plannerDetail=QUOTA, quotaRetry="waiting",
                    quotaBlockedAt="2027-01-15T08:05:00+00:00", cooldownUntil="2027-01-16T08:05:00+00:00"),
        instagram=rcpt("instagram", plannerStatus="PUBLISHED", publicVerifiedAt="2027-01-15T08:10:00+00:00",
                       publicUrl="https://www.instagram.com/reel/abc/?u=x#y"),
    )
    (folder / "clip-7.facebook.json").write_text("{", encoding="utf-8")  # not a sender network: never read
    before = {p.name: p.stat().st_mtime_ns for p in folder.iterdir()}
    hb = {"name": "metricool", "receipts": str(folder)}
    got = {r["network"]: r for r in clip_receipts(hb, 7)}
    assert {p.name: p.stat().st_mtime_ns for p in folder.iterdir()} == before  # read-only
    assert got["instagram"]["url"] == "https://www.instagram.com/reel/abc/"  # no query or fragment
    assert got["tiktok"]["detail"] == QUOTA and got["tiktok"]["cooldown_until"] > got["tiktok"]["planned_at"]
    assert "synthetic" not in str(got) and "uuid" not in str(got)  # only what the trail shows
    for bad in ("http://www.instagram.com/reel/abc/", "https://instagram.com.example.com/reel/abc/",
                "https://www.example.com/reel/abc/", "javascript:alert(1)", 5, "https://www.instagram.com/",
                "https://www.instagram.com/example_clips/"):
        write_receipts(folder, instagram=rcpt("instagram", plannerStatus="PUBLISHED", publicUrl=bad))
        assert clip_receipts(hb, 7)[0]["url"] is None
    write_receipts(folder, instagram="not json", tiktok=rcpt("tiktok", clipId="8"))
    assert clip_receipts(hb, 7) == [{"network": "instagram", "unreadable": True},
                                    {"network": "tiktok", "unreadable": True}]
    assert clip_receipts({"receipts": str(tmp_path / "missing")}, 7) == []
    assert clip_receipts({"receipts": "receipts"}, 7) == clip_receipts(None, 7) == []  # relative, or none


def test_only_a_link_to_one_post_counts_as_the_public_link():
    from live_clipper.publish.social import public_link

    good = {
        "instagram": ["https://www.instagram.com/p/AbC-1_2/", "https://instagram.com/reel/AbC/",
                      "https://www.instagram.com/reels/AbC/", "https://www.instagram.com/example_clips/p/AbC/",
                      "https://www.instagram.com/example_clips/reel/AbC"],
        "tiktok": ["https://www.tiktok.com/@example_clips/video/7300000000000000001",
                   "https://tiktok.com/@example.clips/photo/123/"],
    }
    for net, urls in good.items():
        for u in urls:
            assert public_link(net, u) == u, u
    assert public_link("tiktok", "https://WWW.TikTok.com/@example_clips/video/1?lang=en#top") == (
        "https://www.tiktok.com/@example_clips/video/1")  # host lower-cased, query and fragment dropped
    bad = {
        "instagram": ["https://www.instagram.com/", "https://www.instagram.com/example_clips/",
                      "https://www.instagram.com/p/", "https://www.instagram.com/explore/tags/x/",
                      "https://www.instagram.com/a/b/reels/AbC/", "https://m.instagram.com/p/AbC/",
                      "https://user@www.instagram.com/p/AbC/", "https://www.instagram.com:8443/p/AbC/",
                      "https://www.tiktok.com/@example_clips/video/1"],
        "tiktok": ["https://www.tiktok.com/", "https://www.tiktok.com/@someone", "https://www.tiktok.com/@someone/",
                   "https://www.tiktok.com/@someone/video/", "https://www.tiktok.com/@someone/video/12ab",
                   "https://m.tiktok.com/@someone/video/1", "https://vm.tiktok.com/ZMabc/",
                   "https://www.tiktok.com/video/1", "http://www.tiktok.com/@someone/video/1",
                   "https://www.instagram.com/p/AbC/"],
    }
    for net, urls in bad.items():
        for u in urls:
            assert public_link(net, u) is None, u
    assert public_link("youtube", "https://www.youtube.com/shorts/abc") is None


def test_a_published_receipt_without_a_post_link_is_never_public():
    homepage = {"network": "instagram", "state": "accepted", "planner": "PUBLISHED", "detail": "",
                "url": None, "planned_at": NOW - 600, "published_at": NOW - 60, "cooldown_until": None}
    out = trail(clip(), [], [], NOW, [homepage])
    assert out["platforms"]["instagram"] == {"state": "unverified", "label": "published, link not verified"}
    assert stage(out, "receipt:instagram")["url"] is None
    assert not out["next"].startswith("done") and "public on" not in out["next"]


def test_a_receipt_is_scheduled_only_with_evidence_of_a_schedule():
    base = {"network": "tiktok", "state": "accepted", "detail": "", "url": None, "published_at": None,
            "cooldown_until": None}

    def shown(planner, planned_at):
        out = trail(clip(), [], [], NOW, [{**base, "planner": planner, "planned_at": planned_at}])
        return out["platforms"]["tiktok"]["state"], out["next"]

    assert shown("PENDING", None)[0] == shown("SCHEDULED", None)[0] == shown(None, NOW + 60)[0] == "scheduled"
    state, nxt = shown(None, None)  # accepted, nothing else said
    assert state == "unknown" and not nxt.startswith(("done", "in progress"))
    assert nxt == "no public post: TikTok " + (
        "outcome unknown: the companion sender's receipt does not say it was scheduled or posted")
    assert shown("PUBLISHING_SOMEHOW", None)[0] == "unknown"  # an unrecognized status is no evidence
    assert shown("PUBLISHING_SOMEHOW", NOW + 60)[0] == "unknown"  # not even with a planned time
    assert shown("ERROR", NOW - 60)[0] == "error" and shown("ERROR", NOW + 60)[0] == "error"  # ERROR wins
    assert shown("DRAFT", NOW - 60)[0] == "draft" and shown("DRAFT", NOW + 60)[0] == "draft"  # DRAFT wins


def test_receipts_show_per_network_what_the_sender_did_and_replace_its_claim_rows():
    until = NOW + 3600
    pub_ig = {"network": "instagram", "state": "accepted", "planner": "PUBLISHED", "detail": "",
              "url": "https://www.instagram.com/reel/abc/", "planned_at": NOW - 600, "published_at": NOW - 60,
              "cooldown_until": None}
    cool = {"network": "tiktok", "state": "accepted", "planner": "ERROR", "detail": QUOTA, "url": None,
            "planned_at": NOW - 600, "published_at": None, "cooldown_until": until}
    out = trail(clip(), [], [claim("tiktok", 0, 0), claim("instagram", 0, 1)], NOW, [pub_ig, cool])
    assert not any(s["key"].startswith("claim:") for s in out["stages"])  # the receipt says more
    ig, tt = stage(out, "receipt:instagram"), stage(out, "receipt:tiktok")
    assert ig["status"] == "posted" and ig["url"] == pub_ig["url"]
    assert ig["reason"] == f"public at {_hm(NOW - 60)}"
    assert tt["status"] == "cooling" and tt["url"] is None
    assert tt["reason"].startswith(f"refused by the network, cooling down until {_hm(until)} ({QUOTA})")
    states = {p: v["state"] for p, v in out["platforms"].items()}
    assert states == {"instagram": "posted", "tiktok": "cooling"}
    assert out["next"].startswith("public on Instagram; TikTok refused by the network, cooling down until")
    assert "next: waiting: TikTok: refused by the network" in out["next"]
    ended = trail(clip(), [], [], NOW, [{**cool, "cooldown_until": NOW - 1}])
    assert ended["platforms"]["tiktok"] == {"state": "error",
                                            "label": f"error reported by the companion sender ({QUOTA})"}
    unsure = trail(clip(), [], [], NOW, [{**cool, "state": "uncertain", "planner": None, "detail": ""}])
    assert unsure["platforms"]["tiktok"]["state"] == "uncertain"
    assert unsure["next"].startswith("in progress: TikTok: uncertain")
    planned = trail(clip(), [], [], NOW, [{**cool, "planner": None, "detail": "", "planned_at": NOW + 60}])
    assert stage(planned, "receipt:tiktok")["reason"] == (
        f"scheduled by the companion sender, not public yet at {_hm(NOW + 60)}"
    )
    nolink = trail(clip(), [], [], NOW, [{**pub_ig, "url": None}])
    assert nolink["platforms"]["instagram"]["state"] == "unverified" and not nolink["next"].startswith("done")
    broken = trail(clip(), [], [claim("tiktok", 0, 1)], NOW, [{"network": "tiktok", "unreadable": True}])
    assert stage(broken, "receipt:tiktok")["status"] == "unreadable"
    assert broken["platforms"]["tiktok"]["state"] == "handed"  # skipped: the claim row still speaks


def test_endpoint_reads_the_receipts_folder_the_sender_names(api, tmp_path):
    c, eng = api
    cid = make_clip(eng)
    folder = tmp_path / "sender" / "receipts"
    folder.mkdir(parents=True)
    body = rcpt("instagram", clipId=str(cid), plannerStatus="PUBLISHED",
                publicUrl="https://www.instagram.com/reel/abc/", publicVerifiedAt="2027-01-15T08:10:00+00:00")
    (folder / f"clip-{cid}.instagram.json").write_text(json.dumps(body), encoding="utf-8")
    heartbeat = get_paths().state / "social-sender.json"
    heartbeat.parent.mkdir(parents=True, exist_ok=True)
    heartbeat.write_text(json.dumps({"name": "metricool", "receipts": str(folder)}), encoding="utf-8")
    got = c.get(f"/api/clips/{cid}/trail").json()
    assert got["platforms"]["instagram"]["state"] == "posted"
    assert stage(got, "receipt:instagram")["url"] == "https://www.instagram.com/reel/abc/"
    heartbeat.unlink()
    assert c.get(f"/api/clips/{cid}/trail").json()["platforms"] == {}
