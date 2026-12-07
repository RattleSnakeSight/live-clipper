"""Routing a new capture to the game format its live category names (opt-in, future captures only).

When the user turns routing on (settings ROUTE_ON) and a channel has no format of its own, each new capture is
routed by the official live category: exactly one of the formats chosen for routing (ROUTE_IDS) must match it.
Anything unclear is held for a person with its reason, never judged by the default format: no category, a
category that could not be checked, no format chosen, a match only with a format that is not chosen, several
matches, or a stream title naming another chosen game. A channel's own format always wins. The decision is
stamped on the clip at capture (trigger.routing) and never worked out again later; routing off changes
nothing.
"""
from __future__ import annotations

import re

ROUTE_ON = "formats.route_by_category"
ROUTE_IDS = "formats.route_ids"
GAMES = ("gta-vi", "fortnite", "marvel-rivals")  # the formats that can be routed to, for now


def _matches(regex: str | None, text: str) -> bool:
    try:
        return bool(regex and text and re.search(regex, text))
    except re.error:
        return False


def decide(on: bool, chosen: list[str], channel_format: str | None, topic: dict, unverified: str,
           formats: dict[str, dict]) -> dict | None:
    """The routing stamp for a new capture: None when routing is off (today's behaviour); {"by": "channel",
    "format_id"} for a channel's own format; {"by": "category", "format_id", "category"} for a routed one;
    {"by": "category", "held": reason, "format_id": None, ...} when it must be held for a person. formats: id
    -> format document (name, match.category_regex, match.title_regex)."""
    if not on:
        return None
    if channel_format:
        return {"by": "channel", "format_id": channel_format}
    cat = str(topic.get("category") or "")
    title = str(topic.get("title") or "")

    def held(why: str) -> dict:
        return {"by": "category", "held": why, "format_id": None, "category": cat}

    if topic.get("state") == unverified or not topic.get("observed_at"):
        why = str(topic.get("why") or "no recent official status answer")[:160]
        return held(f"the live category could not be checked ({why})")
    if not cat:
        return held("the stream has no live category")
    picked = [f for f in chosen if f in GAMES and f in formats]
    if not picked:
        return held("no game format is chosen for routing")
    hits = [f for f in picked if _matches((formats[f].get("match") or {}).get("category_regex"), cat)]
    if not hits:
        other = [f for f in GAMES if f in formats and f not in picked
                 and _matches((formats[f].get("match") or {}).get("category_regex"), cat)]
        if other:
            name = formats[other[0]].get("name") or other[0]
            return held(f"the live category '{cat}' is {name}, which is not chosen for routing")
        return held(f"no chosen format matches the live category '{cat}'")
    if len(hits) > 1:
        return held(f"several chosen formats match the live category '{cat}'")
    fid = hits[0]
    rival = [f for f in picked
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
    if r.get("by") == "category" and r.get("format_id") not in known:
        return f"held for review: the format '{r.get('format_id')}' this clip was routed to no longer exists"
    return None
