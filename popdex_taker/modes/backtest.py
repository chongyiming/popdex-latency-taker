"""backtest, a light M2: replay the recorded mainnet data (M1) through the live program's own
Engine and ask whether our IOC orders would have filled at the speed we really have.

    python3 -m popdex_taker backtest [--data-dir data] [--date YYYY-MM-DD] [--symbols A,B]
                                     [--blocks 1,2,3] [--margins 6,10,15] [--notional 200]

Speed is counted in blocks: an order lands k blocks after the newest block we had seen when
we sent it. Two rules bracket what the other traders do inside that block:

  optimistic    the stale price is still in the book before that block: we are first in it
  conservative  it is still there after the block too: nobody took or pulled it before us

Every parameter set runs the real Engine with a clock of its own: the same entries, exits,
size limits, entries per minute and markout guard as live. Only the exchange is simulated:
an order's result comes with the first book after its block. What we bought is taken out of a
level until the exchange changes that level, so a stale price is not sold to us twice.
Not modelled: rejects, rate limits, the write quota and the daily loss limit.
"""

from __future__ import annotations

import heapq
import itertools
import logging
from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Iterable, Iterator

from ..chain.client import SendResult
from ..chain.encode import BUY, SELL
from ..config import Config
from ..feeds.models import AccountOrder, BinanceQuote, PopdexBook
from ..storage import read_rows, stream_files
from ..strategy.engine import TICK_MS, Engine
from ..strategy.market import Market
from ..strategy.names import EXIT_NAMES, SKIP_NAMES
from ..strategy.position import Order
from ..strategy.signal import BP, ZERO, Book, Quote, find_signal
from ..symbols import SymbolSpec, fetch_symbols, parse_symbols
from ..util import iso_utc, loads

log = logging.getLogger("backtest")

RULES = ("optimistic", "conservative")
BLOCK_US = 108_700  # PopDEX mainnet block time: counts the blocks that changed none of our books
LATE_PUSH_BLOCKS = 3  # no push for a symbol this many blocks after an order's block: its book did not change
HOUR_US = 3_600_000_000
MINUTE_US = 60_000_000
DOWN_EVENTS = ("disconnected", "closed", "error", "silent")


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


# ---- one parameter set: an Engine and its simulated exchange (the engine's Actions) ----

@dataclass
class Pending:
    symbol: str
    target: int  # the block it lands in
    order: Order | None  # None: closeAllPositions


