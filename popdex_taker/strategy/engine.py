"""The trading logic, without any network code (PROMPT.md sections 3 and 4).

The live runner feeds the engine Binance quotes, PopDEX books, account pushes, send results
and REST checks, and calls tick() every 50 ms. The engine acts only through Actions (place
an order, close a symbol, ask for a REST check, stop, log). Tests drive it the same way
with a fake clock.

Entries are judged only when a Binance quote arrives (3.4 #1). Exits are judged on quotes,
books and ticks. When the state is unclear (a lost push, an order we did not send, a REST
mismatch) the symbol stops opening, REST decides the position, and the exits take over.
"""

from __future__ import annotations

import itertools
from collections import Counter, deque
from decimal import Decimal
from typing import Callable, Protocol

from ..chain.client import Blocked, RateLimited, SendResult
from ..chain.encode import BUY, SELL
from ..config import Config
from ..feeds.models import AccountOrder, AccountPosition
from ..risk import Risk
from ..symbols import SymbolSpec, floor_to_step
from ..util import now_us
from .fair import Fair, FairPrice
from .position import (CLOSE_ALL, CLOSED, CLOSING_ALL, ENTERING, ENTRY, EXIT, HOLDING, MISSED, OUTSIDE, RESEND,
                       Order, SymbolState, Trade)
from .signal import BP, ZERO, Book, Quote, Signal, exit_limit, find_signal

TICK_MS = 50
RESEND_AFTER_MS = 100  # a resend needs a book at least one block newer than our send (3.6)
RESEND_WAIT_MS = 300  # after an entry got nothing, a resend may still come this long
ORDER_TIMEOUT_MS = 3000  # an IOC with no final push by then: ask REST
EXIT_RETRY_MS = 100  # re-send a failed exit after this, or at once on a new book
CLOSE_ALL_WAIT_MS = 5000  # closeAllPositions should show flat by then
CLOSE_ALL_TRIES = 2  # then stop the program (it closes everything)
MISMATCH_MS = 1000  # position push and our count may differ this long after activity
REST_LAG_MS = 2000  # REST lags the pushes: no comparing this soon after activity
UNCLEAR_MAX_MS = 10_000  # REST could not settle it by then: closeAll the symbol
KEEP_TRADES_S = 60  # forget closed trades after this (their 30 s markout is done)
SKIP_LOG_US = 1_000_000  # with require_new_signal off: one skipped-signal line per second


class Actions(Protocol):
    def place(self, order: Order) -> None: ...

    def close_all(self, symbol: str) -> None: ...

    def reconcile_now(self) -> None: ...

    def stop(self, reason: str, halt: bool) -> None: ...

    def log(self, row: dict) -> None: ...

    def alert(self, code: str, text: str, **fields) -> None: ...


def _side_text(side: int) -> str:
    return "buy" if side == BUY else "sell"


