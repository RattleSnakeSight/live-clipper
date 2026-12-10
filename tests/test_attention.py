"""The Notifications bell lists only what needs a person, each with what happened, why, and the next step;
a resolved problem is not listed; an unconfirmed post is never called "not posted"; ordinary selection
exclusions give one summary, not one alert per clip. Synthetic rows."""

from live_clipper import attention as AT

NOW = 1_000_000.0
DESTS = [
    {"id": 1, "label": "YouTube Shorts", "status": "connected", "enabled": 1},
    {"id": 2, "label": "TikTok", "status": "needs_reconnect", "enabled": 1, "status_detail": "token expired"},
    {"id": 3, "label": "Instagram Reels", "status": "disconnected", "enabled": 0},
]


def d(i, status, dest=1, age=60, err=""):
    return {
        "id": i,
        "clip_id": 100 + i,
        "clip_title": f"Clip title {i}",
        "destination_id": dest,
        "status": status,
        "last_error": err,
        "updated_at": NOW - age,
    }


def test_nothing_to_do_gives_nothing():
    assert AT.build([], [], [DESTS[0]], {"issue": None}, None, NOW) == []


def test_each_problem_has_a_type_what_happened_why_and_a_next_step():
    subs = [{"clip_id": 7, "title": "Big win", "findings": [{"kind": "fit"}], "link": "#/clips/7"}]
    rows = [
        d(1, "failed", err="video too long"),
        d(2, "needs_confirmation"),
        d(3, "uncertain", age=10),
        d(4, "uncertain", age=3 * 3600),
    ]
    out = AT.build(subs, rows, DESTS, None, None, NOW)
    by = {e["key"]: e for e in out}
    assert by["subtitles:7"]["type"] == "Subtitle error" and by["subtitles:7"]["kind"] == "hold"
    assert "platform adds" in by["subtitles:7"]["why"] and by["subtitles:7"]["action"]["link"] == "#/clips/7"
    assert by["failed:1"]["type"] == "Posting error" and "video too long" in by["failed:1"]["why"]
    assert by["failed:1"]["what"] == "Posting to YouTube Shorts failed."
    for k in ("unconfirmed:2", "unconfirmed:4"):  # not confirmed: never claimed as not posted
        assert by[k]["kind"] == "uncertain" and "not posted" not in by[k]["what"] + by[k]["why"]
    assert "unconfirmed:3" not in by  # still being checked automatically, for minutes only
    assert (
        by["destination:2"]["type"] == "Sign in again"
        and by["destination:2"]["action"]["link"] == "#/destinations"
    )
    assert not any(k.startswith("destination:3") for k in by)  # turned off and not connected: not a problem
    for e in out:
        assert (
            e["type"]
            and e["subject"]
            and e["what"]
            and e["why"]
            and e["action"]["label"]
            and e["action"]["link"]
        )


def test_many_waiting_posts_are_one_entry_per_destination_and_a_hold_is_not_a_failure():
    rows = [d(i, "held") for i in range(1, 30)] + [d(40, "paused", dest=2), d(41, "paused", dest=2)]
    out = AT.build([], rows, DESTS, None, None, NOW)
    keys = [e["key"] for e in out]
    assert (
        keys.count("held:1") == 1
        and "29 clips wait for you to press Post" in out[keys.index("held:1")]["what"]
    )
    assert "not failed" in out[keys.index("held:1")]["why"]
    assert "paused:2" in keys and "destination:2" not in keys  # the paused entry already says to sign in


def test_the_posting_route_is_listed_only_when_posts_depend_on_it_and_names_what_is_affected():
    ok = {
        "status": "ok",
        "alive": True,
        "issue": None,
        "owned": ["instagram", "tiktok"],
        "posting": ["instagram", "tiktok"],
        "waiting": 0,
    }
    assert AT.build([], [], DESTS[:1], ok, None, NOW) == []
    assert AT.build([], [], DESTS[:1], None, None, NOW) == []  # the user does not use this route
    issue = AT.build([], [], DESTS[:1], {**ok, "issue": "Metricool sign-in expired ?t=abcdef123"}, None, NOW)
    assert [e["type"] for e in issue] == ["Posting route problem"] and "abcdef123" not in issue[0]["why"]
    missing = AT.build(
        [], [], DESTS[:1], {**ok, "status": "missing", "alive": False, "posting": []}, None, NOW
    )
    assert missing[0]["type"] == "Posting route not reporting" and "missing" in missing[0]["why"]
    silent = {**ok, "alive": False, "posting": [], "seen_at": NOW - 1200}
    stale = AT.build([], [], DESTS[:1], silent, None, NOW)
    assert stale[0]["type"] == "Posting route not reporting" and stale[0]["kind"] == "uncertain"
    assert "in the last 15 minutes" in stale[0]["what"] and "not running" in stale[0]["what"]
    assert stale[0]["at"] == NOW - 1200  # when it last reported
    part = AT.build([], [], DESTS[:1], {**ok, "posting": ["tiktok"]}, None, NOW)
    assert part[0]["type"] == "Posting route partly unavailable" and "Instagram" in part[0]["what"]
    assert "TikTok" not in part[0]["what"]  # only the affected network is named
    unused = {"status": "missing", "alive": False, "issue": None, "owned": [], "posting": [], "waiting": 0}
    assert AT.build([], [], DESTS[:1], unused, None, NOW) == []  # nothing depends on it