class Combo:
    def __init__(self, bt: "Backtest", cfg: Config, k: int, margin_bp: float, rule: str) -> None:
        self.bt, self.k, self.margin_bp, self.rule = bt, k, margin_bp, rule
        self.fee = Decimal(str(cfg.fees.taker_bp)) * BP
        cfg = deepcopy(cfg)
        cfg.strategy.entry_margin_bp, cfg.strategy.entry_margin_bp_by_symbol = margin_bp, {}
        self.engine = Engine(cfg, bt.specs, self, clock=lambda: bt.now, health=bt.health, market=bt.market)
        self.pending: list[Pending] = []
        self.used: dict[tuple[str, bool], dict] = {}  # (symbol, asks?) -> {price: (size, ours)}
        self.want_check = False
        self.next_check_us = 0
        self.trades: list[dict] = []
        self.skipped: Counter = Counter()
        self.entries: Counter = Counter()  # entry orders per symbol
        self.moments: Counter = Counter()  # signals per symbol: entry orders on one side with no 1 s gap
        self._last_entry: dict[tuple[str, int], int] = {}
        self.filled: Counter = Counter()
        self.codes: Counter = Counter()
        self._ids = itertools.count(1)

    # -- Actions --

    def place(self, order: Order) -> None:
        now = self.bt.now
        if order.is_entry:
            self.entries[order.symbol] += 1
            key = (order.symbol, order.side)
            if now - self._last_entry.get(key, 0) > 1_000_000:
                self.moments[order.symbol] += 1
            self._last_entry[key] = now
        self.pending.append(Pending(order.symbol, self.bt.chain_head() + self.k, order))
        self.engine.on_send_result(order.oid, SendResult(tx_hash=None, accepted=True, sent_us=now))

    def close_all(self, symbol: str) -> None:
        self.pending.append(Pending(symbol, self.bt.chain_head() + self.k, None))

    def reconcile_now(self) -> None:
        self.want_check = True

    def stop(self, reason: str, halt: bool) -> None:
        self.codes[f"stop:{reason}"] += 1

    def alert(self, code: str, text: str, **fields) -> None:
        self.codes[code] += 1

    def log(self, row: dict) -> None:
        if row["type"] == "trade":
            self.trades.append(row)
        elif row["type"] == "signal":
            self.skipped[row["decision"]] += 1

    # -- the exchange --

    def active(self) -> bool:
        return bool(self.pending or self.engine.markouts_due) or any(
            st.busy or st.closing or st.unclear for st in self.engine.states.values())

    def tick(self) -> None:
        self.engine.tick()
        if self.want_check and self.bt.now >= self.next_check_us:
            self.want_check = any(st.unclear or st.closing for st in self.engine.states.values())
            self.next_check_us = self.bt.now + 1_000_000
            self.engine.on_reconcile({s: st.position for s, st in self.engine.states.items()})

    def land(self, symbol: str, due) -> None:
        """Fill the orders whose block is over, in the order they were sent."""
        ready = [p for p in self.pending if p.symbol == symbol and due(p)]
        if not ready:
            return
        self.pending = [p for p in self.pending if p.symbol != symbol or not due(p)]
        for p in ready:
            self._fill(p, *self.bt.around(symbol, p.target))

    def _fill(self, p: Pending, before: Book | None, after: Book | None) -> None:
        st = self.engine.states[p.symbol]
        o = p.order
        side = o.side if o is not None else (SELL if st.position > 0 else BUY)
        buy = side == BUY
        qty = o.qty if o is not None else abs(st.position)
        if o is None or o.reduce_only:
            qty = min(qty, st.held(SELL if buy else BUY))
        if qty <= 0 and o is None:
            return
        got = value = ZERO
        if qty > 0 and before is not None and after is not None:
            used = self.used.get((p.symbol, buy))
            levels = minus_ours(_side(before, buy), used)
            if self.rule == "conservative":
                levels = in_both(levels, minus_ours(_side(after, buy), used))
            got, value, taken = walk(levels, o.limit if o is not None else None, qty, buy)
            if o is None and got < qty:  # closeAll takes any price: past the 5 levels we see, the last one
                last = (_side(after, buy) or _side(before, buy))
                if last:
                    value += (qty - got) * last[-1][0]
                    got = qty
            self._remember(p.symbol, buy, after, taken)
        if got and o is not None and o.is_entry:
            self.filled[p.symbol] += 1
        status = "FullyFilled" if got == qty and got else "PartiallyFilledCancelled" if got else "Cancelled"
        self.engine.on_order_push(AccountOrder(
            client_oid=o.oid if o is not None else "", order_id=str(next(self._ids)), symbol=p.symbol,
            side="Buy" if buy else "Sell", status=status, cancel_reason=None, price=str(o.limit if o is not None else 0),
            qty=str(qty), filled_qty=str(got), avg_price=None, fee=str(value * self.fee), reduce_only=o is None or o.reduce_only,
            time_in_force="IOC", created_block=p.target, block=p.target, push_ts=None, recv_us=self.bt.now,
            filled_value=str(value) if got else None))

    def _remember(self, symbol: str, buy: bool, after: Book, taken: list) -> None:
        sizes = dict(_side(after, buy))
        used = self.used.setdefault((symbol, buy), {})
        for price, qty in taken:
            if price in sizes:
                old = used.get(price)
                ours = old[1] if old is not None and old[0] == sizes[price] else ZERO
                used[price] = (sizes[price], ours + qty)

    def forget_changed(self, symbol: str, book: Book) -> None:
        for buy in (True, False):
            used = self.used.get((symbol, buy))
            if used:
                sizes = dict(_side(book, buy))
                for price in [p for p, (size, _) in used.items() if sizes.get(p) != size]:
                    del used[price]

    def finish(self) -> None:
        """Positions still open when the data ends: closed at the last book, at any price."""
        for p in self.pending:
            self.bt.now += 1
            self._fill(p, *self.bt.around(p.symbol, p.target))
        self.pending = []
        for symbol, st in self.engine.states.items():
            if st.position:
                st.closing = st.closing or "end_of_data"
                book = self.bt.market.books.get(symbol) or self.bt.last_books.get(symbol)
                n = len(self.trades)
                self._fill(Pending(symbol, 0, None), book, book)
                for row in self.trades[n:]:
                    row["exit_reason"] = "end_of_data"


