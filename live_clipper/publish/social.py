"""The preferred social route: Instagram and TikTok through an outside scheduling service (Metricool) that a local
sender program operates, with the direct routes (publish/instagram.py, tiktok.py) as the alternative.

Nothing here talks to that service and nothing is inferred from a preference. The state is what the sender itself
says and what it has confirmed:
- preference: settings key `social.route`, "metricool" (default) or "direct". "direct" is the skip.
- connected: the sender wrote a fresh, verified heartbeat to `<state folder>/social-sender.json`
  ({"name": "metricool", "verified": true, "networks": ["instagram", "tiktok"], "at": <epoch seconds>}). A stale,
  unverified, unreadable or missing file means the sender is not running now; it hands nothing back. An optional
  `receipts` (absolute folder path) names where the sender keeps its per-clip receipts; the clip trail only reads them
  (clip_receipts).
- confirmed publications: the counts in the heartbeat's `published`, which the sender computes only from receipts whose
  planner entry was read back as PUBLISHED with a public URL on the right host. A claim row in the shared claims
  table, a scheduled post, a native or test receipt is never counted. Unconfirmed: the sender's claims still pending.
- one minute for a clip (optional, the sender opts in): `coScheduleLeadMinutes`, a whole number from 5 to 60, says
  how many minutes after a new clip is queued the sender schedules it. While the sender is connected and at least
  one of its networks is not cooling down, the app starts that clip's own first automatic English YouTube upload in
  the same whole UTC minute, counted from when the delivery was created (Publisher._together_at), so both go out
  together. Without the field, or with any other value, nothing waits.
- pages (optional; publish/pages.py): `brands` ([{id, name, main, accounts {network: account}}], what the service
  shows) and `pages` ({page id: {issue, networks, published}}, what the sender does with each page now). Both are
  believed only while the sender runs. A page can post to YouTube; for the main accounts the app does that itself.
Ownership is kept apart from liveness. The networks the sender's file names (`owns`, else `networks`; a list), verified
or not, are recorded in app_state `social.owned` the first time they are seen, and from then on the app does not send
them (Publisher.block_reason) whatever the file says later: stale, broken, wrong types or gone. Verification and
freshness decide only "connected". Only the user's explicit skip (route "direct") clears the record. With no sender
file, the default preference claims nothing. One sender per network. A clean install brings the sender, a Metricool account with the brand
and networks connected, and a way for that service to get the video (a public https address or the service's own
uploader); see `needs`.
"""
from __future__ import annotations

import json
import logging
import math
import re
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

NETWORKS = ("instagram", "tiktok")                      # what the sender posts for the main accounts
RECEIPT_NETWORKS = (*NETWORKS, "youtube")              # what it can post for a page (publish/pages.py)
BRANDS_MAX = 100
ROUTES = ("metricool", "direct")
SENDER = "metricool"
# The sender writes its heartbeat once per pass: about every 20 s, every 300 s while it is halted. 3 x 300 s, so a
# halted but running sender never flaps to "not running"; an older heartbeat means it stopped (or cannot write).
FRESH_S = 900.0
SKEW_S = 60.0
HEARTBEAT = "social-sender.json"
TOGETHER = "coScheduleLeadMinutes"                     # optional heartbeat field: see Social.together
TOGETHER_MINUTES = (5, 60)                             # the only leads accepted: a bad file cannot hold uploads long
OWNED = "social.owned"                                 # app_state: networks a verified sender registered
NEEDS = [
    "A Metricool account with your brand and your Instagram and TikTok accounts connected to it.",
    "The local sender program for Metricool, running on this computer. It tells this app it is connected; the app "
    "never sends to Metricool itself.",
    "A way for Metricool to get each video: a public https address, or the sender's own signed-in upload. Metricool's "
    "program interface is on paid plans; its terms do not allow scripted reading of its web pages without written "
    "permission.",
    "None of this is needed to use the app: skip it and connect Instagram and TikTok directly, or post to YouTube only.",
]
HOSTS = {"instagram": ("instagram.com", "www.instagram.com"), "tiktok": ("tiktok.com", "www.tiktok.com"),
         "youtube": ("youtube.com", "www.youtube.com")}
