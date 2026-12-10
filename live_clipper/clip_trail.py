"""What happened to one clip, read-only, from what the app already stores: capture and routing (trigger),
the selection decision per language, the editorial verdict, the holds that apply now (framing_review,
subtitle_review), the automatic recoveries that ran (files.layout_repair, files.payoff_tail, the presence
check in the final's render record), each delivery, and the companion sender's claim rows when that table
exists and its receipts when its heartbeat names their folder.

trail() returns {"stages": [{key, title, status, reason, ...}], "platforms": {name: {state, label}},
"next": str, "audience": None}. Platforms are counted per platform (YouTube, TikTok, Instagram): the app's
deliveries and the companion sender's claims together; the test destination and anything else are shown but
never counted. Only a published delivery with a public link or public time is public evidence ("done").
A claim is evidence, not proof, and never carries a link: pending=1 is in progress, pending=0 with
occupies=1 was handed to the sender (not confirmed here), pending=0 with occupies=0 was released (no
confirmed post). The sender's own receipts (publish.social.clip_receipts, read-only) replace its claim row
on their network: published with a link to the post (without one: "published, link not verified", never
public), refused (ERROR, with the provider's reason), cooling down until a time, a draft, scheduled (only a
PENDING or SCHEDULED planner status, or a planned time with no status; ERROR and DRAFT win over a planned
time), uncertain, or unknown (any other status, or neither); an unreadable receipt is listed and never
counted.
"next" is derived from those fields only. Audience numbers
(views, likes) are not stored by the app: "audience" stays None until a later step records them."""

from __future__ import annotations

import time

from . import framing_review
from . import subtitle_review as SR
from .posting_status import NAMES

PERSON = ("held", "needs_confirmation", "paused")  # a delivery that waits for a person
MOVING = ("queued", "uploading", "processing", "uncertain", "waiting_language")
DONE = ("posted",)  # only public evidence in the app counts as finished on a platform
SCHEDULED = ("PENDING", "SCHEDULED")  # planner statuses that say a receipt's post is scheduled
# a platform's state, best first; a delivery status maps onto one of them
RANK = [
    "posted",
    "unlinked",
    "unverified",
    "scheduled",
    "handed",
    "private",
    "draft",
    "moving",
    "uncertain",
    "unknown",
    "cooling",
    "person",
    "error",
    "failed",
    "released",
    "stopped",
    "none",
]
LABELS = {
    "posted": "public",
    "unlinked": "published by the provider, no public link recorded here",
    "unverified": "published, link not verified",
    "handed": "handed to the companion sender, not confirmed here",
    "scheduled": "scheduled by the companion sender, not public yet",
    "uncertain": "uncertain: the companion sender does not know whether it was sent",
    "unknown": "outcome unknown: the companion sender's receipt does not say it was scheduled or posted",
    "cooling": "refused by the network, cooling down",
    "private": "uploaded as private, not public",
    "draft": "saved as a draft, not public",
    "moving": "in progress",
    "person": "waiting for a person",
    "error": "error reported by the companion sender",
    "failed": "failed",
    "stopped": "not sent",
    "none": "nothing recorded",
    "released": "released by the companion sender, no confirmed post",
}
STATE = {
    "published": "posted",
    "private": "private",
    "draft": "draft",
    "failed": "failed",
    **dict.fromkeys(MOVING, "moving"),
    **dict.fromkeys(PERSON, "person"),
}


def _hm(t) -> str:
    return time.strftime("%H:%M", time.localtime(float(t)))


def _and(names: list[str]) -> str:
    return " and ".join([", ".join(names[:-1]), names[-1]] if len(names) > 1 else names)


def _capture(t: dict) -> dict:
    bits = [str(t.get("kind") or "unknown trigger")]
    if t.get("score"):
        bits.append(f"score {float(t['score']):.1f}")
    if t.get("unique_users"):
        bits.append(f"{t['unique_users']} chatters")
    if cat := (t.get("topic") or {}).get("category"):
        bits.append(f"category {cat}")
    if t.get("format_id"):
        bits.append(f"format {t['format_id']}")
    r = t.get("routing") or {}
    status = "held" if r.get("held") else "done"
    if r.get("held"):
        bits.append(f"routing held: {r['held']}")
    elif r.get("by"):
        bits.append(f"routed by {r['by']}")
    return {"key": "capture", "title": "Capture", "status": status, "reason": ", ".join(bits)}


