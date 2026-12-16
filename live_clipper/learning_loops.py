"""Learning loops: which properties of our own clips and posts go with better or worse results, measured on
the account's own posts, with matched comparisons and a correction for testing many questions at once.

Each loop is one question about a property we already record (posting hour, clip length, chat spike, layout,
...). For every post we take one reading at a mature age (24 h, else 72 h, else 7 d) and compare it only with
posts of the SAME platform, account, language and age window (a cohort): every outcome is centred on its
cohort's median, so a big account or a viral week does not decide a loop.

Outcomes, each used only where the platform reports it (a missing metric is unknown, never zero):
  views        log(1 + views), the difference read as a multiple of the cohort's typical post
  engagement   (likes + comments + shares [+ saves]) per view
  shares       shares per view
  retention    the cohort's own retention measure: stayed to watch, three-second hold, completion, or average
               percent viewed (first one most of the cohort reports)
  growth       net subscribers or followers per 1,000 views

Evidence: a bucket is compared with the rest only when BOTH sides hold MIN_ARM distinct creator moments (a
moment posted to several accounts counts once) from at least two creators and two days. The test statistic is
the largest bucket-versus-rest difference of means, and its p-value comes from shuffling the buckets inside
each cohort (so picking the best bucket afterwards is already paid for). Exploratory loops (the creator) are
described only. All loop x outcome tests of one snapshot are then corrected together (Benjamini-Hochberg,
FDR_Q); only a corrected result is "supported". Each result says how big the difference is, on how many posts,
its 90% interval, and what it did not control.

Nothing here changes the app: a snapshot is a stored report, and a recorded change is judged at later
snapshots with a hold-or-revert suggestion for a person to act on.
"""

from __future__ import annotations

import hashlib
import json
import math
import statistics
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

import numpy as np

from . import __version__, winners
from .post_metrics import PostData

MATURE = ("24h", "72h", "7d")
EARLY = ("1-2h", "2-4h")
MIN_ARM = 8
MIN_COHORT = 4
MIN_RATE_VIEWS = 100   # per-view rates of posts with fewer views are too noisy to compare
PERMUTATIONS = 999
BOOTSTRAP = 499
FDR_Q = 0.10
OUTCOMES = ("views", "engagement", "shares", "retention", "growth")
RETENTION = ("stayed_rate", "hold_3s", "completion_rate", "avg_view_pct")


# ---------------------------------------------------------------- the loops
def _cut(x, edges, labels):
    if x is None:
        return None
    for edge, label in zip(edges, labels[:-1], strict=True):
        if x < edge:
            return label
    return labels[-1]


def _num(d: dict, key: str):
    v = (d or {}).get(key)
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


@dataclass(frozen=True)
class Loop:
    id: str
    question: str
    bucket: Callable[[dict], str | None]
    primary: str
    lever: str          # what a person would change if the loop is supported
    confound: str       # what the comparison does not control
    exploratory: bool = False   # described only: never corrected, never "supported", never advice


def _title_words(p):
    t = (p["clip"].get("title") or "").strip()
    return len(t.split()) if t else None


