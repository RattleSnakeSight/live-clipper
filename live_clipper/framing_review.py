"""A gaming clip must not post with the whole frame by accident: when the finished video that would be sent
was rendered with the whole frame ("fit") because the automatic layout found no camera split, the clip waits
for a person everywhere (the selection gate, the publishing worker for queued deliveries, Post and Retry, an
explicit Publish, a forced hand-off, the Notifications bell; the private sender checks the same rule at plan
and claim).

What is checked is the finished video itself: files.final_layout[lang][final_version] (render.snapshot,
written by every render), so a layout chosen afterwards counts only once a matching video has been rendered.
A clip is gaming when its preset asked for the camera split (layout.framing_posting) or the gameplay check
found the game on screen. A person's deliberate choice of the whole frame (requested "fit") is respected;
other formats (talk, IRL) are never held here."""
from __future__ import annotations

HOLD = ("held for review: the camera split could not be confirmed for this gaming clip ({why}); pick the "
        "layout on the clip's page to post it")
GAMING_KINDS = ("gameplay", "reaction")  # editorial kinds with the game on screen (as framing.GAMING_KINDS)


def gaming(clip: dict) -> bool:
    if (clip.get("layout") or {}).get("framing_posting"):
        return True
    from . import editorial

    return (editorial.current(clip) or {}).get("kind") in GAMING_KINDS


def _rendered(clip: dict, lang: str) -> dict | None:
    """The layout record of the finished video of `lang` as it is now, or None when there is none."""
    files = clip.get("files") or {}
    if not (files.get("final") or {}).get(lang):
        return None
    version = str((files.get("final_version") or {}).get(lang, ""))
    snap = ((files.get("final_layout") or {}).get(lang) or {}).get(version)
    if snap is None:  # a video made before the record existed: judged by the layout it was made from
        lay = clip.get("layout") or {}
        res = lay.get("resolved") or {}
        return {"requested": lay.get("mode", "fit"), "mode": res.get("mode", "fit"),
                "framing_skipped": res.get("framing_skipped"), "fallback": res.get("fallback")}
    return snap


def reason(clip: dict | None, lang: str | None = None) -> str | None:
    """Why the clip (its `lang` video, or any of its videos) waits for a person, or None."""
    if not clip or not gaming(clip):
        return None
    langs = [lang] if lang else sorted((clip.get("files") or {}).get("final") or {})
    for lg in langs:
        snap = _rendered(clip, lg)
        if snap and snap.get("mode") == "fit" and snap.get("requested") != "fit":
            why = snap.get("framing_skipped") or snap.get("fallback") or "no camera split was found"
            return HOLD.format(why=str(why).rstrip("."))
    return None


def pending(clip: dict | None, lang: str | None = None) -> bool:
    return reason(clip, lang) is not None
