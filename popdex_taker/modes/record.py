"""record mode (M1): save Binance bookTicker and PopDEX books/trades for backtests.

Needs no keys and sends nothing but subscriptions and pings. Streams written:
    bn_bbo       Binance bookTicker            (fields: models.BINANCE_FIELDS)
    pd_books1/5  PopDEX order book snapshots   (fields: models.BOOK_FIELDS)
    pd_trade     PopDEX public trades          (fields: models.TRADE_FIELDS)
    events       connects, disconnects, errors (one JSON object per line)
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any, Awaitable

from ..config import Config
from ..feeds.binance import BinanceFeed
from ..feeds.models import BINANCE_FIELDS, BOOK_FIELDS, TRADE_FIELDS, BinanceQuote, PopdexBook, PopdexTrade
from ..feeds.popdex import PopdexPublicFeed
from ..storage import Recorder
from ..symbols import fetch_symbols_payload, parse_symbols
from ..util import dumps, install_stop_signals, iso_utc, now_us

log = logging.getLogger("record")

STREAM_FIELDS: dict[str, list[str] | None] = {
    "bn_bbo": BINANCE_FIELDS,
    "pd_books1": BOOK_FIELDS,
    "pd_books5": BOOK_FIELDS,
    "pd_books50": BOOK_FIELDS,
    "pd_trade": TRADE_FIELDS,
    "events": None,
}


async def run_record(
    cfg: Config,
    data_dir: str | None = None,
    duration_s: float | None = None,
    handle_signals: bool = True,
    ws_options: dict[str, Any] | None = None,
) -> dict[str, int]:
    """Record until Ctrl-C / SIGTERM, or for duration_s seconds. Returns rows written per stream."""
    root = Path(data_dir or cfg.record.data_dir)
    recorder = Recorder(root, cfg.record.gzip_level, STREAM_FIELDS)
    symbols = cfg.record.symbols
    ws_options = ws_options or {}
    await asyncio.to_thread(save_symbols_snapshot, cfg, root, symbols)

    def on_event(feed: str, event: str, fields: dict) -> None:
        t = now_us()
        recorder.write("events", {"recv_us": t, "feed": feed, "event": event, **fields}, t)
        if event != "reconnect_wait":
            log.info("%s %s %s", feed, event, fields or "")

    def on_quote(quote: BinanceQuote) -> None:
        recorder.write("bn_bbo", quote.record(), quote.recv_us)

    def on_book(book: PopdexBook) -> None:
        recorder.write(f"pd_{book.topic}", book.record(), book.recv_us)

    def on_trades(trades: list[PopdexTrade]) -> None:
        for trade in trades:
            recorder.write("pd_trade", trade.record(), trade.recv_us)

    binance = BinanceFeed(cfg, symbols, on_quote, on_event, **ws_options)
    popdex = PopdexPublicFeed(cfg, symbols, cfg.record.popdex_topics, on_book, on_trades, on_event, **ws_options)

    stop = asyncio.Event()
    if handle_signals:
        install_stop_signals(stop)
    jobs = [
        binance.run(stop),
        popdex.run(stop),
        _every(stop, cfg.record.flush_interval_s, recorder.flush_all),
        _every(stop, cfg.record.stats_interval_s, _stats_printer(recorder, binance, popdex)),
    ]
    if duration_s:
        jobs.append(_stop_after(stop, duration_s))
    log.info("recording %s to %s (PopDEX topics %s)", symbols, root.resolve(), cfg.record.popdex_topics)
    on_event("recorder", "started", {"symbols": symbols, "topics": cfg.record.popdex_topics})
    tasks = [asyncio.create_task(_guard(job, stop)) for job in jobs]
    try:
        await stop.wait()
        await asyncio.gather(*tasks)
    finally:
        on_event("recorder", "stopped", {})
        recorder.close_all()
    counts = recorder.counts()
    log.info("stopped; rows written: %s", counts)
    return counts


def save_symbols_snapshot(cfg: Config, root: Path, symbols: list[str]) -> Path | None:
    """Save PopDEX's symbol rules (tick size, lot size, ...) next to the data, so a backtest
    uses the rules of the day; warn about symbols PopDEX does not list as Trading.
    One public GET (weight 1); on failure it only logs a warning."""
    try:
        payload = fetch_symbols_payload(cfg.endpoints.popdex_rest, use_proxy=cfg.endpoints.use_system_proxy)
        specs = parse_symbols(payload)
    except Exception as exc:  # HTTPError 403/429, network errors: do not retry here
        log.warning("could not read PopDEX symbol config (%s); recording anyway", repr(exc)[:200])
        return None
    for symbol in symbols:
        spec = specs.get(symbol)
        if spec is None:
            log.warning("PopDEX does not list %s; it will record nothing for it", symbol)
        elif spec.status != "Trading":
            log.warning("PopDEX lists %s with status %s", symbol, spec.status)
    stamp = iso_utc(now_us()).replace("-", "").replace(":", "")
    path = root / "meta" / f"symbols_{stamp}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(dumps(payload), encoding="utf-8")
    return path


async def _guard(job: Awaitable[None], stop: asyncio.Event) -> None:
    """Run one job; if it crashes, log it and stop everything instead of recording half the data."""
    try:
        await job
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("a recorder task failed; stopping")
        stop.set()


async def _every(stop: asyncio.Event, interval_s: float, action) -> None:
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval_s)
        except asyncio.TimeoutError:
            action()


async def _stop_after(stop: asyncio.Event, duration_s: float) -> None:
    try:
        await asyncio.wait_for(stop.wait(), timeout=duration_s)
    except asyncio.TimeoutError:
        log.info("duration reached (%.0f s)", duration_s)
        stop.set()


def _stats_printer(recorder: Recorder, binance: BinanceFeed, popdex: PopdexPublicFeed):
    last: dict[str, int] = {}

    def show() -> None:
        counts = recorder.counts()
        parts = [f"{name} +{n - last.get(name, 0)}" for name, n in sorted(counts.items()) if name != "events"]
        last.update(counts)
        log.info(
            "%s | binance %s (connects %d) | popdex %s (connects %d, block %s)",
            ", ".join(parts) or "no rows yet",
            "up" if binance.ws.connected else "DOWN",
            binance.ws.connects,
            "up" if popdex.ws.connected else "DOWN",
            popdex.ws.connects,
            popdex.last_block,
        )

    return show
