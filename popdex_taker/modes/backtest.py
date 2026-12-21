"""backtest, a light M2: replay the recorded mainnet data (M1) through the strategy's own code
and ask whether our IOC orders would have filled at the speed we really have.

    python3 -m popdex_taker backtest [--data-dir data] [--date YYYY-MM-DD] [--symbols A,B]
                                     [--blocks 1,2,3] [--thresholds 10,15,20] [--notional 200]

Speed is counted in blocks: an order lands k blocks after the newest block we had seen when
we sent it (on the testnet, send → result took about 2 blocks). Two rules bracket what the
other traders do inside that block:

  optimistic    the stale price is still in the book before that block: we are first in it
  conservative  it is still there after the block too: nobody took or pulled it before us
                (exits: the worse of the books before and after the block)

The same code as live: the fair price (FairPrice), the signal and its limit (find_signal),
the filters of PROMPT 3.4 (held_before, market_block, waiting after a reconnect), one
trade per symbol, the size limits of 3.5, one resend (3.6), the exits of 3.7
(exit_decision; an IOC at the bid or ask ± 5 bp, retried, then closeAll) and taker fees
on both sides. What we bought is taken out of a level until the exchange changes that
level, so a stale price is not sold to us twice.
Not modelled: the markout guard, the entries-per-minute and daily loss limits.
"""

from __future__ import annotations

import heapq
import logging
from collections import Counter
from dataclasses import dataclass, field, replace
from decimal import Decimal
from pathlib import Path
from typing import Callable, Iterable, Iterator

from ..chain.encode import BUY, SELL
from ..config import Config
from ..feeds.models import BinanceQuote, PopdexBook
from ..storage import read_rows, stream_files
from ..strategy.engine import EXIT_RETRY_MS, RESEND_AFTER_MS, RESEND_WAIT_MS, TICK_MS
from ..strategy.fair import Fair, FairPrice
from ..strategy.signal import BP, Book, Quote, exit_decision, exit_limit, find_signal, held_before, market_block
from ..symbols import SymbolSpec, fetch_symbols, floor_to_step, parse_symbols
from ..util import iso_utc, loads

log = logging.getLogger("backtest")

ZERO = Decimal(0)
RULES = ("optimistic", "conservative")
ENTRY, RESEND, EXIT, CLOSE_ALL = "entry", "resend", "exit", "close_all"
ENTERING, HOLDING = "entering", "holding"
BLOCK_US = 108_700  # PopDEX mainnet block time: counts the blocks that changed none of our books
LATE_PUSH_BLOCKS = 3  # no push for a symbol this many blocks after an order's block: its book did not change
FLOAT_MARGIN = 0.5e-4  # the fast float check lets through anything within 0.5 bp of the lowest threshold
HOUR_US = 3_600_000_000
DOWN_EVENTS = ("disconnected", "closed", "error", "silent")

DECISION_NAMES = {"enter": "下单", "small": "旧价位不到 300 USDT", "lag": "币安报价太慢", "gap": "币安报价断档",
                  "crossed": "盘口交叉", "feeds": "断线或刚重连", "size": "数量太小"}
EXIT_NAMES = {"reverse": "反向信号", "caught_up": "价格追上", "stop": "止损", "max_hold": "最长持仓",
              "hold": "到时间", "end_of_data": "数据结束"}


# ---- one parameter set: its own trades and results ----

@dataclass
class SimTrade:
    symbol: str
    side: int  # the entry side: BUY opens a long
    opened_us: int
    edge_bp: Decimal
    state: str = ENTERING
    pending: int = 0  # orders still waiting for their block
    resends: int = 0
    last_sent_us: int = 0
    entries_done_us: int = 0
    first_fill_us: int = 0
    entry_qty: Decimal = ZERO
    entry_value: Decimal = ZERO
    exit_qty: Decimal = ZERO
    exit_value: Decimal = ZERO
    exit_reason: str | None = None
    exit_started_us: int = 0
    exit_failures: int = 0
    next_exit_us: int = 0

    @property
    def long(self) -> bool:
        return self.side == BUY

    @property
    def position(self) -> Decimal:
        return self.entry_qty - self.exit_qty

    def entry_avg(self) -> Decimal | None:
        return self.entry_value / self.entry_qty if self.entry_qty else None


