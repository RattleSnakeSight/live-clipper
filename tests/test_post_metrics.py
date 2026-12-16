"""Imported post readings: checked rows, append-only storage, matching to the app's own deliveries, and the
post data the winners report reads. Synthetic data only; nothing is fetched."""

from __future__ import annotations

import json

import pytest
from monitor_env import env

from live_clipper import post_metrics, winners
from live_clipper.post_metrics import PostData, import_file, post_key

T0 = 1_800_000_000.0  # a fixed publication time (epoch seconds)


@pytest.fixture
def world(tmp_path):
    s, store, _ = env(tmp_path)
    db = store.db
    db.execute("INSERT INTO publish_destinations(provider, label, account, created_at, enabled) "
               "VALUES ('youtube', 'YT', 'UC-example', 0, 1)")
    db.execute("INSERT INTO publish_destinations(provider, label, account, created_at, enabled) "
               "VALUES ('test', 'Test', '', 0, 1)")
    return s, store, db, tmp_path


def deliver(db, did, clip, dest=1, post="vid0001", status="published", public_at: float | None = T0):
    db.execute("INSERT INTO publish_deliveries(id, clip_id, destination_id, language, idempotency_key, "
               "status, provider_post_id, provider_url, created_at, updated_at, public_at) "
               "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
               (did, clip, dest, "en", f"k{did}", status, post,
                f"https://www.youtube.com/shorts/{post}" if post else "", T0, T0, public_at))


def write(path, rows):
    path.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    return path


def test_post_keys_come_from_ids_or_links():
    assert post_key("youtube", url="https://www.youtube.com/shorts/abcDEF123") == "abcDEF123"
    assert post_key("youtube", url="https://www.youtube.com/watch?v=abcDEF123&t=3") == "abcDEF123"
    assert post_key("youtube", url="https://youtu.be/abcDEF123") == "abcDEF123"
    assert post_key("tiktok", url="https://www.tiktok.com/@example_clips/video/7300000000000000001?x=1") == \
        "7300000000000000001"
    assert post_key("instagram", url="https://www.instagram.com/reel/Cxyz_12-3/") == "Cxyz_12-3"
    assert post_key("tiktok", post_id="42", url="https://example.com/whatever") == "42"
    assert post_key("x", url="https://example.com/a/b/") == "example.com/a/b"


def test_rows_are_checked_and_unknown_metrics_stay_unknown(world):
    _, store, db, tmp = world
    f = write(tmp / "r.jsonl", [
        {"platform": "youtube", "post_id": "vid0001", "observed_at": T0 + 3 * 3600, "views": "1,200",
         "likes": "", "source": "metricool"},
        {"platform": "myspace", "post_id": "x", "observed_at": T0},
        {"platform": "tiktok", "observed_at": T0},
        {"platform": "tiktok", "post_id": "9", "observed_at": "2027-01-15T10:00:00"},
        {"platform": "tiktok", "post_id": "9", "observed_at": T0, "views": -1},
        {"platform": "tiktok", "post_id": "9", "observed_at": T0, "completion_rate": 1.5},
        {"platform": "youtube", "post_id": "vid0002", "observed_at": T0, "subs_net": -2, "avg_view_pct": 130},
        {"platform": "youtube", "post_id": "vid0002", "observed_at": T0, "views": "nan"},
    ])
    out = import_file(db, f)
    assert out["added"] == 2 and [r["row"] for r in out["rejected"]] == [2, 3, 4, 5, 6, 8]
    assert "time zone" in out["rejected"][2]["why"]
    r = store.q1("SELECT views, likes, comments FROM learn_readings ORDER BY id")
    assert r == {"views": 1200.0, "likes": None, "comments": None}
    yt = store.q1("SELECT subs_net, avg_view_pct, views FROM learn_readings ORDER BY id DESC")
    assert yt == {"subs_net": -2.0, "avg_view_pct": 130.0, "views": None}   # net may be negative


def test_import_is_append_only_and_idempotent_and_dry_run_writes_nothing(world):
    _, store, db, tmp = world
    rows = [{"platform": "youtube", "post_id": "vid0001", "observed_at": T0 + 3600, "views": 10, "likes": 1}]
    f = write(tmp / "a.jsonl", rows)
    assert import_file(db, f, dry_run=True)["added"] == 1
    assert store.q1("SELECT COUNT(*) AS n FROM learn_readings")["n"] == 0
    assert import_file(db, f)["added"] == 1
    again = import_file(db, f)
    assert again["added"] == 0 and again["already_there"] == 1
    changed = write(tmp / "b.jsonl", [{**rows[0], "views": 11}])
    assert import_file(db, changed)["added"] == 1           # a corrected value is a second reading
    assert [r["views"] for r in store.q("SELECT views FROM learn_readings ORDER BY id")] == [10.0, 11.0]


def test_csv_import_and_known_post_fields_are_never_overwritten(world):
    _, store, db, tmp = world
    (tmp / "r.csv").write_text(
        "Platform,URL,Observed_At,Published_At,Views,Likes,Account_Key\n"
        "tiktok,https://www.tiktok.com/@example_clips/video/111,2027-01-15T10:00:00+00:00,"
        "2027-01-15T08:00:00+00:00,500,40,tt-main\n", encoding="utf-8")
    assert import_file(db, tmp / "r.csv")["added"] == 1
    write(tmp / "later.jsonl", [{"platform": "tiktok", "post_id": "111", "observed_at": T0,
                                 "published_at": T0, "account_key": "other", "clip_id": 7},
                                {"platform": "tiktok", "post_id": "111", "observed_at": T0 + 1,
                                 "published_at": T0 + 999, "clip_id": 7}])
    out = import_file(db, tmp / "later.jsonl")
    assert [r["row"] for r in out["rejected"]] == [1]                  # another account: refused whole
    p = store.q1("SELECT account_key, clip_id, published_at FROM learn_posts")
    assert p["account_key"] == "tt-main" and p["clip_id"] == 7      # unknown clip filled, known kept
    assert p["published_at"] == T0                                    # 2027-01-15 08:00 UTC, kept


