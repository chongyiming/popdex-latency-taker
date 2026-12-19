"""What the feeds produce. Prices and sizes stay as the exchange's strings, so nothing is lost
to floating point; the strategy converts them when it needs numbers.

Each class has record(), the compact row written to disk, and a FIELDS list naming the
columns of that row (the same list goes into each file's header line).
"""

from __future__ import annotations

from dataclasses import dataclass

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
