"""Pages: extra sets of accounts, each one brand of the Metricool sender, that get the clips the user chose for them.

Setting `publish.pages`, a list of {id, name, brand, accounts {network: account}, creators [channel id], formats
[format id], enabled, rights_ack_at, created_at}. A clip belongs to one page: the most specific match wins (creator
and content type, then creator, then content type); with no match it goes where it always went. The answer is kept in
the clip's publish payload as `page` {id, name, by, only}, so editing a page changes later clips only. `only` is the
list of destinations the clip had; its own `destinations` becomes empty, so nothing that does not know pages can send
it: neither this app's uploader nor an older sender.
"""
from __future__ import annotations

import json
import time

KEY = "publish.pages"
PREVIEW_DAYS = 14


def load(settings) -> list[dict]:
    """The stored pages; an entry that is not a page is left out, a damaged setting is no pages."""
    raw = settings.get(KEY)
    return [p for p in raw if _ok(p)] if isinstance(raw, list) else []


def _ok(p) -> bool:
    return (isinstance(p, dict) and all(isinstance(p.get(k), str) and p[k] for k in ("id", "name", "brand"))
            and all(isinstance(p.get(k), list) for k in ("creators", "formats"))
            and all(isinstance(f, str) for f in p["formats"]) and isinstance(p.get("accounts"), dict)
            and bool(p["creators"] or p["formats"]))


def _creators(p: dict) -> set[str]:
    return {str(c) for c in p["creators"]}


def match(pages: list[dict], channel_id, format_id) -> tuple[dict, list[str]] | None:
    """(page, what matched: "creator", "format" or both) for a clip, or None: the main accounts."""
    best = None
    for p in pages:
        if not p.get("enabled"):
            continue
        by = []
        if p["creators"]:
            if str(channel_id) not in _creators(p):
                continue
            by.append("creator")
        if p["formats"]:
            if format_id not in p["formats"]:
                continue
            by.append("format")
        rank = 2 * ("creator" in by) + ("format" in by)
        if best is None or rank > best[0]:
            best = (rank, p, by)
    return best[1:] if best else None


def conflict(pages: list[dict], page: dict) -> str | None:
    """Why this page cannot be saved: another one (on or off) asks for the same clips in the same way."""
    for p in pages:
        if (p["id"] != page["id"] and bool(p["creators"]) == bool(page["creators"])
                and bool(p["formats"]) == bool(page["formats"])
                and (not page["creators"] or _creators(p) & _creators(page))
                and (not page["formats"] or set(p["formats"]) & set(page["formats"]))):
            return f'{p["name"]} already gets some of these clips. Choose other creators or content types.'
    return None


def _english(clip: dict) -> bool:
    """Made and spoken in English: the only clips the sender posts."""
    spoken = str(clip.get("source_lang") or "en").lower()
    return (clip.get("language") or "en") == "en" and spoken.split("-")[0] == "en"


def assign(settings, prior: dict | None, clip: dict) -> dict:
    """The payload to store for a clip: with its page, or as it came. prior is the payload stored before (a clip
    made again), whose answer stands. The sender posts English clips only, so others are never given to a page."""
    if prior:
        page = prior.get("page")
    else:
        found = match(load(settings), clip.get("channel_id"), clip.get("format_id")) if _english(clip) else None
        page = {"id": found[0]["id"], "name": found[0]["name"], "by": found[1]} if found else None
    if not page:
        return clip
    return {**clip, "page": {**page, "only": clip.get("destinations")}, "destinations": []}


def status(page: dict, mode: str, social) -> dict:
    """{state: "off" | "posting" | "waiting", why, networks}: what happens to this page's clips now, as far as the
    running sender says. `why` is what the user reads."""
    live = social.page_states().get(page["id"])
    brand = next((b for b in social.brands() if b["id"] == page["brand"]), None)
    if not page.get("enabled"):
        return {"state": "off", "why": "", "networks": []}
    if mode == "manual":
        why = "Posting is set to Manual. Pages post only in Automatic mode."
    elif mode == "test":
        why = "The test destination is on. Pages post only while it is off."
    elif social.preference() != "metricool":
        why = "Posting through Metricool is skipped. Switch it on to use pages."
    elif not social.running():
        why = "The Metricool sender is not running."
    elif not social.brands():
        why = "The Metricool sender cannot read the accounts just now. It tries again by itself."
    elif brand is None or any(brand["accounts"].get(n) != a for n, a in page["accounts"].items()):
        why = "The accounts in Metricool changed. Turn this page off and on again to confirm them."
    elif live is None:
        why = "The Metricool sender has not picked up this page yet."
    elif live["issue"]:
        why = ("The Metricool sender has a problem with this page and tries again by itself. If this stays, check the "
               "page's accounts in Metricool.")
    elif not live["networks"]:
        why = "The Metricool sender cannot post to any of this page's accounts now."
    elif set(brand["accounts"]) - set(page["accounts"]):
        return {"state": "posting", "networks": live["networks"], "why": "An account was added in Metricool. Turn "
                "this page off and on again to post there too."}
    else:
        why = ""
    return {"state": "waiting" if why else "posting", "why": why, "networks": live["networks"] if live else []}


def preview(db, pages: list[dict], page: dict) -> dict:
    """The clips of the last PREVIEW_DAYS days this page would have got, beside the other pages that are on."""
    page = {"id": "", **page, "enabled": True}
    rows = db.execute("SELECT p.clip_id, p.payload, c.source_lang FROM publish_clips p "
                      "LEFT JOIN monitor_clips c ON c.id = p.clip_id WHERE p.language='en' AND p.created_at > ? "
                      "ORDER BY p.created_at DESC, p.clip_id DESC",
                      (time.time() - PREVIEW_DAYS * 86400,)).fetchall()
    others = [p for p in pages if p["id"] != page["id"]]
    got = []
    for cid, payload, spoken in rows:
        clip = json.loads(payload)
        found = match([*others, page], clip.get("channel_id"), clip.get("format_id"))
        if found and found[0] is page and _english({**clip, "source_lang": spoken}):
            got.append({"clip_id": cid, "title": clip.get("title") or f"Clip {cid}"})
    return {"days": PREVIEW_DAYS, "total": len(got), "clips": got[:10]}
