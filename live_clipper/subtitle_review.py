"""Subtitles a person should check before a clip is posted: the second listen (captions.asr.timing_review)
found a phrase repeated with squeezed timing. Such a clip is held everywhere (selection gate, the publishing
worker; the private sender reads the same rule) until someone marks the version they saw as checked. A check
covers those findings and those finished videos only: a new analysis or a new final opens it again."""
from __future__ import annotations

import hashlib
import json
import time

HOLD = ("the subtitle timing needs a person to look (a phrase was heard repeated with squeezed timing); "
        "check it on the clip page and mark it as checked")


def findings(clip: dict | None) -> list[dict]:
    asr = ((clip or {}).get("captions") or {}).get("asr") or {}
    return [f for f in (asr.get("timing_review") or []) if isinstance(f, dict)]


def shown(clip: dict | None) -> list[dict]:
    """The findings with their time on the clip as it is now: a trim moves the clock the times were heard on.
    at is None when the moment was cut away, or when the finding does not say which clock it was heard on
    (older findings): start then keeps the original time and nothing claims it still matches."""
    asr = ((clip or {}).get("captions") or {}).get("asr") or {}
    files = (clip or {}).get("files") or {}
    origin = asr.get("analysed_trim_in")
    dur = float(files.get("duration") or 0)
    out = []
    for f in findings(clip):
        at = None
        if origin is not None:
            at = float(f.get("start") or 0) - (float(files.get("trim_in") or 0) - float(origin))
            if at < 0 or (dur and at > dur):
                at = None
        out.append({"phrase": f.get("phrase"), "copies": f.get("copies"), "action": f.get("action"),
                    "start": f.get("start"), "at": round(at, 1) if at is not None else None,
                    "known_clock": origin is not None})
    return out


def token(clip: dict | None) -> str:
    """Names what a person looks at: the findings and the version of every finished video."""
    finals = ((clip or {}).get("files") or {}).get("final_version") or {}
    raw = json.dumps([findings(clip), finals], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def pending(clip: dict | None) -> bool:
    if not findings(clip):
        return False
    checked = (((clip or {}).get("trigger") or {}).get("review") or {}).get("subtitles") or {}
    return checked.get("token") != token(clip)


NO_VIDEO = "There is no finished video to check yet. It is made when the clip is ready; check it then."
CHANGED = ("This clip changed since you opened it (an edit or a new analysis). Look at it again, then mark "
           "it as checked.")


def mark_checked(store, clip_id: int, seen: str, files_ok=None) -> str | None:
    """Record that a person checked the version named by `seen` (from the page they looked at). Returns None
    when recorded, else why not (nothing is recorded then). One transaction: the clip is re-read, and only the
    subtitle record is written, so a concurrent change elsewhere on the clip is kept. files_ok(clip): the
    finished files are really there."""
    with store._lock, store.tx():
        clip = store.clip(clip_id)
        if not clip or gone(clip):
            return "This clip was removed or rejected, so there is nothing to post."
        files = clip.get("files") or {}
        if files.get("editing") or files.get("edit_incomplete"):
            return ("This clip is being edited, or its last edit did not finish. Check it once the edit is "
                    "done.")
        if not findings(clip):
            return "There is nothing to check on this clip."
        if not files.get("final") or (files_ok is not None and not files_ok(clip)):
            return NO_VIDEO
        if seen != token(clip):
            return CHANGED
        if not pending(clip):
            return "These subtitles are already marked as checked."
        store.merge_json("clips", clip_id, "trigger", {"review": {"subtitles": {
            "token": seen, "at": round(time.time(), 3)}}})
    return None


def gone(clip: dict) -> bool:
    """No longer something to look at: removed, expired or rejected."""
    trig = clip.get("trigger") or {}
    return (clip.get("status") in ("discarded", "expired", "failed") or bool(trig.get("media_removed"))
            or ((trig.get("review") or {}).get("gameplay") or {}).get("state") == "rejected")
