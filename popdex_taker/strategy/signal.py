"""Market snapshots and the entry signal (PROMPT.md 3.3 and 3.5).

Prices stay Decimal from the exchange's strings to the order: no floats (PROMPT rule 2.1).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING

from ..chain.encode import BUY, SELL
from ..feeds.models import BinanceQuote, PopdexBook
from ..symbols import ceil_to_step, floor_to_step

if TYPE_CHECKING:
    from .fair import Fair

BP = Decimal("0.0001")
ONE = Decimal(1)
ZERO = Decimal(0)


@dataclass(slots=True)
class Quote:
    """Binance best bid and ask of one symbol."""

    bid: Decimal
    ask: Decimal
    T: int  # Binance matching time, ms
    E: int  # Binance event time, ms
    recv_us: int  # when we received it

    @classmethod
    def from_binance(cls, q: BinanceQuote) -> Quote:
        return cls(Decimal(q.bid), Decimal(q.ask), q.T, q.E, q.recv_us)

    @property
    def lag_ms(self) -> float:
        """Our receive time minus Binance's T (needs synced clocks)."""
        return self.recv_us / 1000 - self.T


def _levels(rows: list) -> list[tuple[Decimal, Decimal]]:
    return [(Decimal(str(row[0])), Decimal(str(row[1]))) for row in rows]


@dataclass(slots=True)
class Book:
    """PopDEX top levels of one symbol, best first: [(price, size), ...]."""

    bids: list[tuple[Decimal, Decimal]]
    asks: list[tuple[Decimal, Decimal]]
    block: int | None
    engine_ts: int | None  # block time, ms
    recv_us: int

    @classmethod
    def from_popdex(cls, b: PopdexBook) -> Book:
        return cls(_levels(b.bids), _levels(b.asks), b.block, b.engine_ts, b.recv_us)

    @property
    def best_bid(self) -> Decimal | None:
        return self.bids[0][0] if self.bids else None

    @property
    def best_ask(self) -> Decimal | None:
        return self.asks[0][0] if self.asks else None

    @property
    def crossed(self) -> bool:
        bid, ask = self.best_bid, self.best_ask
        return bid is not None and ask is not None and bid >= ask


@dataclass(slots=True)
class Signal:
    side: int  # SELL: PopDEX bid is too high; BUY: PopDEX ask is too low
    limit: Decimal  # the worst price we accept, on the tick grid
    take_qty: Decimal  # book size at our limit or better
    take_notional: Decimal  # the same in USD
    edge_bp: Decimal  # how far the PopDEX price is past the fair price


def find_signal(side: int, book: Book, e_bid: Decimal, e_ask: Decimal, th: Decimal, tick: Decimal) -> Signal | None:
    """Sell when PopDEX bid >= E_ask × (1 + th); buy when PopDEX ask <= E_bid × (1 − th).

    The limit is that trigger price rounded away from the market (sell up, buy down), so
    every stale level inside the threshold can be taken. Book prices sit on the tick grid,
    so a best price past the trigger is also past the rounded limit."""
    if side == SELL:
        trigger = e_ask * (ONE + th)
        best = book.best_bid
        if best is None or best < trigger:
            return None
        limit = ceil_to_step(trigger, tick)
        levels = [(p, s) for p, s in book.bids if p >= limit]
        edge = (best / e_ask - ONE) / BP
    else:
        trigger = e_bid * (ONE - th)
        best = book.best_ask
        if best is None or best > trigger:
            return None
        limit = floor_to_step(trigger, tick)
        levels = [(p, s) for p, s in book.asks if p <= limit]
        edge = (ONE - best / e_bid) / BP
    qty = sum((s for _, s in levels), ZERO)
    notional = sum((p * s for p, s in levels), ZERO)
    return Signal(side, limit, qty, notional, edge)


def held_before(side: int, book: Book, prev: Quote | None, fair: Fair, th: Decimal, tick: Decimal) -> bool:
    """PROMPT 3.4 #2: the signal also held with the previous Binance quote (same ratios),
    so this update did not create it."""
    return prev is not None and find_signal(
        side, book, prev.bid * fair.r_bid, prev.ask * fair.r_ask, th, tick) is not None


def market_block(quote: Quote, prev: Quote | None, book: Book, sig: Signal, max_lag_ms: float,
                 max_gap_ms: float, min_stale: Decimal) -> str | None:
    """PROMPT 3.4 filters on the market data: Binance lag, gap since the previous Binance
    quote, crossed PopDEX book, too little size at the stale price. None when all pass."""
    if quote.lag_ms > max_lag_ms:
        return "lag"
    if prev is None or quote.T - prev.T > max_gap_ms:
        return "gap"
    if book.crossed:
        return "crossed"
    if sig.take_notional < min_stale:
        return "small"
    return None


def exit_limit(long: bool, book: Book, slip: Decimal, tick: Decimal) -> Decimal | None:
    """Reduce-only exit price (PROMPT 3.7): a long sells at PopDEX bid × (1 − slip) rounded
    down, a short buys at PopDEX ask × (1 + slip) rounded up. None when that side is empty."""
    if long:
        return None if book.best_bid is None else floor_to_step(book.best_bid * (ONE - slip), tick)
    return None if book.best_ask is None else ceil_to_step(book.best_ask * (ONE + slip), tick)


def exit_decision(long: bool, book: Book, fair: Fair | None, th: Decimal, tick: Decimal, slip: Decimal,
                  stop_frac: Decimal, entry_avg: Decimal | None, held_ms: float, hold_ms: float,
                  hold_max_ms: float) -> tuple[str | None, Decimal | None]:
    """PROMPT 3.7 in order: reverse signal (at that signal's price), caught up, stop loss,
    longest hold, normal hold. Returns (reason, limit), or (None, None) to keep holding.
    Without a fair price only the clock exits work."""
    if fair is not None:
        rev = find_signal(SELL if long else BUY, book, fair.e_bid, fair.e_ask, th, tick)
        if rev is not None:
            return "reverse", rev.limit
    limit = exit_limit(long, book, slip, tick)
    if fair is not None:
        if long and book.best_bid is not None and book.best_bid >= fair.e_bid:
            return "caught_up", limit
        if not long and book.best_ask is not None and book.best_ask <= fair.e_ask:
            return "caught_up", limit
        if entry_avg:
            loss = (entry_avg - fair.e_bid) / entry_avg if long else (fair.e_ask - entry_avg) / entry_avg
            if loss >= stop_frac:
                return "stop", limit
    if held_ms >= hold_max_ms:
        return "max_hold", limit
    if held_ms >= hold_ms:
        return "hold", limit
    return None, None