# one post, not a homepage or a profile: /p/<code>/, /reel/<code>/ (either after /<username>/), /reels/<code>/;
# /@<user>/video/<digits>, /@<user>/photo/<digits>; /shorts/<code>
POST_PATH = {"instagram": re.compile(r"/(?:(?:[A-Za-z0-9._]+/)?(?:p|reel)|reels)/[A-Za-z0-9_-]+/?"),
             "tiktok": re.compile(r"/@[A-Za-z0-9._]+/(?:video|photo)/[0-9]+/?"),
             "youtube": re.compile(r"/shorts/[A-Za-z0-9_-]{11}/?")}


def _epoch(v) -> float | None:
    try:
        return datetime.fromisoformat(v).timestamp()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _text(v) -> bool:
    return isinstance(v, str) and 0 < len(v) <= 200


def _list(v) -> list:
    return v if isinstance(v, list) else []


def public_link(network: str, url) -> str | None:
    """An https link to one post (POST_PATH) on the network's own host, with no user, port, query or fragment kept;
    anything else is None."""
    try:
        p = urlsplit(url) if isinstance(url, str) else None
    except ValueError:
        return None
    ok = (p and p.scheme == "https" and p.netloc.lower() in HOSTS.get(network, ())
          and POST_PATH[network].fullmatch(p.path))
    return f"https://{p.netloc.lower()}{p.path}" if ok else None


def confirmed(hb: dict | None, cid: int) -> dict[str, dict]:
    """{network: receipt} for this clip's receipts that prove a public post: accepted, PUBLISHED and a link to the
    post itself. A draft, ERROR, uncertain, unreadable or missing receipt, or no receipts folder, proves nothing."""
    return {r["network"]: r for r in clip_receipts(hb, cid) if r.get("state") == "accepted" and r.get("url")}


def seen_at(hb: dict | None) -> float | None:
    """When the sender last wrote its heartbeat (epoch seconds), or None when the file says nothing usable."""
    v = (hb or {}).get("at")
    try:
        t = float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None
    except OverflowError:
        return None
    return t if t is not None and math.isfinite(t) else None


def _cooldowns(hb: dict, active: list[str], owned: list[str]) -> dict[str, float]:
    """Only future check times for the connected sender. Never copy provider messages or arbitrary keys."""
    pauses = hb.get("cooldowns")
    if not isinstance(pauses, dict) or seen_at(hb) is None:
        return {}
    now = time.time()
    out = {}
    for net in active:  # already restricted to NETWORKS, regardless of the size of the heartbeat map
        if net not in owned:
            continue
        entry = pauses.get(net)
        until = entry.get("until") if isinstance(entry, dict) else None
        # Require an explicit offset so the sender's wall time is never taken as this machine's time.
        if not isinstance(until, str) or len(until) > 40 or not re.fullmatch(
            r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d{1,9})?)?(?:Z|[+-]\d{2}:[0-5]\d)", until
        ):
            continue
        retry = _epoch(until)
        if retry is not None and retry > now:
            out[net] = retry
    return out


