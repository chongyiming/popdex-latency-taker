"""Market snapshots and the entry signal (PROMPT.md 3.3 and 3.5).

Prices stay Decimal from the exchange's strings to the order: no floats (PROMPT rule 2.1).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from ..chain.encode import BUY, SELL
from ..feeds.models import BinanceQuote, PopdexBook
from ..symbols import ceil_to_step, floor_to_step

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


def exit_limit(long: bool, book: Book, slip: Decimal, tick: Decimal) -> Decimal | None:
    """Reduce-only exit price (PROMPT 3.7): a long sells at PopDEX bid × (1 − slip) rounded
    down, a short buys at PopDEX ask × (1 + slip) rounded up. None when that side is empty."""
    if long:
        return None if book.best_bid is None else floor_to_step(book.best_bid * (ONE - slip), tick)
    return None if book.best_ask is None else ceil_to_step(book.best_ask * (ONE + slip), tick)
