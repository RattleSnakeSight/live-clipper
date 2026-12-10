"""Clips whose subtitles the second listen could not confirm are held for a person: the selection gate, every
publishing path (queued, Post, retry) and the last check before a provider write. Only an
explicit check of the version a person saw lifts it; a new final or a new analysis opens it again. Opening a
page changes nothing. Synthetic clips; local sandbox provider."""

import publish_util
import pytest
from test_edit_service import api  # noqa: F401
from test_pipeline import clip as gate_clip
from test_pipeline import setup
from test_publish_storage_reject import Rig, qualify

from live_clipper import subtitle_review as SR
from live_clipper.publish.worker import SUBTITLES

sb, no_keyring = publish_util.sb, publish_util.no_keyring  # the sandbox provider fixtures

FINDING = {
    "phrase": "nice shot.",
    "start": 12.3,
    "copies": 4,
    "heard_alone": 2,
    "action": "removed 2 repeat(s) not heard on a second listen",
}


def flag(store, cid, findings=(FINDING,)):
    trim_in = float(
        (store.clip(cid).get("files") or {}).get("trim_in") or 0
    )  # as the cut's analysis records it
    store.merge_json(
        "clips", cid, "captions", {"asr": {"timing_review": list(findings), "analysed_trim_in": trim_in}}
    )


def detail(r, did):
    return r.w.row(did)["history"][-1]["detail"]


# ---------------------------------------------------------------- the rule
def test_a_check_covers_exactly_the_version_seen(tmp_path):
    _s, store, _sel, _seen = setup(tmp_path)
    ch = store.add_channel("custom", "rtmp://x/a", "rtmp://x/a", display_name="streamer_alpha")
    cid = gate_clip(store, ch)
    assert not SR.pending(store.clip(cid))  # nothing found: nothing to check
    flag(store, cid)
    seen = SR.token(store.clip(cid))
    assert SR.pending(store.clip(cid))
    assert SR.mark_checked(store, cid, "a-stale-token") == SR.CHANGED and SR.pending(store.clip(cid))
    store.merge_json(
        "clips", cid, "trigger", {"review": {"gameplay": {"state": "approved"}}}
    )  # another change
    assert SR.mark_checked(store, cid, seen) is None and not SR.pending(store.clip(cid))
    review = store.clip(cid)["trigger"]["review"]
    assert review["gameplay"] == {"state": "approved"} and review["subtitles"]["token"] == seen  # both kept
    assert "already marked" in SR.mark_checked(store, cid, seen)  # a second press records nothing
    store.merge_json("clips", cid, "files", {"final_version": {"en": 2}})  # an edit made a new video
    assert SR.pending(store.clip(cid)) and SR.token(store.clip(cid)) != seen
    assert SR.mark_checked(store, cid, SR.token(store.clip(cid))) is None
    flag(store, cid, [{**FINDING, "copies": 5}])  # a new analysis
    assert SR.pending(store.clip(cid))
    legacy = {"phrase": "I fell.", "start": 11.3, "copies": 8}  # older finding without the newer fields
    flag(store, cid, [legacy])
    assert SR.pending(store.clip(cid))


def test_the_selection_gate_holds_until_checked(tmp_path):
    _s, store, sel, _seen = setup(tmp_path)
    ch = store.add_channel("custom", "rtmp://x/a", "rtmp://x/a", display_name="streamer_alpha")
    cid = gate_clip(store, ch)
    flag(store, cid)
    held = sel.gate(cid, "en")
    assert held["decision"] == "held" and SR.HOLD in held["reasons"]
    SR.mark_checked(store, cid, SR.token(store.clip(cid)))
    assert sel.gate(cid, "en")["decision"] == "qualified"


# ---------------------------------------------------------------- publishing
def test_no_publishing_path_sends_an_unchecked_clip(sb, tmp_path):  # noqa: F811
    r = Rig(sb, tmp_path)
    cid = r.clip()
    qualify(r, cid)  # a decision recorded before the check existed says qualified
    did = r.deliver(cid)
    flag(r.clips, cid)
    r.w.drain()
    assert r.w.row(did)["status"] == "held" and detail(r, did) == SUBTITLES  # queued
    for press in (
        r.w.pub.post,
        r.w.pub.retry,
    ):  # a Post or Retry click is not a check: refused, nothing stored
        with pytest.raises(ValueError, match="Check this clip's subtitles first"):
            press(did)
        d = r.w.row(did)
        assert d["status"] == "held" and d["post_approved"] == 0 and detail(r, did) == SUBTITLES
    SR.mark_checked(r.clips, cid, SR.token(r.clips.clip(cid)))
    r.w.pub.post(did)
    r.w.drain()
    assert r.w.row(did)["status"] == "published"