def test_readings_match_published_deliveries_and_feed_winners(world):
    _, store, db, tmp = world
    for i in range(6):
        deliver(db, 10 + i, 100 + i, post=f"vid000{i}")
    deliver(db, 30, 130, post="vidtest", dest=2)                        # test destination: never a post
    deliver(db, 31, 131, post="vidfail", status="failed")              # not published
    write(tmp / "r.jsonl", [{"platform": "youtube", "url": f"https://youtu.be/vid000{i}",
                             "observed_at": T0 + 1.5 * 3600, "views": 100 * (i + 1), "likes": 10 * (i + 1)}
                            for i in range(6)])
    import_file(db, tmp / "r.jsonl")
    data = PostData(store)
    anc = data.post_anchors()
    assert sorted(anc) == [("delivery", 10 + i) for i in range(6)]
    first = anc[("delivery", 10)]
    assert first["account"] == "UC-example" and first["time_source"] == "platform"
    rds = data.post_readings(anc)
    assert len(rds) == 6 and rds[0]["age_h"] == pytest.approx(1.5) and rds[0]["by"] == "import"
    winners._CACHE.clear()
    ev = winners.evaluate(data)
    verdicts = {p["ref_id"]: p["verdict"] for g in ev["groups"] for p in g["posts"]}
    assert verdicts[15] == "winner" and set(verdicts) == {10 + i for i in range(6)}
    assert not hasattr(store, "post_anchors")                          # the live store is untouched


def test_unmatched_and_clip_named_posts(world):
    _, store, db, tmp = world
    write(tmp / "r.jsonl", [
        {"platform": "instagram", "url": "https://www.instagram.com/reel/AAA/", "observed_at": T0 + 7200,
         "published_at": T0, "clip_id": 55, "account_key": "ig-main", "views": 5, "likes": 1},
        {"platform": "instagram", "url": "https://www.instagram.com/reel/BBB/", "observed_at": T0 + 7200},
    ])
    import_file(db, tmp / "r.jsonl")
    data = PostData(store)
    anc = data.post_anchors()
    (kind, ref), a = next(iter(anc.items()))
    assert kind == "post" and a["clip_id"] == 55 and a["account"] == "ig-main"
    assert data.post_proof(kind, ref)[0] == "provisional"
    assert data.unmatched() == [{"platform": "instagram", "post_key": "BBB",
                                 "url": "https://www.instagram.com/reel/BBB/"}]


def test_no_publication_time_means_no_age_and_no_reading(world):
    _, store, db, tmp = world
    deliver(db, 10, 100, public_at=None)
    write(tmp / "r.jsonl", [{"platform": "youtube", "post_id": "vid0001", "observed_at": T0, "views": 3}])
    import_file(db, tmp / "r.jsonl")
    data = PostData(store)
    anc = data.post_anchors()
    assert anc[("delivery", 10)]["time_source"] == "unknown" and data.post_readings(anc) == []


def test_bad_rows_are_refused_one_by_one(world):
    _, store, db, tmp = world
    (tmp / "r.jsonl").write_text("\n".join([
        json.dumps({"platform": "tiktok", "post_id": "9", "observed_at": T0, "views": 5, "clip_id": 3,
                    "account_key": "tt", "media_version": 1}),
        "[1, 2]", "{not json", json.dumps({"platform": "tiktok", "post_id": "8", "observed_at": 1e400}),
        json.dumps({"platform": "tiktok", "post_id": "9", "observed_at": T0 + 1, "clip_id": 4}),
        json.dumps({"platform": "tiktok", "post_id": "9", "observed_at": T0 + 2, "account_key": "other"}),
        json.dumps({"platform": "tiktok", "post_id": "9", "observed_at": T0 + 3, "media_version": 2}),
        json.dumps({"platform": "tiktok", "post_id": "9", "observed_at": T0 + 4, "media_version": 1.5}),
        json.dumps({"platform": "tiktok", "post_id": "9", "observed_at": T0 + 5, "views": 7, "clip_id": 3}),
    ]), encoding="utf-8")
    out = import_file(db, tmp / "r.jsonl")
    assert out["added"] == 2 and [r["row"] for r in out["rejected"]] == [2, 3, 4, 5, 6, 7, 8]
    assert "clip_id" in out["rejected"][3]["why"] and "account_key" in out["rejected"][4]["why"]
    assert store.q1("SELECT media_version FROM learn_posts")["media_version"] == 1


def test_a_length_only_row_is_not_a_reading(world):
    _, store, db, tmp = world
    deliver(db, 10, 100)
    write(tmp / "r.jsonl", [{"platform": "youtube", "post_id": "vid0001", "observed_at": T0 + 3600,
                             "duration_s": 31}])
    import_file(db, tmp / "r.jsonl")
    data = PostData(store)
    assert data.post_readings(data.post_anchors()) == []


def test_metrics_list_matches_the_table():
    assert len(post_metrics.METRICS) == len(set(post_metrics.METRICS)) == 17