LOOPS = (
    Loop("post_hour", "Does the local hour a clip goes public matter?",
         lambda p: _cut(p["hour"], (6, 12, 18), ("night", "morning", "afternoon", "evening")), "views",
         "posting schedule", "the streams live at that hour"),
    Loop("weekday", "Do weekend posts do differently from weekday posts?",
         lambda p: None if p["weekday"] is None else ("weekend" if p["weekday"] >= 5 else "weekday"), "views",
         "posting schedule", "which streams run on weekends"),
    Loop("length", "Does the finished clip's length matter?",
         lambda p: _cut(p["duration"], (20, 35, 50), ("under 20 s", "20-35 s", "35-50 s", "over 50 s")),
         "retention",
         "capture window (before and after the moment)", "longer clips come from longer moments"),
    Loop("opening_question", "Does a clip that opens on a question do better?",
         lambda p: _label(p, "opening_question"), "retention", "trim so the clip starts on the line",
         "questions cluster in talk streams"),
    Loop("opening_reaction", "Does a clip that opens on a spoken reaction do better?",
         lambda p: _label(p, "opening_reaction"), "retention", "trim so the clip starts on the reaction",
         "reactions follow bigger moments"),
    Loop("speech_rate", "Does how fast people talk in the clip matter?",
         lambda p: _cut(_speech_rate(p), (1.5, 2.8), ("slow", "normal", "fast")),
         "retention", "which talk moments are kept", "talk streams differ by creator"),
    Loop("spike_strength", "Do bigger chat spikes (the detector's spike ratio) make better posts?",
         lambda p: _cut(_num(p["trigger"], "score"), (3.0, 8.0), ("small spike", "clear spike", "big spike")),
         "views", "chat spike threshold and ranking", "big spikes happen in big streams"),
    Loop("chatters", "Do moments with more distinct chatters make better posts?",
         lambda p: _cut(_num(p["trigger"], "unique_users"), (25, 60), ("few chatters", "some", "many")),
         "views", "minimum chatters for a moment", "audience size of the stream"),
    Loop("chat_reaction_share",
         "Do moments where more of the chat is reacting (not just more chat) do better?",
         lambda p: _cut(_sig(p, "chat", "reaction_share"), (0.25, 0.5), ("few reacting", "some", "most")),
         "views", "reaction share weight in moment selection",
         "reaction-heavy chats belong to some creators"),
    Loop("static_share", "Do clips with more static picture (frozen or unchanged screen) do worse?",
         lambda p: _cut(_sig(p, "visual", "static_ratio"), (0.1, 0.35),
                        ("lively", "some static", "mostly static")),
         "retention", "skip or trim static stretches", "static scenes are menus, pauses or talk"),
    Loop("gameplay_share", "Does the share of gameplay on screen matter?",
         lambda p: _cut(_sig(p, "visual", "gameplay_ratio"), (0.4, 0.8),
                        ("little gameplay", "mixed", "mostly gameplay")),
         "retention", "framing and what counts as a gameplay moment", "gameplay share follows the format"),
    Loop("stream_phase",
         "Does it matter how long the app had been recording the stream when the moment came?",
         lambda p: _cut(_sig(p, None, "since_capture_start_s"), (1800, 7200),
                        ("first 30 min", "30 min-2 h", "after 2 h")), "views", "when to watch a stream",
         "recording start is not the stream's start; long streams are a few creators"),
    Loop("moment_position", "Does it matter how far into the clip the detected moment (its action time, not "
         "the chat peak) lands?",
         lambda p: _cut(_payoff(p), (5, 12), ("early (under 5 s)", "5-12 s", "late (over 12 s)")),
         "retention", "seconds kept before the moment", "the action time is an estimate; how fast the "
         "moment builds"),
    Loop("chat_lag", "Does a long gap between the action and the chat peak go with weaker clips?",
         lambda p: _cut(_hours(_num(p["trigger"], "peak_at"), p["clip"].get("action_time"), seconds=True),
                        (8, 20), ("peak under 8 s", "8-20 s", "over 20 s")), "retention",
         "capture window after the moment", "slow chat on some sources"),
    Loop("creator", "Do some creators' clips do better on these accounts? (exploratory: described only)",
         lambda p: p["creator_bucket"], "views", "which channels are watched or favoured",
         "creators differ in moments, hours and formats", exploratory=True),
    Loop("format", "Does the stream's format or game matter?",
         lambda p: (p["trigger"].get("format_id") or None), "views", "which formats are clipped or posted",
         "formats belong to a few creators"),
    Loop("layout", "Does the posted video's layout (fill, fit, split, talk) matter?",
         lambda p: (p["final"].get("mode") or None), "retention", "default layout per format",
         "layouts follow formats"),
    Loop("translated", "Do translated clips do as well as clips in their original language?",
         lambda p: (("original" if p["language"] == p["clip"].get("source_lang") else "translated")
                    if p["clip"].get("source_lang") and p["language"] else None), "views",
         "which languages are posted to which account", "translated clips are a subset of creators"),
    Loop("title_length", "Does title length matter?",
         lambda p: _cut(_title_words(p), (5, 9), ("short title", "medium title", "long title")), "views",
         "title template", "titles come from the moment's chat"),
    Loop("title_punctuation", "Do titles with a question or exclamation mark do better?",
         lambda p: (("? or !" if any(c in p["clip"]["title"] for c in "?!") else "plain")
                    if p["clip"].get("title") else None), "views", "title template",
         "punctuated titles come from excited chat"),
    Loop("post_lag", "Does posting sooner after the moment help?",
         lambda p: _cut(_hours(p["published_at"], p["clip"].get("action_time")), (1, 3, 12),
                        ("under 1 h", "1-3 h", "3-12 h", "over 12 h")), "views", "posting cadence and queue",
         "queues back up on busy days"),
    Loop("cross_post", "Does a moment that did well on another account also do well here?",
         lambda p: p["elsewhere"], "views", "post a moment more widely once it works somewhere",
         "the same moment is not always posted everywhere", exploratory=True),
    Loop("edited", "Do clips a person edited do better than automatic ones?",
         lambda p: ("edited" if _edited(p["clip"]) else "automatic"), "views", "time spent editing",
         "people edit the clips they already like"),
    Loop("trigger_kind", "Does what started the clip (chat spike, manual, other) matter?",
         lambda p: (p["trigger"].get("kind") or None), "views", "which triggers may post automatically",
         "manual clips are chosen by a person"),
    Loop("onset", "Do sudden chat reactions do better than slow builds?",
         lambda p: _cut(_num(p["trigger"], "onset_score"), (1.5, 3.0), ("slow build", "quick", "sudden")),
         "views", "onset weight in the detector", "sudden reactions are often big moments"),
    Loop("cadence", "Does the gap since the account's previous post matter?",
         lambda p: _cut(p["gap_h"], (1, 3, 8), ("under 1 h", "1-3 h", "3-8 h", "over 8 h")), "views",
         "spacing between posts", "gaps are longer at night"),
    Loop("detect_delay", "Does a late chat signal (long delay) hurt the clip?",
         lambda p: _cut(_num(p["trigger"], "delay"), (5, 15), ("prompt", "late", "very late")), "retention",
         "capture window and chat delay", "delays come from some sources"),
    Loop("facecam", "Do posted videos that show the streamer's camera do better?",
         lambda p: None if p["camera"] is None else ("camera shown" if p["camera"] else "no camera"),
         "retention", "camera placement in layouts", "camera streams are mostly talk"),
    Loop("early_signal", "Does a weak or strong first hours reading predict the mature result?",
         lambda p: p["early_bucket"], "views", "decide early what to repost or stop promoting",
         "early counts depend on the hour posted"),
    Loop("rerendered", "Do clips that were re-rendered (layout repair, new version) do differently?",
         lambda p: None if not p["posted_version"] else ("re-rendered" if p["posted_version"] > 1
                                                         else "first render"),
         "retention", "when to repair or re-render", "repairs target clips that had problems"),
    Loop("after_weak_post", "Does a post that follows a weak post on the same account do worse?",
         lambda p: p["after_weak"], "views", "spacing or skipping after a weak post",
         "weak runs can come from a slow day"),
)


