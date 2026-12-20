"""What the feeds produce. Prices and sizes stay as the exchange's strings, so nothing is lost
to floating point; the strategy converts them when it needs numbers.

Each class has record(), the compact row written to disk, and a FIELDS list naming the
columns of that row (the same list goes into each file's header line).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

BINANCE_FIELDS = ["recv_us", "symbol", "bid", "bid_qty", "ask", "ask_qty", "T", "E", "u"]
BOOK_FIELDS = ["recv_us", "symbol", "block", "engine_ts", "push_ts", "bids", "asks"]
TRADE_FIELDS = ["recv_us", "symbol", "block", "push_ts", "exec_id", "price", "size", "side", "created_at"]


@dataclass(slots=True)
class BinanceQuote:
    """One Binance USDⓈ-M bookTicker update. symbol is Binance's name (for example BTCUSDT)."""

    symbol: str
    bid: str
    bid_qty: str
    ask: str
    ask_qty: str
    T: int  # transaction (matching) time, ms
    E: int  # event time, ms
    u: int  # order book update id
    recv_us: int  # our receive time, µs since epoch

    def record(self) -> list:
        return [self.recv_us, self.symbol, self.bid, self.bid_qty, self.ask, self.ask_qty, self.T, self.E, self.u]

    @classmethod
    def from_record(cls, row: list) -> "BinanceQuote":
        recv_us, symbol, bid, bid_qty, ask, ask_qty, T, E, u = row
        return cls(symbol=symbol, bid=bid, bid_qty=bid_qty, ask=ask, ask_qty=ask_qty, T=T, E=E, u=u, recv_us=recv_us)


@dataclass(slots=True)
class PopdexBook:
    """One PopDEX order book snapshot (books1, books5 or books50)."""

    topic: str
    symbol: str
    block: int | None  # block height when the data was generated
    engine_ts: int | None  # data.ts: matching engine timestamp, ms
    push_ts: int | None  # top-level ts: push timestamp, ms
    bids: list  # [[price, size], ...] best first
    asks: list
    recv_us: int

    def record(self) -> list:
        return [self.recv_us, self.symbol, self.block, self.engine_ts, self.push_ts, self.bids, self.asks]

    @classmethod
    def from_record(cls, row: list, topic: str) -> "PopdexBook":
        recv_us, symbol, block, engine_ts, push_ts, bids, asks = row
        return cls(topic=topic, symbol=symbol, block=block, engine_ts=engine_ts, push_ts=push_ts,
                   bids=bids, asks=asks, recv_us=recv_us)


@dataclass(slots=True)
class PopdexTrade:
    """One PopDEX public trade. side is the taker's side (Buy or Sell)."""

    symbol: str
    block: int | None
    push_ts: int | None
    exec_id: str
    price: str
    size: str
    side: str
    created_at: int | None  # fill timestamp, ms
    recv_us: int

    def record(self) -> list:
        return [self.recv_us, self.symbol, self.block, self.push_ts, self.exec_id,
                self.price, self.size, self.side, self.created_at]

    @classmethod
    def from_record(cls, row: list) -> "PopdexTrade":
        recv_us, symbol, block, push_ts, exec_id, price, size, side, created_at = row
        return cls(symbol=symbol, block=block, push_ts=push_ts, exec_id=exec_id, price=price,
                   size=size, side=side, created_at=created_at, recv_us=recv_us)


# ---- account pushes (order, fill, position channels, subscribed by wallet address) ----

def _opt_int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _fee(row: dict) -> str | None:
    """Total fee of a push: positive = paid, negative = maker rebate (sign since 2026-11-09)."""
    details = row.get("feeDetail") or []
    fees = [d.get("fee") for d in details if isinstance(d, dict) and d.get("fee") is not None]
    return fees[0] if len(fees) == 1 else (str(sum(Decimal(str(f)) for f in fees)) if fees else None)


@dataclass(slots=True)
class AccountOrder:
    """One order update. status: NewAccept, PartiallyFilled, FullyFilled, Cancelled,
    PartiallyFilledCancelled, Rejected... cancel_reason says why it ended."""

    client_oid: str
    order_id: str
    symbol: str
    side: str
    status: str
    cancel_reason: str | None
    price: str
    qty: str
    filled_qty: str
    avg_price: str | None
    fee: str | None  # the order's total fee so far
    reduce_only: bool
    time_in_force: str | None
    created_block: int | None
    block: int | None
    push_ts: int | None
    recv_us: int
    filled_value: str | None = None  # filledQuoteQty: USD filled so far

    @classmethod
    def from_push(cls, row: dict, block: int | None, push_ts: int | None, recv_us: int) -> "AccountOrder":
        return cls(client_oid=str(row.get("clientOid") or ""), order_id=str(row.get("orderId") or ""),
                   symbol=str(row.get("symbol") or ""), side=str(row.get("side") or ""),
                   status=str(row.get("status") or ""), cancel_reason=row.get("cancelReason"),
                   price=str(row.get("price") or "0"), qty=str(row.get("qty") or "0"),
                   filled_qty=str(row.get("filledQty") or "0"), avg_price=row.get("avgDealPrice"),
                   fee=_fee(row), reduce_only=bool(row.get("reduceOnly")), time_in_force=row.get("timeInForce"),
                   created_block=_opt_int(row.get("createdBlock")), block=block, push_ts=push_ts, recv_us=recv_us,
                   filled_value=row.get("filledQuoteQty"))

    @property
    def is_final(self) -> bool:
        return self.status in ("FullyFilled", "Cancelled", "PartiallyFilledCancelled", "Rejected")


@dataclass(slots=True)
class AccountFill:
    exec_id: str
    order_id: str
    client_oid: str
    symbol: str
    side: str
    price: str
    qty: str
    value: str | None
    scope: str | None  # Taker or Maker
    fee: str | None
    pnl: str | None
    updated_at: int | None
    block: int | None
    push_ts: int | None
    recv_us: int

    @classmethod
    def from_push(cls, row: dict, block: int | None, push_ts: int | None, recv_us: int) -> "AccountFill":
        return cls(exec_id=str(row.get("execId") or ""), order_id=str(row.get("orderId") or ""),
                   client_oid=str(row.get("clientOid") or ""), symbol=str(row.get("symbol") or ""),
                   side=str(row.get("side") or ""), price=str(row.get("execPrice") or "0"),
                   qty=str(row.get("execQty") or "0"), value=row.get("execValue"), scope=row.get("tradeScope"),
                   fee=_fee(row), pnl=row.get("execPnl"), updated_at=_opt_int(row.get("updatedAt")),
                   block=block, push_ts=push_ts, recv_us=recv_us)


@dataclass(slots=True)
class AccountPosition:
    symbol: str
    side: str  # Long or Short
    hold_qty: str
    avg_open_price: str | None
    unrealized_pnl: str | None
    block: int | None
    push_ts: int | None
    recv_us: int
    action: str | None = None  # snapshot (the full list) or update

    @classmethod
    def from_push(cls, row: dict, block: int | None, push_ts: int | None, recv_us: int) -> "AccountPosition":
        return cls(symbol=str(row.get("symbol") or ""), side=str(row.get("positionSide") or ""),
                   hold_qty=str(row.get("holdQty") or "0"), avg_open_price=row.get("avgOpenPrice"),
                   unrealized_pnl=row.get("unPnl"), block=block, push_ts=push_ts, recv_us=recv_us)

    @property
    def signed_qty(self) -> Decimal:
        qty = Decimal(self.hold_qty)
        return -qty if self.side.lower() == "short" else qty
