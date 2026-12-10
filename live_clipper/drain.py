"""Maintenance drain before an update: no new clip, layout repair or upload starts; running work finishes.

It closes itself at its deadline, and a restart starts with it open (it lives only in this process), so an
update that is abandoned cannot leave the app closed. The installer opens it, waits for busy() to read all
zero, stops the app, and on failure or timeout opens it again.
shortcut: one process-wide state, as the app runs one worker process; move it onto AppContext if that changes.
"""
from __future__ import annotations

import asyncio
import time
from collections.abc import Callable

MAX_S = 1800

_until = 0.0
_busy: dict[str, Callable[[], int]] = {}


def active() -> bool:
    return time.time() < _until


def start(seconds: float) -> None:
    global _until
    _until = time.time() + max(1.0, min(float(seconds), MAX_S))


def stop() -> None:
    global _until
    _until = 0.0


def track(name: str, count: Callable[[], int]) -> None:
    """What still runs, counted live: cuts, renders, uploads. The newest engine of each name counts."""
    _busy[name] = count


REQUIRED = ("cuts", "renders", "uploads")


def busy() -> dict[str, int | None]:
    """None: that work is not counted here (its engine has not started), so the app is never drained."""
    out: dict[str, int | None] = {name: None for name in REQUIRED}
    for name, count in _busy.items():
        try:
            out[name] = int(count())
        except Exception:  # noqa: BLE001 - an unreadable counter is unknown, never zero
            out[name] = None
    return out


def view() -> dict:
    counts, on = busy(), active()
    return {"draining": on, "closes_in_s": round(max(0.0, _until - time.time()), 1) if on else 0,
            "busy": counts, "drained": on and all(v == 0 for v in counts.values())}


async def opened(poll: float = 2.0) -> None:
    while active():
        await asyncio.sleep(poll)