def _label(p, name):
    v = (p["features"] or {}).get(name)
    return None if v is None else ("yes" if v else "no")


def _payoff(p):
    return (p["features"] or {}).get("payoff_at_s")


def _hours(a, b, seconds=False):
    return (a - b) / (1 if seconds else 3600) if a and b and a >= b else None


def _edited(clip):
    return bool(clip["files"].get("editing")) or bool(set(clip.get("overrides") or {}) - {"window"})


# ---------------------------------------------------------------- posts with their outcomes
def _outcomes(rd: dict) -> dict:
    views = rd.get("views")
    out = {"views": math.log1p(views) if views is not None else None}
    v = views if views is not None and views >= MIN_RATE_VIEWS else None
    parts = [x for x in (rd.get(k) for k in ("likes", "comments", "shares")) if x is not None]
    out["engagement"] = (sum(parts) + (rd.get("saves") or 0)) / v if v and len(parts) == 3 else None
    out["shares"] = rd["shares"] / v if v and rd.get("shares") is not None else None
    for k in RETENTION:
        x = rd.get(k)
        out[k] = None if x is None else x / (100 if k == "avg_view_pct" else 1)
    net = rd.get("subs_net") if rd.get("subs_net") is not None else rd.get("followers_gained")
    out["growth"] = net * 1000 / v if v and net is not None else None
    return out


def posts(store, settings=None, coverage: dict | None = None) -> list[dict]:
    """One row per post with its mature reading, cohort, outcomes and the facts the loops bucket on. With
    `coverage`, also fills in how many known posts could not be used and why."""
    data = PostData(store)
    timeline = data.timeline()
    anc = {k: v for k, v in timeline.items() if v["clip_id"] is not None}
    by_post: dict = {}
    for rd in data.post_readings(anc):
        by_post.setdefault((rd["kind"], rd["ref_id"]), []).append(rd)
    rows = []
    for key, rds in by_post.items():
        a = anc[key]
        windows = _by_window(rds)
        mature = next((w for w in reversed(MATURE) if w in windows), None)
        clip = store.clip(a["clip_id"])
        if mature is None or clip is None or a["published_at"] is None:
            continue
        moment, creator = winners._moment_of(store, a["clip_id"])
        local = datetime.fromtimestamp(a["published_at"])     # the machine's local time: the owner's day
        outcomes, raw = _window_outcomes(windows[mature])
        early_views = next((rd["views"] for w in EARLY for rd in windows.get(w, [])
                            if rd.get("views") is not None), None)
        final, version = _final(clip, a), _posted_version(clip, a)
        current = _current(clip, version, a["language"])
        rows.append({"key": key, "clip_id": a["clip_id"], "moment": moment, "creator": creator,
                     "platform": a["platform"], "account": a["account"], "language": a["language"],
                     "window": mature, "cohort": (a["platform"], a["account"], a["language"], mature),
                     "published_at": a["published_at"],
                     "day": time.strftime("%Y-%m-%d", time.gmtime(a["published_at"])),
                     "hour": local.hour, "weekday": local.weekday(),
                     "clip": clip, "trigger": clip.get("trigger") or {}, "final": final,
                     "posted_version": version, "version_current": current,
                     "duration": _num(clip.get("files") or {}, "duration") if current else None,
                     "camera": _camera(clip, final),
                     "features": _features(store, settings, clip, final, current),
                     "raw": raw, "outcomes": outcomes, "early_views": early_views,
                     "editorial": winners.quality(store, a["clip_id"])})
    used = [r for r in rows if r["editorial"] != "rejected"]
    _context(used, timeline, by_post)
    if coverage is not None:
        coverage.update(_coverage(timeline, by_post, rows, used))
    return used


