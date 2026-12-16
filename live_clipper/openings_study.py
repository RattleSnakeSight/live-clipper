"""The openings study: does a truthful spoken question as the headline hold Instagram viewers better than the
usual headline? Opt-in, off by default, one pre-registered test.

Assignment (before anything is posted): when the study is on and still open, a clip's first final render in
the study language looks for a verified question: a cue of the clip's own original-language subtitles that
ends in a question mark, has 3 to 14 words and at most 70 characters, and starts inside the clip. A clip is
eligible only when it is automatic and never edited by a person, has a known length, shows a usual headline
for at least 2 s, and its question differs from that headline. Its creator moment gets an arm from the study
seed (variant: the question, word for word, is the headline; control: the usual headline). Nothing else
changes: same cut, crop, timing, captions and ending, the same single render, and the headline is read by no
gate (selection, editorial, holds, rights, cadence). Each study render keeps its clip, language, media version
and the SHA-256 of the file; no subtitle text is stored.

Exposure comes from confirmed receipts, imported separately from outcomes (learn study --receipts): an
Instagram post of the study profile with its actual publication time, clip, language, media version and the
digest of the posted file, all matching one study render, published after that render. Pairs are formed from
exposures only, blind to arm: within the same creator, format and local 6-hour band, consecutive unpaired
exposures at most 7 days apart become a pair. Formed pairs are stored and never re-formed, so a late import
cannot reorder them. Only discordant pairs (one of each arm) are analysed. When CAP discordant pairs exist the
study closes for good: no render applies the variant any more, for new or known moments.

Outcome: the Instagram three-second hold from the reading nearest 72 h after the post's own publication (54 to
108 h), variant minus control, in percentage points. Before CAP measured pairs: awaiting, with counts. Then
one sign-flip randomization test of the mean and a 95% bootstrap interval. Success needs all of: mean at least
the +5 point goal, interval above 0, p <= 0.05, and shares and saves per 1,000 views (same reading, at least
100 views) present and not lower on average. Pairs are formed after posting, so the test is conditional on
that pairing (stated in the report). Missing readings are counted, never replaced.
"""

from __future__ import annotations

import hashlib
import re
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from . import winners
from .db import KV

KEY = "learn.study"
CAP = 30
GOAL_PT = 5.0
ALPHA = 0.05
PAIR_DAYS = 7
BAND_H = 6
WINDOW_H = (54.0, 108.0)
TARGET_H = 72.0
SIGN_FLIPS = 99_999
BOOTSTRAP = 9_999
MIN_HEADLINE_S = 2.0
MAX_CUE_START_S = 15.0
QUESTION = re.compile(r"^[A-Z¿][^\[\]<>{}.!?]{2,68}\?$")   # one whole sentence, ending in its only "?"
SENTENCE_END = re.compile(r"[.!?…]['\")\]]*$")


# ---------------------------------------------------------------- settings
def config(db) -> dict:
    c = KV(db, "settings_kv").get(KEY) or {}
    return c if isinstance(c, dict) else {}


def switch(db, on: bool, profile: str = "", language: str = "en") -> dict:
    """Turn the study on (with the Instagram profile label the receipts use) or off. On keeps an existing
    seed; a closed study stays closed; off stops new assignments at once."""
    c = config(db)
    if on:
        if not profile:
            raise ValueError("the study needs the Instagram profile label your receipts use (--profile)")
        if c.get("seed") and (c.get("profile"), c.get("language", "en")) != (profile, language):
            raise ValueError("this study already runs for another profile or language: they cannot change")
        c = {**c, "on": True, "profile": profile, "language": language,
             "seed": c.get("seed") or hashlib.sha256(f"{time.time_ns()}".encode()).hexdigest()[:16]}
    else:
        c = {**c, "on": False}
    KV(db, "settings_kv").set(KEY, c)
    return c


