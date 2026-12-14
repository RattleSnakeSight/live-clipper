"""CPU headroom and exclusive access to the larger FFmpeg thread budget."""

from __future__ import annotations

import asyncio
import ctypes
import os
import sys
import time
from collections.abc import Callable
from contextlib import asynccontextmanager

MIN_CPUS = 16  # the larger budget was measured on a 16-logical-CPU machine
MAX_BUSY = 0.25
MAX_AGE = 1.25  # housekeeping normally samples every half second


def _cpu_ticks() -> tuple[int, int] | None:
    """Cumulative total and idle CPU time, in the platform's own units."""
    if sys.platform == "win32":
        idle, kernel, user = (ctypes.c_uint64() for _ in range(3))
        if ctypes.windll.kernel32.GetSystemTimes(
            ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)
        ):
            return kernel.value + user.value, idle.value  # Windows kernel time includes idle
    elif sys.platform == "linux":
        with open("/proc/stat", encoding="ascii") as counters:
            name, *fields = counters.readline().split()
        if name == "cpu" and len(fields) >= 8:
            ticks = list(map(int, fields[:8]))  # guest time is already included in user/nice
            return sum(ticks), ticks[3]
    elif sys.platform == "darwin":
        system = ctypes.CDLL(None)
        host = system.mach_host_self()
        try:
            ticks = (ctypes.c_uint32 * 4)()  # user, system, idle, nice
            count = ctypes.c_uint32(len(ticks))
            if system.host_statistics(host, 3, ticks, ctypes.byref(count)) == 0 and count.value == 4:
                return sum(ticks), ticks[2]  # HOST_CPU_LOAD_INFO
        finally:
            system.mach_port_deallocate(ctypes.c_uint32.in_dll(system, "mach_task_self_"), host)
    return None


class RenderBudget:
    """Shared by every clip view of the edit engine, on its event loop."""

    def __init__(self, solo: Callable[[], bool]):
        self.solo = solo
        self._previous: tuple[int, int] | None = None
        self._at = 0.0
        self._quiet = False
        self._renders = 0
        self._exclusive: asyncio.Event | None = None

    async def sample(self) -> None:
        """Use the existing housekeeping interval so a render never sleeps to measure CPU."""
        try:
            cpus = min(os.cpu_count() or 1, getattr(os, "process_cpu_count", os.cpu_count)() or 1)
            ticks = await asyncio.to_thread(_cpu_ticks) if cpus >= MIN_CPUS else None
        except (OSError, ValueError, AttributeError, ctypes.ArgumentError):
            ticks = None
        now = time.monotonic()
        previous, age = self._previous, now - self._at
        self._previous, self._at = ticks, now
        self._quiet = False
        if ticks and previous and 0 < age <= MAX_AGE:
            total, idle = ticks[0] - previous[0], ticks[1] - previous[1]
            self._quiet = total > 0 and total * (1 - MAX_BUSY) <= idle <= total

    @asynccontextmanager
    async def render(self):
        """A late arrival waits out a boosted encode. Live capture never takes this slot."""
        self._renders += 1
        try:
            if self._exclusive is not None:
                await self._exclusive.wait()
            elif self._renders == 1 and self._quiet:
                await asyncio.sleep(0)  # let simultaneous requests register before deciding
                recent = time.monotonic() - self._at <= MAX_AGE
                if self._renders == 1 and self._quiet and recent and self.solo():
                    self._exclusive = asyncio.Event()
                    try:
                        yield True
                    finally:
                        self._exclusive.set()
                        self._exclusive = None
                    return
            yield False
        finally:
            self._renders -= 1
