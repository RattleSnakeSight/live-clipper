"""A gaming clip whose preset asks for the camera split (layout.framing_posting) must not post with the whole
frame by default: when its finished video fell back to "fit" (no camera split could be confirmed), the clip is
held everywhere (the selection gate, the publishing worker for queued deliveries, a manual Post, the
Notifications bell; the private sender only plans clips the selection qualified) until a person picks the
layout on the clip's page. Choosing any layout there (the layout is then no longer "auto") lifts the hold;
nothing else does."""
from __future__ import annotations

HOLD = ("held for review: the camera split could not be confirmed for this gaming clip ({why}); pick the "
        "layout on the clip's page to post it")


def reason(clip: dict | None) -> str | None:
    """Why the clip waits for a person, or None."""
    lay = (clip or {}).get("layout") or {}
    res = lay.get("resolved") or {}
    if lay.get("mode") != "auto" or not lay.get("framing_posting") or res.get("mode") != "fit":
        return None
    why = res.get("framing_skipped") or res.get("fallback") or "no camera split was found"
    return HOLD.format(why=str(why).rstrip("."))


def pending(clip: dict | None) -> bool:
    return reason(clip) is not None
