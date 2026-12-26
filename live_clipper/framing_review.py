"""A gaming clip must not post with the whole frame by accident: when the finished video that would be sent
was rendered with the whole frame ("fit") because the automatic layout found no camera split, the clip waits
for a person everywhere (the selection gate, the publishing worker for queued deliveries, Post and Retry, an
explicit Publish, a forced hand-off, the Notifications bell; the private sender checks the same rule at plan
and claim).

What is checked is the finished video itself: files.final_layout[lang][final_version] (render.snapshot,
written by every render), so a layout chosen afterwards counts only once a matching video has been rendered;
a missing, malformed or other-version record proves nothing and holds a gaming clip.
One whole frame needs no person: the gameplay check confirmed the game on screen and the stream itself cuts
the streamer's face off (framing.CUT_OFF) and no camera part could be made of it.
A clip is gaming when its preset asked for the camera split (layout.framing_posting) or the gameplay check
found the game on screen. A person's deliberate choice of the whole frame (requested "fit") is respected;
talk-format clips and individual videos rendered with a talk layout require a verified talk record even
when the capture stamp is missing. A pinned split with a presence reference is held if the camera was
missing, the check did not run or the check was outdated (live_clipper.presence). Such
holds of an enrolled channel are repaired once automatically (live_clipper.layout_repair); a failed repair
says so in the reason."""
from __future__ import annotations

HOLD = ("held for review: the camera split could not be confirmed for this gaming clip ({why}); pick the "
        "layout on the clip's page to post it")
GAMING_KINDS = ("gameplay", "reaction")  # editorial kinds with the game on screen (as framing.GAMING_KINDS)


def gaming(clip: dict) -> bool:
    if (clip.get("layout") or {}).get("framing_posting"):
        return True
    from . import editorial

    return (editorial.current(clip) or {}).get("kind") in GAMING_KINDS


MISSING = "there is no record of how this finished video was made"


def _records(clip: dict, lang: str) -> dict:
    manifest = (clip.get("files") or {}).get("final_layout")
    records = manifest.get(lang) if isinstance(manifest, dict) else None
    return records if isinstance(records, dict) else {}


def _record(clip: dict, lang: str) -> dict | None:
    """The per-render record of the finished video of `lang` as it is now (None when missing)."""
    versions = (clip.get("files") or {}).get("final_version")
    version = versions.get(lang) if isinstance(versions, dict) else None
    snap = _records(clip, lang).get(str(version)) if version else None
    return snap if isinstance(snap, dict) else None


def _at_edge(box, e: float = 0.01) -> bool:
    """A camera box [x, y, w, h] (shares of the picture) touching an edge of the frame, as stream cameras."""
    try:
        x, y, w, h = (float(v) for v in box)
    except (TypeError, ValueError):
        return False
    return x <= e or y <= e or x + w >= 1 - e or y + h >= 1 - e


def _rendered(clip: dict, lang: str) -> dict | None:
    """The layout record of the finished video of `lang` as it is now; None when there is no video. A
    missing, malformed or other-version record cannot prove a split: it reads as a whole-frame video."""
    files = clip.get("files") or {}
    if not (files.get("final") or {}).get(lang):
        return None
    snap = _record(clip, lang)
    if not snap or not isinstance(snap.get("mode"), str):
        return {"requested": "auto", "mode": "fit", "framing_skipped": MISSING}
    return snap


PRESENCE_HOLD = ("held for review: the pinned camera's avatar was not seen in this clip ({why}); pick the "
                 "layout on the clip's page to post it")
STALE_HOLD = ("held for review: the pinned camera's avatar was found by an older version of the check "
              "({why}); it is checked again automatically, or pick the layout on the clip's page to post it")
REPAIR_FAILED = ("held for review: automatic repair could not confirm the camera: {why}; pick the layout on "
                 "the clip's page to post it")
TALK_HOLD = "held for review: the talking-on-camera layout of this video is not verified ({why})"
TALK_FORMATS = ("just-chatting",)  # built-in talk formats (editorial.content "talk")


def _talk_stamp(clip: dict) -> bool:
    """A talk-format clip, by its capture stamp or by any talk verdict it ever had (also an outdated one)."""
    t = clip.get("trigger") or {}
    ed = t.get("editorial")
    ed = ed if isinstance(ed, dict) else {}
    return (t.get("format_id") in TALK_FORMATS or ed.get("kind") == "talk"
            or "scene" in (ed.get("signals") or {}))


def _talk_record(snap) -> bool:
    return isinstance(snap, dict) and (
        snap.get("mode") == "talk" or snap.get("requested") == "talk" or "talk_version" in snap
    )


def _talk_video(clip: dict, lang: str) -> bool:
    """A current non-talk render supersedes an old talk choice. When the current record is missing,
    a talk layout or an earlier talk render in this language can require review, never grant approval."""
    snap = _record(clip, lang)
    if _talk_record(snap):
        return True
    if snap and snap.get("mode") in ("fit", "crop", "split", "stack", "fill"):
        return False
    layout = clip.get("layout") or {}
    return (_talk_record(layout) or _talk_record(layout.get("resolved"))
            or any(_talk_record(r) for r in _records(clip, lang).values()))