def test_a_clip_flagged_after_the_claim_is_refused_before_the_write(sb, tmp_path):  # noqa: F811
    r = Rig(sb, tmp_path)
    cid = r.clip()
    qualify(r, cid)
    did = r.deliver(cid)
    real = r.w.pub._claim_upload

    def analysed_after_the_claim(d_id):
        out = real(d_id)
        flag(r.clips, cid)
        return out

    r.w.pub._claim_upload = analysed_after_the_claim
    r.w.drain(horizon=0)
    d = r.w.row(did)
    assert d["status"] == "held" and detail(r, did) == SUBTITLES and d["provider_post_id"] == ""
    assert d["post_approved"] == 0 and d["reconcile"] == 0


def test_unflagged_clips_post_normally_and_reconciliations_are_left_alone(sb, tmp_path):  # noqa: F811
    r = Rig(sb, tmp_path)
    fine, checking = r.clip(), r.clip()
    for c in (fine, checking):
        qualify(r, c)
    ok, rec = r.deliver(fine), r.deliver(checking)
    r.db.execute("UPDATE publish_deliveries SET reconcile=1, status='held' WHERE id=?", (rec,))
    flag(r.clips, checking)
    r.w.drain()
    assert r.w.row(ok)["status"] == "published"
    assert detail(r, rec) != SUBTITLES  # an upload that may already be at the provider keeps reconciling


# ---------------------------------------------------------------- the bell and the check, through the API
def test_the_list_and_the_check_through_the_api(api):  # noqa: F811
    from tests.edit_util import make_clip

    c, eng, _topics = api
    ready, removed, plain = make_clip(eng), make_clip(eng), make_clip(eng)
    for cid in (ready, removed):
        eng.store.update("clips", cid, files={"final": {"en": "final_en.mp4"}, "final_version": {"en": 1}})
        flag(eng.store, cid)
    eng.store.merge_json("clips", removed, "trigger", {"media_removed": True})
    (eng.clip_dir(ready) / "final_en.mp4").write_bytes(b"ftyp" + b"x" * 100)  # the finished file is there
    calls = []
    eng.publisher = type(
        "P", (), {"on_language_ready": lambda self, cid, lg, force=False: calls.append((cid, lg))}
    )()
    listed = c.get("/api/subtitle-review").json()
    assert [i["clip_id"] for i in listed["items"]] == [ready] and listed["count"] == 1
    found = listed["items"][0]["findings"][0]
    assert (found["phrase"], found["copies"], found["at"]) == ("nice shot.", 4, 12.3)
    view = c.get(f"/api/clips/{ready}").json()["subtitle_review"]
    assert view["pending"] and c.get("/api/subtitle-review").json()["count"] == 1  # looking changes nothing
    assert calls == []
    stale = c.post(f"/api/clips/{ready}/subtitle-review/checked", json={"token": "older"})
    assert stale.status_code == 409 and "changed since you opened it" in stale.json()["detail"]
    assert c.post(f"/api/clips/{plain}/subtitle-review/checked", json={"token": "x"}).status_code == 409
    ok = c.post(f"/api/clips/{ready}/subtitle-review/checked", json={"token": view["token"]})
    assert ok.status_code == 200 and calls == [
        (ready, "en")
    ]  # back to the usual selection rules, nothing posted
    assert c.get("/api/subtitle-review").json()["count"] == 0
    assert not c.get(f"/api/clips/{ready}").json()["subtitle_review"]["pending"]
    assert c.get("/api/attention").json()["count"] == 0  # the Notifications bell has nothing left either


def test_the_notifications_bell_lists_the_hold_and_a_failed_post_through_the_api(api):  # noqa: F811
    import time

    from tests.edit_util import make_clip

    c, eng, _topics = api
    held, failed = make_clip(eng), make_clip(eng)
    eng.store.update("clips", held, files={"final": {"en": "final_en.mp4"}, "final_version": {"en": 1}})
    flag(eng.store, held)
    db = eng.store.db
    cur = db.execute("INSERT INTO publish_destinations (provider, label, account, settings, status, "
                     "enabled, created_at) VALUES ('youtube', 'YouTube Shorts', '', '{}', 'connected', 1, ?)",
                     (time.time(),))
    dest = cur.lastrowid
    db.execute("INSERT INTO publish_deliveries (clip_id, destination_id, language, idempotency_key, status, "
               "mode, last_error, created_at, updated_at) "
               "VALUES (?, ?, 'en', 'k1', 'failed', 'auto', 'video too long', ?, ?)",
               (failed, dest, time.time(), time.time()))
    got = c.get("/api/attention").json()
    kinds = sorted((i["type"], i["action"]["link"]) for i in got["items"])
    assert kinds == [("Posting error", f"#/clips/{failed}"), ("Subtitle check", f"#/clips/{held}")]
    assert got["count"] == 2 and "Reason recorded: video too long" in str(got["items"])