# ---- the replay ----

class Backtest:
    def __init__(self, cfg: Config, specs: dict[str, SymbolSpec], symbols: list[str], blocks: list[int],
                 margins: list[float], notional: float, rules: tuple[str, ...] = RULES) -> None:
        cfg = deepcopy(cfg)
        cfg.risk.order_notional_usd = notional
        self.cfg, self.s = cfg, cfg.strategy
        self.specs = {s: specs[s] for s in symbols}
        self.to_popdex = {cfg.binance_symbol(s): s for s in symbols}
        self.market = Market(self.s, symbols)
        self.now = 0
        self.before: dict[str, Book | None] = {}  # the newest book of an earlier block
        self.last_books: dict[str, Book] = {}  # kept over a feed drop, for the end of the data
        self.margin = Decimal(str(min(margins))) * BP
        self.head = 0  # the newest block seen, on any recorded symbol
        self.head_us = 0  # when it came
        self.first_head: tuple[int, int] | None = None
        self.down = {"binance": False, "popdex": False}
        self.warm_until = 0
        self.next_tick_us = 0
        self.first_us: int | None = None
        self.rows: Counter = Counter()
        self.combos = [Combo(self, cfg, k, m, rule) for m in margins for k in blocks for rule in rules]

    def health(self) -> str | None:
        """Live waits for both feeds, and 10 s after a reconnect (PROMPT 3.4 #5)."""
        return "feeds" if self.down["binance"] or self.down["popdex"] or self.now < self.warm_until else None

    def chain_head(self) -> int:
        """The newest block, counting the blocks since the last push that changed no book."""
        return self.head + max(0, (self.now - self.head_us) // BLOCK_US) if self.head else 0

    def around(self, symbol: str, target: int) -> tuple[Book | None, Book | None]:
        """The book before and after the order's block. PopDEX pushes a book in every block
        where it changes, so a block without a push left the book as it was."""
        cur = self.market.books.get(symbol)
        if cur is None:
            return None, None
        return (self.before.get(symbol), cur) if cur.block >= target else (cur, cur)

    def run(self, rows: Iterable[tuple[int, str, object]]) -> None:
        hour = None
        for t, kind, row in rows:
            if self.first_us is None:
                self.first_us, self.next_tick_us = t, t
            if t // HOUR_US != hour:
                hour = t // HOUR_US
                log.info("回测到 %s", iso_utc(t)[:13] + ":00Z")
            while self.next_tick_us <= t:
                self.now = self.next_tick_us
                self._tick()
                self.next_tick_us += TICK_MS * 1000
            self.now = t
            self.rows[kind] += 1
            if kind == "bn":
                self.on_quote(row)
            elif kind == "book":
                self.on_book(row)
            else:
                self.on_event(row)
        for c in self.combos:
            c.finish()

    def _tick(self) -> None:
        self.market.sample(self.now)
        head = self.chain_head()
        for c in self.combos:
            for symbol in {p.symbol for p in c.pending}:  # no push for a few blocks: the book did not change
                c.land(symbol, lambda p: p.target + LATE_PUSH_BLOCKS <= head)
            if c.active():
                c.tick()

    def on_event(self, row: dict) -> None:
        feed, event = row.get("feed"), row.get("event")
        if feed not in self.down:
            return
        if event in DOWN_EVENTS and not self.down[feed]:
            self.down[feed] = True
            if feed == "popdex":  # its books are stale now
                self.last_books.update(self.market.books)
                self.before.clear()
                for c in self.combos:
                    c.engine.on_popdex_down()
        elif event == "connected":
            self.down[feed] = False
            self.warm_until = max(self.warm_until, self.now + int(self.s.reconnect_warmup_s * 1_000_000))

    def on_quote(self, row: list) -> None:
        symbol = self.to_popdex.get(row[1])
        if symbol is None:
            return
        last = self.market.quotes.get(symbol)
        quote = Quote.from_binance(BinanceQuote.from_record(row))
        self.market.quotes[symbol] = quote
        if last is None or quote.bid != last.bid or quote.ask != last.ask:
            self._look(symbol)

    def on_book(self, row: list) -> None:
        symbol, block = row[1], row[2]
        if block is None:
            return
        if block > self.head:
            self.head, self.head_us = block, self.now
            if self.first_head is None:
                self.first_head = (self.now, block)
        cur = self.market.books.get(symbol)
        if symbol not in self.specs or (cur is not None and block < cur.block):
            return
        if cur is None or block > cur.block:
            for c in self.combos:
                if c.pending:
                    c.land(symbol, lambda p: p.target < block)  # their blocks are over
            self.before[symbol] = cur
        book = Book.from_popdex(PopdexBook.from_record(row, "books5"))
        self.market.books[symbol] = book
        for c in self.combos:
            c.engine.states[symbol].no_book_since_us = 0
            c.forget_changed(symbol, book)
        self._look(symbol)

    def _look(self, symbol: str) -> None:
        """A quick check first: almost no price is worth waking every engine for."""
        book = self.market.books.get(symbol)
        if book is None:
            return
        fair = self.market.fair(symbol, self.now)
        near = fair is not None and any(
            find_signal(side, book, fair.mid, self.margin, self.specs[symbol].tick_size) for side in (BUY, SELL))
        for c in self.combos:
            if near or c.engine.states[symbol].position:
                c.engine.look(symbol)

    # -- the report --

    def report(self) -> dict:
        hours = max((self.now - (self.first_us or 0)) / HOUR_US, 1e-9)
        block_ms = None
        if self.first_head and self.head > self.first_head[1]:
            block_ms = round((self.head_us - self.first_head[0]) / 1000 / (self.head - self.first_head[1]), 1)
        return {
            "data": {"from": iso_utc(self.first_us or 0), "to": iso_utc(self.now), "hours": round(hours, 2),
                     "symbols": list(self.specs), "rows": dict(self.rows), "block_ms": block_ms},
            "notional_usd": self.cfg.risk.order_notional_usd, "fee_bp": self.cfg.fees.taker_bp,
            "hold_max_ms": self.cfg.exits.hold_max_ms, "stop_bp": self.cfg.exits.stop_bp,
            "combos": [self._combo_report(c, hours) for c in self.combos],
        }

    def _combo_report(self, c: Combo, hours: float) -> dict:
        by_symbol = defaultdict(list)
        for t in c.trades:
            by_symbol[t["symbol"]].append(t)
        counts = c.engine.counts
        return {"k": c.k, "margin_bp": c.margin_bp, "rule": c.rule,
                **_money(c.trades, c.moments.total(), c.entries.total(), c.filled.total(), hours),
                "exit_orders": counts.get("exits", 0), "close_all": counts.get("close_all", 0),
                "skipped": dict(c.skipped), "codes": dict(c.codes),
                "exit_reasons": dict(Counter(t["exit_reason"] for t in c.trades)),
                "per_symbol": {s: _money(by_symbol[s], c.moments[s], c.entries[s], c.filled[s], hours)
                               for s in self.specs}}


def _money(trades: list[dict], signals: int, entries: int, filled: int, hours: float) -> dict:
    known = [t for t in trades if t["pnl_usd"] is not None]
    pnl = sum((t["pnl_usd"] for t in known), ZERO)
    peak = run = worst = ZERO
    for t in sorted(known, key=lambda t: t["closed_us"]):
        run += t["pnl_usd"]
        peak = max(peak, run)
        worst = min(worst, run - peak)
    n = len(known)
    return {"signals": signals, "entries": entries, "filled": filled, "trades": n,
            "fill_rate": round(filled / entries, 3) if entries else None,
            "pnl_usd": round(float(pnl), 4), "per_hour_usd": round(float(pnl) / hours, 4),
            "avg_bp": round(float(sum((t["pnl_bp"] for t in known), ZERO)) / n, 2) if n else None,
            "win_rate": round(sum(1 for t in known if t["pnl_usd"] > 0) / n, 3) if n else None,
            "hold_ms": sorted(t["hold_ms"] for t in known)[n // 2] if n else None,
            "fees_usd": round(float(sum((t["fees"] for t in known), ZERO)), 4),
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
                 blocks: list[int] | None = None, margins: list[float] | None = None,
                 notional: float | None = None) -> dict:
    root = Path(data_dir)
    if not stream_files(root, "bn_bbo", date) or not stream_files(root, "pd_books5", date):
        raise FileNotFoundError(f"{root} 里没有{date + ' 的' if date else ''}录制数据（bn_bbo 和 pd_books5）")
    blocks = blocks or [1, 2, 3]
    if min(blocks) < 1:
        raise ValueError("--blocks 至少是 1（单子最快也要等下一个区块）")
    specs = load_specs(cfg, root)
    if symbols is None:  # the recording may not have every symbol we trade
        recorded = set(cfg.record.symbols)
        symbols = [s for s in cfg.strategy.symbols if s in recorded] or cfg.strategy.symbols
    missing = [s for s in symbols if s not in specs]
    if missing:
        raise ValueError(f"品种规则里没有：{missing}")
    margins = margins or [6.0, 10.0, 15.0]
    bt = Backtest(cfg, specs, symbols, blocks, margins,
                  notional if notional is not None else cfg.risk.order_notional_usd)
    bt.run(recorded_rows(root, date))
    report = bt.report()
    margin = cfg.strategy.entry_margin_bp if cfg.strategy.entry_margin_bp in margins else min(margins)
    report["base"] = {"margin_bp": margin, "k": 2 if 2 in blocks else min(blocks), "rule": "conservative"}
    return report


# ---- printing ----

def _line(x: dict) -> str:
    if not x["entries"]:
        return "没有下单"
    avg = f"{x['avg_bp']:+.1f} bp" if x["avg_bp"] is not None else "—"
    return (f"机会 {x['signals']}，下单 {x['entries']}，成交 {x['filled']}，做完 {x['trades']} 次，每次扣费后 {avg}，"
            f"合计 {x['pnl_usd']:+.2f} USDT（每小时 {x['per_hour_usd']:+.2f}）")


def _named(counts: dict, names: dict) -> str:
    return "，".join(f"{names.get(k, k)} {v}" for k, v in sorted(counts.items(), key=lambda kv: -kv[1])) or "—"


def format_backtest(rep: dict) -> str:
    d = rep["data"]
    block = f"；区块平均 {d['block_ms']:g} ms" if d.get("block_ms") else ""
    lines = [
        f"== 回测：录下的主网数据 {d['from'][:16]} → {d['to'][:16]} UTC（{d['hours']:.1f} 小时）==",
        f"品种 {', '.join(d['symbols'])}；每笔 {rep['notional_usd']:g} USDT；吃单手续费每边 {rep['fee_bp']:g} bp；"
        f"最多拿 {rep['hold_max_ms'] / 1000:g} 秒，止损 {rep['stop_bp']:g} bp{block}",
        "晚 k 个区块：单子落在发出时看到的最新区块之后第 k 个区块",
        "乐观：那个区块开始时旧价格还在就算成交；保守：那个区块结束后旧价格还在才算成交",
        "机会：同一个币同一边连着发的单（间隔不到 1 秒）算一次",
    ]
    by_key = {(c["margin_bp"], c["k"], c["rule"]): c for c in rep["combos"]}
    for m in sorted({c["margin_bp"] for c in rep["combos"]}):
        lines += ["", f"开仓门槛 {m:g} bp："]
        for k in sorted({c["k"] for c in rep["combos"]}):
            for rule, name in (("optimistic", "乐观"), ("conservative", "保守")):
                x = by_key.get((m, k, rule))
                if x is not None:
                    lines.append(f"  晚 {k} 个区块，{name}：{_line(x)}")
    b = rep.get("base")
    x = by_key.get((b["margin_bp"], b["k"], b["rule"])) if b else None
    if x is not None:
        lines += ["", f"细节（门槛 {b['margin_bp']:g} bp、晚 {b['k']} 个区块、保守）："]
        for sym, m in x["per_symbol"].items():
            if m["trades"]:
                lines.append(f"  {sym}：下单 {m['entries']}，成交 {m['filled']}，每次扣费后 {m['avg_bp']:+.1f} bp，"
                             f"合计 {m['pnl_usd']:+.2f} USDT，赚钱的占 {m['win_rate']:.0%}，一般拿 {m['hold_ms'] / 1000:.1f} 秒")
            else:
                lines.append(f"  {sym}：下单 {m['entries']}，没有成交")
        lines += [f"  平仓原因：{_named(x['exit_reasons'], EXIT_NAMES)}",
                  f"  手续费 {x['fees_usd']:.2f} USDT；最大回撤 {x['max_drawdown_usd']:.2f} USDT；"
                  f"平仓单 {x['exit_orders']} 笔；closeAll {x['close_all']} 次",
                  f"  有机会但没下单（每秒最多记一次）：{_named(x['skipped'], SKIP_NAMES)}"]
        if x["codes"]:
            lines.append(f"  提醒：{_named(x['codes'], {})}")
    return "\n".join(lines)