# ---------------------------------------------------------------- before and after the final render
def folder(engine, clip: dict) -> SimpleNamespace:
    """Where the clip's files are, in the shape winners._srt reads (the edit settings carry no clips_dir)."""
    return SimpleNamespace(clips_dir=engine.clip_dir(clip["id"]).parent)


def question(settings, clip: dict, lang: str, where=None) -> tuple[str, float] | None:
    """(the first verified spoken question, its start in seconds), or None. Verified: one whole sentence in
    one cue, starting with a capital in the first 15 s, after a cue that ended a sentence (or a pause), not
    continued by the next cue, 3 to 14 words, and fitting the headline whole in every layout's wrapping."""
    p = winners._srt(where or settings, clip, lang)
    dur = (clip.get("files") or {}).get("duration")
    if p is None or not dur:
        return None
    try:
        cues = winners._parse_srt(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    texts = [" ".join(str(c["text"]).split()) for c in cues]
    for i, (c, text) in enumerate(zip(cues, texts, strict=True)):
        start = float(c["start"])
        if not (QUESTION.match(text) and 3 <= len(text.split()) <= 14 and 0 <= start <= min(MAX_CUE_START_S,
                                                                                        float(dur))):
            continue
        prev_open = i > 0 and not SENTENCE_END.search(texts[i - 1]) and \
            start - float(cues[i - 1]["end"]) < 1.0
        next_on = i + 1 < len(cues) and texts[i + 1][:1].islower() and \
            float(cues[i + 1]["start"]) - float(c["end"]) < 0.5
        if prev_open or next_on or not fits(settings, text):
            continue
        return text, start
    return None


def fits(settings, text: str) -> bool:
    """The headline shows whole (no line dropped) at every wrap width the renders use."""
    from .render import wrap_title
    want = " ".join(text.split())
    return all(" ".join(wrap_title(text, w).split()) == want and max(map(len, text.split())) <= w
               for w in {int(getattr(settings, "title_wrap", 20) or 20), 26})


def why_not(settings, clip: dict, lang: str, usual: str | None, cfg: dict, where=None) -> str | None:
    files = clip.get("files") or {}
    if lang != cfg.get("language", "en") or (clip.get("source_lang") or "") != lang:
        return "not in the study language"
    if (clip.get("trigger") or {}).get("kind") != "chat_spike":
        return "not an automatic clip"
    if ((clip.get("captions") or {}).get(lang) or {}).get("title_edited") or files.get("edit_count") or \
            files.get("editing") or files.get("edit_incomplete"):
        return "edited by a person or an edit is open"
    if not files.get("duration"):
        return "unknown length"
    if not (usual or "").strip() or float(getattr(settings, "title_secs", 2.8) or 0) < MIN_HEADLINE_S:
        return "no usual headline shown for 2 s"
    q = question(settings, clip, lang, where)
    if q is None:
        return "no verified spoken question"
    if " ".join((usual or "").split()).lower() == q[0].lower():
        return "the question is already the headline"
    return None


def arm(seed: str, moment: str) -> str:
    return "variant" if int(hashlib.sha256(f"{seed}:{moment}".encode()).hexdigest(), 16) & 1 else "control"


def before(engine, clip: dict, lang: str, usual: str | None) -> tuple[str | None, dict | None]:
    """(headline to use instead of the usual one, or None; the note for after()). Cheap when off or closed:
    one settings read, nothing written for clips the study never touches."""
    cfg = config(engine.store.db)
    if not cfg.get("on") or cfg.get("closed"):
        return None, None
    where = folder(engine, clip)
    if why_not(engine.settings, clip, lang, usual, cfg, where) is not None:
        return None, None
    found = question(engine.settings, clip, lang, where)
    if found is None:
        return None, None
    moment, creator = winners._moment_of(engine.store, clip["id"])
    known = engine.store.q1("SELECT arm FROM learn_study WHERE moment=?", moment)
    chosen = known["arm"] if known else arm(cfg["seed"], moment)
    note = {"moment": moment, "creator": creator, "clip_id": clip["id"], "language": lang, "arm": chosen,
            "cue_s": found[1], "question_sha": hashlib.sha256(found[0].encode()).hexdigest()[:16],
            "format_id": (clip.get("trigger") or {}).get("format_id") or ""}
    return (found[0] if chosen == "variant" else None), note


def after(store, note: dict | None, path: Path, version: int) -> None:
    """Record a finished study render (blocking file read: call it off the event loop)."""
    if not note:
        return
    with open(path, "rb") as f:
        digest = hashlib.file_digest(f, "sha256").hexdigest()
    now = time.time()
    with store.tx():
        store.x("INSERT OR IGNORE INTO learn_study(moment, creator, arm, format_id, created_at) "
                "VALUES (?,?,?,?,?)", note["moment"], note["creator"], note["arm"], note["format_id"], now)
        store.x("INSERT OR IGNORE INTO learn_study_renders(sha256, moment, clip_id, language, version, arm, "
                "headline, cue_s, created_at) VALUES (?,?,?,?,?,?,?,?,?)", digest, note["moment"],
                note["clip_id"], note["language"], version, note["arm"], note["question_sha"], note["cue_s"],
                now)


# ---------------------------------------------------------------- exposures, pairs, analysis
def exposures(store, cfg: dict) -> list[dict]:
    """Confirmed Instagram posts of the study profile matching one study render on clip, language, media
    version and file digest, published after that render."""
    rows = store.q("SELECT p.id, p.published_at, r.arm, r.moment, s.creator, s.format_id "
                   "FROM learn_posts p JOIN learn_study_renders r ON r.sha256=p.digest "
                   "AND r.clip_id=p.clip_id AND r.language=p.language AND r.version=p.media_version "
                   "JOIN learn_study s ON s.moment=r.moment "
                   "WHERE p.platform='instagram' AND p.account_key=? AND p.published_at>=r.created_at "
                   "ORDER BY p.published_at, p.id", cfg.get("profile") or "")
    for e in rows:
        band = datetime.fromtimestamp(e["published_at"]).hour // BAND_H
        e["stratum"] = (e["creator"], e["format_id"], band)
    return rows


def form_pairs(store, cfg: dict) -> list[dict]:
    """Pair new exposures with unpaired ones (stored, never re-formed) and close the study at CAP discordant
    pairs. Returns every stored pair."""
    have = store.q("SELECT * FROM learn_study_pairs ORDER BY id")
    used = {p["first_post"] for p in have} | {p["second_post"] for p in have}
    used_moments = {m for p in have for m in (p["first_moment"], p["second_moment"])}
    free: dict = {}
    for e in exposures(store, cfg):
        if e["id"] not in used and e["moment"] not in used_moments:
            used_moments.add(e["moment"])
            free.setdefault(e["stratum"], []).append(e)
    discordant = sum(p["discordant"] for p in have)
    with store.tx():
        for seq in free.values():
            for a, b in zip(seq, seq[1:], strict=False):
                if discordant >= CAP:
                    break
                if a.get("paired") or b["published_at"] - a["published_at"] > PAIR_DAYS * 86400:
                    continue
                a["paired"] = b["paired"] = True
                d = int(a["arm"] != b["arm"])
                discordant += d
                store.x("INSERT INTO learn_study_pairs(first_post, second_post, first_moment, second_moment, "
                        "discordant, formed_at) VALUES (?,?,?,?,?,?)", a["id"], b["id"], a["moment"],
                        b["moment"], d, time.time())
        if discordant >= CAP and not cfg.get("closed"):
            KV(store.db, "settings_kv").set(KEY, {**config(store.db), "closed": True})
    return store.q("SELECT * FROM learn_study_pairs ORDER BY id")


def _reading(store, post_id: int, published_at: float, need: tuple) -> dict | None:
    """The reading nearest 72 h after publication (54-108 h) that has every field in `need`."""
    rows = store.q(f"SELECT observed_at, {', '.join(need)} FROM learn_readings WHERE post_id=? AND "
                   "observed_at>=? AND observed_at<=?", post_id, published_at + WINDOW_H[0] * 3600,
                   published_at + WINDOW_H[1] * 3600)
    rows = [r for r in rows if all(r[k] is not None for k in need)]
    target = published_at + TARGET_H * 3600
    return min(rows, key=lambda r: (abs(r["observed_at"] - target), r["observed_at"])) if rows else None


def report(store, form: bool = True) -> dict:
    """The study's state. With form (the default) new exposures are paired first, which may close it."""
    cfg = config(store.db)
    if form and cfg.get("profile"):
        form_pairs(store, cfg)
        cfg = config(store.db)
    pairs = store.q("SELECT * FROM learn_study_pairs ORDER BY id")
    posts = {p["id"]: p for p in store.q("SELECT id, published_at FROM learn_posts")}
    arms = {r["moment"]: r["arm"] for r in store.q("SELECT moment, arm FROM learn_study")}
    found = [p for p in pairs if p["discordant"]][:CAP]
    diffs, guard = [], {"shares": [], "saves": []}
    for p in found:
        v, c = ((p["first_post"], p["second_post"]) if arms[p["first_moment"]] == "variant"
                else (p["second_post"], p["first_post"]))
        hv, hc = (_reading(store, x, posts[x]["published_at"], ("hold_3s",)) for x in (v, c))
        if hv and hc:
            diffs.append((hv["hold_3s"] - hc["hold_3s"]) * 100)
        for k in guard:
            gv, gc = (_reading(store, x, posts[x]["published_at"], ("views", k)) for x in (v, c))
            if gv and gc and gv["views"] >= 100 and gc["views"] >= 100:
                guard[k].append(gv[k] * 1000 / gv["views"] - gc[k] * 1000 / gc["views"])
    renders = store.q1("SELECT COUNT(*) AS n, SUM(arm='variant') AS v FROM learn_study_renders")
    out = {"on": bool(cfg.get("on")), "closed": bool(cfg.get("closed")), "profile": cfg.get("profile"),
           "cap": CAP, "goal_pt": GOAL_PT, "study_renders": renders["n"] or 0,
           "variant_renders": renders["v"] or 0, "pairs_formed": len(pairs), "discordant_pairs": len(found),
           "concordant_pairs": sum(not p["discordant"] for p in pairs), "measured_pairs": len(diffs),
           "missing_primary": len(found) - len(diffs),
           "note": "pairs are formed after posting, blind to arm: the test is conditional on that pairing"}
    if len(diffs) < CAP:
        return {**out, "state": "awaiting", "why": f"{len(diffs)} of {CAP} pairs have a three-second hold "
                f"read 54-108 h after posting"}
    x = np.array(diffs)
    rng = np.random.default_rng(20261215)
    flips = rng.choice((-1.0, 1.0), size=(SIGN_FLIPS, x.size))
    p = (1 + int((np.abs((flips * x).mean(axis=1)) >= abs(x.mean()) - 1e-12).sum())) / (SIGN_FLIPS + 1)
    lo, hi = (float(v) for v in np.percentile(x[rng.integers(0, x.size, size=(BOOTSTRAP, x.size))]
                                               .mean(axis=1), [2.5, 97.5]))
    checks = {k: {"pairs": len(g), "mean_per_1k": round(float(np.mean(g)), 3) if g else None}
              for k, g in guard.items()}
    guards_ok = all(c["mean_per_1k"] is not None and c["mean_per_1k"] >= 0 for c in checks.values())
    mean = float(x.mean())
    return {**out, "state": "decided", "mean_pt": round(mean, 2), "interval_95": [round(lo, 2), round(hi, 2)],
            "p": round(p, 5), "non_deterioration": checks,
            "success": mean >= GOAL_PT and lo > 0 and p <= ALPHA and guards_ok}
