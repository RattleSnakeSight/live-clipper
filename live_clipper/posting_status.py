"""Where a clip stands on each platform it is meant for, from recorded evidence only: a clip in the
library ("Ready") is not therefore posted, a clip that qualified is not therefore sent, and a missing record
is shown as "nothing recorded", not as "not sent".

Evidence per platform:
- the app's own deliveries (several versions or attempts are all kept: the best result is shown, and an
  attempt that failed or whose result is not known is still mentioned);
- the Metricool sender's claim rows: owner "metricool:...", occupies=1 and pending=0 is posted only where the
  sender's receipt for that clip and network shows the post public (publish.social.confirmed: PUBLISHED with a
  link to the post); without one it was handed over and its outcome is not known here; pending=1 is claimed
  but not confirmed; a released row (occupies=0) proves nothing and is never shown as posted.
States: posted (public, with its link when recorded), private (uploaded, not public), draft (saved, not
public), accepted (handed over, not public yet), uploading, waiting, you (waits for Post), blocked, failed,
cancelled, unknown (an upload whose result is not known), handed (settled by the Metricool sender, no receipt
shows it public), claimed (Metricool claim, not confirmed), released (claim given back), none (nothing
recorded)."""

from __future__ import annotations

NAMES = {"youtube": "YouTube", "tiktok": "TikTok", "instagram": "Instagram"}
LABELS = {
    "posted": "posted",
    "sender_posted": "posted (confirmed by the Metricool sender)",
    "private": "uploaded as private, not public",
    "draft": "saved as a draft, not public",
    "accepted": "accepted by the platform, not public yet",
    "uploading": "uploading",
    "waiting": "waiting to be sent",
    "you": "waiting for you to press Post",
    "blocked": "blocked",
    "failed": "failed",
    "cancelled": "cancelled",
    "unknown": "result not known",
    "handed": "handed to the Metricool sender, no receipt shows it public",
    "claimed": "claimed by the Metricool sender, not confirmed",
    "released": "Metricool claim given back, not posted by it",
    "none": "nothing recorded",
}
DELIVERY = {
    "published": "posted",
    "private": "private",
    "draft": "draft",
    "accepted": "accepted",
    "processing": "accepted",
    "uploading": "uploading",
    "queued": "waiting",
    "waiting_language": "waiting",
    "held": "you",
    "paused": "blocked",
    "blocked": "blocked",
    "disallowed": "blocked",
    "failed": "failed",
    "cancelled": "cancelled",
    "uncertain": "unknown",
    "needs_confirmation": "unknown",
}
BEST = [
    "posted",
    "sender_posted",
    "private",
    "draft",
    "accepted",
    "uploading",
    "unknown",
    "handed",
    "claimed",
    "waiting",
    "you",
    "blocked",
    "failed",
    "cancelled",
    "released",
    "none",
]
WORRY = {"failed", "unknown"}  # never hidden behind a better result of another attempt


def _safe(url) -> str | None:
    u = str(url or "")
    return u if u.startswith("https://") and " " not in u and len(u) < 500 else None


def outcome(
    deliveries: list[dict],
    claims: list[dict],
    intended: list[str],
    selection: dict | None,
    captions: dict | None = None,
    confirmed: dict | None = None,
) -> dict:
    """deliveries: {provider, status, url}; claims: {owner, network, occupies, pending}; intended: the
    platforms the clip's channel posts to; confirmed: {network: post link} of the sender's receipts that show
    the post public. Returns {platforms: {name: {state, label, url, also}}, summary}."""
    seen: dict[str, list[tuple[str, str | None]]] = {}
    for d in deliveries:
        p = d.get("provider")
        if p in NAMES:
            st = DELIVERY.get(str(d.get("status")), "unknown")
            seen.setdefault(p, []).append((st, _safe(d.get("url")) if st == "posted" else None))
    confirmed = confirmed or {}
    for c in claims:
        p = c.get("network")
        if p in NAMES and str(c.get("owner") or "").startswith("metricool:"):
            st = ("released" if not c.get("occupies") else "claimed" if c.get("pending")
                  else "sender_posted" if p in confirmed else "handed")
            seen.setdefault(p, []).append((st, _safe(confirmed.get(p)) if st == "sender_posted" else None))
    out: dict[str, dict] = {}
    for p in NAMES:
        if p not in seen and p not in (intended or []):
            continue
        states = seen.get(p) or [("none", None)]
        best = min(states, key=lambda s: BEST.index(s[0]))
        also = sorted({LABELS[s] for s, _ in states if s in WORRY and s != best[0]})
        out[p] = {"state": best[0], "label": LABELS[best[0]], "url": best[1], "also": also}
    if any(v["state"] != "none" for v in out.values()):
        parts = []
        for p, v in out.items():
            extra = f" (another attempt: {', '.join(v['also'])})" if v["also"] else ""
            parts.append(f"{NAMES[p]} {v['label']}{extra}")
        summary = " · ".join(parts)
    else:
        summary = _no_record(selection or {}, captions or {})
    return {"platforms": out, "summary": summary}


def _no_record(selection: dict, captions: dict) -> str:
    decisions = [v for v in selection.values() if isinstance(v, dict)]
    if any(d.get("decision") == "qualified" for d in decisions):
        return "Qualified for posting; no send is recorded"
    for word, text in (("held", "Held"), ("rejected", "Not chosen for posting")):
        hit = next((d for d in decisions if d.get("decision") == word), None)
        if hit:
            why = (hit.get("reasons") or [""])[0]
            return f"{text}: {why}" if why else text
    asr = captions.get("asr") or {}
    if asr.get("speech_status") == "no_speech":
        return "No posting decision: no speech was found in the clip"
    notes = [
        str((v or {}).get("note") or "") for k, v in captions.items() if k != "asr" and isinstance(v, dict)
    ]
    if note := next((n for n in notes if n), ""):
        return f"No posting decision: {note}"
    return "No posting decision is recorded"


def collect(q, clip: dict, channel: dict | None, hb: dict | None = None) -> dict:
    """outcome() for one clip from the database (q(sql, *params) -> rows); a missing table is no record.
    hb: the Metricool sender's heartbeat; its receipts folder is read only when the sender settled a claim."""
    try:
        ds = [
            dict(r)
            for r in q(
                "SELECT t.provider AS provider, d.status AS status, d.provider_url AS url "
                "FROM publish_deliveries d JOIN publish_destinations t ON t.id = d.destination_id "
                "WHERE d.clip_id = ? AND t.provider != 'test'",
                clip["id"],
            )
        ]
    except Exception:  # noqa: BLE001 - publishing not set up: no records
        ds = []
    try:
        cl = [
            dict(r)
            for r in q(
                "SELECT owner, network, occupies, pending FROM local_english_claims WHERE clip_id = ?",
                clip["id"],
            )
        ]
    except Exception:  # noqa: BLE001 - no Metricool sender here: no claims
        cl = []
    intended = list((channel or {}).get("publish_platforms") or [])
    trig = clip.get("trigger") or {}
    conf = {}
    if any(c["occupies"] and not c["pending"] and str(c["owner"]).startswith("metricool:") for c in cl):
        from .publish.social import confirmed

        conf = {n: r["url"] for n, r in confirmed(hb, clip["id"]).items()}
    return outcome(ds, cl, intended, trig.get("selection"), clip.get("captions"), conf)