def test_the_bell_asks_for_subtitles_only_when_they_are_what_stops_the_clip(api):  # noqa: F811
    from tests.edit_util import make_clip

    c, eng, _topics = api
    cid = make_clip(eng)
    eng.store.update("clips", cid, files={"final": {"en": "final_en.mp4"}, "final_version": {"en": 1}})
    flag(eng.store, cid)

    def bell(selection):
        eng.store.merge_json("clips", cid, "trigger", {"selection": {"en": selection}})
        return [i for i in c.get("/api/attention").json()["items"] if i["type"].startswith("Subtitle")]

    assert bell({"decision": "held", "reasons": [SR.HOLD]})  # only the subtitles: a person can act
    low = "chat spike 2.2x is below the threshold (2.6x)"
    assert not bell({"decision": "held", "reasons": [low, SR.HOLD]})
    assert not bell({"decision": "rejected", "reasons": ["rejected by the user"]})
    assert c.get("/api/subtitle-review").json()["count"] == 1  # the clip's own check is still listed and held
    assert SR.pending(eng.store.clip(cid))


def test_times_follow_a_trim_and_a_cut_away_moment_says_so():
    clip = {
        "captions": {"asr": {"timing_review": [FINDING], "analysed_trim_in": 18.0}},
        "files": {"trim_in": 18.0, "duration": 30.0},
    }
    assert SR.shown(clip)[0]["at"] == 12.3
    clip["files"] = {"trim_in": 23.0, "duration": 20.0}  # 5 s cut from the start
    assert SR.shown(clip)[0]["at"] == 7.3 and SR.shown(clip)[0]["start"] == 12.3
    clip["files"] = {"trim_in": 31.0, "duration": 10.0}  # that moment was cut away
    assert SR.shown(clip)[0]["at"] is None


def test_a_clip_without_a_finished_video_cannot_be_checked_yet(api):  # noqa: F811
    from tests.edit_util import make_clip

    c, eng, _topics = api
    cid = make_clip(eng)
    flag(eng.store, cid)
    view = c.get(f"/api/clips/{cid}").json()["subtitle_review"]
    assert view["pending"] and view["has_video"] is False
    r = c.post(f"/api/clips/{cid}/subtitle-review/checked", json={"token": view["token"]})
    assert r.status_code == 409 and "no finished video" in r.json()["detail"]
    assert SR.pending(eng.store.clip(cid))


def test_a_zero_origin_is_a_real_clock_and_an_unknown_one_claims_no_time():
    clip = {
        "captions": {"asr": {"timing_review": [FINDING], "analysed_trim_in": 0.0}},
        "files": {"trim_in": 5.0, "duration": 25.0},
    }
    assert SR.shown(clip)[0]["at"] == 7.3
    del clip["captions"]["asr"]["analysed_trim_in"]  # older finding: which clock it was heard on is unknown
    shown = SR.shown(clip)[0]
    assert shown["at"] is None and shown["start"] == 12.3 and shown["known_clock"] is False


