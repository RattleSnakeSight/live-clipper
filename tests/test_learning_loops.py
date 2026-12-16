"""Learning loops on synthetic posts: matched cohorts, diverse arms counted in moments, correction for many
tests, exploratory loops, no future readings in sequence labels, the posted layout, recorded changes and
reproducible snapshots. Nothing is fetched or posted."""

from __future__ import annotations

import json

import pytest
from monitor_env import env

from live_clipper import learning_loops as L
from live_clipper.post_metrics import import_file

DAY = 86400.0
T0 = 1_800_000_000.0


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(L, "PERMUTATIONS", 199)
    monkeypatch.setattr(L, "BOOTSTRAP", 99)


class World:
    def __init__(self, tmp_path):
        self.s, self.store, _ = env(tmp_path)
        self.db, self.tmp = self.store.db, tmp_path
        self.dest = {}
        self.rows = []
        self.n = 0
        self.channels = [self.store.add_channel("twitch", f"streamer_{x}")
                         for x in ("alpha", "beta", "gamma")]

    def destination(self, provider, account):
        if account not in self.dest:
            self.dest[account] = self.db.execute(
                "INSERT INTO publish_destinations(provider, label, account, created_at, enabled) "
                "VALUES (?,?,?,0,1)", (provider, account, account)).lastrowid
        return self.dest[account]

    def clip(self, creator=0, duration=30.0, title="what a play", final=None, **trigger):
        ch = self.channels[creator]
        cid = self.store.create_clip(ch, f"k{self.n}-{len(self.rows)}-{creator}-{duration}", "chat_spike",
                                     {"kind": "chat_spike", "score": 4.0, **trigger,
                                      "moment_creator": f"channel:{ch}"})
        self.store.merge_json("clips", cid, "trigger", {"moment_id": f"m{cid}"})
        files = {"duration": duration, "final_version": {"en": 1}}
        if final:
            files["final_layout"] = final
        self.store.update("clips", cid, files=files, title=title, status="ready", source_lang="en")
        return cid

    def post(self, cid, at, views, account="yt-main", provider="youtube", public=True, likes=None,
             observed=None, version=1):
        self.n += 1
        did = self.db.execute(
            "INSERT INTO publish_deliveries(clip_id, destination_id, language, idempotency_key, status, "
            "provider_post_id, provider_url, created_at, updated_at, public_at, media_version) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (cid, self.destination(provider, account), "en", f"i{self.n}", "published", f"p{self.n}",
             f"https://example.com/v/p{self.n}", at - 60, at, at if public else None, version)).lastrowid
        if views is not None:
            self.rows.append({"platform": provider, "post_id": f"p{self.n}",
                              "observed_at": observed or at + DAY,
                              "views": views, "likes": likes if likes is not None else views / 20,
                              "comments": 1, "shares": views / 100})
        return did

    def load(self):
        f = self.tmp / f"r{len(self.rows)}.jsonl"
        f.write_text("\n".join(json.dumps(r) for r in self.rows), encoding="utf-8")
        import_file(self.db, f)


