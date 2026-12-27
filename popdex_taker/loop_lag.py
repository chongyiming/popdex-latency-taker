"""Stalls of our own program: how late the event loop wakes a 10 ms timer.

While the loop is stuck (busy with other work, or the machine's CPU is held back, as on a
burstable instance such as t3.micro) every message waits too, so the Binance quote reaches
us late. live writes the stall at each signal into the signal row and a summary into each
status row; the report puts them next to the Binance delay, so the two can be told apart.

Two causes of our own are dealt with elsewhere: hundreds of Binance messages in one go
(ws.py, newest_by) and Python's garbage collector (settle_memory below). busy_10ms counts the
stalls during which our own code was running; in the others the machine woke us late.
"""

from __future__ import annotations

import asyncio
import gc
import time
from collections import deque
from typing import Callable

from .util import mono_ns

INTERVAL_S = 0.01
KEEP_NS = 2_000_000_000  # stalls of the last 2 s are kept for stall_ms()


def settle_memory() -> None:
    """Now and then the garbage collector stops the program to look through every object it knows:
    tens of thousands once everything is loaded, 10 ms or more on a small machine, at a moment we
    cannot choose. Nearly all of them (modules, settings) stay until the end, so take them out of
    the search. What trading adds later is little."""
    gc.collect()
    gc.freeze()


class LoopLag:
    def __init__(self, interval_s: float = INTERVAL_S, clock: Callable[[], int] = mono_ns,
                 cpu_clock: Callable[[], int] = time.thread_time_ns) -> None:
        self.interval_ns = int(interval_s * 1e9)
        self.clock = clock
        self.cpu_clock = cpu_clock  # the CPU time our thread has used
        self.last_wake_ns: int | None = None
        self.recent: deque[tuple[int, float]] = deque()  # (wake time, ms late), stalls of 1 ms or more
        self.period = self._empty()

    @staticmethod
    def _empty() -> dict:
        return {"n": 0, "max_ms": 0.0, "over_10ms": 0, "over_50ms": 0, "busy_10ms": 0}

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            start, cpu = self.clock(), self.cpu_clock()
            await asyncio.sleep(self.interval_ns / 1e9)
            now = self.clock()
            self.note(now, (now - start - self.interval_ns) / 1e6, (self.cpu_clock() - cpu) / 1e6)

    def note(self, now_ns: int, late_ms: float, busy_ms: float = 0.0) -> None:
        late_ms = max(0.0, late_ms)
        self.last_wake_ns = now_ns
        period = self.period
        period["n"] += 1
        period["max_ms"] = max(period["max_ms"], late_ms)
        if late_ms >= 10:
            period["over_10ms"] += 1
            period["busy_10ms"] += busy_ms >= late_ms / 2
        if late_ms >= 50:
            period["over_50ms"] += 1
        if late_ms >= 1:
            self.recent.append((now_ns, late_ms))
        while self.recent and self.recent[0][0] < now_ns - KEEP_NS:
            self.recent.popleft()

    def stall_ms(self, window_ms: float = 200) -> float | None:
        """The longest stall that ended in the last window_ms, or the one going on now (the
        timer is overdue: we are being called from inside it). None before the first wake-up."""
        if self.last_wake_ns is None:
            return None
        now = self.clock()
        overdue = (now - self.last_wake_ns - self.interval_ns) / 1e6
        since = now - window_ms * 1e6
        ended = max((late for t, late in self.recent if t >= since), default=0.0)
        return round(max(0.0, overdue, ended), 1)

    def take_period(self) -> dict:
        """The summary since the last call, for a status row; then start counting again."""
        period, self.period = self.period, self._empty()
        period["max_ms"] = round(period["max_ms"], 1)
        return period
