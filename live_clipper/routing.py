"""Routing a new capture to the game format its live category names (on unless the user turned it off; future
captures only).

With routing on (the setting KEY, saved and read as one value; a fresh install starts on with every built-in
game format, and a game a later version adds is on until the user unticks it) and no format locked on the
channel, each new capture is routed by the official live category: exactly one of the chosen formats must
match it.
Anything unclear is held for a person with its reason, never judged by the default format: no category, a
category that could not be checked, no format chosen, a match only with a format that is not chosen, several
matches, or a stream title naming another chosen game (a title listing several segments is a schedule and
names nothing; see SEGMENTS). A format saved on a channel wins only when the
channel locks it (settings.format_locked: a per-channel exception); otherwise every channel follows its live
category, also when the streamer switches mid-stream. The decision is stamped on the clip at capture
(trigger.routing) and never worked out again later; routing off changes nothing.
"""
from __future__ import annotations

import re

KEY = "formats.routing"  # {"on", "ids", "known"} in one row: a save never leaves a half-changed choice
GAMES = ("gta-vi", "fortnite", "marvel-rivals", "rainbow-six-siege", "league-of-legends",
         "just-chatting")  # routable formats
# The games every saved choice was offered (a row saved up to 0.5.3 does not say which games it knew): one of
# these that is not ticked was unticked by the user, whatever else the row says. Never add to this list.
LEGACY = ("gta-vi", "fortnite", "marvel-rivals", "rainbow-six-siege", "league-of-legends", "just-chatting")
HELD = "unrouted"  # the neutral built-in format of a held capture: no game words, titles or hashtags
# A held capture whose live category is exactly this (any case) is drawn with this editing preset, whose
# layout keeps a board whole beside the people. Only the picture, and only as the neutral format's own
# choice: a rule, a change on the clip or a channel's own layout still decides. It stays held.
BOARD_VIEW = {"chess": "just-chatting"}
DEFAULT_IDS = GAMES  # a fresh install: every built-in format (League stays review-only by its own gate)


def read(db) -> tuple[bool, list[str]]:
    """The routing choice as one snapshot: (on, chosen ids). Never saved (a fresh install): on, with every
    built-in format, so every channel follows its live content. A saved choice, also "off", is the user's and
    is kept: the ticked games ("ids"), plus any game this version has that the row was never offered
    ("known": the games offered when it was saved), so a game added later is on until the user unticks it.
    Anything malformed reads as off, and a row without a ticked game never turns routing on."""
    import json

    row = db.execute("SELECT value_json FROM settings_kv WHERE key=?", (KEY,)).fetchone()
    if row is None:
        return True, list(DEFAULT_IDS)
    try:
        v = json.loads(row[0])
    except ValueError:
        v = None
    ticked, known = (v.get("ids"), v.get("known", [])) if isinstance(v, dict) else (None, None)
    if not all(isinstance(x, list) and all(isinstance(i, str) for i in x) for x in (ticked, known)):
        return False, []
    offered = {*LEGACY, *known}
    ids = sorted(g for g in GAMES if g in ticked or g not in offered)
    return v.get("on") is True and any(g in GAMES for g in ticked), ids


def write(db, on: bool, ids: list[str], now: float) -> None:
    """Save the choice in one statement. Turning it on needs at least one game (ValueError otherwise)."""
    import json

    ids = sorted({i for i in ids if i in GAMES})
    if on and not ids:
        raise ValueError("tick at least one game before turning this on")
    db.execute("INSERT OR REPLACE INTO settings_kv VALUES (?, ?, ?)",
               (KEY, json.dumps({"on": bool(on), "ids": ids, "known": sorted(GAMES)}), now))


# A title that lists the stream's parts in order ("REACTS -> CHESS -> FANMAIL") is a schedule, not a claim
# about this moment: a game named in it does not contradict the live category. Only an order counts (arrows
# or "then"); a bar or a slash usually ends a title ("FORTNITE | !socials"), so a game named there counts.
SEGMENTS = re.compile(r"->|→|=>|\s+then\s+", re.IGNORECASE)


def _schedule(title: str) -> bool:
    return len([p for p in SEGMENTS.split(title) if p.strip()]) >= 2


def _matches(regex: str | None, text: str) -> bool:
    try:
        return bool(regex and text and re.search(regex, text))
    except re.error:
        return False


def decide(on: bool, chosen: list[str], channel_format: str | None, topic: dict, unverified: str,
           formats: dict[str, dict], *, now: float, category_trusted: bool = True) -> dict | None:
    """The routing stamp for a new capture: None when routing is off (today's behaviour); {"by": "channel",
    "format_id"} for a channel's own format; {"by": "category", "format_id", "category"} for a routed one;
    {"by": "category", "held": reason, "format_id": HELD, ...} when it must be held for a person (plus
    "preset_id" for a category in BOARD_VIEW).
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
        stamp = held(f"no chosen format matches the live category '{cat}'")
        if view := BOARD_VIEW.get(cat.strip().casefold()):
            stamp["preset_id"] = view
        return stamp
    if len(hits) > 1:
        return held(f"several formats match the live category '{cat}'")
    fid = chosen_hits[0]
    if not (formats[fid].get("match") or {}).get("category_evidence", True):
        return held(f"{formats[fid].get('name') or fid} does not accept the live category as evidence")
    rival = [f for f in known
             if f != fid and _matches((formats[f].get("match") or {}).get("title_regex"), title)]
    if rival and not _schedule(title):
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