def _coverage(timeline: dict, readings: dict, rows: list[dict], used: list[dict]) -> dict:
    """What the snapshot could not see: counted, never silently dropped."""
    with_clip = [k for k, a in timeline.items() if a["clip_id"] is not None]
    return {
        "known_posts": len(timeline), "without_clip": len(timeline) - len(with_clip),
        "without_public_time": sum(a["published_at"] is None for a in timeline.values()),
        "without_any_reading": sum(k not in readings for k in with_clip),
        "no_comparable_window_reading": sum(k in readings for k in with_clip) - len(rows),
        "editorially_rejected": len(rows) - len(used), "compared": len(used),
        "without_content_descriptor": sum(r["features"] is None and r["version_current"] for r in used),
        "posted_version_not_current": sum(not r["version_current"] for r in used),
        "outcome_measured": {o: len(_centre(used, o)) for o in OUTCOMES},
        "loop_known": {lp.id: sum(lp.bucket(r) is not None for r in used) for lp in LOOPS},
    }


def next_actions(coverage: dict, results: list[dict]) -> list[str]:
    """Distinct things to do next, most useful first: fix what blocks the loops, then try supported advice."""
    c, out = coverage, []
    if c.get("without_any_reading"):
        out.append(f"Import readings for {c['without_any_reading']} published post(s) that have none yet.")
    if c.get("no_comparable_window_reading"):
        out.append(f"{c['no_comparable_window_reading']} post(s) have numbers but none taken 24 h, 72 h or "
                   "7 d after publishing (read too early, or only long after): look for snapshots from those "
                   "ages, for example earlier exports; a reading of an old post today is not comparable.")
    if c.get("without_public_time"):
        out.append(f"Add the publication time of {c['without_public_time']} post(s): without it they have "
                   "no age and block the cadence and weak-previous loops on their accounts.")
    if c.get("without_clip"):
        out.append(f"Match {c['without_clip']} imported post(s) to their clip (clip_id) so they can be "
                   "compared.")
    if c.get("posted_version_not_current"):
        out.append(f"{c['posted_version_not_current']} post(s) were posted from an older or unknown "
                   "render: length and loops read from the current files leave them out; layout, camera and "
                   "the facts kept with a render still count where that exact render's record exists.")
    if c.get("without_content_descriptor"):
        out.append(f"{c['without_content_descriptor']} compared clip(s) have no content descriptor "
                   "(subtitles gone): the opening loops cannot use them; keeping descriptors when a clip is "
                   "made would fix this for new clips.")
    out += [r["advice"] for r in sorted((r for r in results if r["state"] == "supported"),
                                         key=lambda r: (not r["primary"], r["q"]))]
    close = sorted({r["loop"] for r in results if r["state"] == "insufficient" and r["primary"]
                    and r["posts"] >= MIN_ARM})
    if close:
        out.append("Closest to a verdict once more posts are measured: " + ", ".join(close) + ".")
    return out


def _by_window(rds: list[dict]) -> dict:
    """{window: [its readings, closest to the window's middle first]}."""
    out: dict = {}
    for rd in rds:
        w = winners.window_of(rd["age_h"])
        if w:
            out.setdefault(w, []).append(rd)
    for w, xs in out.items():
        xs.sort(key=lambda rd: (abs(rd["age_h"] - _mid(w)), -rd["observed_at"]))
    return out


def _window_outcomes(rds: list[dict]) -> tuple[dict, dict]:
    """(outcomes, raw counts) of one window: each outcome from the reading nearest the window's middle that
    measures it, numerator and denominator always from that same row, so a sparse later list never hides a
    fuller reading."""
    out: dict = {}
    for rd in rds:
        for k, v in _outcomes(rd).items():
            if v is not None and out.get(k) is None:
                out[k] = v
    first = next((rd for rd in rds if rd.get("views") is not None), rds[0])
    return out, {m: first.get(m) for m in ("views", "likes", "comments", "shares")}


def _mid(w):
    _, lo, hi = next(x for x in winners.WINDOWS if x[0] == w)
    return (lo + hi) / 2