def test_free_text_from_platforms_has_secrets_taken_out():
    rows = [
        d(1, "failed", err="refused: https://x.example/upload?access_token=SECRET1&t=SECRET2 Bearer abc.def")
    ]
    dests = [
        *DESTS[:1],
        {
            "id": 9,
            "label": "X",
            "status": "error",
            "enabled": 1,
            "status_detail": "callback ?code=SECRET3 failed",
        },
    ]
    text = str(AT.build([], rows, dests, None, None, NOW))
    assert not any(s in text for s in ("SECRET1", "SECRET2", "SECRET3", "abc.def"))


def test_no_clip_matching_a_format_gives_one_summary_not_an_alert_per_clip():
    clips = [
        {
            "status": "ready",
            "trigger": {
                "topic": {"state": "live_off_topic", "category": c},
                "selection": {"en": {"decision": "rejected"}},
            },
        }
        for c in ["Fortnite"] * 14 + ["Just Chatting"] * 6
    ]
    sel = AT.selection_summary(clips, 24, ["GTA VI"])
    out = AT.build([], [], DESTS[:1], None, sel, NOW)
    assert len(out) == 1 and out[0]["type"] == "Outside the chosen formats" and "Fortnite 14" in out[0]["why"]
    assert out[0]["what"] == "20 of 20 ready clips were outside GTA VI. 0 qualified for posting."
    clips[0]["trigger"]["selection"] = {"en": {"decision": "qualified"}}  # one did qualify: nothing to report
    assert AT.build([], [], DESTS[:1], None, AT.selection_summary(clips, 24, ["GTA VI"]), NOW) == []
    assert (
        AT.build([], [], DESTS[:1], None, AT.selection_summary(clips[:5], 24, ["GTA VI"]), NOW) == []
    )  # too few


def test_a_sender_that_stopped_reporting_is_listed_only_when_posts_wait_on_it():
    quiet = AT.build([], [], DESTS[:1], {"state": "held", "issue": None, "waiting": 0}, None, NOW)
    assert quiet == []
    waiting = AT.build([], [], DESTS[:1], {"state": "held", "issue": None, "waiting": 3}, None, NOW)
    assert [e["type"] for e in waiting] == ["Posting route not reporting"] and waiting[0][
        "kind"
    ] == "uncertain"


def test_a_channel_that_needs_action_is_listed_with_its_fix():
    chans = [
        {
            "id": 2,
            "display_name": "streamer_beta",
            "state": "needs_action",
            "detail": "Kick public API livestreams failed: credentials rejected",
            "fix": "Reconnect Kick on the Sources page",
            "fix_link": "#/sources/kick",
        },
        {"id": 3, "display_name": "streamer_alpha", "state": "recording"},
    ]
    out = AT.build([], [], DESTS[:1], None, None, NOW, chans)
    assert [e["type"] for e in out] == ["Channel problem"] and out[0]["action"]["link"] == "#/sources/kick"
    assert out[0]["why"] == "To fix: Reconnect Kick on the Sources page"


def test_a_deliberate_pause_is_an_information_notice_not_a_fault():
    marker = {"reason": "kept off while the new framing check is installed ?t=abc123", "at": 1796700000.0}
    paused = {"status": "ok", "alive": False, "issue": "paused", "owned": ["instagram", "tiktok"],
              "posting": [], "waiting": 2, "paused": marker}
    got = AT.build([], [], DESTS[:1], paused, None, NOW)
    assert [(e["type"], e["kind"]) for e in got] == [("Posting route paused", "info")]
    assert "paused on purpose" in got[0]["what"] and "Instagram and TikTok" in got[0]["what"]
    assert "new framing check" in got[0]["why"] and "abc123" not in got[0]["why"]
    assert got[0]["at"] == 1796700000.0
    # the marker counts only in the sender's own file: another program's file is still "not reporting"
    other = AT.build([], [], DESTS[:1], {**paused, "status": "other", "issue": None}, None, NOW)
    assert other[0]["type"] == "Posting route not reporting"
    # without the marker a stopped sender is still a warning
    silent = AT.build([], [], DESTS[:1], {**paused, "paused": None, "issue": None}, None, NOW)
    assert silent[0]["type"] == "Posting route not reporting" and silent[0]["kind"] == "uncertain"
