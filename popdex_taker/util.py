"""Small helpers shared by every module: clocks, JSON, percentiles and backoff."""

from __future__ import annotations

import asyncio
import json
import math
import random
import signal
import time
import urllib.request
from datetime import datetime, timezone
from typing import Any, Iterable, Sequence

try:  # orjson is optional: faster, but everything works without it
    import orjson as _orjson
except ImportError:  # pragma: no cover - depends on the machine
    _orjson = None


def now_us() -> int:
    """Wall-clock time in microseconds. Use it to compare with exchange timestamps."""
    return time.time_ns() // 1_000


def mono_ns() -> int:
    """Monotonic time in nanoseconds. Use it to measure durations."""
    return time.perf_counter_ns()


def iso_utc(t_us: int | float, timespec: str = "seconds") -> str:
    """Microseconds since epoch as an ISO time in UTC, for example 2026-12-19T03:45:01Z."""
    dt = datetime.fromtimestamp(t_us / 1e6, tz=timezone.utc)
    return dt.isoformat(timespec=timespec).replace("+00:00", "Z")


def url_opener(use_proxy: bool = False) -> urllib.request.OpenerDirector:
    """A urllib opener. By default it ignores proxy settings, so requests take the direct route."""
    if use_proxy:
        return urllib.request.build_opener()
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def dumps(obj: Any) -> str:
    """Compact JSON text."""
    if _orjson is not None:
        return _orjson.dumps(obj).decode()
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


def loads(text: str | bytes) -> Any:
    if _orjson is not None:
        return _orjson.loads(text)
    return json.loads(text)


def percentile(sorted_values: Sequence[float], q: float) -> float:
    """Linear-interpolated percentile of values that are already sorted; q is 0..100."""
    if not sorted_values:
        return math.nan
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    pos = (len(sorted_values) - 1) * q / 100.0
    lo, hi = math.floor(pos), math.ceil(pos)
    if lo == hi:
        return float(sorted_values[lo])
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (pos - lo)


def summarize(values: Iterable[float | None], digits: int = 3) -> dict[str, float]:
    """Count, mean and the percentiles we report everywhere (NaN and None are ignored)."""
    vals = sorted(float(v) for v in values if v is not None and not math.isnan(v))
    if not vals:
        return {"n": 0}
    out = {
        "n": len(vals),
        "mean": sum(vals) / len(vals),
        "min": vals[0],
        "p50": percentile(vals, 50),
        "p90": percentile(vals, 90),
        "p99": percentile(vals, 99),
        "max": vals[-1],
    }
    return {k: (v if k == "n" else round(v, digits)) for k, v in out.items()}


class Reservoir:
    """Keeps a fixed-size random sample of a long stream (for percentiles over a whole day)."""

    def __init__(self, size: int = 50_000, seed: int = 0) -> None:
        self.size = size
        self.seen = 0
        self.values: list[float] = []
        self._rng = random.Random(seed)

    def add(self, value: float) -> None:
        self.seen += 1
        if len(self.values) < self.size:
            self.values.append(value)
            return
        j = self._rng.randrange(self.seen)
        if j < self.size:
            self.values[j] = value


def install_stop_signals(stop: asyncio.Event) -> None:
    """Make Ctrl-C and SIGTERM set stop, so files are closed cleanly instead of cut off."""
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):  # Windows, or not the main thread
            pass


class Backoff:
    """Exponential backoff with jitter: about 1s, 2s, 4s ... capped at max_s."""

    def __init__(self, base_s: float = 1.0, max_s: float = 30.0) -> None:
        self.base_s = base_s
        self.max_s = max_s
        self.attempt = 0

    def next_delay(self) -> float:
        delay = min(self.max_s, self.base_s * (2 ** self.attempt))
        self.attempt += 1
        return delay * (0.5 + random.random() / 2)

    def reset(self) -> None:
        self.attempt = 0