def _final(clip: dict, a: dict) -> dict:
    """The layout record of exactly the video that was posted (its language and media version); empty when
    that version is unknown or not recorded, so a later render never speaks for an earlier post."""
    by_version = ((clip.get("files") or {}).get("final_layout") or {}).get(a["language"]) or {}
    snap = by_version.get(str(a.get("media_version"))) if isinstance(by_version, dict) else None
    return snap if isinstance(snap, dict) and a.get("media_version") else {}


def _posted_version(clip: dict, a: dict) -> int | None:
    v = a.get("media_version")
    return int(v) if isinstance(v, int) and v > 0 else None


def _current(clip: dict, version: int | None, lang: str) -> bool:
    """The clip's current files describe the posted video: the same version for that language. The app keeps
    {language: version}; an older scalar applies to every language; no record at all means never re-rendered
    (1); a record without this language, or an unreadable one, is unknown (False)."""
    fv = (clip.get("files") or {}).get("final_version")
    if isinstance(fv, dict):
        fv = fv.get(lang)
    elif fv is None:
        fv = 1
    try:
        return version is not None and fv is not None and int(fv) == version
    except (TypeError, ValueError):
        return False


def _sig(p, group, key):
    sig = (p["trigger"].get("editorial") or {}).get("signals") or {}
    return _num(sig.get(group) if group else sig, key)


def _speech_rate(p):
    f = (p["features"] or {}).get("words_per_s")
    if f is not None:
        return f
    words, dur = _sig(p, "speech", "words"), _sig(p, None, "duration_s")
    return words / dur if words is not None and dur else None


def _camera(clip: dict, final: dict):
    """True or False when the exact posted layout records the camera, else None (never the current
    layout's guess)."""
    for k in ("camera", "facecam"):
        if final.get(k) is not None:
            return bool(final[k])
    return None


def _features(store, settings, clip, final: dict, current: bool) -> dict | None:
    """The facts kept with the posted render, else (only when the clip's files are that render) the stored
    descriptor or one read now from its subtitles (nothing is written), else None."""
    if isinstance(final.get("facts"), dict):
        return final["facts"]
    if not current:
        return None
    d = winners.descriptor(store, clip["id"])
    if d:
        return d.get("features") or {}
    if settings is None:
        return None
    try:
        return winners.features(settings, clip)[0]
    except (OSError, ValueError, TypeError, KeyError):
        return None


def _pct(values, q):
    return float(np.percentile(values, q)) if values else None


def _context(rows: list[dict], timeline: dict, readings: dict) -> None:
    """Facts that need other posts: creator groups, cadence and the weak-previous flag (from every published
    post of the account, measured or not, using only readings taken before this post went public), early
    buckets, and how the same moment did on other accounts."""
    moments_of: dict = {}
    for r in rows:
        moments_of.setdefault(r["creator"], set()).add(r["moment"])
    for r in rows:
        r["creator_bucket"] = r["creator"] if len(moments_of[r["creator"]]) >= MIN_ARM else "other creators"
    by_account: dict = {}
    for a in timeline.values():
        by_account.setdefault((a["platform"], a["account"]), []).append(a)
    for r in rows:
        r["gap_h"], r["after_weak"] = _previous(r, by_account[(r["platform"], r["account"])], readings)
    early: dict = {}
    for r in rows:
        if r["early_views"] is not None:
            early.setdefault(r["cohort"], []).append(r["early_views"])
    for r in rows:
        group = early.get(r["cohort"], [])
        r["early_bucket"] = None
        if r["early_views"] is not None and len(group) >= MIN_COHORT:
            lo, hi = _pct(group, 33), _pct(group, 67)
            r["early_bucket"] = ("slow start" if r["early_views"] < lo else
                                 "fast start" if r["early_views"] > hi else "normal start")
    centred = _centre(rows, "views")
    by_moment: dict = {}
    for r in rows:
        if id(r) in centred:
            by_moment.setdefault(r["moment"], []).append(r)
    for r in rows:
        others = [centred[id(o)] for o in by_moment.get(r["moment"], [])
                  if (o["platform"], o["account"]) != (r["platform"], r["account"])]
        r["elsewhere"] = None if not others else ("did well elsewhere" if statistics.median(others) > 0
                                                  else "did not do well elsewhere")


def _previous(r: dict, account: list[dict], readings: dict):
    """(hours since the account's previous post, "after a weak post" | "after a normal post"), each None when
    it cannot be known without guessing: a post of the account with an unknown publication time may fall in
    between, or the previous post had no reading before this one went public."""
    t = r["published_at"]
    if any(a["published_at"] is None and (a.get("created_at") or 0) <= t for a in account):
        return None, None
    before = sorted((a for a in account if a["published_at"] is not None and a["published_at"] < t),
                    key=lambda a: a["published_at"])
    if not before:
        return None, None
    prev = before[-1]
    gap = (t - prev["published_at"]) / 3600

    def seen(a):    # the latest reading of a post taken before r went public, with its window
        rds = [rd for rd in readings.get((a["kind"], a["ref_id"]), [])
               if rd["observed_at"] < t and rd.get("views") is not None and winners.window_of(rd["age_h"])]
        return max(rds, key=lambda rd: rd["observed_at"]) if rds else None

    mine = seen(prev)
    if mine is None:
        return gap, None
    w = winners.window_of(mine["age_h"])
    peers = [x["views"] for x in (seen(a) for a in before[:-1] if a["language"] == prev["language"])
             if x is not None and winners.window_of(x["age_h"]) == w]
    if len(peers) < MIN_COHORT:
        return gap, None
    return gap, ("after a weak post" if mine["views"] <= _pct(peers, 25) else "after a normal post")