@dataclass
class Combo:
    k: int  # blocks after the newest block seen
    th_bp: float
    rule: str  # optimistic or conservative
    th: Decimal
    trades: dict[str, SimTrade] = field(default_factory=dict)  # the open trade of each symbol
    used: dict[tuple[str, bool], dict] = field(default_factory=dict)  # (symbol, asks?) -> {price: (size, ours)}
    closed: list[dict] = field(default_factory=list)
    decisions: Counter = field(default_factory=Counter)  # enter, or why a new signal was not traded
    counts: Counter = field(default_factory=Counter)


@dataclass
class SimOrder:
    combo: Combo
    symbol: str
    side: int
    qty: Decimal
    limit: Decimal | None  # None: closeAll, any price
    purpose: str
    target: int  # the block it lands in


# ---- filling an IOC from book levels ----

def walk(levels: list, limit: Decimal | None, qty: Decimal, buy: bool) -> tuple[Decimal, Decimal, list]:
    """Take up to qty from levels (best first) at the limit or better (None: any price).
    Returns (qty, value, [(price, qty taken)])."""
    got, value, taken = ZERO, ZERO, []
    for price, size in levels:
        if limit is not None and (price > limit if buy else price < limit):
            break
        n = min(size, qty - got)
        if n > 0:
            got += n
            value += n * price
            taken.append((price, n))
        if got >= qty:
            break
    return got, value, taken


def in_both(a: list, b: list) -> list:
    """The size that is at each price in both books (the conservative rule)."""
    sizes = dict(b)
    return [(p, min(s, sizes[p])) for p, s in a if p in sizes]


def minus_ours(levels: list, used: dict | None) -> list:
    """Levels without what our earlier fills took. used: {price: (size then, taken)}; a level
    whose size has changed since then was updated by the exchange, so ours is forgotten."""
    if not used:
        return levels
    out = []
    for price, size in levels:
        seen = used.get(price)
        if seen is not None and seen[0] == size:
            size -= seen[1]
        if size > 0:
            out.append((price, size))
    return out


def _side(book: Book, buy: bool) -> list:
    return book.asks if buy else book.bids


# ---- the replay ----

