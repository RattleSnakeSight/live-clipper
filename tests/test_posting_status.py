"""Where a clip stands on each platform comes only from recorded evidence: a ready or qualified clip is never
shown as posted, a private or draft upload is not public, a released Metricool claim is not a post, a failed
or unknown attempt is never hidden, and a platform without any record says so. Synthetic rows and a real
schema."""

import json
import time

import publish_util
from test_publish_storage_reject import POST_LINK, Rig, outside_claim, qualify, receipt, with_outside_sender

from live_clipper.posting_status import collect, outcome

sb, no_keyring = publish_util.sb, publish_util.no_keyring
QUAL = {"en": {"decision": "qualified", "reasons": []}}
ALL = ["youtube", "tiktok", "instagram"]


def test_nothing_recorded_says_why_without_promising_a_send():
    assert outcome([], [], ALL, QUAL)["summary"] == "Qualified for posting; no send is recorded"
    held = {"en": {"decision": "held", "reasons": ["below the 3x threshold"]}}
    assert outcome([], [], ALL, held)["summary"] == "Held: below the 3x threshold"
    rej = {"any": {"decision": "rejected", "reasons": ["camera view"]}}
    assert outcome([], [], ALL, rej)["summary"] == "Not chosen for posting: camera view"
    quiet = {"asr": {"speech_status": "no_speech"}}
    assert (
        outcome([], [], ALL, None, quiet)["summary"] == "No posting decision: no speech was found in the clip"
    )
    assert outcome([], [], ALL, None)["summary"] == "No posting decision is recorded"
    assert {v["state"] for v in outcome([], [], ALL, QUAL)["platforms"].values()} == {"none"}


def test_only_public_evidence_counts_as_posted_and_worrying_attempts_stay_visible():
    def st(status):
        got = outcome([{"provider": "youtube", "status": status}], [], ["youtube"], QUAL)
        return got["platforms"]["youtube"]

    assert st("private")["label"] == "uploaded as private, not public"
    assert st("draft")["label"] == "saved as a draft, not public"
    assert st("uploading")["state"] == "uploading" and st("cancelled")["state"] == "cancelled"
    assert st("needs_confirmation")["label"] == "result not known"
    two = outcome(
        [
            {"provider": "youtube", "status": "published", "url": "https://example.com/v"},
            {"provider": "youtube", "status": "failed"},
        ],
        [],
        ["youtube"],
        QUAL,
    )
    yt = two["platforms"]["youtube"]
    assert yt["state"] == "posted" and yt["url"] == "https://example.com/v" and yt["also"] == ["failed"]
    assert "another attempt: failed" in two["summary"]
    unsafe = outcome(
        [{"provider": "youtube", "status": "published", "url": "javascript:alert(1)"}], [], [], QUAL
    )
    assert unsafe["platforms"]["youtube"]["url"] is None


def test_metricool_claims_count_only_when_the_sender_settled_them_and_its_receipt_shows_them_public():
    cl = [
        {"owner": "metricool:9:tiktok", "network": "tiktok", "occupies": 1, "pending": 0},
        {"owner": "metricool:9:instagram", "network": "instagram", "occupies": 1, "pending": 1},
        {"owner": "metricool:8:instagram", "network": "instagram", "occupies": 0, "pending": 0},
        {"owner": "native:3", "network": "youtube", "occupies": 1, "pending": 0},
    ]  # the app's own row: ignored
    link = "https://www.tiktok.com/@example_clips/video/9"
    p = outcome([], cl, ALL, QUAL, confirmed={"tiktok": link})["platforms"]
    assert p["tiktok"]["label"] == "posted (confirmed by the Metricool sender)" and p["tiktok"]["url"] == link
    handed = outcome([], cl, ALL, QUAL)["platforms"]["tiktok"]  # settled, but no receipt shows it public
    assert handed == {"state": "handed", "url": None, "also": [],
                      "label": "handed to the Metricool sender, no receipt shows it public"}
    assert p["instagram"]["state"] == "claimed"  # a pending claim beats a released one, and is not a post
    assert p["youtube"]["state"] == "none"  # intended, nothing recorded
    released = outcome([], [cl[2]], ["instagram"], QUAL)["platforms"]["instagram"]
    assert released["state"] == "released" and "not posted" in released["label"]


def test_reading_the_real_schema_one_posted_one_failed_and_a_platform_with_nothing(sb, tmp_path):
    r = Rig(sb, tmp_path)
    with_outside_sender(r)
    cid = r.clip()
    qualify(r, cid)
    r.deliver(cid)
    r.w.drain(horizon=0)  # the sandbox YouTube publishes it
    outside_claim(r, cid, "tiktok", 0)
    r.db.execute("UPDATE local_english_claims SET occupies=0 WHERE clip_id=? AND network='tiktok'", (cid,))
    yt = r.db.execute("SELECT destination_id FROM publish_deliveries WHERE clip_id=?", (cid,)).fetchone()[0]
    r.db.execute(
        "INSERT INTO publish_deliveries (clip_id, destination_id, language, idempotency_key, status, "
        "mode, last_error, version, created_at, updated_at) VALUES (?, ?, 'en', 'retry', 'failed', 'auto', "
        "'refused', 2, ?, ?)",
        (cid, yt, time.time(), time.time()),
    )
    got = collect(r.clips.q, r.clips.clip(cid), {"publish_platforms": ALL})
    p = got["platforms"]
    assert p["youtube"]["state"] == "posted" and p["youtube"]["also"] == [
        "failed"
    ]  # the failed attempt shows
    assert p["tiktok"]["state"] == "released"  # given back: never read as posted
    assert p["instagram"]["state"] == "none"


def test_reading_the_senders_receipts_for_settled_claims(sb, tmp_path):
    r = Rig(sb, tmp_path)
    with_outside_sender(r)
    cid = r.clip()
    outside_claim(r, cid, "instagram", 0)  # its receipt: PUBLISHED with a link to the post
    outside_claim(r, cid, "tiktok", 0, published=False)
    receipt(r, cid, "tiktok", plannerStatus="PUBLISHED", publicUrl="https://www.tiktok.com/@example_clips")
    hb = json.loads((r.w.ctx.paths.state / "social-sender.json").read_text(encoding="utf-8"))
    c, ch = r.clips.clip(cid), {"publish_platforms": ALL}
    p = collect(r.clips.q, c, ch, hb)["platforms"]
    assert p["instagram"]["state"] == "sender_posted"
    assert p["instagram"]["url"] == POST_LINK["instagram"].format(cid)
    assert p["tiktok"]["state"] == "handed"  # a profile link is not a post
    assert collect(r.clips.q, c, ch)["platforms"]["instagram"]["state"] == "handed"  # no folder known
