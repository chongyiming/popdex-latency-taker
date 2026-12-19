"""Statistics about the feeds, shared by the latency probe and the record summary.

Pure code, no network: feed it parsed messages (live, or read back from disk) and call
report(). Memory stays bounded however long the input is.
"""

from __future__ import annotations

from collections import Counter, OrderedDict, defaultdict

from .feeds.models import BinanceQuote, PopdexBook, PopdexTrade
from .util import Reservoir, iso_utc, summarize

GAP_ALERT_MS = 2000.0  # a feed silent for longer than this counts as a gap
RESERVOIR_SIZE = 50_000


def _reservoirs() -> defaultdict:
    return defaultdict(lambda: Reservoir(RESERVOIR_SIZE))


def _pct(part: float, whole: float) -> float | None:
    return round(100.0 * part / whole, 2) if whole > 0 else None


class GapTracker:
    """Time between consecutive messages of each key (for example each symbol)."""

    def __init__(self, alert_ms: float = GAP_ALERT_MS, keep_examples: int = 20) -> None:
        self.alert_ms = alert_ms
        self.keep_examples = keep_examples
        self.first_us: dict[str, int] = {}
        self.last_us: dict[str, int] = {}
        self.max_gap_ms: dict[str, float] = {}
        self.long_gaps: Counter = Counter()
        self.examples: dict[str, list] = defaultdict(list)  # [gap start µs, gap seconds]

    def add(self, key: str, t_us: int) -> None:
        last = self.last_us.get(key)
        if last is None:
            self.first_us[key] = t_us
        else:
            gap_ms = (t_us - last) / 1000.0
            if gap_ms > self.max_gap_ms.get(key, 0.0):
                self.max_gap_ms[key] = gap_ms
            if gap_ms > self.alert_ms:
                self.long_gaps[key] += 1
                if len(self.examples[key]) < self.keep_examples:
                    self.examples[key].append([last, round(gap_ms / 1000.0, 1)])
        self.last_us[key] = t_us

    def span_s(self, key: str) -> float:
        if key not in self.first_us:
            return 0.0
        return (self.last_us[key] - self.first_us[key]) / 1e6

    def report(self, key: str) -> dict:
        if key not in self.first_us:
            return {}
        return {
            "first": iso_utc(self.first_us[key]),
            "last": iso_utc(self.last_us[key]),
            "max_gap_s": round(self.max_gap_ms.get(key, 0.0) / 1000.0, 3),
            "gaps_over_alert": self.long_gaps[key],
            "gap_examples": [[iso_utc(t), s] for t, s in self.examples[key]],
        }


class BinanceStats:
    """Binance bookTicker: receive time minus T (matching time) and E (event time), rate, gaps."""

    def __init__(self, gap_alert_ms: float = GAP_ALERT_MS) -> None:
        self.count: Counter = Counter()
        self.lag_T = _reservoirs()
        self.lag_E = _reservoirs()
        self.E_minus_T = _reservoirs()
        self.gaps = GapTracker(gap_alert_ms)
        self.prev_u: dict[str, int] = {}
        self.u_backwards: Counter = Counter()

    def add(self, q: BinanceQuote) -> None:
        s = q.symbol
        recv_ms = q.recv_us / 1000.0
        self.count[s] += 1
        self.lag_T[s].add(recv_ms - q.T)
        self.lag_E[s].add(recv_ms - q.E)
        self.E_minus_T[s].add(q.E - q.T)
        self.gaps.add(s, q.recv_us)
        prev = self.prev_u.get(s)
        if prev is not None and q.u < prev:
            self.u_backwards[s] += 1
        self.prev_u[s] = q.u

    def report(self) -> dict:
        out = {}
        for s in sorted(self.count):
            span = self.gaps.span_s(s)
            out[s] = {
                "messages": self.count[s],
                "per_second": round(self.count[s] / span, 2) if span > 0 else None,
                "recv_minus_T_ms": summarize(self.lag_T[s].values),
                "recv_minus_E_ms": summarize(self.lag_E[s].values),
                "E_minus_T_ms": summarize(self.E_minus_T[s].values),
                "update_id_backwards": self.u_backwards[s],
                **self.gaps.report(s),
            }
        return out