def _value(r, outcome, field):
    return r["outcomes"].get(field if outcome == "retention" else outcome)


def _centre(rows: list[dict], outcome: str) -> dict:
    """{id(row): outcome minus its cohort median} for rows whose cohort has MIN_COHORT values."""
    out = {}
    cohorts: dict = {}
    for r in rows:
        cohorts.setdefault(r["cohort"], []).append(r)
    for group in cohorts.values():
        field = None
        if outcome == "retention":
            have = [k for k in RETENTION
                    if sum(g["outcomes"].get(k) is not None for g in group) * 2 >= len(group)]
            field = have[0] if have else None
            if field is None:
                continue
        vals = [(g, _value(g, outcome, field)) for g in group]
        vals = [(g, v) for g, v in vals if v is not None]
        if len(vals) < MIN_COHORT:
            continue
        med = statistics.median(v for _, v in vals)
        out.update({id(g): v - med for g, v in vals})
    return out


# ---------------------------------------------------------------- one loop x outcome test
def strata(rows: list[dict]) -> dict:
    """{"platform account": posts} with one post per creator moment (its earliest on that account), so every
    unit of a test is independent: a moment never counts twice, and accounts are never pooled."""
    out: dict = {}
    for r in sorted(rows, key=lambda x: (x["published_at"], x["key"])):
        group = out.setdefault(f"{r['platform']} {r['account']}", {})
        group.setdefault(r["moment"], r)
    return {k: list(v.values()) for k, v in sorted(out.items())}


def _spread(rows: list[dict]) -> dict:
    return {"posts": len(rows), "moments": len({r["moment"] for r in rows}),
            "creators": len({r["creator"] for r in rows}), "days": len({r["day"] for r in rows})}


def _diverse(c: dict, creators: int) -> bool:
    return c["moments"] >= MIN_ARM and c["creators"] >= creators and c["days"] >= 2


def _stat(values, labels, arms):
    best = 0.0
    for a in arms:
        m = labels == a
        best = max(best, abs(values[m].mean() - values[~m].mean()))
    return best


def test(rows: list[dict], loop: Loop, outcome: str, seed: int) -> dict:
    centred = _centre(rows, outcome)
    use = [(r, loop.bucket(r)) for r in rows if id(r) in centred]
    use = [(r, b) for r, b in use if b is not None]
    counts = {b: _spread([r for r, x in use if x == b]) for b in dict.fromkeys(x for _, x in use)}
    n = len(use)
    need_creators = 1 if loop.exploratory else 2   # one creator's own arm is the point of that loop
    arms = [b for b, c in counts.items() if _diverse(c, need_creators)
            and _diverse(_spread([r for r, x in use if x != b]), 2)]
    buckets = {b: counts[b] for b in sorted(counts)}
    base = {"loop": loop.id, "outcome": outcome, "primary": outcome == loop.primary, "posts": n,
            "moments": len({r["moment"] for r, _ in use}), "buckets": buckets,
            "exploratory": loop.exploratory}
    if len(counts) < 2 or not arms:
        short = {b: ", ".join(x for x in (
            f"{MIN_ARM - c['moments']} more moments" if c["moments"] < MIN_ARM else "",
            "a second creator" if c["creators"] < need_creators else "",
            "a second day" if c["days"] < 2 else "") if x) or "a more varied rest to compare with"
            for b, c in counts.items()}
        return {**base, "state": "insufficient",
                "why": f"no bucket has {MIN_ARM} distinct moments from {need_creators} creator(s) on 2 days "
                       "against as many outside it" + (f"; still needed: {short}" if short
                                                       else "; no posts with this data")}
    values = np.array([centred[id(r)] for r, _ in use])
    labels = np.array([b for _, b in use], dtype=object)
    cohorts = [r["cohort"] for r, _ in use]
    groups = [np.array([i for i, c in enumerate(cohorts) if c == k]) for k in dict.fromkeys(cohorts)]
    observed = _stat(values, labels, arms)
    rng = np.random.default_rng(seed)
    hits = 0
    shuffled = labels.copy()
    for _ in range(PERMUTATIONS):
        for g in groups:
            shuffled[g] = labels[rng.permutation(g)]
        hits += _stat(values, shuffled, arms) >= observed - 1e-12
    raw = np.array([r["raw"]["views"] if r["raw"]["views"] is not None else np.nan for r, _ in use], float)
    for a in arms:
        m = labels == a
        buckets[a]["mean"] = round(float(values[m].mean()), 4)
        buckets[a]["median_views"] = _median(raw[m])
    diffs = {a: float(values[labels == a].mean() - values[labels != a].mean()) for a in arms}
    top = max(arms, key=lambda a: abs(diffs[a]))
    boot = []
    for _ in range(BOOTSTRAP):
        idx = np.concatenate([rng.choice(g, len(g)) for g in groups])
        v, lab = values[idx], labels[idx]
        if (lab == top).any() and (lab != top).any():
            boot.append(v[lab == top].mean() - v[lab != top].mean())
    lo, hi = np.percentile(boot, [5, 95]) if boot else (None, None)
    return {**base, "state": "tested", "p": (hits + 1) / (PERMUTATIONS + 1), "bucket": top,
            "rest_median_views": _median(raw[labels != top]),
            "difference": round(diffs[top], 4), "interval_90": [_r(lo), _r(hi)],
            "effect": _effect(outcome, diffs[top], lo, hi)}