class Backtest:
    def __init__(self, cfg: Config, specs: dict[str, SymbolSpec], symbols: list[str], blocks: list[int],
                 thresholds: list[float], notional: float, rules: tuple[str, ...] = RULES) -> None:
        self.s, self.x = cfg.strategy, cfg.exits
        self.specs = {s: specs[s] for s in symbols}
        self.to_popdex = {cfg.binance_symbol(s): s for s in symbols}
        self.combos = [Combo(k, th, rule, Decimal(str(th)) * BP)
                       for th in thresholds for k in blocks for rule in rules]
        risk = replace(cfg.risk, order_notional_usd=notional)
        self.notional = Decimal(str(notional))
        self.pos_cap = Decimal(str(risk.pos_limit_usd))
        self.gross_cap = Decimal(str(risk.gross_limit_usd))
        self.slip = Decimal(str(self.x.exit_slip_bp)) * BP
        self.stop_frac = Decimal(str(self.x.stop_bp)) * BP
        self.fee = Decimal(str(cfg.fees.taker_bp)) * BP
        self.min_stale = Decimal(str(self.s.min_stale_notional_usd))
        self.max_quote_age_us = int(self.s.feed_silence_ms * 1000)
        self.warmup_us = int(self.s.reconnect_warmup_s * 1_000_000)
        self.give_up_us = int(self.x.exit_give_up_s * 1_000_000)
        self.pre_th = min(thresholds) * 1e-4 - FLOAT_MARGIN
        self.fair = {s: FairPrice(self.s) for s in symbols}
        self.next_sample_us = dict.fromkeys(symbols, 0)
        self.r: dict[str, tuple[float, float] | None] = dict.fromkeys(symbols)  # ratios as floats
        # slots [row, converted object or None]: rows become Decimals only when needed
        self.quotes: dict[str, list] = {}
        self.prev_quotes: dict[str, list | None] = {}
        self.books: dict[str, list] = {}  # the newest books5 row of each symbol
        self.before: dict[str, list | None] = {}  # the newest row of an earlier block
        self.best: dict[str, tuple[float | None, float | None]] = {}
        self.pending: dict[str, list[SimOrder]] = {s: [] for s in symbols}
        self.active: Counter = Counter()  # symbol -> parameter sets with an open trade in it
        self.used_syms: set[str] = set()  # symbols where some parameter set took a level
        self.head = 0  # the newest block seen, on any recorded symbol
        self.head_us = 0  # when it came
        self.first_head: tuple[int, int] | None = None
        self.down = {"binance": False, "popdex": False}
        self.warm_until = 0
        self.first_us: int | None = None
        self.last_us = 0
        self.rows: Counter = Counter()

    # -- conversions --

    @staticmethod
    def _book(slot: list | None) -> Book | None:
        if slot is None:
            return None
        if slot[1] is None:
            slot[1] = Book.from_popdex(PopdexBook.from_record(slot[0], "books5"))
        return slot[1]

    @staticmethod
    def _quote(slot: list | None) -> Quote | None:
        if slot is None:
            return None
        if slot[1] is None:
            slot[1] = Quote.from_binance(BinanceQuote.from_record(slot[0]))
        return slot[1]

    def _fair_now(self, sym: str, now: int) -> Fair | None:
        quote = self._quote(self.quotes.get(sym))
        if quote is None or now - quote.recv_us > self.max_quote_age_us:
            return None
        return self.fair[sym].fair(quote, now)

    def _health(self, now: int) -> str | None:
        """Live waits for both feeds, and 10 s after a reconnect (PROMPT 3.4 #5)."""
        return "feeds" if self.down["binance"] or self.down["popdex"] or now < self.warm_until else None

    def _chain_head(self, now: int) -> int:
        """The newest block, counting the blocks since the last push that changed no book."""
        return self.head + max(0, (now - self.head_us) // BLOCK_US) if self.head else 0

    # -- the loop --

    def run(self, rows: Iterable[tuple[int, str, object]]) -> None:
        hour = None
        for t, kind, row in rows:
            if self.first_us is None:
                self.first_us = t
            self.last_us = t
            self.rows[kind] += 1
            if t // HOUR_US != hour:
                hour = t // HOUR_US
                log.info("回测到 %s", iso_utc(t)[:13] + ":00Z")
            if kind == "bn":
                self.on_quote(row)
            elif kind == "book":
                self.on_book(row)
            else:
                self.on_event(row)
        self.finish()

    def on_event(self, row: dict) -> None:
        feed, event, now = row.get("feed"), row.get("event"), row.get("recv_us", 0)
        if feed not in self.down:
            return
        if event in DOWN_EVENTS:
            self.down[feed] = True
            if feed == "popdex":  # its books are stale now
                self.books.clear()
                self.before.clear()
                self.best.clear()
            else:
                self.quotes.clear()
                self.prev_quotes.clear()
        elif event == "connected":
            self.down[feed] = False
            self.warm_until = max(self.warm_until, now + self.warmup_us)

    def on_quote(self, row: list) -> None:
        sym = self.to_popdex.get(row[1])
        if sym is None:
            return
        now = row[0]
        slot = [row, None]
        self.prev_quotes[sym] = self.quotes.get(sym)
        self.quotes[sym] = slot
        self._sample(sym, now)
        self._resolve_late(now)
        if sym not in self.books:
            return
        if self.active[sym]:
            self._timers(sym, now)
            fair, known = None, False
            for c in self.combos:
                trade = c.trades.get(sym)
                if trade is not None and trade.state == HOLDING:
                    if not known:
                        fair, known = self.fair[sym].fair(self._quote(slot), now), True
                    self._manage(c, sym, now, fair)
        if self._promising(sym, row):
            free = [c for c in self.combos if sym not in c.trades]
            if free:
                self._entries(free, sym, now)

    def on_book(self, row: list) -> None:
        now, sym, block = row[0], row[1], row[2]
        if block is None:
            return
        if block > self.head:
            self.head, self.head_us = block, now
            if self.first_head is None:
                self.first_head = (now, block)
        if sym in self.specs:
            cur = self.books.get(sym)
            if cur is not None and block < cur[0][2]:
                return  # an older block than the one we have
            slot = [row, None]
            if cur is None or block > cur[0][2]:
                if self.pending[sym]:
                    self._resolve(sym, lambda o: o.target < block, now)  # their blocks are over
                self.before[sym] = cur
            self.books[sym] = slot
            bids, asks = row[5], row[6]
            self.best[sym] = (float(bids[0][0]) if bids else None, float(asks[0][0]) if asks else None)
            self._forget_changed(sym, slot)
            self._sample(sym, now)
            if self.active[sym]:
                self._timers(sym, now)
                fair = self._fair_now(sym, now)
                for c in self.combos:
                    trade = c.trades.get(sym)
                    if trade is not None and trade.state == ENTERING:
                        self._maybe_resend(c, sym, trade, now, fair)
                    elif trade is not None:
                        self._manage(c, sym, now, fair, new_book=True)
        self._resolve_late(now)

    def _sample(self, sym: str, now: int) -> None:
        """The fair price takes a sample every 250 ms; live tries every 50 ms (its tick)."""
        if now < self.next_sample_us[sym]:
            return
        self.next_sample_us[sym] = now + TICK_MS * 1000
        fp = self.fair[sym]
        if fp.last_sample_us is not None and now - fp.last_sample_us < fp.sample_us:
            return
        fp.maybe_sample(now, self._book(self.books.get(sym)), self._quote(self.quotes.get(sym)), self.max_quote_age_us)
        r = fp.ratios(now)
        self.r[sym] = None if r is None else (float(r[0]), float(r[1]))

    def _promising(self, sym: str, row: list) -> bool:
        """A fast float check before the exact one: almost every quote fails it."""
        r, best = self.r[sym], self.best.get(sym)
        if r is None or best is None:
            return False
        pd_bid, pd_ask = best
        if pd_bid is not None and pd_bid >= float(row[4]) * r[1] * (1 + self.pre_th):
            return True
        return pd_ask is not None and pd_ask <= float(row[2]) * r[0] * (1 - self.pre_th)

    # -- entries --

    def _entries(self, free: list[Combo], sym: str, now: int) -> None:
        quote, prev = self._quote(self.quotes[sym]), self._quote(self.prev_quotes.get(sym))
        book = self._book(self.books[sym])
        fair = self.fair[sym].fair(quote, now)
        if fair is None:
            return
        health = self._health(now)
        for c in free:
            self._look(c, sym, book, quote, prev, fair, now, health)

    def _look(self, c: Combo, sym: str, book: Book, quote: Quote, prev: Quote | None, fair: Fair,
              now: int, health: str | None) -> None:
        """Engine._look_for_entry for one parameter set."""
        tick = self.specs[sym].tick_size
        for side in (SELL, BUY):
            sig = find_signal(side, book, fair.e_bid, fair.e_ask, c.th, tick)
            if sig is None:
                continue
            if self.s.require_new_signal and held_before(side, book, prev, fair, c.th, tick):
                c.counts["not_new"] += 1
                return
            why = market_block(quote, prev, book, sig, self.s.max_feed_lag_ms, self.s.max_bn_gap_ms,
                               self.min_stale) or health
            qty = None
            if why is None:
                qty = self._qty(c, sym, sig.limit)
                if qty is None:
                    why = "size"
            c.decisions[why or "enter"] += 1
            if why is None:
                c.counts[f"enter:{sym}"] += 1
                trade = SimTrade(sym, side, now, sig.edge_bp)
                c.trades[sym] = trade
                self.active[sym] += 1
                self._send(c, sym, trade, ENTRY, side, qty, sig.limit, now)
            return

    def _used(self, c: Combo, sym: str) -> Decimal:
        """Engine._used: the position plus open entry orders counted as filled."""
        trade = c.trades.get(sym)
        if trade is None:
            return ZERO
        quote = self._quote(self.quotes.get(sym))
        price = quote.bid if quote is not None else (trade.entry_avg() or ZERO)
        used = trade.position * price
        for o in self.pending[sym]:
            if o.combo is c and o.purpose in (ENTRY, RESEND):
                used += o.qty * o.limit
        return used

    def _qty(self, c: Combo, sym: str, limit: Decimal) -> Decimal | None:
        """Engine._entry_qty with the limits of PROMPT 3.5."""
        used = {s: self._used(c, s) for s in self.specs}
        allowed = max(ZERO, min(self.notional, self.pos_cap - used[sym], self.gross_cap - sum(used.values())))
        spec = self.specs[sym]
        qty = floor_to_step(allowed / limit, spec.lot_size)
        if qty <= 0 or qty < spec.min_qty or qty * limit < spec.min_notional:
            return None
        return qty

    def _maybe_resend(self, c: Combo, sym: str, trade: SimTrade, now: int, fair: Fair | None) -> None:
        """Engine._maybe_resend: a book at least 100 ms newer than our send still shows the price."""
        if fair is None or trade.resends >= self.s.max_resends or trade.entry_qty > 0:
            return
        book = self._book(self.books[sym])
        if book.engine_ts is None or book.engine_ts * 1000 < trade.last_sent_us + RESEND_AFTER_MS * 1000:
            return
        sig = find_signal(trade.side, book, fair.e_bid, fair.e_ask, c.th, self.specs[sym].tick_size)
        if sig is None or sig.take_notional < self.min_stale or self._health(now):
            return
        qty = self._qty(c, sym, sig.limit)
        if qty is not None:
            self._send(c, sym, trade, RESEND, trade.side, qty, sig.limit, now)

    def _send(self, c: Combo, sym: str, trade: SimTrade, purpose: str, side: int, qty: Decimal,
              limit: Decimal | None, now: int) -> None:
        self.pending[sym].append(SimOrder(c, sym, side, qty, limit, purpose, self._chain_head(now) + c.k))
        trade.pending += 1
        trade.last_sent_us = now
        if purpose == RESEND:
            trade.resends += 1
        c.counts[purpose] += 1

    # -- exits --

    def _manage(self, c: Combo, sym: str, now: int, fair: Fair | None, new_book: bool = False) -> None:
        """Engine._manage for one parameter set."""
        trade = c.trades.get(sym)
        if trade is None or trade.state != HOLDING or trade.pending:
            return
        book = self._book(self.books.get(sym))
        if book is None:
            return  # no prices while the feed is down
        long, tick = trade.long, self.specs[sym].tick_size
        side = SELL if long else BUY
        if trade.exit_reason is None:
            held_ms = (now - (trade.first_fill_us or trade.opened_us)) / 1000
            reason, limit = exit_decision(long, book, fair, c.th, tick, self.slip, self.stop_frac, trade.entry_avg(),
                                          held_ms, self.x.hold_ms, self.x.hold_max_ms)
            if reason is None:
                return
            trade.exit_reason, trade.exit_started_us = reason, now
        else:  # an earlier exit did not close it all
            if trade.exit_failures >= self.x.exit_retry_max or now - trade.exit_started_us >= self.give_up_us:
                self._send(c, sym, trade, CLOSE_ALL, side, trade.position, None, now)
                return
            if now < trade.next_exit_us and not new_book:
                return
            limit = None
            if fair is not None:
                rev = find_signal(side, book, fair.e_bid, fair.e_ask, c.th, tick)
                limit = rev.limit if rev is not None else None
            if limit is None:
                limit = exit_limit(long, book, self.slip, tick)
        if limit is not None:
            self._send(c, sym, trade, EXIT, side, trade.position, limit, now)

    def _timers(self, sym: str, now: int) -> None:
        """Engine.tick: an entry that got nothing ends as missed if no resend came in 300 ms."""
        for c in self.combos:
            trade = c.trades.get(sym)
            if (trade is not None and trade.state == ENTERING and not trade.pending and trade.entry_qty == 0
                    and now - trade.entries_done_us >= RESEND_WAIT_MS * 1000):
                self._close(c, trade, now)

    # -- orders landing in their block --

    def _resolve_late(self, now: int) -> None:
        """Orders whose symbol had no push for a few blocks after their block: nothing changed."""
        for sym, orders in self.pending.items():
            if orders:
                head = self._chain_head(now)
                self._resolve(sym, lambda o: o.target + LATE_PUSH_BLOCKS <= head, now)

    def _resolve(self, sym: str, due: Callable[[SimOrder], bool], now: int) -> None:
        orders = self.pending[sym]
        ready = [o for o in orders if due(o)]
        if not ready:
            return
        self.pending[sym] = [o for o in orders if not due(o)]
        for o in ready:
            before, after = self._around(sym, o.target)
            self._fill(o, before, after, now)

    def _around(self, sym: str, target: int) -> tuple[Book | None, Book | None]:
        """The book before and after the order's block. Our newest book is from that block or
        an earlier one. PopDEX pushes a book in every block where it changes, so a block
        without a push left the book as it was."""
        cur = self.books.get(sym)
        if cur is None:
            return None, None
        if cur[0][2] >= target:  # the book changed in that very block
            return self._book(self.before.get(sym)), self._book(cur)
        return self._book(cur), self._book(cur)

    def _fill(self, o: SimOrder, before: Book | None, after: Book | None, now: int) -> None:
        c = o.combo
        trade = c.trades.get(o.symbol)
        if trade is None:
            return
        trade.pending -= 1
        buy = o.side == BUY
        stale = o.purpose in (ENTRY, RESEND)
        got = value = ZERO
        if before is not None and after is not None:
            if stale:
                used = c.used.get((o.symbol, buy))
                lv_before, lv_after = minus_ours(_side(before, buy), used), minus_ours(_side(after, buy), used)
                levels = lv_before if c.rule == "optimistic" else in_both(lv_before, lv_after)
                got, value, taken = walk(levels, o.limit, o.qty, buy)
                if taken:
                    self._remember(c, o.symbol, buy, after, taken)
            else:
                books = (before,) if c.rule == "optimistic" else (before, after)
                fills = [self._take(_side(b, buy), o, buy) for b in books]
                got, value = min(fills, key=lambda f: (f[0], -f[1] if buy else f[1]))  # the worse one
        if stale:
            trade.entry_qty += got
            trade.entry_value += value
            if got and not trade.first_fill_us:
                trade.first_fill_us = now
            if not trade.pending:
                if trade.entry_qty > 0:
                    trade.state = HOLDING
                else:
                    trade.entries_done_us = now
                    if trade.resends >= self.s.max_resends:
                        self._close(c, trade, now)
            return
        trade.exit_qty += got
        trade.exit_value += value
        if trade.position <= 0:
            self._close(c, trade, now)
        elif o.purpose == EXIT:
            trade.exit_failures += 1
            trade.next_exit_us = now + EXIT_RETRY_MS * 1000

    @staticmethod
    def _take(levels: list, o: SimOrder, buy: bool) -> tuple[Decimal, Decimal]:
        got, value, _ = walk(levels, o.limit, o.qty, buy)
        if o.limit is None and got < o.qty and levels:
            value += (o.qty - got) * levels[-1][0]  # closeAll past the 5 levels we see: at the last one
            got = o.qty
        return got, value

    def _remember(self, c: Combo, sym: str, buy: bool, after: Book, taken: list) -> None:
        sizes = dict(_side(after, buy))
        used = c.used.setdefault((sym, buy), {})
        for price, qty in taken:
            if price in sizes:
                old = used.get(price)
                ours = old[1] if old is not None and old[0] == sizes[price] else ZERO
                used[price] = (sizes[price], ours + qty)
                self.used_syms.add(sym)

    def _forget_changed(self, sym: str, slot: list) -> None:
        if sym not in self.used_syms:
            return
        book = self._book(slot)
        sizes = {True: dict(book.asks), False: dict(book.bids)}
        left = False
        for c in self.combos:
            for buy in (True, False):
                used = c.used.get((sym, buy))
                if used:
                    for price in [p for p, (size, _) in used.items() if sizes[buy].get(p) != size]:
                        del used[price]
                    left = left or bool(used)
        if not left:
            self.used_syms.discard(sym)

    def _close(self, c: Combo, trade: SimTrade, now: int, note: str | None = None) -> None:
        if c.trades.pop(trade.symbol, None) is not None:
            self.active[trade.symbol] -= 1
        if trade.entry_qty == 0:
            c.counts["missed"] += 1
            return
        fees = (trade.entry_value + trade.exit_value) * self.fee
        gross = trade.exit_value - trade.entry_value if trade.long else trade.entry_value - trade.exit_value
        pnl = gross - fees
        c.closed.append({
            "symbol": trade.symbol, "long": trade.long, "opened_us": trade.opened_us, "qty": trade.entry_qty,
            "fees": fees, "pnl": pnl, "pnl_bp": pnl / trade.entry_value / BP, "edge_bp": trade.edge_bp,
            "exit_reason": note or trade.exit_reason, "resends": trade.resends,
        })

    def finish(self) -> None:
        """Trades still open when the data ends: closed at the last book, at any price."""
        for c in self.combos:
            for sym, trade in list(c.trades.items()):
                book = self._book(self.books.get(sym))
                if trade.position > 0 and book is not None:
                    o = SimOrder(c, sym, SELL if trade.long else BUY, trade.position, None, CLOSE_ALL, 0)
                    got, value = self._take(_side(book, not trade.long), o, not trade.long)
                    trade.exit_qty += got
                    trade.exit_value += value
                self._close(c, trade, self.last_us, note="end_of_data")

    # -- the report --

    def report(self) -> dict:
        hours = max((self.last_us - (self.first_us or 0)) / HOUR_US, 1e-9)
        block_ms = None
        if self.first_head and self.head > self.first_head[1]:
            block_ms = round((self.head_us - self.first_head[0]) / 1000 / (self.head - self.first_head[1]), 1)
        return {
            "data": {"from": iso_utc(self.first_us or 0), "to": iso_utc(self.last_us), "hours": round(hours, 2),
                     "symbols": list(self.specs), "rows": dict(self.rows), "block_ms": block_ms},
            "notional_usd": float(self.notional), "fee_bp": float(self.fee / BP),
            "hold_ms": self.x.hold_ms, "stop_bp": float(self.stop_frac / BP),
            "combos": [self._combo_report(c, hours) for c in self.combos],
        }

    def _combo_report(self, c: Combo, hours: float) -> dict:
        out = {"k": c.k, "th_bp": c.th_bp, "rule": c.rule, "signals": sum(c.decisions.values()),
               "not_new": c.counts.get("not_new", 0), "decisions": dict(c.decisions),
               "resends": c.counts.get(RESEND, 0), "exit_orders": c.counts.get(EXIT, 0),
               "close_all": c.counts.get(CLOSE_ALL, 0),
               **_money(c.closed, c.decisions.get("enter", 0), hours)}
        out["exit_reasons"] = dict(Counter(r["exit_reason"] for r in c.closed))
        out["per_symbol"] = {sym: _money([r for r in c.closed if r["symbol"] == sym],
                                         c.counts.get(f"enter:{sym}", 0), hours) for sym in self.specs}
        return out


def _money(rows: list[dict], entries: int, hours: float) -> dict:
    pnl = sum((r["pnl"] for r in rows), ZERO)
    peak = run = worst = ZERO
    for r in sorted(rows, key=lambda r: r["opened_us"]):
        run += r["pnl"]
        peak = max(peak, run)
        worst = min(worst, run - peak)
    n = len(rows)
    return {"entries": entries, "filled": n, "fill_rate": round(n / entries, 3) if entries else None,
            "pnl_usd": round(float(pnl), 4), "per_hour_usd": round(float(pnl) / hours, 4),
            "avg_bp": round(float(sum((r["pnl_bp"] for r in rows), ZERO)) / n, 2) if n else None,
            "avg_edge_bp": round(float(sum((r["edge_bp"] for r in rows), ZERO)) / n, 2) if n else None,
            "win_rate": round(sum(1 for r in rows if r["pnl"] > 0) / n, 3) if n else None,
            "fees_usd": round(float(sum((r["fees"] for r in rows), ZERO)), 4),
            "max_drawdown_usd": round(float(worst), 4)}


# ---- reading the recording ----

def recorded_rows(root: Path, date: str | None = None) -> Iterator[tuple[int, str, object]]:
    """Binance quotes, PopDEX books5 snapshots and feed events, merged by our receive time."""
    def one(stream: str, kind: str) -> Iterator[tuple[int, str, object]]:
        for path in stream_files(root, stream, date):
            for row in read_rows(path):
                yield (row["recv_us"] if isinstance(row, dict) else row[0]), kind, row

    return heapq.merge(one("bn_bbo", "bn"), one("pd_books5", "book"), one("events", "event"), key=lambda r: r[0])


def load_specs(cfg: Config, root: Path) -> dict[str, SymbolSpec]:
    """The symbol rules saved next to the recording; without them, asked from PopDEX now."""
    snapshots = sorted((Path(root) / "meta").glob("symbols_*.json"))
    if snapshots:
        return parse_symbols(loads(snapshots[-1].read_text(encoding="utf-8")))
    log.warning("%s/meta 里没有品种规则，改从 %s 读", root, cfg.endpoints.popdex_rest)
    return fetch_symbols(cfg.endpoints.popdex_rest, use_proxy=cfg.endpoints.use_system_proxy)


def run_backtest(cfg: Config, data_dir: str | Path, *, date: str | None = None, symbols: list[str] | None = None,
                 blocks: list[int] | None = None, thresholds: list[float] | None = None,
                 notional: float | None = None) -> dict:
    root = Path(data_dir)
    if not stream_files(root, "bn_bbo", date) or not stream_files(root, "pd_books5", date):
        raise FileNotFoundError(f"{root} 里没有{date + ' 的' if date else ''}录制数据（bn_bbo 和 pd_books5）")
    blocks = blocks or [1, 2, 3]
    if min(blocks) < 1:
        raise ValueError("--blocks 至少是 1（单子最快也要等下一个区块）")
    symbols = symbols or cfg.strategy.symbols
    specs = load_specs(cfg, root)
    missing = [s for s in symbols if s not in specs]
    if missing:
        raise ValueError(f"品种规则里没有：{missing}")
    thresholds = thresholds or [10.0, 15.0, 20.0]
    bt = Backtest(cfg, specs, symbols, blocks, thresholds,
                  notional if notional is not None else cfg.risk.order_notional_usd)
    bt.run(recorded_rows(root, date))
    report = bt.report()
    th = cfg.strategy.threshold_bp if cfg.strategy.threshold_bp in thresholds else min(thresholds)
    report["base"] = {"th_bp": th, "k": 2 if 2 in blocks else min(blocks), "rule": "conservative"}
    return report


# ---- printing ----

def _line(x: dict) -> str:
    if not x["entries"]:
        return "没有下单"
    avg = f"{x['avg_bp']:+.1f} bp" if x["avg_bp"] is not None else "—"
    return (f"下单 {x['entries']}，成交 {x['filled']}（{x['fill_rate']:.0%}），每笔扣费后 {avg}，"
            f"合计 {x['pnl_usd']:+.2f} USDT（每小时 {x['per_hour_usd']:+.2f}）")


def _named(counts: dict, names: dict) -> str:
    return "，".join(f"{names.get(k, k)} {v}" for k, v in sorted(counts.items(), key=lambda kv: -kv[1])) or "—"


def format_backtest(rep: dict) -> str:
    d = rep["data"]
    block = f"；区块平均 {d['block_ms']:g} ms" if d.get("block_ms") else ""
    lines = [
        f"== 回测：录下的主网数据 {d['from'][:16]} → {d['to'][:16]} UTC（{d['hours']:.1f} 小时）==",
        f"品种 {', '.join(d['symbols'])}；每笔 {rep['notional_usd']:g} USDT；吃单手续费每边 {rep['fee_bp']:g} bp；"
        f"持仓 {rep['hold_ms'] / 1000:g} 秒，止损 {rep['stop_bp']:g} bp{block}",
        "晚 k 个区块：单子落在发出时看到的最新区块之后第 k 个区块（测试网实测约 2 个）",
        "乐观：那个区块开始时旧价格还在就算成交；保守：那个区块结束后旧价格还在才算成交",
    ]
    by_key = {(c["th_bp"], c["k"], c["rule"]): c for c in rep["combos"]}
    for th in sorted({c["th_bp"] for c in rep["combos"]}):
        lines += ["", f"门槛 {th:g} bp："]
        for k in sorted({c["k"] for c in rep["combos"]}):
            for rule, name in (("optimistic", "乐观"), ("conservative", "保守")):
                x = by_key.get((th, k, rule))
                if x is not None:
                    lines.append(f"  晚 {k} 个区块，{name}：{_line(x)}")
    b = rep.get("base")
    x = by_key.get((b["th_bp"], b["k"], b["rule"])) if b else None
    if x is not None:
        lines += ["", f"细节（门槛 {b['th_bp']:g} bp、晚 {b['k']} 个区块、保守）："]
        for sym, m in x["per_symbol"].items():
            if m["filled"]:
                lines.append(f"  {sym}：下单 {m['entries']}，成交 {m['filled']}，信号时价差平均 {m['avg_edge_bp']:.1f} bp，"
                             f"每笔扣费后 {m['avg_bp']:+.1f} bp，合计 {m['pnl_usd']:+.2f} USDT，赚钱的占 {m['win_rate']:.0%}")
            else:
                lines.append(f"  {sym}：下单 {m['entries']}，没有成交")
        lines += [f"  平仓原因：{_named(x['exit_reasons'], EXIT_NAMES)}",
                  f"  手续费 {x['fees_usd']:.2f} USDT；最大回撤 {x['max_drawdown_usd']:.2f} USDT；"
                  f"补发 {x['resends']} 次；closeAll {x['close_all']} 次",
                  f"  新信号 {x['signals']} 个：{_named(x['decisions'], DECISION_NAMES)}",
                  f"  （同一个旧价格接着出现、不算新信号的 {x['not_new']} 次）"]
    return "\n".join(lines)