def clip_receipts(hb: dict | None, cid: int) -> list[dict]:
    """The sender's receipt per network for one clip, read-only, from the folder its heartbeat names (`receipts`, an
    absolute path); the sender keeps one file per clip and network, `clip-<id>.<network>.json`. Only what the trail
    shows is returned: {network, state ("accepted", else "uncertain"), planner (the planner status), detail (the
    provider's reason with an ERROR), url (public_link), planned_at, published_at, cooldown_until (epoch seconds)}.
    A file that cannot be read or names another clip or network is {network, unreadable: True}. Nothing is written;
    no folder or no file gives nothing."""
    from ..logging_setup import redact

    folder = (hb or {}).get("receipts")
    if not isinstance(folder, str) or not Path(folder).is_absolute():
        return []
    out = []
    for net in RECEIPT_NETWORKS:
        try:
            r = json.loads((Path(folder) / f"clip-{int(cid)}.{net}.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            r = None
        if not isinstance(r, dict) or r.get("network") != net or str(r.get("clipId")) != str(cid):
            out.append({"network": net, "unreadable": True})
            continue
        planner = r.get("plannerStatus") if isinstance(r.get("plannerStatus"), str) else None
        out.append({"network": net, "state": "accepted" if r.get("state") == "accepted" else "uncertain",
                    "planner": planner,
                    "detail": redact(str(r.get("plannerDetail") or ""))[:300] if planner == "ERROR" else "",
                    "url": public_link(net, r.get("publicUrl")) if planner == "PUBLISHED" else None,
                    "planned_at": _epoch(r.get("plannedFor")), "published_at": _epoch(r.get("publicVerifiedAt")),
                    "cooldown_until": _epoch(r.get("cooldownUntil"))})
    return out


RETRY_MAX_S = 3 * 86400   # a cooldown said to end later than this is not believed (the sender's is 24 h)


def _retry_until(r, cid: int, net: str, now: float) -> float | None:
    """The cooldown end of one receipt if it is a post a platform refused for a time-limited quota that the sender
    will try once more: accepted, planner status exactly ERROR, no public link, `quotaRetry` "waiting" (for the
    cooldown) or "ready" (for the new upload), for this clip and network, with a believable end. Else None."""
    if not isinstance(r, dict) or r.get("network") != net or str(r.get("clipId")) != str(cid):
        return None
    if r.get("state") != "accepted" or r.get("plannerStatus") != "ERROR" or r.get("publicUrl"):
        return None
    until = _epoch(r.get("cooldownUntil")) if r.get("quotaRetry") in ("waiting", "ready") else None
    return until if until is not None and until <= now + RETRY_MAX_S else None


def retry_of(hb: dict | None, cid: int, now: float) -> float | None:
    """The latest cooldown end among this clip's receipts that wait for a quota retry (_retry_until), read now from
    its own receipt files only; None: no retry waits. Read-only; no folder or file gives None."""
    folder = (hb or {}).get("receipts")
    if not isinstance(folder, str) or not Path(folder).is_absolute():
        return None
    found = []
    for net in RECEIPT_NETWORKS:
        try:
            r = json.loads((Path(folder) / f"clip-{int(cid)}.{net}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        found.append(_retry_until(r, int(cid), net, now))
    return max((u for u in found if u is not None), default=None)


def retries(hb: dict | None, now: float) -> dict[int, float]:
    """{clip id: cooldown end} for every receipt that waits for a quota retry (_retry_until): one read of the
    folder. Read-only; files that cannot be read or do not match their own name are left out."""
    folder = (hb or {}).get("receipts")
    if not isinstance(folder, str) or not Path(folder).is_absolute():
        return {}
    out: dict[int, float] = {}
    try:
        files = list(Path(folder).glob("clip-*.*.json"))
    except OSError:
        return {}
    for f in files:
        parts = f.name.split(".")
        if len(parts) != 3 or not parts[0].startswith("clip-") or not parts[0][5:].isdigit() or parts[1] not in RECEIPT_NETWORKS:
            continue
        try:
            until = _retry_until(json.loads(f.read_text(encoding="utf-8")), int(parts[0][5:]), parts[1], now)
        except (OSError, ValueError):
            continue
        if until is not None:
            out[int(parts[0][5:])] = max(until, out.get(int(parts[0][5:]), 0.0))
    return out


class Social:
    def __init__(self, ctx, lock=None):
        self.ctx = ctx
        self._lock = lock if lock is not None else threading.RLock()
        self._write_failed = False
        self._seen: set[str] = set()

    def preference(self) -> str:
        v = self.ctx.settings.get("social.route", "metricool")
        return v if v in ROUTES else "metricool"

    def read(self) -> tuple[str, dict | None]:
        """One snapshot of the sender's file: ("ok", body) for this sender, else ("missing" | "unreadable" | "other",
        None). Every decision works from one snapshot."""
        try:
            d = json.loads((self.ctx.paths.state / HEARTBEAT).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return "missing", None
        except (OSError, ValueError):
            return "unreadable", None
        if not isinstance(d, dict):
            return "unreadable", None
        return ("ok", d) if d.get("name") == SENDER else ("other", None)

    @staticmethod
    def _fresh(hb: dict | None) -> bool:
        """Written within the last FRESH_S seconds; a timestamp in the future never passes."""
        try:
            age = time.time() - float(hb.get("at"))
        except (AttributeError, TypeError, ValueError, OverflowError):
            return False
        return -SKEW_S <= age <= FRESH_S

    @classmethod
    def _alive(cls, hb: dict | None) -> bool:
        """Fresh, and the main accounts are verified."""
        return cls._fresh(hb) and hb.get("verified") is True

    @staticmethod
    def _named(hb: dict | None) -> set[str]:
        v = (hb.get("owns") or hb.get("networks")) if hb else None
        return {n for n in v if isinstance(n, str) and n in NETWORKS} if isinstance(v, list) else set()

    @staticmethod
    def _posting(hb: dict | None) -> set[str]:
        """The networks the sender says it can post to now: its `networks` list and nothing else. `owns` is its
        reservation (which networks the app must leave to it) and says nothing about now; a sender can own a network
        it cannot post to at the moment. This is the sender's own check of itself, not a delivery."""
        v = hb.get("networks") if hb else None
        return {n for n in v if isinstance(n, str) and n in NETWORKS} if isinstance(v, list) else set()

    def _registered(self) -> set[str]:
        """The recorded networks. A record that cannot be read holds both networks (fail closed)."""
        try:
            v = self.ctx.app_state.get(OWNED)
        except sqlite3.Error:
            return set(NETWORKS)
        return {n for n in v if isinstance(n, str) and n in NETWORKS} if isinstance(v, list) else set()

    def owned(self, snap: tuple[str, dict | None] | None = None) -> set[str]:
        """Networks the sender posts: the app leaves them alone, alive or not (no fall-through to the direct route on
        a stale, unverified or broken heartbeat or an outage). The networks the sender's file names are recorded for
        good; only the user's skip (release) frees them. A bad heartbeat or a failed write of the record never raises;
        a failed write is retried on the next call."""
        with self._lock:
            if self.preference() != "metricool":
                return set()
            hb = (snap or self.read())[1]
            kept = self._registered()
            self._seen |= self._named(hb)                  # held in memory too, until the record is written
            want = kept | self._seen
            if not want <= kept:
                try:
                    self.ctx.app_state.set(OWNED, sorted(want))
                    log.info("social sender registered for %s; only skipping the route hands them back",
                             ", ".join(sorted(want)))
                except sqlite3.Error as e:
                    if not self._write_failed:
                        log.warning("could not record the social sender's networks (%s); holding them in memory", e)
                    self._write_failed = True
                else:
                    self._write_failed = False
            return want

    def together(self) -> tuple[float, set[str]]:
        """(lead in seconds, networks): a connected sender that opted in (`coScheduleLeadMinutes`) schedules a new
        clip that long after it is queued, on these networks, which it posts now and which are not cooling down.
        (0.0, empty) for any other state: another route, a stale, unverified, unreadable or missing heartbeat, no
        field, a value that is not a whole number of minutes from 5 to 60, or every network cooling down."""
        with self._lock:
            snap = self.read()
            hb = snap[1]
            lead = hb.get(TOGETHER) if hb else None
            if (self.preference() != "metricool" or not self._alive(hb) or isinstance(lead, bool)
                    or not isinstance(lead, int) or not TOGETHER_MINUTES[0] <= lead <= TOGETHER_MINUTES[1]):
                return 0.0, set()
            now, owned = sorted(self._posting(hb)), sorted(self.owned(snap))
            live = {n for n in now if n in owned} - set(_cooldowns(hb, now, owned))
            return (lead * 60.0, live) if live else (0.0, set())

    def set_route(self, route: str) -> None:
        """Change preference and release ownership together; a failed transaction releases nothing.

        The service shares the publisher's lock so this cannot invert its lock/DB transaction order.
        """
        if route not in ROUTES:
            raise ValueError("invalid social route")
        with self._lock:
            with self.ctx.db.tx():
                if route == "direct":
                    self.ctx.app_state.set(OWNED, [])
                self.ctx.settings.set("social.route", route)
            if route == "direct":
                self._seen.clear()
                self._write_failed = False
                log.info("social sender networks handed back by the user's skip")

    def receipts(self, hb: dict | None = None) -> tuple[dict, dict]:
        """(confirmed, unconfirmed) per network. Confirmed is what the sender reports as read back PUBLISHED."""
        hb = hb if hb is not None else self.read()[1]
        pub = (hb or {}).get("published")
        confirmed = {n: c for n, c in (pub if isinstance(pub, dict) else {}).items()
                     if n in NETWORKS and isinstance(c, int) and not isinstance(c, bool) and c > 0}
        open_: dict = {}
        try:
            rows = self.ctx.db.execute(                # a page's clips are not the main accounts'
                "SELECT network, pending FROM local_english_claims c WHERE owner LIKE ? AND occupies=1 AND NOT EXISTS("
                "SELECT 1 FROM publish_clips p WHERE p.clip_id=c.clip_id AND p.language='en' "
                "AND json_extract(p.payload,'$.page') IS NOT NULL)", (f"{SENDER}:%",)).fetchall()
        except sqlite3.OperationalError:               # no shared claims table: nothing is waiting
            return confirmed, {}
        for net, pending in rows:
            if pending and net in NETWORKS:
                open_[net] = open_.get(net, 0) + 1
        return confirmed, open_

    def _live(self, key: str):
        """An optional heartbeat field, only while this route is chosen and the sender runs; else None. A problem of
        the main accounts (not verified) does not matter here: brands and pages carry their own."""
        hb = self.read()[1]
        return hb.get(key) if self.preference() == "metricool" and self._fresh(hb) else None

    def running(self) -> bool:
        return self._fresh(self.read()[1])

    def brands(self) -> list[dict]:
        """[{id, name, main, accounts {network: account}}]: the Metricool brands the running sender can post to."""
        out = []
        for b in _list(self._live("brands"))[:BRANDS_MAX]:
            if isinstance(b, dict) and _text(b.get("id")) and _text(b.get("name")):
                acc = b.get("accounts") if isinstance(b.get("accounts"), dict) else {}
                out.append({"id": b["id"], "name": b["name"], "main": b.get("main") is True,
                            "accounts": {n: acc[n] for n in RECEIPT_NETWORKS if _text(acc.get(n))}})
        return out

    def page_states(self) -> dict[str, dict]:
        """{page id: {issue, networks}} as the running sender reports its pages (publish/pages.py)."""
        raw = self._live("pages")
        out = {}
        for pid, p in list(raw.items() if isinstance(raw, dict) else ())[:BRANDS_MAX]:
            if isinstance(p, dict):
                nets = _list(p.get("networks"))
                out[pid] = {"issue": p["issue"] if _text(p.get("issue")) else None,
                            "networks": [n for n in RECEIPT_NETWORKS if n in nets]}
        return out

    def state(self) -> dict:
        with self._lock:
            return self._state()

    def _state(self) -> dict:
        pref, snap = self.preference(), self.read()
        hb, owned = snap[1], sorted(self.owned(snap))
        now = sorted(self._posting(hb)) if self._alive(hb) else []     # verified, fresh, and what it posts now
        if pref != "metricool":
            state = "skipped"
        elif now:
            state = "connected"
        elif owned:
            state = "held"                             # its networks stay off until it reports again or the user skips
        elif hb:
            state = "waiting"                          # a sender has been seen, but it is not verified or not alive
        else:
            state = "not_connected"
        confirmed, unconfirmed = self.receipts(hb or {})
        cooldowns = _cooldowns(hb, now, owned) if state == "connected" and hb else {}
        # networks: what the live sender says it posts now, the evidence of a working route. owned: every network
        # it ever registered, which the app keeps off its direct route; one it does not post now stays owned and is
        # not reported as posted through it.
        return {"preference": pref, "state": state, "networks": now, "owned": owned,
                "sender": snap[0], "seen_at": seen_at(hb),
                "label": "Metricool (preferred for Instagram and TikTok)", "needs": NEEDS,
                "confirmed": confirmed, "unconfirmed": unconfirmed,
                **({"cooldowns": cooldowns} if cooldowns else {})}