def trail(
    clip: dict, deliveries: list[dict], claims: list[dict], now: float, receipts: list[dict] = ()
) -> dict:
    t, f = clip.get("trigger") or {}, clip.get("files") or {}
    finals = sorted(f.get("final") or {})
    sel = t.get("selection") or {}
    stages = [_capture(t)]
    for lg in sorted(set(finals) | set(sel)) or [clip.get("source_lang") or "en"]:
        if lg == "any" and finals:
            continue  # shown under each finished language instead
        d = sel.get(lg) or (sel.get("any") if lg in finals else None)
        d = d if isinstance(d, dict) else {"reasons": ["no selection decision is recorded for this language"]}
        stages.append(
            {
                "key": f"selection:{lg}",
                "title": f"Selection ({lg})",
                "status": d.get("decision") or "none",
                "reason": "; ".join(d.get("reasons") or []),
            }
        )
    ed = t.get("editorial")
    if isinstance(ed, dict):
        stages.append(
            {
                "key": "editorial",
                "title": "Editorial check",
                "status": ed.get("state") or "none",
                "reason": f"{ed.get('kind') or 'no kind'}: {ed.get('reason') or ''}".rstrip(": "),
            }
        )
    holds = []
    if finals:
        why = framing_review.reason(clip)
        holds += [why] if why else []
        stages.append(
            {
                "key": "framing",
                "title": "Framing check",
                "status": "held" if why else "done",
                "reason": why or "no framing hold",
            }
        )
    if SR.findings(clip):
        pending = SR.pending(clip)
        holds += [SR.HOLD] if pending else []
        stages.append(
            {
                "key": "subtitles",
                "title": "Subtitle check",
                "status": "held" if pending else "done",
                "reason": SR.HOLD if pending else "checked by a person",
            }
        )
    for lg, rec in sorted((f.get("layout_repair") or {}).items()):
        if isinstance(rec, dict):
            stages.append(
                {
                    "key": f"repair:{lg}",
                    "title": f"Automatic layout repair ({lg})",
                    "status": rec.get("result") or "none",
                    "reason": rec.get("why") or f"attempt {rec.get('attempt') or 1}",
                }
            )
    if isinstance(tail := f.get("payoff_tail"), dict):
        added = tail.get("added_s")
        stages.append(
            {
                "key": "payoff_tail",
                "title": "Payoff tail",
                "status": "done" if added else "started",
                "reason": str(tail.get("reason") or "") + (f"; added {float(added):.1f} s" if added else ""),
            }
        )
    for lg in finals:
        p = (framing_review._record(clip, lg) or {}).get("presence")
        if isinstance(p, dict):
            stages.append(
                {
                    "key": f"presence:{lg}",
                    "title": f"Camera presence check ({lg})",
                    "status": "passed" if p.get("ok") else "failed",
                    "reason": f"found in {p.get('matched', 0)} of {p.get('of', 0)} frames"
                    + (f" ({p['reason']})" if p.get("reason") else ""),
                }
            )
    seen: dict[str, list[tuple[str, str]]] = {}  # platform -> [(state, label)]
    waits, moving = [], []
    for d in deliveries:
        h = d.get("history") or []
        detail = str((h[-1] if h and isinstance(h[-1], dict) else {}).get("detail") or "")
        name = d.get("label") or d.get("provider") or "destination"
        st, nxt = d.get("status") or "", float(d.get("next_attempt_at") or 0)
        why = d.get("last_error") or detail
        stages.append(
            {
                "key": f"delivery:{d.get('id')}",
                "title": f"{name} ({d.get('language')})",
                "status": st,
                "reason": why,
                "detail": detail,
                "attempts": d.get("attempts") or 0,
                "url": d.get("provider_url") or None,
                "public_at": d.get("public_at"),
                "next_attempt_at": nxt or None,
                "delivery": True,
            }
        )
        if d.get("provider") in NAMES:
            ps = "moving" if st == "failed" and nxt > now else STATE.get(st, "stopped")  # a retry is due
            if ps == "posted" and not (d.get("provider_url") or d.get("public_at")):
                ps = "unlinked"  # public evidence is a link or a public time, not the status alone
            more = f" ({why})" if why and ps in ("failed", "stopped") else ""
            seen.setdefault(d["provider"], []).append((ps, LABELS[ps] + more))
        if st in PERSON:
            holds.append(f"{name}: {detail or st}")
        elif st in ("queued", "failed") and nxt > now:
            waits.append(f"{name}: {detail or st}; next try at {_hm(nxt)}")
        elif st in MOVING:
            moving.append(f"{name}: {detail or st}")
    told = set()
    for r in receipts:
        net = r["network"]
        name = NAMES.get(net, net)
        key, title = f"receipt:{net}", f"Companion sender on {name}"
        if r.get("unreadable"):
            why = "its receipt for this clip could not be read; skipped"
            stages.append({"key": key, "title": title, "status": "unreadable", "reason": why})
            continue
        told.add(net)
        pl, until = r.get("planner"), r.get("cooldown_until") or 0
        if r["state"] != "accepted":
            st = "uncertain"
        elif pl == "PUBLISHED":
            st = "posted" if r.get("url") else "unverified"  # no link to the post itself: not public evidence
        elif pl == "ERROR":
            st = "cooling" if until > now else "error"
        elif pl == "DRAFT":
            st = "draft"
        elif pl in SCHEDULED or (not pl and r.get("planned_at")):
            st = "scheduled"
        else:
            st = "unknown"  # an unrecognized status, or no status and no planned time: no evidence either way
        label = LABELS[st] + (f" until {_hm(until)}" if st == "cooling" else "")
        label += f" ({r['detail']})" if r.get("detail") else ""
        when = r.get("published_at") if st in ("posted", "unverified") else r.get("planned_at")
        at = f" at {_hm(when)}" if when else ""
        stages.append({"key": key, "title": title, "status": st, "reason": label + at, "url": r.get("url")})
        seen.setdefault(net, []).append((st, label))
        if st == "cooling":
            waits.append(f"{name}: {label}")
        elif st in ("scheduled", "uncertain"):
            moving.append(f"{name}: {label}")
    for c in claims:
        owner, net = str(c.get("owner") or ""), str(c.get("network") or "?")
        if owner.startswith("native:") or net in told:
            continue  # the app's own delivery rows, or the sender's receipt, say the same
        raw = str(c.get("state") or c.get("status") or "")  # only where the sender's table records one
        st = (
            "error"
            if raw.upper() == "ERROR"
            else "moving"
            if c.get("pending")
            else "handed"
            if c.get("occupies")
            else "released"
        )
        more = str(c.get("reason") or ("" if st == "error" else raw))  # the row's own words, if any
        label = LABELS[st] + (
            f" ({more})" if more else " (reason with the sender)" if st == "released" else ""
        )
        at = f" at {_hm(c['post_time'])}" if c.get("post_time") else ""
        stages.append(
            {
                "key": f"claim:{owner}",
                "title": f"Companion sender on {NAMES.get(net, net)}",
                "status": st,
                "reason": f"{label}{at}",
            }
        )
        if net in NAMES:
            seen.setdefault(net, []).append((st, label))
        if st == "error":
            holds.append(f"the companion sender reports {raw} for {NAMES.get(net, net)}")
        elif st == "moving":
            moving.append(f"the companion sender has not confirmed {NAMES.get(net, net)} yet (claimed{at})")
    plats = {}
    for p in NAMES:
        if p in seen:
            st, label = min(seen[p], key=lambda s: RANK.index(s[0]))
            plats[p] = {"state": st, "label": label}
    return {
        "stages": stages,
        "platforms": plats,
        "next": _next(clip, sel, holds, waits, moving, plats),
        "audience": None,
    }


