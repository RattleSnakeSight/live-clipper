"""Routing a new capture to the game format its live category names (on unless the user turned it off; future
captures only).

With routing on (the setting KEY: {"on", "ids"}, saved and read as one value; a fresh install starts on with
every built-in game format) and no format locked on the channel, each new capture is routed by the official
live category: exactly one of the chosen formats must match it.
Anything unclear is held for a person with its reason, never judged by the default format: no category, a
category that could not be checked, no format chosen, a match only with a format that is not chosen, several
matches, or a stream title naming another chosen game. A format saved on a channel wins only when the
channel locks it (settings.format_locked: a per-channel exception); otherwise every channel follows its live
category, also when the streamer switches mid-stream. The decision is stamped on the clip at capture
(trigger.routing) and never worked out again later; routing off changes nothing.
"""
from __future__ import annotations

import re

KEY = "formats.routing"  # {"on": bool, "ids": [...]} in one row: a save never leaves a half-changed choice
GAMES = ("gta-vi", "fortnite", "marvel-rivals", "rainbow-six-siege", "league-of-legends",
         "just-chatting")  # routable formats
HELD = "unrouted"  # the neutral built-in format of a held capture: no game words, titles or hashtags
DEFAULT_IDS = GAMES  # a fresh install: every built-in format (League stays review-only by its own gate)


def read(db) -> tuple[bool, list[str]]:
    """The routing choice as one snapshot: (on, chosen ids). Never saved (a fresh install): on, with every
    built-in format, so every channel follows its live content. A saved choice, also "off", is the user's and
    is kept; anything malformed reads as off."""
    import json

    row = db.execute("SELECT value_json FROM settings_kv WHERE key=?", (KEY,)).fetchone()
    if row is None:
        return True, list(DEFAULT_IDS)
    try:
        v = json.loads(row[0]) if row else {}
    except ValueError:
        v = {}
    ids = [i for i in (v.get("ids") or []) if i in GAMES] if isinstance(v, dict) else []
    return bool(isinstance(v, dict) and v.get("on") is True and ids), ids


def write(db, on: bool, ids: list[str], now: float) -> None:
    """Save the choice in one statement. Turning it on needs at least one game (ValueError otherwise)."""
    import json

    ids = sorted({i for i in ids if i in GAMES})
    if on and not ids:
        raise ValueError("tick at least one game before turning this on")
    db.execute("INSERT OR REPLACE INTO settings_kv VALUES (?, ?, ?)",
               (KEY, json.dumps({"on": bool(on), "ids": ids}), now))


def _matches(regex: str | None, text: str) -> bool:
    try:
        return bool(regex and text and re.search(regex, text))
    except re.error:
        return False


def decide(on: bool, chosen: list[str], channel_format: str | None, topic: dict, unverified: str,
           formats: dict[str, dict], *, now: float, category_trusted: bool = True) -> dict | None:
    """The routing stamp for a new capture: None when routing is off (today's behaviour); {"by": "channel",
    "format_id"} for a channel's own format; {"by": "category", "format_id", "category"} for a routed one;
    {"by": "category", "held": reason, "format_id": HELD, ...} when it must be held for a person.
    formats: id -> format document (name, match.category_regex, match.title_regex,
    match.category_evidence). topic: the capture-time evidence, which must be a fresh answer (observed_at)
    from the platform's official status (source "official"), whichever watch gave it."""
    if not on:
        return None
    cat = str(topic.get("category") or "")
    title = str(topic.get("title") or "")

    def held(why: str) -> dict:
        return {"by": "category", "held": why, "format_id": HELD, "category": cat}

    if channel_format:
        if channel_format not in formats:
            return held(f"the channel's own format '{channel_format}' no longer exists")
        return {"by": "channel", "format_id": channel_format}
    seen = topic.get("observed_at")
    if topic.get("state") == unverified or not seen:
        why = str(topic.get("why") or "no recent official status answer")[:160]
        return held(f"the live category could not be checked ({why})")
    if float(seen) > now + 60:
        return held("the live status answer carries a time in the future")
    if topic.get("source") != "official":
        return held("the live category came from the stream probe, not the platform's official status")
    if not category_trusted:
        return held("category evidence is turned off in the settings, so the game cannot be told from it")
    if not cat:
        return held("the stream has no live category")
    picked = [f for f in chosen if f in GAMES and f in formats]
    if not picked:
        return held("no game format is chosen for routing")
    known = [f for f in GAMES if f in formats]
    hits = [f for f in known if _matches((formats[f].get("match") or {}).get("category_regex"), cat)]
    chosen_hits = [f for f in hits if f in picked]
    if not chosen_hits:
        if hits:
            name = formats[hits[0]].get("name") or hits[0]
            return held(f"the live category '{cat}' is {name}, which is not chosen for routing")
        return held(f"no chosen format matches the live category '{cat}'")
    if len(hits) > 1:
        return held(f"several formats match the live category '{cat}'")
    fid = chosen_hits[0]
    if not (formats[fid].get("match") or {}).get("category_evidence", True):
        return held(f"{formats[fid].get('name') or fid} does not accept the live category as evidence")
    rival = [f for f in known
             if f != fid and _matches((formats[f].get("match") or {}).get("title_regex"), title)]
    if rival:
        return held(f"the live category '{cat}' and the stream title point to different games")
    return {"by": "category", "format_id": fid, "category": cat}


def hold_reason(clip: dict, known: set[str]) -> str | None:
    """Why a clip must be held because of its routing stamp (read as stamped, never worked out again): a held
    routing, or a routed format that no longer exists. None otherwise."""
    r = ((clip or {}).get("trigger") or {}).get("routing") or {}
    if r.get("held"):
        return f"held for review: {r['held']}"
    if r.get("by") in ("category", "channel") and r.get("format_id") not in known:
        return f"held for review: the format '{r.get('format_id')}' this clip was routed to no longer exists"
    return None