class Engine:
    def __init__(self, cfg: Config, specs: dict[str, SymbolSpec], actions: Actions, *,
                 clock: Callable[[], int] = now_us, health: Callable[[], str | None] = lambda: None) -> None:
        self.cfg = cfg
        self.s, self.x = cfg.strategy, cfg.exits
        self.actions = actions
        self.clock = clock
        self.health = health  # why the feeds are not good enough to open (3.4 #5), or None
        self.risk = Risk(cfg)
        guard_n = max(1, cfg.risk.markout_guard_n)
        self.states = {sym: SymbolState(spec, markouts=deque(maxlen=guard_n)) for sym, spec in specs.items()}
        self.fair = {sym: FairPrice(cfg.strategy) for sym in specs}
        self.th = {sym: Decimal(str(cfg.strategy.threshold_for(sym))) * BP for sym in specs}
        self.quotes: dict[str, Quote] = {}
        self.books: dict[str, Book] = {}
        self.orders: dict[str, Order] = {}  # every order of the last minute or so, by oid
        self.trades: dict[str, Trade] = {}  # open trades and recently closed ones
        self.horizons = sorted({1.0, 5.0, 30.0, float(cfg.risk.markout_horizon_s)})
        self.markouts_due: list[tuple[int, str, float]] = []  # (due time, trade id, horizon s)
        self.slip = Decimal(str(cfg.exits.exit_slip_bp)) * BP
        self.stop_frac = Decimal(str(cfg.exits.stop_bp)) * BP
        self.fee_bp = Decimal(str(cfg.fees.taker_bp))
        self.min_stale = Decimal(str(cfg.strategy.min_stale_notional_usd))
        self.max_quote_age_us = int(cfg.strategy.feed_silence_ms * 1000)
        self.stopping = False  # no new entries
        self.frozen = False  # the runner is closing everything itself: do nothing
        self.counts: Counter = Counter()
        self._seq = itertools.count(1)
        self._skip_logged: dict[tuple, int] = {}
        self._last_prune_us = 0

    # ---- small helpers ----

    def _id(self, tag: str, st: SymbolState, now: int) -> str:
        """clientOid / trade id: tag + symbolId + ms + sequence, e.g. e20000x1797782400123-7 (≤ 32 chars)."""
        return f"{tag}{st.spec.symbol_id}x{now // 1000}-{next(self._seq)}"

    def fair_now(self, symbol: str, now: int) -> Fair | None:
        quote = self.quotes.get(symbol)
        if quote is None or now - quote.recv_us > self.max_quote_age_us:
            return None
        return self.fair[symbol].fair(quote, now)

    def ready(self, symbol: str) -> bool:
        return self.fair[symbol].ratios(self.clock()) is not None

    def _used(self, st: SymbolState) -> Decimal:
        """USD used by the position and by open entry orders (counted as fully filled, 3.5)."""
        quote = self.quotes.get(st.symbol)
        if quote is not None:
            price = quote.bid
        elif st.trade is not None and st.trade.entry_avg() is not None:
            price = st.trade.entry_avg()
        else:
            price = ZERO
        used = abs(st.position) * price
        for o in st.open_orders.values():
            if o.is_entry:
                used += (o.qty - o.filled) * o.limit
        return used

    def _entry_qty(self, st: SymbolState, limit: Decimal) -> Decimal | None:
        total = sum((self._used(x) for x in self.states.values()), ZERO)
        allowed = self.risk.allowance(self._used(st), total)
        qty = floor_to_step(allowed / limit, st.spec.lot_size)
        if qty <= 0 or qty < st.spec.min_qty or qty * limit < st.spec.min_notional:
            return None
        return qty

    # ---- market data ----

    def on_quote(self, symbol: str, quote: Quote) -> None:
        st = self.states.get(symbol)
        if st is None or self.frozen:
            return
        prev = self.quotes.get(symbol)
        self.quotes[symbol] = quote
        book = self.books.get(symbol)
        if book is None:
            return
        now = self.clock()
        fair = self.fair[symbol].fair(quote, now)
        if st.busy:
            self._manage(st, now, fair)
        elif fair is not None:
            self._look_for_entry(st, book, quote, prev, fair, now)

    def on_book(self, symbol: str, book: Book) -> None:
        st = self.states.get(symbol)
        if st is None:
            return
        self.books[symbol] = book
        if not st.busy or self.frozen:
            return  # entries are judged on Binance updates only (3.4 #1)
        now = self.clock()
        fair = self.fair_now(symbol, now)
        if st.trade is not None and st.trade.state == ENTERING:
            self._maybe_resend(st, book, fair, now)
        else:
            self._manage(st, now, fair, new_book=True)

    def on_popdex_down(self) -> None:
        """The PopDEX feed dropped: its books are stale and account pushes may be lost.
        Busy symbols are closed by tick() (no book) and settled by REST."""
        self.books.clear()
        now = self.clock()
        for st in self.states.values():
            if st.busy:
                self._set_unclear(st, "popdex_down", now)

    # ---- entries ----

    def _look_for_entry(self, st: SymbolState, book: Book, quote: Quote, prev: Quote | None, fair: Fair,
                        now: int) -> None:
        th, tick = self.th[st.symbol], st.spec.tick_size
        for side in (SELL, BUY):
            sig = find_signal(side, book, fair.e_bid, fair.e_ask, th, tick)
            if sig is None:
                continue
            if self.s.require_new_signal and prev is not None and find_signal(
                    side, book, prev.bid * fair.r_bid, prev.ask * fair.r_ask, th, tick) is not None:
                self.counts["not_new"] += 1  # it held with the previous quote too (3.4 #2)
                return
            why = self._entry_block(st, book, quote, prev, sig, now)
            qty = None
            if why is None:
                qty = self._entry_qty(st, sig.limit)
                if qty is None:
                    why = "size"
            trade = self._enter(st, sig, quote, qty, now) if why is None else None
            self._log_signal(st, sig, fair, quote, book, now, why, qty, trade)
            return

    def _entry_block(self, st: SymbolState, book: Book, quote: Quote, prev: Quote | None, sig: Signal,
                     now: int) -> str | None:
        """PROMPT 3.4 filters 3 to 8 (1 and 2 are checked by the caller), plus the risk limits."""
        if self.stopping:
            return "stopping"
        if quote.lag_ms > self.s.max_feed_lag_ms:
            return "lag"
        if prev is None or quote.T - prev.T > self.s.max_bn_gap_ms:
            return "gap"
        if book.crossed:
            return "crossed"
        if sig.take_notional < self.min_stale:
            return "small"
        if st.disabled:
            return "disabled"
        if st.unclear:
            return "unclear"
        return self.health() or self.risk.entry_block(now)

    def _enter(self, st: SymbolState, sig: Signal, quote: Quote, qty: Decimal, now: int) -> Trade | None:
        trade = Trade(id=self._id("T", st, now), symbol=st.symbol, side=sig.side, opened_us=now,
                      signal={"bn_recv_us": quote.recv_us, "bn_T": quote.T, "limit": sig.limit,
                              "take_notional": sig.take_notional, "edge_bp": sig.edge_bp})
        st.trade = trade
        if self._send(st, trade, ENTRY, sig.side, qty, sig.limit, False, now) is None:
            st.trade = None
            return None
        self.trades[trade.id] = trade
        self.risk.note_entry(now)
        self.counts["entries"] += 1
        return trade

    def _maybe_resend(self, st: SymbolState, book: Book, fair: Fair | None, now: int) -> None:
        """PROMPT 3.6: a book at least one block newer than our send still shows the stale
        level, the signal still holds and nothing has filled: send once more."""
        trade = st.trade
        if fair is None or trade.resends >= self.s.max_resends or trade.entry_qty() > 0 or st.unclear:
            return
        last = trade.orders[-1]
        if not last.sent_us or book.engine_ts is None or book.engine_ts * 1000 < last.sent_us + RESEND_AFTER_MS * 1000:
            return
        sig = find_signal(trade.side, book, fair.e_bid, fair.e_ask, self.th[st.symbol], st.spec.tick_size)
        if sig is None or sig.take_notional < self.min_stale:
            return
        if self.stopping or st.disabled or self.health() or self.risk.entry_block(now) not in (None, "entry_rate"):
            return
        qty = self._entry_qty(st, sig.limit)  # the open entry still counts as filled
        if qty is None:
            return
        if self._send(st, trade, RESEND, trade.side, qty, sig.limit, False, now) is not None:
            trade.resends += 1
            self.counts["resends"] += 1

    def _send(self, st: SymbolState, trade: Trade, purpose: str, side: int, qty: Decimal, limit: Decimal,
              reduce_only: bool, now: int) -> Order | None:
        if not self.risk.can_send(now):
            return None  # HTTP 429 or quota used up: tick() tries again later
        tag = {ENTRY: "e", RESEND: "r", EXIT: "x"}[purpose]
        order = Order(oid=self._id(tag, st, now), symbol=st.symbol, side=side, qty=qty, limit=limit,
                      reduce_only=reduce_only, purpose=purpose, trade_id=trade.id, created_us=now)
        st.open_orders[order.oid] = order
        st.last_activity_us = now
        self.orders[order.oid] = order
        trade.orders.append(order)
        self.actions.place(order)
        return order

    # ---- exits ----

    def _manage(self, st: SymbolState, now: int, fair: Fair | None, new_book: bool = False) -> None:
        """Exits (3.7) for a symbol that holds a position and has nothing in flight."""
        if st.open_orders or st.unclear or self.frozen:
            return
        trade = st.trade
        if trade is None:
            if st.position == 0:
                return
            trade = self._adopt(st, now, "untracked_position")
        if trade.state != HOLDING:
            return
        if st.position == 0:
            self._close_trade(st, now)
            return
        book = self.books.get(st.symbol)
        if book is None:
            return  # no prices: tick() sends closeAll
        long = st.position > 0
        tick = st.spec.tick_size
        if trade.exit_reason is None:
            reason, limit = self._exit_decision(st, trade, book, fair, now, long)
            if reason is None:
                return
            trade.exit_reason, trade.exit_started_us = reason, now
        else:  # an earlier exit did not close it all
            give_up_us = int(self.x.exit_give_up_s * 1_000_000)
            if trade.exit_failures >= self.x.exit_retry_max or now - trade.exit_started_us >= give_up_us:
                self._close_all(st, "exit_failed", now)
                return
            if now < trade.next_exit_us and not new_book:
                return
            limit = None
            if fair is not None:
                rev = find_signal(SELL if long else BUY, book, fair.e_bid, fair.e_ask, self.th[st.symbol], tick)
                limit = rev.limit if rev is not None else None
            if limit is None:
                limit = exit_limit(long, book, self.slip, tick)
        if limit is None:
            return
        self._send(st, trade, EXIT, SELL if long else BUY, abs(st.position), limit, True, now)

    def _exit_decision(self, st: SymbolState, trade: Trade, book: Book, fair: Fair | None, now: int,
                       long: bool) -> tuple[str | None, Decimal | None]:
        """PROMPT 3.7 in order: reverse signal (at that signal's price), caught up, stop loss,
        longest hold, normal hold. Without a fair price only the clock exits work."""
        tick = st.spec.tick_size
        if fair is not None:
            rev = find_signal(SELL if long else BUY, book, fair.e_bid, fair.e_ask, self.th[st.symbol], tick)
            if rev is not None:
                return "reverse", rev.limit
        limit = exit_limit(long, book, self.slip, tick)
        if fair is not None:
            if long and book.best_bid is not None and book.best_bid >= fair.e_bid:
                return "caught_up", limit
            if not long and book.best_ask is not None and book.best_ask <= fair.e_ask:
                return "caught_up", limit
            avg = trade.entry_avg()
            if avg:
                loss = (avg - fair.e_bid) / avg if long else (fair.e_ask - avg) / avg
                if loss >= self.stop_frac:
                    return "stop", limit
        held_ms = (now - (trade.first_fill_us or trade.opened_us)) / 1000
        if held_ms >= self.x.hold_max_ms:
            return "max_hold", limit
        if held_ms >= self.x.hold_ms:
            return "hold", limit
        return None, None

    def _close_all(self, st: SymbolState, reason: str, now: int) -> None:
        if not self.risk.can_send(now):
            return  # tick() tries again
        trade = st.trade or self._adopt(st, now, reason)
        trade.state = CLOSING_ALL
        trade.exit_reason = trade.exit_reason or reason
        trade.close_all_us = now
        trade.close_all_tries += 1
        st.last_activity_us = now
        self.counts["close_all"] += 1
        self.actions.alert("close_all", f"{st.symbol}：调用 closeAllPositions（原因：{reason}）",
                           symbol=st.symbol, trade=trade.id, reason=reason)
        self.actions.close_all(st.symbol)

    def _check_close_all(self, st: SymbolState, trade: Trade, now: int) -> None:
        if st.position == 0 and not st.open_orders:
            self._close_trade(st, now)
            return
        if now - trade.close_all_us < CLOSE_ALL_WAIT_MS * 1000:
            return
        if trade.close_all_tries >= CLOSE_ALL_TRIES:
            self._stop("close_all_failed", f"{st.symbol}：closeAllPositions 发了 {trade.close_all_tries} 次还没平掉，"
                                           "停止程序（停止时会再撤单全平一次）")
            return
        self.actions.reconcile_now()
        self._close_all(st, trade.exit_reason or "close_all_retry", now)

    def _adopt(self, st: SymbolState, now: int, why: str) -> Trade:
        """A position we have no trade for (REST found it, or an order we did not send): exit it."""
        trade = Trade(id=self._id("T", st, now), symbol=st.symbol, side=BUY if st.position >= 0 else SELL,
                      opened_us=now, signal={"adopted": why}, state=HOLDING, first_fill_us=now, note=why)
        st.trade = trade
        self.trades[trade.id] = trade
        if st.position != 0:
            self.actions.alert("adopt", f"{st.symbol}：有一个程序没跟踪到的仓位 {st.position}（{why}），按平仓规则平掉",
                               symbol=st.symbol, position=st.position, why=why)
        return trade

    def _close_trade(self, st: SymbolState, now: int, note: str | None = None) -> None:
        trade = st.trade
        if trade is None:
            return
        trade.state = CLOSED if trade.first_fill_us else MISSED
        trade.closed_us = now
        if note:
            trade.note = note
        st.trade = None
        self.counts[trade.state] += 1
        self.actions.log(self._trade_row(trade))

    # ---- account pushes and send results ----

    def on_order_push(self, row: AccountOrder) -> None:
        st = self.states.get(row.symbol)
        if st is None:
            return
        now = self.clock()
        order = self.orders.get(row.client_oid) if row.client_oid else None
        if order is None:  # not ours (closeAll has no clientOid): keyed by the exchange's order id
            order = self.orders.get(f"sys:{row.order_id}") or self._outside_order(st, row, now)
        st.last_activity_us = now
        if not order.first_push_us:
            order.first_push_us = now
        filled = Decimal(row.filled_qty or "0")
        if filled != order.filled:
            delta = filled - order.filled
            order.filled = filled
            order.filled_value = self._filled_value(row, filled, order)
            st.position += delta if order.side == BUY else -delta
            trade = self.trades.get(order.trade_id)
            if trade is not None and order.is_entry and not trade.first_fill_us:
                trade.first_fill_us = now
                self._schedule_markouts(trade, now)
            if order.done:  # a fill after we gave up on this order
                self._set_unclear(st, "late_fill", now)
        if row.fee is not None:
            order.fee = Decimal(row.fee)
        order.status = row.status
        if row.block is not None:
            order.block = row.block
        if row.status == "Rejected" and order.state != "final":
            self._reject(now, f"{order.oid} 被拒：{row.cancel_reason}")
        if row.is_final and order.state not in ("final", "rejected"):
            gave_up = order.state == "timeout"
            order.state = "final"
            order.final_us = now
            st.open_orders.pop(order.oid, None)
            if order.rpc_us or gave_up or order.purpose in (CLOSE_ALL, OUTSIDE):
                self._log_order(order)  # else when the RPC answer comes (the push can be first)
            if not gave_up:
                self._order_done(st, order, now)

    @staticmethod
    def _filled_value(row: AccountOrder, filled: Decimal, order: Order) -> Decimal:
        if row.filled_value:
            return Decimal(row.filled_value)
        if row.avg_price:
            return Decimal(row.avg_price) * filled
        return order.limit * filled

    def _outside_order(self, st: SymbolState, row: AccountOrder, now: int) -> Order:
        """An order we did not send: closeAllPositions while we close all, or anything else
        (then the symbol becomes unclear and REST decides)."""
        trade = st.trade
        closing = trade is not None and trade.state == CLOSING_ALL
        order = Order(oid=f"sys:{row.order_id}", symbol=st.symbol,
                      side=BUY if row.side.lower() == "buy" else SELL, qty=Decimal(row.qty or "0"),
                      limit=Decimal(row.price or "0"), reduce_only=row.reduce_only,
                      purpose=CLOSE_ALL if closing else OUTSIDE, trade_id=trade.id if trade else "",
                      created_us=now, state="accepted")
        self.orders[order.oid] = order
        if trade is not None:
            trade.orders.append(order)
        if not row.is_final:
            st.open_orders[order.oid] = order
        if not closing:
            self.actions.alert("outside_order", f"{st.symbol}：收到一个不是本程序下的订单 "
                                                f"{row.client_oid or row.order_id}（{row.side} {row.qty}）",
                               symbol=st.symbol, oid=order.oid)
            self._set_unclear(st, "outside_order", now)
        return order

    def _order_done(self, st: SymbolState, order: Order, now: int) -> None:
        trade = st.trade
        if trade is None or order.trade_id != trade.id or order.purpose == OUTSIDE:
            return  # an order we did not send: REST settles the symbol
        if order.is_entry:
            if any(o.is_entry and not o.done for o in trade.orders):
                return
            trade.entries_done_us = now
            if trade.entry_qty() > 0:
                trade.state = HOLDING
                self._manage(st, now, self.fair_now(st.symbol, now))
            elif trade.resends >= self.s.max_resends or self.stopping:
                self._close_trade(st, now)  # missed
            # else: a resend may still come; tick() ends it after RESEND_WAIT_MS
        elif trade.state == CLOSING_ALL:
            if st.position == 0 and not st.open_orders:
                self._close_trade(st, now)
        elif st.position == 0 and not st.open_orders:
            self._close_trade(st, now)
        else:  # the exit did not close it all: try again on the next block (3.7)
            trade.exit_failures += 1
            trade.next_exit_us = now + EXIT_RETRY_MS * 1000
            self._manage(st, now, self.fair_now(st.symbol, now))

    def on_send_result(self, oid: str, result: SendResult) -> None:
        order = self.orders.get(oid)
        if order is None:
            return
        st = self.states[order.symbol]
        now = self.clock()
        order.sent_us = result.sent_us
        order.rpc_us = result.sent_us + result.elapsed_us
        order.tx = result.tx_hash
        self.risk.note_limits(result.limits)
        if result.ok or result.uncertain:
            if order.state == "sending":
                order.state = "accepted" if result.ok else "uncertain"
            elif order.state == "final" and not order.logged:
                self._log_order(order)  # the final push came before the RPC answer
            if result.uncertain:  # it may or may not be on chain: the pushes or a timeout will tell
                self.actions.log({"type": "uncertain_send", "oid": oid, "error": result.error_message})
            return
        if result.quota_exhausted:
            self.risk.note_quota_used_up(now)
            self.actions.alert("quota", "写入额度用完了：不开新仓，只平仓（每 10 秒最多一笔）")
        self._refused(st, order, now, f"{result.error_code} {result.error_message}", count=True)

    def on_send_error(self, oid: str, exc: Exception) -> None:
        """The send raised before anything went out (HTTP 429, 403, or a bug)."""
        order = self.orders.get(oid)
        if order is None:
            return
        st = self.states[order.symbol]
        now = self.clock()
        if isinstance(exc, RateLimited):
            self.risk.note_rate_limited(now, exc.retry_after_s)
            self.actions.alert("rate_limited", f"PopDEX 限流（HTTP 429）：{exc.retry_after_s:.0f} 秒内不发任何交易")
        elif isinstance(exc, Blocked):
            self._stop("blocked", "PopDEX 返回 403（被防火墙拦截）：停止。请把日志给我看")
        else:
            self._stop("send_error", f"发单出错：{type(exc).__name__}: {exc}")
        self._refused(st, order, now, f"{type(exc).__name__}: {exc}", count=False)

    def _refused(self, st: SymbolState, order: Order, now: int, why: str, count: bool) -> None:
        if order.done:
            return
        order.state = "rejected"
        order.final_us = now
        st.open_orders.pop(order.oid, None)
        self._log_order(order, error=why)
        if count:
            self._reject(now, why)
        self._order_done(st, order, now)

    def on_receipt(self, oid: str, info: dict) -> None:
        """Background receipt check: block, transactionIndex, OrderCreate.succeeded and code."""
        order = self.orders.get(oid)
        if order is None:
            return
        order.receipt = info
        self.actions.log({"type": "receipt", "oid": oid, "trade": order.trade_id, "symbol": order.symbol, **info})
        if info.get("succeeded") is False and order.status != "Rejected":
            self._reject(self.clock(), f"{oid} OrderCreate 失败 code={info.get('code')}")

    def on_position_push(self, row: AccountPosition) -> None:
        st = self.states.get(row.symbol)
        if st is not None:
            st.pushed_position = row.signed_qty

    def on_reconcile(self, positions: dict[str, Decimal]) -> None:
        """REST positions (PROMPT 4.7). A symbol that is unclear or closing all takes them as
        the truth; otherwise two mismatches in a row (away from recent activity) do."""
        if self.frozen:
            return
        now = self.clock()
        for sym, st in self.states.items():
            rest = positions.get(sym, ZERO)
            closing = st.trade is not None and st.trade.state == CLOSING_ALL
            if st.unclear or closing:
                recent = [o for o in st.open_orders.values() if now - o.created_us <= ORDER_TIMEOUT_MS * 1000]
                if recent or now - st.last_activity_us < REST_LAG_MS * 1000:
                    continue  # let orders finish and REST catch up; the next check decides
                for o in list(st.open_orders.values()):
                    o.state = "timeout"
                    st.open_orders.pop(o.oid)
                if st.unclear or rest != st.position:
                    self._take_rest(st, rest, now, st.unclear or "close_all")
                continue
            if st.open_orders or now - st.last_activity_us < REST_LAG_MS * 1000 or rest == st.position:
                st.rest_mismatches = 0
                continue
            st.rest_mismatches += 1
            if st.rest_mismatches >= 2:
                self.actions.alert("rest_mismatch", f"{sym}：REST 仓位 {rest}，程序记的是 {st.position}，以 REST 为准",
                                   symbol=sym, rest=rest, ours=st.position)
                self._take_rest(st, rest, now, "rest_mismatch")

    def _take_rest(self, st: SymbolState, rest: Decimal, now: int, why: str) -> None:
        self.actions.log({"type": "reconcile", "symbol": st.symbol, "ours": st.position, "rest": rest, "why": why})
        st.position = rest
        st.unclear = None
        st.rest_mismatches = 0
        st.pushed_position = None  # an old push must not make it unclear again
        trade = st.trade
        if rest == 0:
            if trade is not None and not st.open_orders:
                self._close_trade(st, now, note=f"rest:{why}")
        elif trade is None:
            self._adopt(st, now, why)
        elif trade.state == ENTERING:  # the entry filled but we missed the push: an IOC fills when it lands
            trade.state = HOLDING
            trade.first_fill_us = trade.first_fill_us or trade.opened_us

    def on_equity(self, equity: Decimal) -> None:
        if self.risk.note_equity(equity):
            self._stop("daily_loss", f"今天的盈亏 {self.risk.day_pnl()} USDT，达到每日亏损上限 {self.risk.loss_limit}："
                                     "撤单、全平、停止。确认后删掉 HALT 文件才能再启动", halt=True)

    # ---- the clock ----

    def tick(self) -> None:
        if self.frozen:
            return
        now = self.clock()
        for sym, st in self.states.items():
            self.fair[sym].maybe_sample(now, self.books.get(sym), self.quotes.get(sym), self.max_quote_age_us)
            self._check_timeouts(st, now)
            trade = st.trade
            closing = trade is not None and trade.state == CLOSING_ALL
            if closing:
                self._check_close_all(st, trade, now)
            elif st.unclear and now - st.unclear_since_us > UNCLEAR_MAX_MS * 1000 and st.busy:
                self._close_all(st, f"unclear_{st.unclear}", now)
            elif st.busy and sym not in self.books and not st.open_orders:
                self._close_all(st, "no_book", now)  # no prices to exit at
            elif trade is not None and trade.state == ENTERING:
                if (not st.open_orders and not st.unclear and trade.entry_qty() == 0
                        and now - trade.entries_done_us >= RESEND_WAIT_MS * 1000):
                    self._close_trade(st, now)  # missed
            else:
                self._manage(st, now, self.fair_now(sym, now))
            self._check_mismatch(st, now)
        self._run_markouts(now)
        self._prune(now)

    def _check_timeouts(self, st: SymbolState, now: int) -> None:
        for o in list(st.open_orders.values()):
            if now - o.created_us > ORDER_TIMEOUT_MS * 1000:
                o.state = "timeout"
                o.final_us = now
                st.open_orders.pop(o.oid)
                self._log_order(o, error="3 秒内没有最终推送")
                self._set_unclear(st, "order_timeout", now)

    def _check_mismatch(self, st: SymbolState, now: int) -> None:
        if st.pushed_position is None or st.open_orders or st.unclear or st.pushed_position == st.position:
            return
        if now - st.last_activity_us >= MISMATCH_MS * 1000:
            self._set_unclear(st, "position_push_mismatch", now)

    def _set_unclear(self, st: SymbolState, why: str, now: int) -> None:
        if not st.unclear:
            st.unclear = why
            st.unclear_since_us = now
            self.actions.log({"type": "unclear", "symbol": st.symbol, "why": why, "position": st.position})
        self.actions.reconcile_now()

    # ---- markouts (1/5/30 s results) and the markout guard (PROMPT 4.4) ----

    def _schedule_markouts(self, trade: Trade, now: int) -> None:
        for h in self.horizons:
            self.markouts_due.append((now + int(h * 1_000_000), trade.id, h))

    def _run_markouts(self, now: int) -> None:
        if not any(due <= now for due, _, _ in self.markouts_due):
            return
        due = [m for m in self.markouts_due if m[0] <= now]
        self.markouts_due = [m for m in self.markouts_due if m[0] > now]
        for _, tid, h in due:
            trade = self.trades.get(tid)
            book = self.books.get(trade.symbol) if trade is not None else None
            avg = trade.entry_avg() if trade is not None else None
            if book is None or avg is None:
                continue
            long = trade.side == BUY
            px = book.best_bid if long else book.best_ask
            if px is None:
                continue
            bp = ((px - avg) / avg if long else (avg - px) / avg) / BP - 2 * self.fee_bp
            self.actions.log({"type": "markout", "trade": tid, "symbol": trade.symbol, "horizon_s": h,
                              "price": px, "bp": bp})
            if h == float(self.cfg.risk.markout_horizon_s):
                self._markout_guard(self.states[trade.symbol], bp)

    def _markout_guard(self, st: SymbolState, bp: Decimal) -> None:
        st.markouts.append(bp)
        n = st.markouts.maxlen
        if st.disabled or len(st.markouts) < n:
            return
        mean = sum(st.markouts, ZERO) / len(st.markouts)
        if mean < 0:
            st.disabled = "markout"
            self.actions.alert("symbol_off", f"{st.symbol}：最近 {n} 笔开仓的 {self.cfg.risk.markout_horizon_s:g} 秒结果"
                                             f"（扣费后）平均 {mean:.2f} bp，是负的，关掉这个品种",
                               symbol=st.symbol, mean_bp=mean)

    def _prune(self, now: int) -> None:
        if now - self._last_prune_us < 5_000_000:
            return
        self._last_prune_us = now
        cutoff = now - KEEP_TRADES_S * 1_000_000
        for tid, trade in list(self.trades.items()):
            if trade.closed_us and trade.closed_us < cutoff:
                del self.trades[tid]
                for o in trade.orders:
                    self.orders.pop(o.oid, None)

    # ---- stopping ----

    def freeze(self) -> None:
        """The runner closes everything itself now (cancelAll + closeAll): the engine sends
        nothing more, and the closeAll fills that come back still count for the open trades."""
        now = self.clock()
        self.stopping = True
        for st in self.states.values():
            if st.busy:
                trade = st.trade or self._adopt(st, now, "stop")
                trade.state = CLOSING_ALL
                trade.exit_reason = trade.exit_reason or "stop"
        self.frozen = True

    def finish(self) -> None:
        """Log the trades that are still open after the final kill."""
        now = self.clock()
        for st in self.states.values():
            if st.trade is not None:
                self._close_trade(st, now, note="open_at_stop" if st.position or st.open_orders else "stop")

    def _reject(self, now: int, why: str) -> None:
        self.counts["rejects"] += 1
        self.actions.log({"type": "reject", "why": why})
        if self.risk.note_reject(now):
            self._stop("too_many_rejects", f"{self.cfg.risk.reject_window_s:g} 秒内被拒超过 "
                                           f"{self.cfg.risk.reject_limit} 次：停止。请把日志给我看")

    def _stop(self, code: str, text: str, halt: bool = False) -> None:
        if self.stopping:
            return
        self.stopping = True
        self.actions.alert(code, text)
        self.actions.stop(code, halt)

    # ---- log rows ----

    def _log_signal(self, st: SymbolState, sig: Signal, fair: Fair, quote: Quote, book: Book, now: int,
                    why: str | None, qty: Decimal | None, trade: Trade | None) -> None:
        self.counts["signals"] += 1
        if trade is None and not self.s.require_new_signal:
            key = (st.symbol, sig.side, why)
            if now - self._skip_logged.get(key, 0) < SKIP_LOG_US:
                return
            self._skip_logged[key] = now
        self.actions.log({
            "type": "signal", "symbol": st.symbol, "side": _side_text(sig.side),
            "decision": "enter" if trade is not None else why, "trade": trade.id if trade else None,
            "bn": {"bid": quote.bid, "ask": quote.ask, "T": quote.T, "E": quote.E, "recv_us": quote.recv_us},
            "pd": {"bid": book.best_bid, "ask": book.best_ask, "block": book.block, "ts": book.engine_ts,
                   "recv_us": book.recv_us},
            "r_bid": fair.r_bid, "r_ask": fair.r_ask, "e_bid": fair.e_bid, "e_ask": fair.e_ask,
            "limit": sig.limit, "take_notional": sig.take_notional, "edge_bp": sig.edge_bp, "qty": qty,
            "decide_us": self.clock() - quote.recv_us,
        })

    def _log_order(self, order: Order, error: str | None = None) -> None:
        def ms(t: int) -> float | None:
            return round((t - order.sent_us) / 1000, 2) if t and order.sent_us else None

        order.logged = True
        trade = self.trades.get(order.trade_id)
        bn_recv = trade.signal.get("bn_recv_us") if trade is not None else None
        self.actions.log({
            "type": "order", "oid": order.oid, "trade": order.trade_id, "symbol": order.symbol,
            "purpose": order.purpose, "side": _side_text(order.side), "qty": order.qty, "limit": order.limit,
            "reduce_only": order.reduce_only, "state": order.state, "status": order.status, "filled": order.filled,
            "avg": order.avg_price, "fee": order.fee, "block": order.block, "tx": order.tx,
            "created_us": order.created_us, "sent_us": order.sent_us, "rpc_ms": ms(order.rpc_us),
            "first_push_ms": ms(order.first_push_us), "final_ms": ms(order.final_us),
            "send_after_bn_us": (order.sent_us - bn_recv) if (order.purpose == ENTRY and bn_recv and order.sent_us) else None,
            "error": error,
        })

    def _trade_row(self, trade: Trade) -> dict:
        pnl = trade.pnl()
        entry_value, exit_qty = trade.entry_value(), trade.exit_qty()
        return {
            "type": "trade", "trade": trade.id, "symbol": trade.symbol,
            "side": "long" if trade.side == BUY else "short", "state": trade.state,
            "opened_us": trade.opened_us, "first_fill_us": trade.first_fill_us, "closed_us": trade.closed_us,
            "hold_ms": round((trade.closed_us - trade.first_fill_us) / 1000) if trade.first_fill_us else None,
            "entry_qty": trade.entry_qty(), "entry_avg": trade.entry_avg(), "exit_qty": exit_qty,
            "exit_avg": trade.exit_value() / exit_qty if exit_qty else None, "fees": trade.fees(),
            "pnl_usd": pnl, "pnl_bp": pnl / entry_value / BP if pnl is not None and entry_value else None,
            "exit_reason": trade.exit_reason, "exit_failures": trade.exit_failures, "resends": trade.resends,
            "close_all_tries": trade.close_all_tries, "note": trade.note, "signal": trade.signal,
            "orders": [o.oid for o in trade.orders],
        }

    def status(self) -> dict:
        now = self.clock()
        return {
            "ready": {s: self.fair[s].ratios(now) is not None for s in self.states},
            "positions": {s: st.position for s, st in self.states.items() if st.position},
            "open_trades": {s: st.trade.state for s, st in self.states.items() if st.trade},
            "unclear": {s: st.unclear for s, st in self.states.items() if st.unclear},
            "disabled": {s: st.disabled for s, st in self.states.items() if st.disabled},
            "counts": dict(self.counts), "write_quota": self.risk.write_quota, "weight_used": self.risk.weight_used,
            "day_pnl": self.risk.day_pnl(),
        }