def _median(x):
    x = x[~np.isnan(x)]
    return round(float(np.median(x)), 1) if x.size else None


def _r(x):
    return None if x is None else round(float(x), 4)


def _times(x) -> str:
    return f"{math.exp(x):.2f}x"


def _effect(outcome, d, lo, hi) -> str:
    if outcome == "views":
        return (f"about {_times(d)} a typical comparable post's views, measured on log(1 + views) "
                f"(90% interval {_times(lo)} to {_times(hi)})")
    unit = {"growth": " per 1,000 views", "retention": " (share of viewers)"}.get(outcome, " per view")
    return f"{d:+.4f}{unit} against comparable posts (90% interval {lo:+.4f} to {hi:+.4f})"


# ---------------------------------------------------------------- snapshot
def _bh(results: list[dict]) -> None:
    for r in results:
        if r["state"] == "tested" and r.get("exploratory"):
            r["state"] = "exploratory"
    tested = sorted((r for r in results if r["state"] == "tested"), key=lambda r: r["p"])
    m = len(tested)
    q_prev = 1.0
    for i, r in reversed(list(enumerate(tested, 1))):
        q_prev = min(q_prev, r["p"] * m / i)
        r["q"] = round(q_prev, 4)
    for r in tested:
        r["state"] = "supported" if r["q"] <= FDR_Q else "no clear difference"


def _advice(loop: Loop, r: dict) -> str:
    better = r["difference"] > 0
    arm = r["buckets"][r["bucket"]]
    return (f"On {r['stratum']}: '{r['bucket']}' went with {'better' if better else 'worse'} {r['outcome']} "
            f"({loop.lever}): {r['effect']}; median views {arm.get('median_views')} against "
            f"{r.get('rest_median_views')} for the rest; {arm['moments']} of {r['moments']} moments, "
            f"corrected q {r['q']}. An association on this account only, not a rule for others. Not "
            f"controlled: {loop.confound}. To act on it, record it as a change and judge it at later "
            "snapshots.")