class BookStats:
    """PopDEX order book snapshots of one topic: receive lags, pushes per block, unchanged
    pushes, block coverage, and the chain's block interval."""

    def __init__(self, gap_alert_ms: float = GAP_ALERT_MS, recent_blocks: int = 5000) -> None:
        self.count: Counter = Counter()
        self.lag_engine = _reservoirs()  # receive time − data.ts
        self.lag_push = _reservoirs()  # receive time − ts
        self.push_minus_engine = _reservoirs()
        self.unchanged: Counter = Counter()  # same bids and asks as the symbol's previous push
        self.repeat_block: Counter = Counter()  # same block as the symbol's previous push
        self.distinct_blocks: Counter = Counter()
        self.block_backwards: Counter = Counter()
        self.block_lo: dict[str, int] = {}
        self.block_hi: dict[str, int] = {}
        self.no_block = 0
        self.prev: dict[str, tuple] = {}
        self.gaps = GapTracker(gap_alert_ms)
        # Books are pushed only when they change, so one quiet symbol can be silent for long.
        # The gap between pushes of *any* symbol says more about the connection itself.
        self.any_gaps = GapTracker(gap_alert_ms)
        # chain level: the highest block seen on any symbol
        self.head: int | None = None
        self.head_recv_us = 0
        self.head_engine_ts: int | None = None
        self.first_head: int | None = None
        self.first_head_recv_us = 0
        self.jumps: Counter = Counter()
        self.recv_interval = Reservoir(RESERVOIR_SIZE)
        self.engine_interval = Reservoir(RESERVOIR_SIZE)
        # block -> [min engine ts, max engine ts, first push ts, first receive µs], recent blocks only
        self.recent: OrderedDict[int, list] = OrderedDict()
        self.recent_max = recent_blocks

    def add(self, b: PopdexBook) -> None:
        s = b.symbol
        n = self.count[s] = self.count[s] + 1
        self.gaps.add(s, b.recv_us)
        self.any_gaps.add("all", b.recv_us)
        recv_ms = b.recv_us / 1000.0
        if b.engine_ts is not None:
            self.lag_engine[s].add(recv_ms - b.engine_ts)
        if b.push_ts is not None:
            self.lag_push[s].add(recv_ms - b.push_ts)
            if b.engine_ts is not None:
                self.push_minus_engine[s].add(b.push_ts - b.engine_ts)
        prev = self.prev.get(s)
        if prev is not None:
            prev_block, prev_bids, prev_asks = prev
            if b.bids == prev_bids and b.asks == prev_asks:
                self.unchanged[s] += 1
            if b.block is not None and prev_block is not None:
                if b.block == prev_block:
                    self.repeat_block[s] += 1
                elif b.block < prev_block:
                    self.block_backwards[s] += 1
        if b.block is None:
            self.no_block += 1
        else:
            if prev is None or prev[0] != b.block:
                self.distinct_blocks[s] += 1
            if n == 1 or s not in self.block_lo:
                self.block_lo[s] = b.block
                self.block_hi[s] = b.block
            else:
                self.block_lo[s] = min(self.block_lo[s], b.block)
                self.block_hi[s] = max(self.block_hi[s], b.block)
            self._chain(b)
        self.prev[s] = (b.block, b.bids, b.asks)

    def _chain(self, b: PopdexBook) -> None:
        if self.head is None or b.block > self.head:
            if self.head is None:
                self.first_head, self.first_head_recv_us = b.block, b.recv_us
            else:
                jump = b.block - self.head
                self.jumps[min(jump, 10)] += 1
                if jump == 1:
                    self.recv_interval.add((b.recv_us - self.head_recv_us) / 1000.0)
                    if b.engine_ts is not None and self.head_engine_ts is not None:
                        self.engine_interval.add(b.engine_ts - self.head_engine_ts)
            self.head, self.head_recv_us, self.head_engine_ts = b.block, b.recv_us, b.engine_ts
        entry = self.recent.get(b.block)
        if entry is None:
            self.recent[b.block] = [b.engine_ts, b.engine_ts, b.push_ts, b.recv_us]
            if len(self.recent) > self.recent_max:
                self.recent.popitem(last=False)
        elif b.engine_ts is not None:
            entry[0] = b.engine_ts if entry[0] is None else min(entry[0], b.engine_ts)
            entry[1] = b.engine_ts if entry[1] is None else max(entry[1], b.engine_ts)

    def avg_block_ms(self) -> float | None:
        if self.head is None or self.first_head is None or self.head == self.first_head:
            return None
        return (self.head_recv_us - self.first_head_recv_us) / 1000.0 / (self.head - self.first_head)

    def report(self) -> dict:
        symbols = {}
        for s in sorted(self.count):
            n = self.count[s]
            span = self.gaps.span_s(s)
            lo, hi = self.block_lo.get(s), self.block_hi.get(s)
            blocks_in_range = (hi - lo + 1) if lo is not None else 0
            distinct = self.distinct_blocks[s]
            symbols[s] = {
                "messages": n,
                "per_second": round(n / span, 2) if span > 0 else None,
                "recv_minus_engine_ts_ms": summarize(self.lag_engine[s].values),
                "recv_minus_push_ts_ms": summarize(self.lag_push[s].values),
                "push_ts_minus_engine_ts_ms": summarize(self.push_minus_engine[s].values),
                "pushes_per_block": round(n / distinct, 3) if distinct else None,
                "block_coverage_pct": _pct(distinct, blocks_in_range),
                "unchanged_pushes_pct": _pct(self.unchanged[s], n - 1),
                "block_backwards": self.block_backwards[s],
                **self.gaps.report(s),
            }
        avg = self.avg_block_ms()
        any_gaps = self.any_gaps.report("all")
        chain = {
            "first_block": self.first_head,
            "last_block": self.head,
            "avg_block_ms": round(avg, 2) if avg is not None else None,
            "max_gap_any_symbol_s": any_gaps.get("max_gap_s"),
            "gaps_any_symbol_over_alert": any_gaps.get("gaps_over_alert", 0),
            "gap_examples_any_symbol": any_gaps.get("gap_examples", []),
            "recv_interval_ms": summarize(self.recv_interval.values),
            "engine_ts_interval_ms": summarize(self.engine_interval.values),
            "head_jumps": {("10+" if k >= 10 else str(k)): v for k, v in sorted(self.jumps.items())},
            "messages_without_block": self.no_block,
        }
        return {"symbols": symbols, "chain": chain}