def _summary(plats: dict) -> str:
    """'public on YouTube and Instagram; TikTok released by ...': platforms grouped by what happened."""
    groups: dict[str, list[str]] = {}
    for p, v in plats.items():
        groups.setdefault(v["label"], []).append(NAMES[p])
    posted = groups.pop(LABELS["posted"], [])
    parts = [f"public on {_and(posted)}"] if posted else []
    return "; ".join(parts + [f"{_and(names)} {label}" for label, names in groups.items()])


def _next(clip, sel, holds, waits, moving, plats) -> str:
    done = [p for p, v in plats.items() if v["state"] in DONE]
    summary = _summary(plats)
    removed = clip.get("status") == "expired" or bool((clip.get("trigger") or {}).get("media_removed"))
    if removed:
        return (
            f"files removed after posting: {summary}"
            if done
            else "expired: the files were removed; " + (summary or "no public record")
        )
    if clip.get("status") == "discarded":
        return "discarded before it was finished"
    if clip.get("status") == "failed":
        return f"stopped: {clip.get('error') or 'the clip failed'}"
    if clip.get("status") != "ready":
        return f"being made ({clip.get('status')})"
    decisions = [v for v in sel.values() if isinstance(v, dict)]
    held = [v for v in decisions if v.get("decision") == "held"]
    if held and not any(v.get("decision") == "qualified" for v in decisions):
        holds.insert(0, (held[0].get("reasons") or ["held by the selection"])[0])
    if plats and len(done) == len(plats):  # already out everywhere: a hold only restricts
        out = f"done: {summary} ({len(done)} of {len(plats)} platforms)"
        return out + (f"; any further sending is restricted: {holds[0]}" if holds else "")
    step = (
        f"held for a person: {holds[0]}"
        if holds
        else f"waiting: {waits[0]}"
        if waits
        else f"in progress: {moving[0]}"
        if moving
        else ""
    )
    if done:  # lead with what already went out
        return f"{summary}" + (f"; next: {step}" if step else "")
    if step:
        return step
    if summary:
        return f"no public post: {summary}"
    if decisions and all(v.get("decision") == "rejected" for v in decisions):
        return f"stopped: not chosen for posting ({(decisions[0].get('reasons') or ['no reason'])[0]})"
    return "nothing sent yet: no delivery is recorded"