def talk(clip: dict) -> bool:
    """Whether the clip or any of its finished videos needs the talk check."""
    finals = (clip.get("files") or {}).get("final") or {}
    return _talk_stamp(clip) or any(name and _talk_video(clip, lg) for lg, name in finals.items())


def valid_destinations(boxes) -> bool:
    """Fitted panels may touch edges, but a later overlay must never cover an earlier one.
    Coordinates are fractions of the output frame. Source crops may legitimately overlap."""
    if not isinstance(boxes, list) or len(boxes) < 2:
        return False
    placed = []
    for box in boxes:
        if not isinstance(box, list) or len(box) != 4:
            return False
        if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= 1 for v in box):
            return False
        x, y, w, h = box
        right, bottom = x + w, y + h
        if w <= 0 or h <= 0 or right > 1.0001 or bottom > 1.0001:  # four-decimal layout rounding
            return False
        for x0, y0, x1, y1 in placed:
            # A shared decimal edge can differ by a floating-point rounding error.
            if min(x1, right) - max(x0, x) > 1e-12 and min(y1, bottom) - max(y0, y) > 1e-12:
                return False
        placed.append((x, y, right, bottom))
    return True


def reason(clip: dict | None, lang: str | None = None) -> str | None:
    """Why the clip (its `lang` video, or any of its videos) waits for a person, or None. A talking clip's
    finished video must be recorded with a verified talk layout (live_clipper.talk_layout.verified)."""
    if not clip:
        return None
    langs = [lang] if lang else sorted((clip.get("files") or {}).get("final") or {})
    for lg in langs:                               # the automatic repair of this video failed: say so
        rec = ((clip.get("files") or {}).get("layout_repair") or {}).get(lg)
        if isinstance(rec, dict) and rec.get("result") == "failed" and _reason(clip, [lg]):
            return REPAIR_FAILED.format(why=str(rec.get("why") or "no reason was recorded").rstrip("."))
    return _reason(clip, langs)


def repairable(clip: dict | None, lang: str) -> bool:
    """The hold of `lang` is one a render with the preset's pinned split can lift
    (live_clipper.layout_repair): no camera split was confirmed, or the presence check it passed is out of
    date."""
    why = _reason(clip, [lang]) if clip else None
    return bool(why) and why.startswith((HOLD.split("{")[0], STALE_HOLD.split("{")[0]))


def _cut_off_gameplay(clip: dict, snap: dict) -> bool:
    """Confirmed gameplay finished with the whole frame because the stream cuts its own camera off, and no
    drawn avatar was suggested for it (live_clipper.avatar_find): that question keeps the clip waiting."""
    from . import editorial, framing

    ed = editorial.current(clip) or {}
    return (snap.get("mode") == "fit" and framing.CUT_OFF in str(snap.get("framing_skipped") or "")
            and ed.get("state") == "qualified" and ed.get("kind") in GAMING_KINDS
            and not (clip.get("files") or {}).get("avatar"))


def _reason(clip: dict, langs: list) -> str | None:
    for lg in langs:                               # a pinned split whose presence check failed or did not run
        p = (_rendered(clip, lg) or {}).get("presence")
        if isinstance(p, dict) and not p.get("ok"):
            return PRESENCE_HOLD.format(why=str(p.get("reason") or "the check did not run").rstrip("."))
        if isinstance(p, dict):                    # passed, but by an older check (unrecorded: version 1)
            from .presence import VERSION

            v = p.get("version")
            if not isinstance(v, int) or v < VERSION:
                return STALE_HOLD.format(why=f"version {v if isinstance(v, int) else 1}, now {VERSION}")
    stamped = _talk_stamp(clip)
    finals = (clip.get("files") or {}).get("final") or {}
    for lg in langs:
        if not finals.get(lg) or not (stamped or _talk_video(clip, lg)):
            continue
        from . import talk_layout

        why = talk_layout.verified(_record(clip, lg))
        if why:
            from . import talk_review

            if not talk_review.checked(clip, lg):    # a person checked exactly this video: it may go
                return TALK_HOLD.format(why=why)
    if stamped or not gaming(clip):
        return None
    for lg in langs:
        snap = _rendered(clip, lg)
        # the whole frame by accident, or a split the face detector guessed after the framing check declined
        # (framing_skipped) whose box floats inside the picture (a game portrait, not a stream camera, which
        # sits against an edge); a person's own choice (requested fit/split) is respected
        fallback_split = (snap and snap.get("requested") == "auto" and snap.get("framing_skipped")
                          and not _at_edge(snap.get("facecam")))
        if (snap and snap.get("requested") != "fit" and (snap.get("mode") == "fit" or fallback_split)
                and not _cut_off_gameplay(clip, snap)):
            why = snap.get("framing_skipped") or snap.get("fallback") or "no camera split was found"
            return HOLD.format(why=str(why).rstrip("."))
    return None


def pending(clip: dict | None, lang: str | None = None) -> bool:
    return reason(clip, lang) is not None
