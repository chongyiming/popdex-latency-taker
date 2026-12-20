"""Fair price from Binance bid and ask (PROMPT.md 3.2).

Every 250 ms, when both quotes are valid, sample q_bid = PopDEX bid ÷ Binance bid and
q_ask = PopDEX ask ÷ Binance ask. Keep the last 120 s and take the medians, leaving out the
newest sample (it may already contain the jump we are about to trade):

    E_bid = Binance bid × r_bid        E_ask = Binance ask × r_ask

Bid ratios only scale bids and ask ratios only asks.
"""

from __future__ import annotations

from bisect import bisect_left, insort
from collections import deque
from dataclasses import dataclass
from decimal import Decimal

from ..config import StrategyConfig
from .signal import Book, Quote


class RatioWindow:
    """Median of the samples of the last window_us, leaving out the newest one."""

    def __init__(self, window_us: int, max_samples: int) -> None:
        self.window_us = window_us
        self.max_samples = max_samples
        self._old: deque[tuple[int, Decimal]] = deque()  # every sample but the newest, oldest first
        self._sorted: list[Decimal] = []  # the same values, sorted
        self._newest: tuple[int, Decimal] | None = None

    def add(self, t_us: int, value: Decimal) -> None:
        if self._newest is not None:
            self._old.append(self._newest)
            insort(self._sorted, self._newest[1])
        self._newest = (t_us, value)
        self._prune(t_us)

    def _prune(self, now_us: int) -> None:
        # max_samples counts the newest sample too
        while self._old and (self._old[0][0] < now_us - self.window_us or len(self._old) >= self.max_samples):
            _, value = self._old.popleft()
            del self._sorted[bisect_left(self._sorted, value)]

    def count(self, now_us: int) -> int:
        """How many samples the median uses (the newest one is not counted)."""
        self._prune(now_us)
        return len(self._sorted)

    def median(self, now_us: int) -> Decimal | None:
        self._prune(now_us)
        n = len(self._sorted)
        if n == 0:
            return None
        mid = n // 2
        return self._sorted[mid] if n % 2 else (self._sorted[mid - 1] + self._sorted[mid]) / 2


@dataclass(slots=True)
class Fair:
    r_bid: Decimal
    r_ask: Decimal
    e_bid: Decimal  # where the PopDEX bid "should be"
    e_ask: Decimal  # where the PopDEX ask "should be"


class FairPrice:
    def __init__(self, cfg: StrategyConfig) -> None:
        window_us = int(cfg.ratio_window_s * 1_000_000)
        max_samples = max(1, int(cfg.ratio_window_s * 1000 / cfg.ratio_sample_ms))
        self.bid = RatioWindow(window_us, max_samples)
        self.ask = RatioWindow(window_us, max_samples)
        self.sample_us = cfg.ratio_sample_ms * 1000
        self.min_samples = cfg.ratio_min_samples
        self.last_sample_us: int | None = None

    def maybe_sample(self, now_us: int, book: Book | None, quote: Quote | None, max_quote_age_us: int) -> bool:
        """Take a sample if one is due and both quotes are valid. Returns True when sampled."""
        if self.last_sample_us is not None and now_us - self.last_sample_us < self.sample_us:
            return False
        if book is None or quote is None or book.crossed or now_us - quote.recv_us > max_quote_age_us:
            return False
        if book.best_bid is None or book.best_ask is None or quote.bid <= 0 or quote.ask <= 0:
            return False
        self.bid.add(now_us, book.best_bid / quote.bid)
        self.ask.add(now_us, book.best_ask / quote.ask)
        self.last_sample_us = now_us
        return True

    def ratios(self, now_us: int) -> tuple[Decimal, Decimal] | None:
        """(r_bid, r_ask), or None while there are fewer than ratio_min_samples."""
        if self.bid.count(now_us) < self.min_samples or self.ask.count(now_us) < self.min_samples:
            return None
        return self.bid.median(now_us), self.ask.median(now_us)

    def fair(self, quote: Quote, now_us: int) -> Fair | None:
        r = self.ratios(now_us)
        if r is None:
            return None
        return Fair(r[0], r[1], quote.bid * r[0], quote.ask * r[1])
