"""A person's check of a talking clip's finished video whose layout needs a person (talk_layout.verified: a
part with warnings, for example another person's video on screen). Such a video is held everywhere
(framing_review: the selection gate, the publishing worker, Post and Retry, and the private sender, which
reads the same rule) until someone looks at that exact video and marks it as checked. The check names the
video's version and the record of its parts: a new render, an edit or a trim opens it again. Nothing else is
accepted by it: a layout that is incomplete, of an older talk version or not a verified kind stays held.

trigger.review.talk[lang] = {"token", "at"}."""
from __future__ import annotations

import hashlib
import json
import time


def _snap(clip: dict | None, lang: str) -> dict | None:
    from .framing_review import _record

    return _record(clip or {}, lang) if clip else None


def flags(clip: dict | None, lang: str) -> list[dict]:
    """The parts of `lang`'s finished video that need a person, when that is the only thing between it and
    a verified talk layout; else []."""
    from .talk_layout import verified

    snap = _snap(clip, lang)
    if not snap or not verified(snap) or verified(snap, flags_ok=True):
        return []
    return [{"kind": p.get("kind"), "start": p.get("start"), "end": p.get("end"), "flags": p.get("flags")}
            for p in snap.get("parts") or [] if isinstance(p, dict) and p.get("flags")]


def token(clip: dict | None, lang: str) -> str:
    """Names what is checked, as stored on the clip: the language, the video's version and the record of its
    parts. It needs no clip id, so the private sender can compare it from the clip's own fields."""
    version = (((clip or {}).get("files") or {}).get("final_version") or {}).get(lang)
    raw = json.dumps([lang, version, (_snap(clip, lang) or {}).get("parts")], sort_keys=True,
                     separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def challenge(clip_id: int, clip: dict | None, lang: str) -> str:
    """What the clip page sends back: the stored token bound to this clip too, so a page of another clip, or
    of another language or version, can never mark this one."""
    raw = f"{int(clip_id)}:{lang}:{token(clip, lang)}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def checked(clip: dict | None, lang: str) -> bool:
    """A person checked exactly this video (and it needs nothing else)."""
    rec = ((((clip or {}).get("trigger") or {}).get("review") or {}).get("talk") or {}).get(lang)
    return bool(flags(clip, lang)) and isinstance(rec, dict) and rec.get("token") == token(clip, lang)


def pending(clip: dict | None) -> list[str]:
    """Languages whose finished video waits for a person's check."""
    finals = ((clip or {}).get("files") or {}).get("final") or {}
    return [lg for lg in sorted(finals) if flags(clip, lg) and not checked(clip, lg)]


def view(clip_id: int, clip: dict | None) -> dict:
    """For the clip page: {lang: {"pending", "token" (the challenge), "version", "parts"}} for each video that
    needs or had the check."""
    files = (clip or {}).get("files") or {}
    return {lg: {"pending": not checked(clip, lg), "token": challenge(clip_id, clip, lg),
                 "version": (files.get("final_version") or {}).get(lg), "parts": flags(clip, lg)}
            for lg in sorted(files.get("final") or {}) if flags(clip, lg)}


CHANGED = ("This video changed since you opened the page (a new render or an edit). Look at it again, then "
           "mark it as checked.")


def mark_checked(store, clip_id: int, lang: str, seen: str, files_ok=None) -> str | None:
    """Record that a person checked the video named by `seen` (from the page they looked at). Returns None
    when recorded, else why not (nothing is recorded then). One transaction: the clip is re-read, and only
    this record is written."""
    from .subtitle_review import gone

    with store._lock, store.tx():
        clip = store.clip(clip_id)
        if not clip or gone(clip):
            return "This clip was removed or rejected, so there is nothing to post."
        files = clip.get("files") or {}
        if files.get("editing") or files.get("edit_incomplete"):
            return "This clip is being edited, or its last edit did not finish. Check it once it is done."
        if not (files.get("final") or {}).get(lang) or (files_ok is not None and not files_ok(clip)):
            return "There is no finished video in this language to check."
        if not flags(clip, lang):
            return "This video has nothing a person needs to check."
        if seen != challenge(clip_id, clip, lang):
            return CHANGED
        if checked(clip, lang):
            return "This video is already marked as checked."
        talk = ((clip.get("trigger") or {}).get("review") or {}).get("talk") or {}
        store.merge_json("clips", clip_id, "trigger", {"review": {"talk": {    # other languages' checks stay
            **(talk if isinstance(talk, dict) else {}), lang: {"token": token(clip, lang),
                                                              "at": round(time.time(), 3)}}}})
    return None
