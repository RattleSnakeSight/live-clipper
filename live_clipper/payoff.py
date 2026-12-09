"""Does the speech show a timed challenge or countdown whose payoff comes after the clip ends?

A countdown ("three, two, one") or a timer cue ("I'm gonna time you", "wait for it") anywhere in the clip,
with speech still going in its last moments, means the moment has not landed yet: the clip gets a short tail
(postprocess.payoff_tail). Ordinary talk that runs to the end has no cue and is left alone. English only.
"""
from __future__ import annotations

import re

END_S = 1.5        # speech ending this close to the clip end is "still going"
NUMS = {w: i for i, w in enumerate("zero one two three four five six seven eight nine ten".split())}
CUES = ("time you", "timer", "countdown", "count down", "on three", "on 3", "wait for it", "watch this")


def _countdown(tokens: list[str]) -> bool:
    """Three or more numbers descending by one, at most one other word between them ("three, two, one")."""
    run, last, gap = 0, None, 0
    for t in tokens:
        n = NUMS.get(t, int(t) if t.isdigit() and len(t) <= 2 else None)
        if n is None:
            gap += 1
            if gap > 1:
                run, last = 0, None
            continue
        run = run + 1 if last is not None and n == last - 1 else 1
        last, gap = n, 0
        if run >= 3:
            return True
    return False


def pending(transcript: dict, duration: float) -> str | None:
    """A short reason when a countdown or timer cue is in the clip and speech runs into its last END_S s."""
    segs = (transcript or {}).get("segments") or []
    ends = [float(w.get("end") or 0) for s in segs for w in (s.get("words") or [])] or \
           [float(s.get("end") or 0) for s in segs]
    if not ends or max(ends) < duration - END_S:
        return None
    text = " ".join(str(s.get("text") or "") for s in segs).lower().replace("'", "")
    tokens = re.findall(r"[a-z0-9]+", text)
    if _countdown(tokens):
        return "countdown still running at the end"
    text = f" {' '.join(tokens)} "
    cue = next((c for c in CUES if f" {c} " in text), None)
    return f"'{cue}' cue with speech to the end" if cue else None