class TradeStats:
    """PopDEX public trades: receive time minus createdAt (fill time) and ts (push time)."""

    def __init__(self, gap_alert_ms: float = 600_000.0) -> None:
        self.count: Counter = Counter()
        self.notional: defaultdict = defaultdict(float)
        self.lag_created = _reservoirs()
        self.lag_push = _reservoirs()
        self.push_minus_created = _reservoirs()
        self.gaps = GapTracker(gap_alert_ms)  # trades are irregular: only very long silences matter

    def add(self, t: PopdexTrade) -> None:
        s = t.symbol
        self.count[s] += 1
        self.gaps.add(s, t.recv_us)
        recv_ms = t.recv_us / 1000.0
        if t.created_at is not None:
            self.lag_created[s].add(recv_ms - t.created_at)
        if t.push_ts is not None:
            self.lag_push[s].add(recv_ms - t.push_ts)
            if t.created_at is not None:
                self.push_minus_created[s].add(t.push_ts - t.created_at)
        try:
            self.notional[s] += float(t.price) * float(t.size)
        except (TypeError, ValueError):
            pass

    def report(self) -> dict:
        out = {}
        for s in sorted(self.count):
            out[s] = {
                "trades": self.count[s],
                "notional_usd": round(self.notional[s], 2),
                "recv_minus_created_ms": summarize(self.lag_created[s].values),
                "recv_minus_push_ts_ms": summarize(self.lag_push[s].values),
                "push_ts_minus_created_ms": summarize(self.push_minus_created[s].values),
                **self.gaps.report(s),
            }
        return out