def test_a_check_is_refused_while_editing_after_removal_and_without_the_file(api):  # noqa: F811
    from tests.edit_util import make_clip

    c, eng, _topics = api
    cid = make_clip(eng)
    eng.store.update("clips", cid, files={"final": {"en": "final_en.mp4"}, "final_version": {"en": 1}})
    flag(eng.store, cid)
    token = c.get(f"/api/clips/{cid}").json()["subtitle_review"]["token"]
    r = c.post(f"/api/clips/{cid}/subtitle-review/checked", json={"token": token})  # the file is not there
    assert r.status_code == 409 and "no finished video" in r.json()["detail"]
    (eng.clip_dir(cid) / "final_en.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"x" * 100)
    eng.store.merge_json("clips", cid, "files", {"editing": True})
    r = c.post(f"/api/clips/{cid}/subtitle-review/checked", json={"token": token})
    assert r.status_code == 409 and "being edited" in r.json()["detail"]
    eng.store.merge_json("clips", cid, "files", {"editing": False})
    eng.store.merge_json("clips", cid, "trigger", {"review": {"gameplay": {"state": "rejected"}}})
    r = c.post(f"/api/clips/{cid}/subtitle-review/checked", json={"token": token})
    assert r.status_code == 409 and "removed or rejected" in r.json()["detail"]
    assert SR.pending(eng.store.clip(cid))


def test_an_explicit_publish_of_an_unchecked_clip_is_refused_and_hands_nothing_over(api):  # noqa: F811
    from tests.edit_util import make_clip

    c, eng, topics = api
    ch = eng.store.add_channel("custom", "streamer_alpha", "rtmp://x/a")
    cid = make_clip(eng, channel_id=ch)
    eng.store.update("clips", cid, files={"final": {"en": "final_en.mp4"}, "final_version": {"en": 1}})
    (eng.clip_dir(cid) / "final_en.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"x" * 100)
    flag(eng.store, cid)
    assert eng.publisher.on_language_ready(cid, "en", force=True) is False
    r = c.post(f"/api/clips/{cid}/publish", json={"lang": "en"})
    assert r.status_code == 409 and "subtitles first" in r.json()["detail"]
    assert not [t for t, _ in topics if t == "edit.clip_ready"]


def test_the_real_handoff_records_the_hold_and_hands_over_only_after_the_check(api):  # noqa: F811
    c, eng, topics = api
    ch = eng.store.add_channel("custom", "rtmp://x/a", "rtmp://x/a", display_name="streamer_alpha")
    cid = gate_clip(eng.store, ch)  # otherwise qualified; final_en.mp4 recorded
    eng.clip_dir(cid).mkdir(parents=True, exist_ok=True)
    (eng.clip_dir(cid) / "final_en.mp4").write_bytes(b"ftyp" + b"x" * 100)
    eng.store.merge_json(
        "clips", cid, "trigger", {"selection": {"en": {"decision": "qualified", "reasons": []}}}
    )
    flag(eng.store, cid)  # a decision cached as qualified before the finding
    assert eng.publisher.on_language_ready(cid, "en") is False
    sel = eng.store.clip(cid)["trigger"]["selection"]["en"]
    assert sel["decision"] == "held" and SR.HOLD in sel["reasons"]  # the hold is recorded, not skipped
    assert not [t for t, _ in topics if t == "edit.clip_ready"]
    view = c.get(f"/api/clips/{cid}").json()
    assert view["subtitle_review"]["pending"] and view["trigger"]["selection"]["en"]["decision"] == "held"
    ok = c.post(f"/api/clips/{cid}/subtitle-review/checked", json={"token": view["subtitle_review"]["token"]})
    assert ok.status_code == 200
    assert eng.store.clip(cid)["trigger"]["selection"]["en"]["decision"] == "qualified"
    assert [p["clip_id"] for t, p in topics if t == "edit.clip_ready"] == [cid]
    again = c.post(
        f"/api/clips/{cid}/subtitle-review/checked", json={"token": view["subtitle_review"]["token"]}
    )
    assert (
        again.status_code == 409 and len([t for t, _ in topics if t == "edit.clip_ready"]) == 1
    )  # no re-handoff


def test_polling_the_notifications_bell_changes_nothing_stored(api):  # noqa: F811
    import json
    import time

    c, eng, _topics = api
    db = eng.store.db
    hb = {"name": "metricool", "verified": True, "owns": ["instagram", "tiktok"], "networks": [],
          "at": time.time(), "issue": None}
    (eng.paths.state / "social-sender.json").write_text(json.dumps(hb), encoding="utf-8")

    def stored():
        return [tuple(r) for r in db.execute("SELECT key, value_json FROM app_state ORDER BY key")]

    before = stored()
    got = c.get("/api/attention").json()
    assert stored() == before  # ownership is not recorded by looking
    route = [i for i in got["items"] if i["key"] == "route"]
    assert route and route[0]["type"] == "Posting route unavailable"
    old = time.time() - 20 * 60  # the sender stopped; its last file still names an old problem
    hb.update(at=old, networks=["instagram", "tiktok"], issue="check_planner")
    (eng.paths.state / "social-sender.json").write_text(json.dumps(hb), encoding="utf-8")
    route = [i for i in c.get("/api/attention").json()["items"] if i["key"] == "route"]
    assert route[0]["type"] == "Posting route not reporting" and abs(route[0]["at"] - old) < 1
