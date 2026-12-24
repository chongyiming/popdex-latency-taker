"""Market snapshots, and the price rules for our orders (docs/RULES.md).

Prices stay Decimal from the exchange's strings to the order: no floats (PROMPT rule 2.1).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from ..chain.encode import BUY, SELL
from ..feeds.models import BinanceQuote, PopdexBook
from ..symbols import ceil_to_step, floor_to_step, nearest_step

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
    def mid(self) -> Decimal:
        return (self.bid + self.ask) / 2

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
    side: int  # BUY: the PopDEX ask is cheap enough; SELL: the PopDEX bid is dear enough
    limit: Decimal  # the worst price we accept, on the tick grid
    take_usd: Decimal  # book size at our limit or better, in USD
    edge_bp: Decimal | None  # entries: how much better than ref the best PopDEX price is


def _take_usd(side: int, book: Book, limit: Decimal) -> Decimal:
    """What the book offers at the limit or better."""
    if side == BUY:
        return sum((p * s for p, s in book.asks if p <= limit), ZERO)
    return sum((p * s for p, s in book.bids if p >= limit), ZERO)


def find_signal(side: int, book: Book, ref: Decimal, margin: Decimal, tick: Decimal) -> Signal | None:
    """Enter: buy when the PopDEX ask <= ref × (1 − margin); sell when the bid >= ref × (1 + margin).

    ref is PopDEX's normal mid price (Fair.mid). The limit is the price of that condition
    rounded away from the market (buy down, sell up). Book prices sit on the tick grid, so a
    best price that meets the condition is also inside the rounded limit."""
    if side == BUY:
        trigger, best = ref * (ONE - margin), book.best_ask
        if best is None or best > trigger:
            return None
        limit, edge = floor_to_step(trigger, tick), ONE - best / ref
    else:
        trigger, best = ref * (ONE + margin), book.best_bid
        if best is None or best < trigger:
            return None
        limit, edge = ceil_to_step(trigger, tick), best / ref - ONE
    return Signal(side, limit, _take_usd(side, book, limit), edge / BP)


def market_block(quote: Quote, book: Book, sig: Signal, max_lag_ms: float, min_usd: Decimal) -> str | None:
    """Why the prices themselves speak against this entry, or None."""
    if quote.lag_ms > max_lag_ms:
        return "lag"  # Binance's message came late: the price may be an old one
    if book.crossed:
        return "crossed"
    if sig.take_usd < min_usd:
        return "thin"  # we could not close what we would get with a normal order
    return None


def fair_exit(side: int, book: Book, ref: Decimal, tick: Decimal) -> Signal | None:
    """Leave once the best price is back at ref (Fair.out). To the nearest tick: the usual price
    moves with Binance's and seldom sits on the tick grid itself."""
    best = book.best_ask if side == BUY else book.best_bid
    limit = nearest_step(ref, tick)
    if best is None or (best > limit if side == BUY else best < limit):
        return None
    return Signal(side, limit, _take_usd(side, book, limit), None)


def market_exit(side: int, book: Book, slip: Decimal, tick: Decimal) -> Signal | None:
    """Leave at the best price there is, at most `slip` worse (rounded to the worse side)."""
    best = book.best_ask if side == BUY else book.best_bid
    if best is None:
        return None
    limit = ceil_to_step(best * (ONE + slip), tick) if side == BUY else floor_to_step(best * (ONE - slip), tick)
    return Signal(side, limit, _take_usd(side, book, limit), None)


@dataclass(slots=True)
class Sent:
    """The last entry order on one side."""

    limit: Decimal
    block: int | None  # the newest PopDEX block we had seen when sending


def send_again(last: Sent | None, sig: Signal, book: Book, step: Decimal) -> bool:
    """A newer block still shows the price, or the limit has moved at least `step` further
    with the market since the last order."""
    if last is None or book.block != last.block:
        return True
    further = sig.limit - last.limit if sig.side == BUY else last.limit - sig.limit
    return further >= last.limit * step


__all__ = ["BP", "BUY", "SELL", "ONE", "ZERO", "Book", "Quote", "Sent", "Signal", "fair_exit", "find_signal",
           "market_block", "market_exit", "send_again"]
