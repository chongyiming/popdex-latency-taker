"""PopDEX public WebSocket: order book snapshots (books1/books5/books50), public trades, and
the account channels (order, fill, position) of one wallet address.

One endpoint serves everything; it is receive-only (orders go on-chain). The server wants
the text "ping" at least every 2 minutes and answers "pong". The recorder pings every 25 s;
the trading program pings every 0.5 s, so a healthy connection is never silent for a second
even when no book changes (rule 3.4 #5, option A).
"""

from __future__ import annotations

from typing import Any, Callable

from ..config import Config
from ..util import dumps, loads
from .models import AccountFill, AccountOrder, AccountPosition, PopdexBook, PopdexTrade
from .ws import EventHandler, ReconnectingWS

SUBSCRIBE_PAYLOAD_LIMIT = 4096  # bytes per subscribe message (PopDEX docs)
BOOK_TOPICS = ("books1", "books5", "books50")
ACCOUNT_TOPICS = ("order", "fill", "position")
_ACCOUNT_MODELS = {"order": AccountOrder, "fill": AccountFill, "position": AccountPosition}


def subscribe_messages(symbols: list[str], topics: list[str], category: str = "Futures") -> list[str]:
    """Subscribe messages for every (symbol, topic), split so each stays under 4096 bytes."""
    args = [{"category": category, "topic": t, "symbol": s} for s in symbols for t in topics]
    messages: list[str] = []
    batch: list[dict] = []
    for arg in args:
        trial = dumps({"op": "subscribe", "args": batch + [arg]})
        if batch and len(trial.encode()) > SUBSCRIBE_PAYLOAD_LIMIT:
            messages.append(dumps({"op": "subscribe", "args": batch}))
            batch = [arg]
        else:
            batch.append(arg)
    if batch:
        messages.append(dumps({"op": "subscribe", "args": batch}))
    return messages


def account_subscribe_message(wallet: str, topics: list[str]) -> str:
    return dumps({"op": "subscribe", "args": [{"walletId": wallet, "topic": t} for t in topics]})


def ack_key(arg: dict) -> tuple[str, str]:
    """(topic, symbol) for market channels, (topic, wallet in lower case) for account channels."""
    return str(arg.get("topic")), str(arg.get("symbol") or (arg.get("walletId") or "").lower())


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def parse_message(raw: Any, recv_us: int) -> tuple[str, Any]:
    """Classify one message. Returns (kind, payload), kind being one of:
    pong, book, trades, order, fill, position (payload: a list), ack, error, other."""
    if raw in ("pong", b"pong"):
        return "pong", None
    msg = loads(raw)
    if not isinstance(msg, dict):
        return "other", msg
    if "event" in msg:
        if msg.get("event") == "subscribe" and not msg.get("errCode") and not msg.get("code"):
            return "ack", msg.get("arg") or {}
        return "error", msg
    arg = msg.get("arg") or {}
    topic = arg.get("topic")
    if topic in BOOK_TOPICS:
        data = msg.get("data") or {}
        return "book", PopdexBook(
            topic=topic,
            symbol=arg.get("symbol"),
            block=_int(msg.get("blockNumber")),
            engine_ts=_int(data.get("ts")),
            push_ts=_int(msg.get("ts")),
            bids=data.get("b") or [],
            asks=data.get("a") or [],
            recv_us=recv_us,
        )
    if topic == "publicTrade":
        block, push_ts = _int(msg.get("blockNumber")), _int(msg.get("ts"))
        trades = [
            PopdexTrade(
                symbol=arg.get("symbol"),
                block=block,
                push_ts=push_ts,
                exec_id=str(t.get("execId")),
                price=t.get("price"),
                size=t.get("size"),
                side=t.get("side"),
                created_at=_int(t.get("createdAt")),
                recv_us=recv_us,
            )
            for t in msg.get("data") or []
        ]
        return "trades", trades
    if topic in ACCOUNT_TOPICS:
        model = _ACCOUNT_MODELS[topic]
        block, push_ts = _int(msg.get("blockNumber")), _int(msg.get("ts"))
        rows = msg.get("data") or []
        if isinstance(rows, dict):
            rows = [rows]
        parsed = [model.from_push(r, block, push_ts, recv_us) for r in rows if isinstance(r, dict)]
        if topic == "position":
            for row in parsed:
                row.action = msg.get("action")
        return topic, parsed
    return "other", msg


class PopdexPublicFeed:
    def __init__(
        self,
        cfg: Config,
        symbols: list[str],
        topics: list[str],
        on_book: Callable[[PopdexBook], None] | None = None,
        on_trades: Callable[[list[PopdexTrade]], None] | None = None,
        on_event: EventHandler | None = None,
        *,
        wallet: str | None = None,
        account_topics: list[str] | tuple[str, ...] = (),
        on_account: Callable[[str, list], None] | None = None,
        **ws_options: Any,
    ) -> None:
        self.symbols = list(symbols)
        self.topics = list(topics)
        self.on_book = on_book
        self.on_trades = on_trades
        self.wallet = wallet
        self.account_topics = list(account_topics) if wallet else []
        self.on_account = on_account
        self.last_block: int | None = None
        self.pending_acks: set[tuple[str, str]] = set()
        self.subscribed = False
        # Books are pushed only when they change, so a quiet symbol can be silent for a long
        # time. Our "ping" every 25 s gets a "pong", so a live connection is never silent for
        # more than about 25 s: 60 s of silence means the connection is dead.
        options = {"app_ping_text": "ping", "app_ping_interval_s": 25.0, "max_silence_s": 60.0}
        options.update(ws_options)
        self.ws = ReconnectingWS(
            "popdex",
            cfg.endpoints.popdex_ws,
            self._on_message,
            on_open=self._on_open,
            on_event=on_event,
            use_system_proxy=cfg.endpoints.use_system_proxy,
            **options,
        )

    async def _on_open(self, ws) -> None:
        self.subscribed = False
        self.pending_acks = {(t, s) for s in self.symbols for t in self.topics}
        self.pending_acks |= {(t, self.wallet.lower()) for t in self.account_topics}
        for text in subscribe_messages(self.symbols, self.topics):
            await ws.send(text)
        if self.account_topics:
            await ws.send(account_subscribe_message(self.wallet, self.account_topics))

    def _on_message(self, raw: Any, recv_us: int) -> None:
        kind, payload = parse_message(raw, recv_us)
        if kind == "book":
            if payload.block is not None and (self.last_block is None or payload.block > self.last_block):
                self.last_block = payload.block
            if self.on_book is not None:
                self.on_book(payload)
        elif kind == "trades":
            if payload and self.on_trades is not None:
                self.on_trades(payload)
        elif kind in ACCOUNT_TOPICS:
            if payload and self.on_account is not None:
                self.on_account(kind, payload)
        elif kind == "ack":
            key = ack_key(payload)
            if key in self.pending_acks:
                self.pending_acks.discard(key)
                if not self.pending_acks:
                    self.subscribed = True
                    self.ws.emit("subscribed", channels=len(self.symbols) * len(self.topics) + len(self.account_topics))
        elif kind == "error":
            self.ws.emit("server_error", message=str(payload)[:300])

    async def run(self, stop) -> None:
        await self.ws.run(stop)
