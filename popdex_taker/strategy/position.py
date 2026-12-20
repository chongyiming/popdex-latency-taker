"""Our orders and trades on one symbol (PROMPT.md 3.5–3.8).

A trade is one round on one symbol: the entry IOC (plus at most one resend), then
reduce-only exit IOCs until flat. Trade states:

    entering → holding → closed          (an exit order may be out while holding)
    entering → missed                    (the entry got nothing)
    holding  → closing_all → closed      (exits failed: closeAllPositions was sent)

The position comes from our own order pushes (filledQty); position pushes and REST only
check it.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from decimal import Decimal

from ..chain.encode import BUY
from ..symbols import SymbolSpec

ZERO = Decimal(0)

ENTRY, RESEND, EXIT, CLOSE_ALL, OUTSIDE = "entry", "resend", "exit", "close_all", "outside"
ENTERING, HOLDING, CLOSING_ALL, CLOSED, MISSED = "entering", "holding", "closing_all", "closed", "missed"


@dataclass
class Order:
    oid: str  # clientOid, or "sys:<orderId>" for orders we did not send (closeAll, liquidation)
    symbol: str
    side: int  # BUY or SELL
    qty: Decimal
    limit: Decimal
    reduce_only: bool
    purpose: str  # entry, resend, exit, close_all, outside
    trade_id: str
    created_us: int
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
    final_us: int = 0
    receipt: dict | None = None
    logged: bool = False

    @property
    def done(self) -> bool:
        return self.state in ("rejected", "final", "timeout")

    @property
    def is_entry(self) -> bool:
        return self.purpose in (ENTRY, RESEND)

    @property
    def avg_price(self) -> Decimal | None:
        return self.filled_value / self.filled if self.filled else None


@dataclass
class Trade:
    id: str
    symbol: str
    side: int  # BUY: a long trade, SELL: a short trade
    opened_us: int
    signal: dict  # what the entry saw, for the log
    state: str = ENTERING
    orders: list[Order] = field(default_factory=list)
    resends: int = 0
    first_fill_us: int = 0
    entries_done_us: int = 0
    exit_reason: str | None = None
    exit_started_us: int = 0
    exit_failures: int = 0
    next_exit_us: int = 0
    close_all_us: int = 0
    close_all_tries: int = 0
    closed_us: int = 0
    note: str | None = None  # how it ended, when not by our own orders

    def _sum(self, attr: str, entry: bool) -> Decimal:
        return sum((getattr(o, attr) for o in self.orders if o.is_entry == entry), ZERO)

    def entry_qty(self) -> Decimal:
        return self._sum("filled", True)

    def entry_value(self) -> Decimal:
        return self._sum("filled_value", True)

    def exit_qty(self) -> Decimal:
        return self._sum("filled", False)

    def exit_value(self) -> Decimal:
        return self._sum("filled_value", False)

    def fees(self) -> Decimal:
        return sum((o.fee for o in self.orders), ZERO)

    def entry_avg(self) -> Decimal | None:
        qty = self.entry_qty()
        return self.entry_value() / qty if qty else None

    def pnl(self) -> Decimal | None:
        """USD after fees, when every fill of the round is known (entries = exits)."""
        qty = self.entry_qty()
        if not qty or self.exit_qty() != qty:
            return None
        gross = self.exit_value() - self.entry_value()
        return (gross if self.side == BUY else -gross) - self.fees()


@dataclass
class SymbolState:
    spec: SymbolSpec
    position: Decimal = ZERO  # signed: + long, - short
    trade: Trade | None = None
    open_orders: dict[str, Order] = field(default_factory=dict)
    pushed_position: Decimal | None = None  # the latest position push
    last_activity_us: int = 0  # last order sent or order push (REST lags behind)
    unclear: str | None = None  # why we need REST before trusting our position again
    unclear_since_us: int = 0
    rest_mismatches: int = 0
    disabled: str | None = None  # the markout guard switched this symbol off
    markouts: deque = field(default_factory=deque)  # 5 s results (bp) of recent entries

    @property
    def symbol(self) -> str:
        return self.spec.symbol

    @property
    def busy(self) -> bool:
        return self.trade is not None or bool(self.open_orders) or self.position != 0