def length_world(tmp_path, effect=4.0, days=6, per_day=9):
    """Three creators over several days; clips of 20-35 s get `effect` times the views."""
    w = World(tmp_path)
    t = T0
    for d in range(days):
        for i in range(per_day):
            duration = (25.0, 45.0, 60.0)[i % 3]
            cid = w.clip(creator=(i // 3 + d) % 3, duration=duration)   # creators spread over lengths
            base = 1000 * (1 + (i * 7 + d * 3) % 5) / 3
            w.post(cid, t + d * DAY + i * 2400, base * (effect if duration == 25.0 else 1.0))
    w.load()
    return w


def by(results, loop, outcome):
    return next(r for r in results if r["loop"] == loop and r["outcome"] == outcome)


def test_a_real_difference_is_supported_after_correction_and_noise_is_not(tmp_path):
    w = length_world(tmp_path)
    rep = L.snapshot(w.store, save=True)
    hit = by(rep["results"], "length", "views")
    assert hit["state"] == "supported" and hit["bucket"] == "20-35 s" and hit["difference"] > 0
    assert hit["q"] <= L.FDR_Q and hit["stratum"] == "youtube yt-main"
    assert "On youtube yt-main: '20-35 s' went with better views" in hit["advice"]
    assert "not a rule for others" in hit["advice"] and "log(1 + views)" in hit["advice"]
    assert hit["buckets"]["20-35 s"]["median_views"] > hit["rest_median_views"]
    assert by(rep["results"], "title_punctuation", "views")["state"] == "insufficient"   # one title only
    assert rep["tests"] >= 1 and all("q" in r for r in rep["results"] if r["state"] in
                                     ("supported", "no clear difference"))
    stored = w.store.q1("SELECT fingerprint, report FROM learn_snapshots")
    assert stored["fingerprint"] == rep["fingerprint"] and json.loads(stored["report"])["posts"] == 54


def test_snapshots_are_reproducible_and_the_creator_loop_is_only_described(tmp_path):
    w = length_world(tmp_path)
    a, b = L.snapshot(w.store, save=False), L.snapshot(w.store, save=False)
    strip = [{k: v for k, v in r.items()} for r in a["results"]]
    assert a["fingerprint"] == b["fingerprint"] and strip == b["results"]
    creator = [r for r in a["results"] if r["loop"] == "creator"]
    assert all(r["state"] in ("exploratory", "insufficient") for r in creator)
    assert not any("advice" in r for r in creator)


def test_too_little_data_says_how_many_moments_are_missing(tmp_path):
    w = length_world(tmp_path, days=2, per_day=6)
    r = by(L.snapshot(w.store, save=False)["results"], "length", "views")
    assert r["state"] == "insufficient" and "more moments" in r["why"]


def test_a_moment_posted_to_two_accounts_counts_once_in_an_arm(tmp_path):
    w = World(tmp_path)
    for i in range(10):
        cid = w.clip(creator=i % 2)
        w.post(cid, T0 + i * 3600, 100 + i, account="yt-a")
        w.post(cid, T0 + i * 3600 + 60, 100 + i, account="yt-b")
    w.load()
    rows = L.posts(w.store)
    r = L.test(rows, L.LOOPS[0], "views", seed=1)
    assert r["posts"] == 20 and r["moments"] == 10


def test_weak_previous_post_uses_only_readings_from_before_and_abstains_on_gaps(tmp_path):
    w = World(tmp_path)
    t = T0
    for i in range(6):                                           # peers measured within two hours
        w.post(w.clip(), t + i * DAY, 1000, observed=t + i * DAY + 5400)
    weak = w.post(w.clip(), t + 6 * DAY, 10, observed=t + 6 * DAY + 5400)
    nxt = w.post(w.clip(), t + 6 * DAY + 3 * 3600, 500)
    late = w.post(w.clip(), t + 8 * DAY, 10, observed=t + 9 * DAY + 3 * 3600)  # read only after the next
    after_late = w.post(w.clip(), t + 8 * DAY + 3600, 500)
    w.load()
    rows = {r["key"][1]: r for r in L.posts(w.store)}
    assert rows[nxt]["after_weak"] == "after a weak post" and rows[nxt]["gap_h"] == pytest.approx(3)
    assert rows[after_late]["after_weak"] is None                       # no reading of it before: abstain
    assert weak not in rows and late in rows          # no mature reading: not compared, still used before
    w.post(w.clip(), T0 + 10 * DAY, None, public=False)               # a post with no known public time
    last = w.post(w.clip(), T0 + 11 * DAY, 500)
    w.load()
    rows = {r["key"][1]: r for r in L.posts(w.store)}
    assert rows[last]["gap_h"] is None and rows[last]["after_weak"] is None


def loop(name):
    return next(lp for lp in L.LOOPS if lp.id == name)


def test_layout_camera_and_length_speak_only_for_the_posted_version(tmp_path):
    w = World(tmp_path)
    final = {"en": {"1": {"mode": "split", "facecam": True}, "2": {"mode": "fit", "facecam": False}}}
    cid = w.clip(final=final, duration=25.0)
    w.store.merge_json("clips", cid, "files", {"final_version": {"en": 2, "es": 1}})
    current = w.post(cid, T0, 100, version=2)
    old = w.post(cid, T0 + 60, 100, version=1, account="yt-other")      # posted before the re-render
    unknown = w.post(cid, T0 + 120, 100, version=0, account="yt-third")
    w.load()
    coverage: dict = {}
    rows = {r["key"][1]: r for r in L.posts(w.store, coverage=coverage)}
    now = rows[current]
    assert loop("layout").bucket(now) == "fit" and loop("facecam").bucket(now) == "no camera"
    assert loop("length").bucket(rows[current]) == "20-35 s" and loop("rerendered").bucket(rows[current]) == \
        "re-rendered"
    assert loop("layout").bucket(rows[old]) == "split" and loop("length").bucket(rows[old]) is None
    assert loop("layout").bucket(rows[unknown]) is None and loop("rerendered").bucket(rows[unknown]) is None
    assert coverage["posted_version_not_current"] == 2


@pytest.mark.parametrize("stored, posted, current", [
    ({"en": 2}, 2, True), ({"en": 2}, 1, False), ({"es": 2}, 1, False), (2, 2, True), (None, 1, True),
    (None, 2, False), ({"en": "x"}, 1, False), ({"en": 1}, None, False),
])
def test_the_posted_version_is_read_per_language_with_legacy_and_unknown_forms(stored, posted, current):
    files = {} if stored is None else {"final_version": stored}
    assert L._current({"files": files}, posted, "en") is current


def test_camera_is_only_taken_from_the_exact_posted_layout(tmp_path):
    w = World(tmp_path)
    cid = w.clip()
    w.store.update("clips", cid, layout={"resolved": {"camera": [0.1, 0.1, 0.2, 0.2], "mode": "split"}})
    w.post(cid, T0, 100)
    w.load()
    (row,) = L.posts(w.store)
    assert loop("facecam").bucket(row) is None and loop("layout").bucket(row) is None


def test_each_outcome_comes_from_the_fullest_reading_of_its_window(tmp_path):
    w = World(tmp_path)
    cid = w.clip()
    w.post(cid, T0, None)
    w.rows += [{"platform": "youtube", "post_id": "p1", "observed_at": T0 + 30 * 3600, "views": 35162,
                "subs_net": 13, "stayed_rate": 0.74, "likes": 900, "comments": 40, "shares": 60},
               {"platform": "youtube", "post_id": "p1", "observed_at": T0 + 27 * 3600, "views": 35164}]
    w.load()
    (row,) = L.posts(w.store)
    assert row["raw"]["views"] == 35164                                 # nearest the window's middle
    assert row["outcomes"]["stayed_rate"] == pytest.approx(0.74)
    assert row["outcomes"]["growth"] == pytest.approx(13 * 1000 / 35162)   # same row for both numbers
    assert row["outcomes"]["engagement"] == pytest.approx(1000 / 35162)


def test_render_facts_are_numbers_only_and_outlive_the_files(tmp_path):
    from live_clipper import postprocess, winners

    w = World(tmp_path)
    cid = w.clip(duration=30.0)
    clip = w.store.clip(cid)
    engine = type("E", (), {"settings": w.s, "clip_dir": lambda self, c: w.s.clips_dir / str(c)})()
    snap = postprocess._render_record(engine, clip, {"mode": "fit"})
    assert set(snap["facts"]) == set(winners.FACTS) and snap["facts"]["duration_s"] == 30.0
    assert not any(isinstance(v, str) for v in snap["facts"].values())
    w.store.merge_json("clips", cid, "files", {"final_version": {"en": 2}, "final_layout": {
        "en": {"1": {**snap, "facts": {**snap["facts"], "words_per_s": 3.5}}}}})
    w.post(cid, T0, 100, version=1)                                   # posted before a re-render
    w.load()
    (row,) = L.posts(w.store)
    assert row["version_current"] is False and loop("speech_rate").bucket(row) == "fast"


def test_stored_editorial_signals_feed_their_loops(tmp_path):
    w = World(tmp_path)
    cid = w.clip(editorial={"signals": {"chat": {"reaction_share": 0.6}, "visual": {"static_ratio": 0.05,
                                        "gameplay_ratio": 0.9}, "speech": {"words": 90},
                                        "duration_s": 30.0, "since_capture_start_s": 600}})
    w.post(cid, T0, 100)
    w.load()
    (row,) = L.posts(w.store)
    assert [loop(x).bucket(row) for x in ("chat_reaction_share", "static_share", "gameplay_share",
                                           "stream_phase", "speech_rate")] == \
        ["most", "lively", "mostly gameplay", "first 30 min", "fast"]


def test_the_fingerprint_follows_features_as_well_as_readings(tmp_path):
    w = length_world(tmp_path, days=2, per_day=3)
    before = L.fingerprint(L.posts(w.store))
    cid = L.posts(w.store)[0]["clip_id"]
    w.store.update("clips", cid, title="changed title?")
    assert L.fingerprint(L.posts(w.store)) != before


def test_missing_metrics_never_become_zero(tmp_path):
    w = World(tmp_path)
    cid = w.clip()
    w.post(cid, T0, 100)
    w.rows[-1].update(likes="", shares="")
    w.load()
    (row,) = L.posts(w.store)
    got = row["outcomes"]
    assert got.get("engagement") is None and got.get("shares") is None and got.get("growth") is None
    assert got["views"] > 0


def change_world(tmp_path, factor):
    w = World(tmp_path)
    for d in range(8):
        for i in range(6):
            cid = w.clip(creator=i % 3)
            w.post(cid, T0 + d * DAY + i * 3600, (300 * factor if d >= 4 else 300) * (1 + i % 3))
    w.load()
    return w


@pytest.mark.parametrize("factor, verdict, suggestion", [
    (3.0, "followed by better results", "hold"), (1 / 3, "followed by worse results", "revert")])
def test_a_recorded_change_is_judged_on_its_own_outcome_as_an_association(tmp_path, factor, verdict,
                                                                          suggestion):
    w = change_world(tmp_path, factor)
    with pytest.raises(ValueError):
        L.record_change(w.store, "no_such_loop", "x")
    L.record_change(w.store, "post_hour", "post in the evening", started_at=T0 + 4 * DAY - 1)
    (judged,) = L.snapshot(w.store, save=False)["changes"]
    assert judged["verdict"] == verdict and judged["suggestion"] == suggestion and "q" in judged
    assert judged["posts_after"] == 24 and judged["posts_before"] == 24
    assert w.store.q1("SELECT COUNT(*) AS n FROM learn_changes")["n"] == 1


def test_an_unmeasured_primary_outcome_is_too_early_not_replaced_by_views(tmp_path):
    w = change_world(tmp_path, 3.0)
    L.record_change(w.store, "length", "kept 2 s more before the moment", started_at=T0 + 4 * DAY - 1)
    (judged,) = L.snapshot(w.store, save=False)["changes"]
    assert judged["outcome"] == "retention" and judged["verdict"] == "too early"
    assert judged["suggestion"] == "keep collecting"


def test_known_posts_without_a_clip_or_time_still_break_the_sequence(tmp_path):
    w = World(tmp_path)
    for i in range(6):
        w.post(w.clip(), T0 + i * DAY, 1000)
    w.rows[0]["account_key"] = "Main YT"                           # the profile label of the import
    w.rows.append({"platform": "youtube", "post_id": "outside1", "account_key": "Main YT",
                   "published_at": T0 + 6 * DAY, "observed_at": T0 + 7 * DAY, "views": 5})
    last = w.post(w.clip(), T0 + 6 * DAY + 2 * 3600, 800)
    w.load()
    rows = {r["key"][1]: r for r in L.posts(w.store)}
    assert rows[last]["gap_h"] == pytest.approx(2)                  # the clip-less post sits in between
    w.rows.append({"platform": "youtube", "post_id": "outside2", "account_key": "Main YT",
                   "observed_at": T0 + 8 * DAY, "views": 5})        # known post, unknown time
    w.load()
    coverage: dict = {}
    rows = {r["key"][1]: r for r in L.posts(w.store, coverage=coverage)}
    assert rows[last]["gap_h"] is None and rows[last]["after_weak"] is None
    assert coverage["without_clip"] == 2 and coverage["without_public_time"] == 1
    actions = L.next_actions(coverage, [])
    assert any("Match 2 imported" in a for a in actions)
    assert any("publication time of 1" in a for a in actions)


def test_accounts_are_never_pooled_and_a_moment_counts_once_per_account(tmp_path):
    w = World(tmp_path)
    cid = w.clip()
    w.post(cid, T0, 100, account="yt-a")
    again = w.clip()                                                 # a re-cut of the same moment
    w.store.merge_json("clips", again, "trigger", {"moment_id": f"m{cid}"})
    w.post(again, T0 + 3600, 900, account="yt-a")
    w.post(cid, T0 + 60, 100, account="yt-b")
    w.load()
    groups = L.strata(L.posts(w.store))
    assert sorted(groups) == ["youtube yt-a", "youtube yt-b"]
    assert [r["raw"]["views"] for r in groups["youtube yt-a"]] == [100]  # the earliest post of the moment


def test_rows_without_numbers_only_place_a_post_in_time(tmp_path):
    w = World(tmp_path)
    cid = w.clip()
    w.post(cid, T0, 100)
    w.rows[-1] = {"platform": "youtube", "post_id": w.rows[-1]["post_id"], "observed_at": T0 + DAY}
    w.load()
    coverage: dict = {}
    assert L.posts(w.store, coverage=coverage) == []
    assert coverage["without_any_reading"] == 1 and coverage["no_comparable_window_reading"] == 0


def test_per_view_rates_need_enough_views():
    few = L._outcomes({"views": 40, "likes": 30, "comments": 5, "shares": 5, "subs_net": 3})
    many = L._outcomes({"views": 400, "likes": 30, "comments": 5, "shares": 5, "subs_net": 3})
    assert few["engagement"] is None and few["shares"] is None and few["growth"] is None
    assert few["views"] is not None and many["engagement"] == pytest.approx(0.1)


def test_every_loop_has_a_question_lever_and_confound():
    assert len(L.LOOPS) >= 25 and len({lp.id for lp in L.LOOPS}) == len(L.LOOPS)
    assert all(lp.question and lp.lever and lp.confound and lp.primary in L.OUTCOMES for lp in L.LOOPS)
