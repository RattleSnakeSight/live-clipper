"""What needs a person, for the top-bar Notifications bell: subtitle checks that hold a clip, posts that
failed or could not be confirmed, destinations or the posting route that need attention, clips waiting for
Post, and one summary when no clip matches the formats chosen for its channel. Built from the current state
every time, so a resolved problem simply stops being listed (nothing to dismiss, no stale entries). Pure: rows
in, entries out.

Each entry: {key, type, kind (hold | error | uncertain | setup), subject, what, why, action: {label, link},
at}.
The wording says what is known: a post that could not be confirmed is never called "not posted"."""

from __future__ import annotations

import re
from collections import Counter

from .logging_setup import redact

STUCK_S = 2 * 3600  # an automatic re-check that has not settled after this long is listed
SUMMARY_MIN = 10  # ready clips in the window before "nothing matched" is worth saying
SUMMARY_SHARE = 0.8


_QUERY_SECRET = re.compile(
    r"(?i)([?&](?:t|token|access_token|refresh_token|code|key|sig|signature)=)[^&\s\"']+"
)
NETWORK_NAMES = {"tiktok": "TikTok", "instagram": "Instagram"}


def _trim(text: str | None, n: int = 160) -> str:
    """One line, secrets taken out (known values, credential fields, token query fields), at most n
    characters."""
    t = _QUERY_SECRET.sub(r"\1***", redact(" ".join(str(text or "").split())))
    return t if len(t) <= n else t[: n - 1] + "…"


def _route(route: dict | None) -> list[dict]:
    """The Metricool sender, only when posts depend on it (networks it owns, or posts waiting on it).
    route: {status: ok | missing | unreadable | other, alive, issue, seen_at, owned: [...], posting: [...],
    waiting}, read without changing anything; None when the user does not use this route."""
    if not route or not (route.get("owned") or route.get("waiting")):
        return []
    owned = set(route.get("owned") or NETWORK_NAMES)
    posting = set(route.get("posting") or [])
    stuck = sorted(owned - posting) or sorted(owned)
    names = " and ".join(NETWORK_NAMES.get(n, n) for n in stuck)
    base = {
        "key": "route",
        "subject": "Metricool sender",
        "at": None,
        "action": {"label": "Open Destinations", "link": "#/destinations"},
    }
    paused = route.get("paused") if route.get("status") == "ok" else None
    if isinstance(paused, dict):  # the sender recorded that it was stopped on purpose: not a fault
        why = _trim(paused.get("reason")) or "No reason was given."
        return [
            {
                **base,
                "type": "Posting route paused",
                "kind": "info",
                "what": f"The Metricool sender was paused on purpose: posts to {names} wait until it is "
                "started again.",
                "why": why,
                "at": paused.get("at") if isinstance(paused.get("at"), (int, float)) else None,
            }
        ]
    if route.get("issue"):
        return [
            {
                **base,
                "type": "Posting route problem",
                "kind": "error",
                "what": f"The Metricool sender reports a problem: posts to {names} wait.",
                "why": _trim(route.get("issue")),
            }
        ]
    if route.get("status") != "ok":
        why = {
            "missing": "Its status file is missing.",
            "unreadable": "Its status file could not be read.",
        }.get(route.get("status"), "Another program wrote its status file.")
        return [
            {
                **base,
                "type": "Posting route not reporting",
                "kind": "uncertain",
                "what": f"Posts to {names} wait: the app cannot tell whether the Metricool sender can post.",
                "why": why,
            }
        ]
    if not route.get("alive"):
        return [
            {
                **base,
                "type": "Posting route not reporting",
                "kind": "uncertain",
                "what": f"Posts to {names} wait: no verified report from the Metricool sender in the last 15 "
                "minutes, so it is treated as not running.",
                "why": "The app does not know whether it can post now, so it does not send anything there.",
                "at": route.get("seen_at"),  # its last report
            }
        ]
    if owned - posting:
        return [
            {
                **base,
                "type": "Posting route partly unavailable" if posting else "Posting route unavailable",
                "kind": "uncertain",
                "what": f"Posts to {names} wait: the Metricool sender says it cannot post there now.",
                "why": (
                    "The other networks it handles are not affected."
                    if posting
                    else "It reports that it cannot post to any of its networks at the moment."
                ),
            }
        ]
    return []


def _finding(f: dict) -> str:
    at = f.get("at")
    when = f"At {float(at):.1f} s: " if at is not None else ""
    if f.get("kind") == "fit":
        return f'{when}"{f.get("phrase")}" does not fit inside the area platforms leave free'
    return f'{when}"{f.get("phrase")}" heard {f.get("copies")} times'


