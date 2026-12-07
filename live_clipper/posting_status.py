"""Where a clip stands on each platform, from what is recorded and nothing else: a clip in the library
("Ready") is not therefore posted, and a clip that qualified is not therefore sent. Pure: rows in, a summary
out.

Per platform: confirmed (the platform or the Metricool sender reported it published), accepted (handed over,
not confirmed yet), waiting (queued to send), you (waits for Post), blocked, failed, unknown (an upload whose
result is not known), not_sent."""

from __future__ import annotations

NAMES = {"youtube": "YouTube", "tiktok": "TikTok", "instagram": "Instagram"}
LABELS = {
    "confirmed": "posted",
    "accepted": "sent, not confirmed yet",
    "waiting": "waiting to be sent",
    "you": "waiting for you to press Post",
    "blocked": "blocked",
    "failed": "failed",
    "unknown": "result not known",
    "not_sent": "not sent",
}
DELIVERY = {
    "published": "confirmed",
    "private": "confirmed",
    "draft": "confirmed",
    "accepted": "accepted",
    "processing": "accepted",
    "uploading": "accepted",
    "queued": "waiting",
    "waiting_language": "waiting",
    "held": "you",
    "paused": "blocked",
    "blocked": "blocked",
    "disallowed": "blocked",
    "failed": "failed",
    "cancelled": "failed",
    "uncertain": "unknown",
    "needs_confirmation": "unknown",
}
RANK = ["confirmed", "accepted", "unknown", "waiting", "you", "blocked", "failed", "not_sent"]


def outcome(deliveries: list[dict], claims: list[dict], selection: dict | None) -> dict:
    """deliveries: {provider, status, url} of real destinations; claims: the Metricool sender's {network,
    pending} rows for this clip; selection: trigger.selection. Returns {platforms: {name: {state, label,
    via}}, summary}."""
    out: dict[str, dict] = {}
    for d in deliveries:
        p = d.get("provider")
        if p not in NAMES:
            continue
        st = DELIVERY.get(str(d.get("status")), "unknown")
        if p not in out or RANK.index(st) < RANK.index(out[p]["state"]):
            out[p] = {"state": st, "label": LABELS[st], "via": "direct", "url": d.get("url") or None}
    for c in claims:
        p = c.get("network")
        if p not in NAMES or p in out:
            continue
        st = "accepted" if c.get("pending") else "confirmed"
        out[p] = {
            "state": st,
            "label": LABELS[st] + (" by the Metricool sender" if st == "confirmed" else ""),
            "via": "metricool",
            "url": None,
        }
    if out:
        summary = " · ".join(f"{NAMES[p]} {v['label']}" for p, v in sorted(out.items(), key=lambda kv: kv[0]))
    else:
        summary = _not_sent(selection or {})
    return {"platforms": out, "summary": summary}


def _not_sent(selection: dict) -> str:
    decisions = [v for v in selection.values() if isinstance(v, dict)]
    if any(d.get("decision") == "qualified" for d in decisions):
        return "Qualified, not sent yet"
    for word, text in (("held", "Held"), ("rejected", "Not chosen for posting")):
        hit = next((d for d in decisions if d.get("decision") == word), None)
        if hit:
            why = (hit.get("reasons") or [""])[0]
            return f"{text}: {why}" if why else text
    return "Not sent: no posting decision yet"
