"""Our orders and our position on one symbol.

Entries and exits may be in flight together, so the position is counted from the fills of
our own order pushes (filledQty); position pushes and REST only check it.

A round goes from flat to flat: every fill that adds to the position, and every fill that
takes from it. A fill that turns a long into a short ends one round and starts the next.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Callable

from ..chain.encode import BUY, SELL
from ..symbols import SymbolSpec
from .signal import Sent

ZERO = Decimal(0)

ENTRY, EXIT, CLOSE_ALL, OUTSIDE = "entry", "exit", "close_all", "outside"


@dataclass
class Order:
    oid: str  # clientOid, or "sys:<orderId>" for orders we did not send (closeAll, liquidation)
    symbol: str
    side: int  # BUY or SELL
    qty: Decimal
    limit: Decimal
    reduce_only: bool
    purpose: str  # entry, exit, close_all, outside
    created_us: int
    reason: str | None = None  # exits: fair, time or stop
    seen: dict = field(default_factory=dict)  # the market when we decided, for the log
    state: str = "sending"  # sending, accepted, uncertain, rejected, final, timeout
    status: str | None = None  # the exchange's status (FullyFilled, Cancelled, ...)
    sent_us: int = 0
    rpc_us: int = 0  # when the RPC answered
    tx: str | None = None
    filled: Decimal = ZERO  # cumulative, from the order pushes
    filled_value: Decimal = ZERO
    fee: Decimal = ZERO
    block: int | None = None
    first_push_us: int = 0
    first_fill_us: int = 0
    final_us: int = 0
    logged: bool = False

    @property
    def done(self) -> bool:
        return self.state in ("rejected", "final", "timeout")

    @property
    def is_entry(self) -> bool:
        return self.purpose == ENTRY

    @property
    def avg_price(self) -> Decimal | None:
        return self.filled_value / self.filled if self.filled else None


@dataclass
class Round:
    id: str
    symbol: str
    side: int  # BUY: long, SELL: short
    opened_us: int
    in_qty: Decimal = ZERO
    in_value: Decimal = ZERO
    out_qty: Decimal = ZERO
    out_value: Decimal = ZERO
    fees: Decimal = ZERO
    closed_us: int = 0
    exit_orders: int = 0  # how many exit orders it took
    exit_reason: str | None = None  # of the order that ended it
    price_known: bool = True  # False: REST found the position, so we do not know what it cost
    note: str | None = None

    def pnl(self) -> Decimal | None:
        """USD after fees, when every fill of the round is known."""
        if not self.price_known or not self.in_qty or self.in_qty != self.out_qty:
            return None
        gross = self.out_value - self.in_value
        return (gross if self.side == BUY else -gross) - self.fees


@dataclass
class SymbolState:
    spec: SymbolSpec
    position: Decimal = ZERO  # signed: + long, - short
    round: Round | None = None
    open_orders: dict[str, Order] = field(default_factory=dict)
    last_sent: dict[int, Sent] = field(default_factory=dict)  # side -> the last entry order
    last_exit_us: int = 0  # when the last exit order was sent
    pushed_position: Decimal | None = None  # the latest position push
    last_activity_us: int = 0  # last order sent or order push (REST lags behind)
    unclear: str | None = None  # why we need REST before trusting our position again
    unclear_since_us: int = 0
    rest_mismatches: int = 0
    closing: str | None = None  # closeAllPositions was sent, and why
    closing_since_us: int = 0
    closing_tries: int = 0
    no_book_since_us: int = 0  # the PopDEX feed dropped then
    disabled: str | None = None  # the markout guard switched this symbol off
    markouts: deque = field(default_factory=deque)  # 5 s results (bp) of recent entries

    @property
    def symbol(self) -> str:
        return self.spec.symbol

    @property
    def busy(self) -> bool:
        return bool(self.open_orders) or self.position != 0

    @property
    def exit_open(self) -> bool:
        return any(o.purpose == EXIT for o in self.open_orders.values())

    def held(self, side: int) -> Decimal:
        """The position on this side (0 when it is on the other side)."""
        return max(self.position if side == BUY else -self.position, ZERO)

    def fill(self, side: int, qty: Decimal, value: Decimal, fee: Decimal, now_us: int,
             new_id: Callable[[], str]) -> Round | None:
        """Count one fill. Returns the round it ended, if any."""
        ended = None
        against = self.held(SELL if side == BUY else BUY)
        self.position += qty if side == BUY else -qty
        out = min(qty, against)
        if out and self.round is not None:
            share = out / qty
            self.round.out_qty += out
            self.round.out_value += value * share
            self.round.fees += fee * share
            if out == against:
                ended, self.round = self.round, None
                ended.closed_us = now_us
        left = qty - out
        if left:
            if self.round is None:
                self.round = Round(new_id(), self.symbol, side, now_us)
            self.round.in_qty += left
            self.round.in_value += value * left / qty
            self.round.fees += fee * left / qty
        return ended