def build(
    subtitles: list[dict],
    deliveries: list[dict],
    destinations: list[dict],
    route: dict | None = None,
    selection: dict | None = None,
    now: float = 0.0,
    channels: list[dict] | None = None,
    framing: list[dict] | None = None,
) -> list[dict]:
    """subtitles: the subtitle-review items (clip_id, title, findings, link). deliveries: real-destination
    rows {id, clip_id, clip_title, destination_id, status, last_error, updated_at}. destinations: {id, label,
    status, enabled}. route: the Metricool sender ({state, issue, waiting}) or None. selection: {hours, ready,
    qualified, off_topic, formats, top} or None. channels: the channel views (id, display_name, state, detail,
    fix, fix_link); those that need action are listed."""
    out: list[dict] = []
    for c in channels or []:
        if c.get("state") == "needs_action":
            name = c.get("display_name") or c.get("login") or f"Channel {c.get('id')}"
            detail = _trim(c.get("detail")) or "it stopped working"
            out.append(
                {
                    "key": f"channel:{c.get('id')}",
                    "type": "Channel problem",
                    "kind": "error",
                    "subject": name,
                    "what": f"Watching {name} needs attention: {detail}.",
                    "why": f"To fix: {_trim(c.get('fix'))}"
                    if c.get("fix")
                    else "Open the channel to see what to do.",
                    "action": {"label": "Fix this", "link": c.get("fix_link") or f"#/channels/{c.get('id')}"},
                    "at": None,
                }
            )
    for s in subtitles:
        fs = s.get("findings") or []
        fit = any(f.get("kind") == "fit" for f in fs)
        said = "; ".join(_finding(f) for f in fs[:2]) + ("; and more" if len(fs) > 2 else "")
        out.append(
            {
                "key": f"subtitles:{s['clip_id']}",
                "type": "Subtitle error" if fit else "Subtitle check",
                "kind": "hold",
                "subject": s.get("title") or f"Clip {s['clip_id']}",
                "what": f"Held before posting. {said}.",
                "why": (
                    "A subtitle would sit under the buttons or caption a platform adds."
                    if fit
                    else "Some words may have been repeated by mistake."
                ),
                "action": {
                    "label": "Check the subtitles",
                    "link": s.get("link") or f"#/clips/{s['clip_id']}",
                },
                "at": s.get("created_at"),
            }
        )
    from .framing_review import TALK_HOLD

    for f in framing or []:  # framing_review: a gaming clip that would post the whole frame, or a talk clip
        talk = str(f.get("why") or "").startswith(TALK_HOLD.split("(")[0])
        avatar = not talk and bool(f.get("avatar"))  # avatar_find: a suggestion to confirm or reject
        out.append(
            {
                "key": f"framing:{f['clip_id']}",
                "type": "Layout check",
                "kind": "hold",
                "subject": f.get("title") or f"Clip {f['clip_id']}",
                "what": ("Held before posting: the layout of this clip of people talking on camera is not "
                         "verified." if talk else "Held before posting: no camera was found, but something "
                         "that looks like the streamer's avatar was. Confirm or reject it on the clip's page."
                         if avatar else "Held before posting: the camera split could not be "
                         "confirmed, so it would post with the whole frame."),
                "why": _trim(f.get("why")) or "No camera split was found.",
                "action": {"label": ("Open the clip" if talk else "Check the avatar" if avatar
                                     else "Pick the layout"),
                           "link": f"#/clips/{f['clip_id']}"},
                "at": f.get("created_at"),
            }
        )
    dests = {d["id"]: d for d in destinations}
    groups: dict[tuple, list[dict]] = {}
    for d in deliveries:
        st, dest = d.get("status"), dests.get(d.get("destination_id")) or {}
        label = dest.get("label") or "a destination"
        clip = d.get("clip_title") or f"Clip {d.get('clip_id')}"
        link = f"#/clips/{d.get('clip_id')}"
        if st == "failed":
            out.append(
                {
                    "key": f"failed:{d['id']}",
                    "type": "Posting error",
                    "kind": "error",
                    "subject": clip,
                    "what": f"Posting to {label} failed.",
                    "why": (
                        f"Reason recorded: {_trim(d.get('last_error'))}"
                        if d.get("last_error")
                        else "No reason was recorded."
                    ),
                    "action": {"label": "Open the clip", "link": link},
                    "at": d.get("updated_at"),
                }
            )
        elif st == "needs_confirmation" or (
            st == "uncertain" and now - float(d.get("updated_at") or now) > STUCK_S
        ):
            out.append(
                {
                    "key": f"unconfirmed:{d['id']}",
                    "type": "Posting not confirmed",
                    "kind": "uncertain",
                    "subject": clip,
                    "what": f"It is not known whether this clip reached {label}.",
                    "why": (
                        "The upload started but the platform did not confirm it, so it may already be "
                        "there. The app does not send it again until this is settled."
                    ),
                    "action": {"label": "Check it on the clip page", "link": link},
                    "at": d.get("updated_at"),
                }
            )
        elif st in ("paused", "held", "blocked"):
            groups.setdefault((st, d.get("destination_id")), []).append(d)
    for (st, did), ds in sorted(groups.items(), key=lambda kv: (kv[0][0], str(kv[0][1]))):
        label = (dests.get(did) or {}).get("label") or "a destination"
        n = len(ds)
        clips = f"{n} {'clip' if n == 1 else 'clips'}"
        at = max(float(x.get("updated_at") or 0) for x in ds)
        if st == "paused":
            out.append(
                {
                    "key": f"paused:{did}",
                    "type": "Sign in again",
                    "kind": "error",
                    "subject": label,
                    "what": f"Posting to {label} is paused: {clips} waiting.",
                    "why": f"The sign-in for {label} expired. Nothing is sent there until you sign in again.",
                    "action": {"label": "Sign in on Destinations", "link": "#/destinations"},
                    "at": at,
                }
            )
        elif st == "blocked":
            out.append(
                {
                    "key": f"blocked:{did}",
                    "type": "Destination turned off",
                    "kind": "setup",
                    "subject": label,
                    "what": f"{clips} wait because {label} is turned off.",
                    "why": "Nothing is sent to a destination that is turned off.",
                    "action": {"label": "Turn it on in Destinations", "link": "#/destinations"},
                    "at": at,
                }
            )
        else:
            out.append(
                {
                    "key": f"held:{did}",
                    "type": "Waiting for you",
                    "kind": "hold",
                    "subject": label,
                    "what": f"{clips} wait for you to press Post for {label}.",
                    "why": "They are held, not failed: manual posting, or the clip changed after qualifying.",
                    "action": {"label": "Review the clips", "link": "#/clips"},
                    "at": at,
                }
            )
    for d in destinations:  # a destination already listed for its paused posts is not listed twice
        if (
            d.get("enabled")
            and d.get("status") in ("needs_reconnect", "error")
            and ("paused", d["id"]) not in groups
        ):
            out.append(
                {
                    "key": f"destination:{d['id']}",
                    "type": "Sign in again",
                    "kind": "error",
                    "subject": d.get("label") or "A destination",
                    "what": f"{d.get('label') or 'This destination'} needs you to sign in again.",
                    "why": _trim(d.get("status_detail"))
                    or "The platform no longer accepts the saved sign-in.",
                    "action": {"label": "Sign in on Destinations", "link": "#/destinations"},
                    "at": None,
                }
            )
    out += _route(route)
    sel = selection or {}
    ready, off = int(sel.get("ready") or 0), int(sel.get("off_topic") or 0)
    if ready >= SUMMARY_MIN and not sel.get("qualified") and off >= SUMMARY_SHARE * ready:
        top = ", ".join(f"{c} {n}" for c, n in (sel.get("top") or [])[:3])
        fmts = " or ".join(sel.get("formats") or []) or "the chosen format"
        out.append(
            {
                "key": "selection",
                "type": "Outside the chosen formats",
                "kind": "setup",
                "subject": f"Last {int(sel.get('hours') or 24)} hours",
                "what": (
                    f"{off} of {ready} ready clips were outside {fmts}. "
                    f"{int(sel.get('qualified') or 0)} qualified for posting."
                ),
                "why": (
                    f"Most were {top}. A clip qualifies only when it matches a format chosen for its channel."
                    if top
                    else "A clip qualifies only when it matches a format chosen for its channel."
                ),
                "action": {"label": "Choose formats for channels", "link": "#/channels"},
                "at": None,
            }
        )
    return out


def selection_summary(clips: list[dict], hours: float, formats: list[str]) -> dict:
    """From recent clip rows (status, trigger): how many were ready, qualified, and off-topic, and their
    commonest categories."""
    ready = [c for c in clips if c.get("status") == "ready"]
    qualified = off = 0
    cats: Counter = Counter()
    for c in ready:
        t = c.get("trigger") or {}
        sel = t.get("selection") or {}
        if any(isinstance(v, dict) and v.get("decision") == "qualified" for v in sel.values()):
            qualified += 1
        topic = t.get("topic") or {}
        if str(topic.get("state") or "").endswith("off_topic"):
            off += 1
            cats[topic.get("category") or "unknown"] += 1
    return {
        "hours": hours,
        "ready": len(ready),
        "qualified": qualified,
        "off_topic": off,
        "formats": formats,
        "top": cats.most_common(3),
    }
