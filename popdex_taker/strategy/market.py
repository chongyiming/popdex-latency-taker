"""The newest Binance quote and PopDEX book of every symbol, and the fair prices made from them."""

from __future__ import annotations

from typing import Iterable

from ..config import StrategyConfig
from .fair import Fair, FairPrice
from .signal import Book, Quote


class Market:
    def __init__(self, cfg: StrategyConfig, symbols: Iterable[str]) -> None:
        self.quotes: dict[str, Quote] = {}
        self.books: dict[str, Book] = {}
        self.prices = {s: FairPrice(cfg) for s in symbols}
        self.max_quote_age_us = int(cfg.feed_silence_ms * 1000)

    def sample(self, now_us: int) -> None:
        for symbol, price in self.prices.items():
            price.maybe_sample(now_us, self.books.get(symbol), self.quotes.get(symbol), self.max_quote_age_us)

    def ready(self, symbol: str, now_us: int) -> bool:
        return self.prices[symbol].ready(now_us)

    def fair(self, symbol: str, now_us: int) -> Fair | None:
        """None while the ratios have too few samples, or without a recent Binance quote."""
        quote = self.quotes.get(symbol)
        if quote is None or now_us - quote.recv_us > self.max_quote_age_us:
            return None
        return self.prices[symbol].fair(quote, now_us)
