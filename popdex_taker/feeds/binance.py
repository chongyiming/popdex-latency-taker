"""Binance USDⓈ-M futures best bid/ask (bookTicker), real time, from the /public WebSocket path.

Since 2026-03 Binance splits futures WebSocket traffic by data type: /public (high-frequency
data such as bookTicker and depth), /market and /private. The legacy paths (/ws, /stream)
now carry only /public-category data, and Binance asks clients to move to the new paths.
"""

from __future__ import annotations

from typing import Any, Callable

from ..config import Config
from ..util import loads
from .models import BinanceQuote
from .ws import EventHandler, ReconnectingWS


def stream_url(base: str, binance_symbols: list[str]) -> str:
    """Combined-stream URL, for example .../public/stream?streams=btcusdt@bookTicker/ethusdt@bookTicker"""
    streams = "/".join(f"{s.lower()}@bookTicker" for s in binance_symbols)
    return f"{base}?streams={streams}"


def parse_message(raw: Any, recv_us: int) -> BinanceQuote | None:
    """Parse one message; returns None for anything that is not a bookTicker update."""
    msg = loads(raw)
    if not isinstance(msg, dict):
        return None
    data = msg.get("data", msg)  # combined streams wrap the payload in {"stream", "data"}
    if not isinstance(data, dict) or data.get("e") != "bookTicker":
        return None
    return BinanceQuote(
        symbol=data["s"],
        bid=data["b"],
        bid_qty=data["B"],
        ask=data["a"],
        ask_qty=data["A"],
        T=int(data["T"]),
        E=int(data["E"]),
        u=int(data["u"]),
        recv_us=recv_us,
    )


def stream_of(raw: Any) -> Any:
    """What tells the coins apart without reading the whole message: {"stream":"btcusdt of
    {"stream":"btcusdt@bookTicker",... (anything else stays whole, so it is never left out)."""
    return raw.partition("@")[0] if isinstance(raw, str) else raw


class BinanceFeed:
    """bookTicker for a list of PopDEX symbols (mapped to Binance names through the config).
    newest_only: of the quotes that came in one go, hand over only the newest of each coin."""

    def __init__(
        self,
        cfg: Config,
        popdex_symbols: list[str],
        on_quote: Callable[[BinanceQuote], None],
        on_event: EventHandler | None = None,
        *,
        newest_only: bool = False,
        **ws_options: Any,
    ) -> None:
        self.to_popdex = {cfg.binance_symbol(s): s for s in popdex_symbols}
        self.on_quote = on_quote
        self.ws = ReconnectingWS(
            "binance",
            stream_url(cfg.endpoints.binance_ws, list(self.to_popdex)),
            self._on_message,
            on_event=on_event,
            newest_by=stream_of if newest_only else None,
            use_system_proxy=cfg.endpoints.use_system_proxy,
            max_silence_s=30.0,
            **ws_options,
        )

    def _on_message(self, raw: Any, recv_us: int) -> None:
        quote = parse_message(raw, recv_us)
        if quote is not None:
            self.on_quote(quote)

    async def run(self, stop) -> None:
        await self.ws.run(stop)