def fingerprint(rows: list[dict]) -> str:
    """Changes when any reading, outcome or loop bucket changes."""
    raw = json.dumps(sorted([list(r["key"]), r["window"], r["raw"], r["outcomes"],
                             [lp.bucket(r) for lp in LOOPS]] for r in rows), sort_keys=True, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def snapshot(store, settings=None, save: bool = True) -> dict:
    """Run every loop on every outcome, correct for multiple tests, and (with save) store the report."""
    coverage: dict = {}
    rows = posts(store, settings, coverage)
    fp = fingerprint(rows)
    results = []
    for stratum, srows in strata(rows).items():
        for loop in LOOPS:
            for outcome in OUTCOMES:
                key = f"{fp}:{stratum}:{loop.id}:{outcome}"
                seed = int(hashlib.sha256(key.encode()).hexdigest()[:8], 16)
                results.append({**test(srows, loop, outcome, seed), "stratum": stratum})
    _bh(results)
    by = {lp.id: lp for lp in LOOPS}
    for r in results:
        r["question"] = by[r["loop"]].question
        if r["state"] == "supported":
            r["advice"] = _advice(by[r["loop"]], r)
    report = {"at": time.time(), "version": __version__, "fingerprint": fp, "posts": len(rows),
              "strata": {k: len(v) for k, v in strata(rows).items()},
              "cohorts": len({r["cohort"] for r in rows}), "creators": len({r["creator"] for r in rows}),
              "tests": sum(r["state"] in ("supported", "no clear difference") for r in results),
              "fdr_q": FDR_Q, "coverage": coverage, "next_actions": next_actions(coverage, results),
              "results": results, "changes": judge_changes(store, rows)}
    if save:
        with store.tx():
            report["id"] = store.x("INSERT INTO learn_snapshots(at, fingerprint, version, report) "
                                   "VALUES (?,?,?,?)", report["at"], fp, __version__,
                                   json.dumps(report, default=str))
    return report


# ---------------------------------------------------------------- recorded changes
def record_change(store, loop_id: str, what: str, started_at: float | None = None) -> int:
    if loop_id not in {lp.id for lp in LOOPS}:
        raise ValueError(f"unknown loop {loop_id!r}")
    last = store.q1("SELECT id FROM learn_snapshots ORDER BY id DESC LIMIT 1")
    with store.tx():
        return store.x("INSERT INTO learn_changes(loop_id, what, started_at, baseline_snapshot, created_at) "
                       "VALUES (?,?,?,?,?)", loop_id, what, started_at or time.time(),
                       last["id"] if last else None, time.time())


def judge_changes(store, rows: list[dict]) -> list[dict]:
    """Each recorded change: posts after it against posts before it in the same cohorts, on its loop's primary
    outcome only (an unmeasured primary is "too early", never replaced by another outcome). The changes of one
    snapshot are corrected together like the loops. An association in time, not proof the change caused it;
    the suggestion (hold, revert, keep collecting) is for a person."""
    by = {lp.id: lp for lp in LOOPS}
    out = []
    for ch in store.q("SELECT * FROM learn_changes ORDER BY id"):
        loop = by.get(ch["loop_id"])
        if loop is None:
            continue
        timed = Loop(f"change {ch['id']}", ch["what"], lambda p, t=ch["started_at"]: "after" if
                     p["published_at"] >= t else "before", loop.primary, loop.lever,
                     "everything else that changed over the same days")
        for stratum, srows in strata(rows).items():
            r = test(srows, timed, loop.primary, seed=ch["id"])
            better = r["state"] == "tested" and (r["bucket"] == "after") == (r["difference"] > 0)
            out.append({"change": ch["id"], "loop": loop.id, "what": ch["what"],
                        "started_at": ch["started_at"], "stratum": stratum, "outcome": loop.primary,
                        "state": r["state"], "p": r.get("p"), "after_better": better,
                        "difference": r.get("difference"), "effect": r.get("effect"), "why": r.get("why"),
                        "posts_after": r["buckets"].get("after", {}).get("posts", 0),
                        "posts_before": r["buckets"].get("before", {}).get("posts", 0)})
    _bh(out)
    for c in out:
        if c["state"] == "supported":
            c["verdict"] = "followed by better results" if c["after_better"] else "followed by worse results"
            c["suggestion"] = "hold" if c["after_better"] else "revert"
        elif c["state"] == "no clear difference":
            c["verdict"], c["suggestion"] = "no clear difference yet", "keep collecting"
        else:
            c["verdict"], c["suggestion"] = "too early", "keep collecting"
        c.pop("exploratory", None)
    return out


# ---------------------------------------------------------------- plain text
def render(report: dict) -> str:
    """The snapshot as plain text for the command line: coverage, next actions, findings, changes."""
    c = report.get("coverage") or {}
    lines = [f"Learning snapshot {report.get('id', '(not saved)')}: {report['posts']} compared post(s) on "
             f"{len(report.get('strata') or {})} account(s), {report['tests']} test(s), corrected at "
             f"q {report['fdr_q']} (data {report['fingerprint']}).",
             f"Known posts {c.get('known_posts', 0)}: without a reading {c.get('without_any_reading', 0)}, "
             f"none at 24 h/72 h/7 d {c.get('no_comparable_window_reading', 0)}, without a publication time "
             f"{c.get('without_public_time', 0)}, without a clip {c.get('without_clip', 0)}, editorially "
             f"rejected {c.get('editorially_rejected', 0)}."]
    lines += ["", "Next:"] + [f"- {a}" for a in report.get("next_actions") or ["nothing to do yet"]]
    found = [r for r in report["results"] if r["state"] in ("supported", "exploratory")]
    lines += ["", "Findings (associations on one account each, not causes):"]
    lines += [f"- {r['advice']}" if r["state"] == "supported" else
              f"- (described only) {r['stratum']}, {r['loop']}, {r['outcome']}: '{r['bucket']}' "
              f"{r['effect']}" for r in found] or ["- none supported yet"]
    if report.get("changes"):
        lines += ["", "Recorded changes:"]
        lines += [f"- #{x['change']} {x['what']} ({x['loop']}, {x['stratum']}, {x['outcome']}): "
                  f"{x['verdict']}; suggestion: {x['suggestion']}" for x in report["changes"]]
    return "\n".join(lines)
