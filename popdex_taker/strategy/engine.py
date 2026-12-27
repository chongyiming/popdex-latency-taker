"""The trading logic, without any network code.

The live runner feeds the engine Binance quotes, PopDEX books, account pushes, send results
and REST checks, and calls tick() every 50 ms. The engine acts only through Actions (place
an order, close a symbol, ask for a REST check, stop, log). The tests and the backtest drive
it the same way with a clock of their own.

The rule is modelled on PopDEX account 0x1986 (docs/RULES.md; it replaces PROMPT.md 3.2–3.7):

  entry  PopDEX's ask is entry_margin_bp under the mid price it normally has at Binance's
         price now (or its bid as far over it; further where PopDEX's normal spread is wide, so
         that min_gain_bp is left): an IOC with exactly that limit, and one more
         for every resend_step_bp the price is better still, with that much stricter a limit.
         Judged on every quote and every book without waiting for earlier orders, and sent
         again when a newer block still shows the price or the price has moved on
  exit   as soon as PopDEX's bid (for a short: ask) is back where it normally is: a
         reduce-only IOC for everything we hold. At the market after hold_max_ms, or once
         that normal price is stop_bp against us. One exit order at a time, until nothing
         is left

When the state is unclear (a lost push, an order we did not send, a REST mismatch) the
symbol sends nothing until REST has settled its position.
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
from .fair import Fair
from .market import Market
from .position import CLOSE_ALL, ENTRY, EXIT, OUTSIDE, Order, Round, SymbolState
from .signal import BP, ZERO, Book, Quote, Sent, Signal, fair_exit, find_signal, market_block, market_exit, send_again

TICK_MS = 50
EXIT_GAP_MS = 200  # between exit orders: about two blocks, so the last one's result is known
ORDER_TIMEOUT_MS = 3000  # an IOC with no final push by then: ask REST
CLOSE_ALL_WAIT_MS = 5000  # closeAllPositions should show flat by then
CLOSE_ALL_TRIES = 2  # then stop the program (it closes everything)
MISMATCH_MS = 1000  # position push and our count may differ this long after activity
REST_LAG_MS = 2000  # REST lags the pushes: no comparing this soon after activity
UNCLEAR_MAX_MS = 10_000  # REST could not settle it by then: closeAll the symbol
NO_BOOK_MAX_MS = 10_000  # holding a position without PopDEX prices this long: closeAll the symbol
STUCK_MS = 10_000  # still not out this long after hold_max_ms: closeAll the symbol
KEEP_ORDERS_S = 60  # forget finished orders after this (their 30 s markout is done)
SKIP_LOG_US = 1_000_000  # at most one line a second for the same reason not to enter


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
                 clock: Callable[[], int] = now_us, health: Callable[[], str | None] = lambda: None,
                 market: Market | None = None) -> None:
        s = cfg.strategy
        self.cfg = cfg
        self.actions = actions
        self.clock = clock
        self.health = health  # why the feeds are not good enough to open, or None
        self.market = market or Market(s, specs)
        self.risk = Risk(cfg)
        guard_n = max(1, cfg.risk.markout_guard_n)
        self.states = {sym: SymbolState(spec, markouts=deque(maxlen=guard_n)) for sym, spec in specs.items()}
        self.entry_margin = {sym: Decimal(str(s.entry_margin_for(sym))) * BP for sym in specs}
        self.step = Decimal(str(s.resend_step_bp)) * BP
        # what an entry has to be better than PopDEX's normal exit price: both fees and the least gain
        self.least = (2 * Decimal(str(cfg.fees.taker_bp)) + Decimal(str(s.min_gain_bp))) * BP
        self.exit_slip = Decimal(str(cfg.exits.exit_slip_bp)) * BP
        self.stop_loss = Decimal(str(cfg.exits.stop_bp)) * BP
        self.fee_bp = Decimal(str(cfg.fees.taker_bp))
        self.orders: dict[str, Order] = {}  # every order of the last minute or so, by oid
        self.horizons = sorted({1.0, 5.0, 30.0, float(cfg.risk.markout_horizon_s)})
        self.markouts_due: list[tuple[int, str, float]] = []  # (due time, order id, horizon s)
        self.stopping = False  # no new entries
        self.frozen = False  # the runner is closing everything itself: do nothing
        self.counts: Counter = Counter()
        self._seq = itertools.count(1)
        self._skip_logged: dict[tuple, int] = {}
        self._last_prune_us = 0

    # ---- market data ----

    def on_quote(self, symbol: str, quote: Quote) -> None:
        if symbol not in self.states:
            return
        last = self.market.quotes.get(symbol)
        self.market.quotes[symbol] = quote
        if last is None or quote.bid != last.bid or quote.ask != last.ask:  # most updates only change the sizes
            self.look(symbol)

    def on_book(self, symbol: str, book: Book) -> None:
        st = self.states.get(symbol)
        if st is not None:
            self.market.books[symbol] = book
            st.no_book_since_us = 0
            self.look(symbol)

    def on_popdex_down(self) -> None:
        """The PopDEX feed dropped: its books are stale and account pushes may be lost."""
        self.market.books.clear()
        now = self.clock()
        for st in self.states.values():
            st.no_book_since_us = now
            if st.busy:
                self._set_unclear(st, "popdex_down", now)

    def ready(self, symbol: str) -> bool:
        return self.market.ready(symbol, self.clock())

    # ---- the rule ----

    def look(self, symbol: str) -> None:
        """Judge the exit and both entry sides on the newest prices."""
        st = self.states[symbol]
        book = self.market.books.get(symbol)
        if book is None or st.unclear or st.closing or self.frozen:
            return
        now = self.clock()
        fair = self.market.fair(symbol, now)
        if st.position:
            self._exit(st, book, fair, now)
        if fair is None:
            return
        margin = self._margin(symbol, fair)
        for side in (SELL, BUY):
            sig = find_signal(side, book, fair.mid, margin, st.spec.tick_size)
            if sig is not None and send_again(st.last_sent.get(side), sig, book, self.step):
                if self._entry(st, sig, book, fair, now):
                    st.last_sent[side] = Sent(sig.limit, book.block)
                    self._more_entries(st, side, book, fair, margin, now)

    def _margin(self, symbol: str, fair: Fair) -> Decimal:
        """How much better than PopDEX's normal mid an entry must be. We leave at its normal bid (a
        short: ask), half its normal spread away from the mid: where that spread is wide, the
        margin of the settings alone would not pay for the fees."""
        return max(self.entry_margin[symbol], (fair.ask - fair.bid) / 2 / fair.mid + self.least)

    def _exit(self, st: SymbolState, book: Book, fair: Fair | None, now: int) -> None:
        if st.exit_open or now - st.last_exit_us < EXIT_GAP_MS * 1000 or not self.risk.can_send(now):
            return
        held, side = (BUY, SELL) if st.position > 0 else (SELL, BUY)
        tick = st.spec.tick_size
        reason, sig = "fair", None
        if fair is not None:
            sig = fair_exit(side, book, fair.out(held), tick)
        if sig is None:
            reason = self._must_exit(st, held, book, fair, now)
            if reason is not None:
                sig = market_exit(side, book, self.exit_slip, tick)
        if sig is None:
            return
        qty = abs(st.position)
        if qty < st.spec.min_qty or qty * sig.limit < st.spec.min_notional:
            if not st.open_orders:  # else an entry on its way may still add to it
                self._close_all(st, "under_minimum", now)  # PopDEX refuses an order this small (13005)
            return
        st.last_exit_us = now
        if st.round is not None:
            st.round.exit_orders += 1
        self._send(st, EXIT, sig, qty, book, fair, now, reason)

    def _must_exit(self, st: SymbolState, held: int, book: Book, fair: Fair | None, now: int) -> str | None:
        """Why the position has to go at any price: held for hold_max_ms, or down stop_bp. The
        loss is judged at PopDEX's normal price: while the market makers move their quotes, its
        best price can be far off for a moment."""
        rnd = st.round
        if rnd is None:
            return "time"
        if now - rnd.opened_us >= self.cfg.exits.hold_max_ms * 1000:
            return "time"
        if fair is not None:
            price = fair.out(held)
        else:
            price = book.best_bid if held == BUY else book.best_ask
        if price is None or not rnd.price_known or not rnd.in_qty:
            return None
        paid = rnd.in_value / rnd.in_qty
        loss = (paid - price if held == BUY else price - paid) / paid
        return "stop" if loss >= self.stop_loss else None

    def _entry(self, st: SymbolState, sig: Signal, book: Book, fair: Fair, now: int) -> bool:
        """Send one entry order, or say why not."""
        why = self._entry_block(st, sig, book, fair, now)
        qty = None
        if why is None:
            qty = self._entry_qty(st, sig)
            why = "size" if qty is None else None
        if why is not None:
            self._log_skip(st, sig, why, book, fair, now)
            return False
        self.risk.note_entry(now)
        self._send(st, ENTRY, sig, qty, book, fair, now)
        return True

    def _more_entries(self, st: SymbolState, side: int, book: Book, fair: Fair, margin: Decimal, now: int) -> None:
        """The price is better than it has to be: more orders at the same moment, each with a limit
        one step stricter than the one before, as long as the price meets it and there is room."""
        for n in range(1, self.cfg.strategy.max_orders_at_once):
            sig = find_signal(side, book, fair.mid, margin + n * self.step, st.spec.tick_size)
            if sig is None or not self._entry(st, sig, book, fair, now):
                return

    def _entry_block(self, st: SymbolState, sig: Signal, book: Book, fair: Fair, now: int) -> str | None:
        """Why a new entry is not allowed now, or None."""
        if self.stopping:
            return "stopping"
        why = market_block(self.market.quotes[st.symbol], book, sig, self.cfg.strategy.max_feed_lag_ms,
                           st.spec.min_notional)
        if why is not None:
            return why
        if st.disabled:
            return "disabled"
        if st.held(sig.side) and self._must_exit(st, sig.side, book, fair, now):
            return "leaving"  # we are closing this very position at the market
        return self.health() or self.risk.entry_block(now)

    def _exposure(self, st: SymbolState, side: int) -> Decimal:
        """USD held on this side if every open entry there fills. A position on the other
        side does not count: its exit may fill first."""
        quote = self.market.quotes.get(st.symbol)
        usd = st.held(side) * (quote.mid if quote is not None else ZERO)
        for o in st.open_orders.values():
            if o.is_entry and o.side == side:
                usd += (o.qty - o.filled) * o.limit
        return usd

    def _entry_qty(self, st: SymbolState, sig: Signal) -> Decimal | None:
        """The order size, cut to what the limits per symbol and in total have left."""
        here = self._exposure(st, sig.side)
        others = sum((max(self._exposure(x, BUY), self._exposure(x, SELL))
                      for x in self.states.values() if x is not st), ZERO)
        qty = floor_to_step(self.risk.allowance(here, here + others) / sig.limit, st.spec.lot_size)
        if qty <= 0 or qty < st.spec.min_qty or qty * sig.limit < st.spec.min_notional:
            return None
        return qty

    def _id(self, tag: str, st: SymbolState, now: int) -> str:
        """clientOid / round id: tag + symbolId + ms + sequence, e.g. e20000x1797782400123-7 (≤ 32 chars)."""
        return f"{tag}{st.spec.symbol_id}x{now // 1000}-{next(self._seq)}"

    def _send(self, st: SymbolState, purpose: str, sig: Signal, qty: Decimal, book: Book, fair: Fair | None,
              now: int, reason: str | None = None) -> None:
        order = Order(oid=self._id("e" if purpose == ENTRY else "x", st, now), symbol=st.symbol, side=sig.side,
                      qty=qty, limit=sig.limit, reduce_only=purpose == EXIT, purpose=purpose, created_us=now,
                      reason=reason, seen=self._seen(st, sig, book, fair))
        st.open_orders[order.oid] = order
        st.last_activity_us = now
        self.orders[order.oid] = order
        self.counts["entries" if purpose == ENTRY else "exits"] += 1
        self.actions.place(order)

    # ---- closeAllPositions ----

    def _close_all(self, st: SymbolState, reason: str, now: int) -> None:
        if not self.risk.can_send(now):
            return  # tick() or the next price tries again
        if not st.closing:
            st.closing, st.closing_tries = reason, 0
        st.closing_since_us = st.last_activity_us = now
        st.closing_tries += 1
        self.counts["close_all"] += 1
        if reason == "under_minimum":  # what a small partial fill leaves: nothing is wrong
            self.actions.log({"type": "close_all", "symbol": st.symbol, "reason": reason, "position": st.position})
        else:
            self.actions.alert("close_all", f"{st.symbol}：调用 closeAllPositions（原因：{reason}）",
                               symbol=st.symbol, reason=reason)
        self.actions.close_all(st.symbol)

    def _check_closing(self, st: SymbolState, now: int) -> None:
        if st.position == 0 and not st.open_orders and not st.unclear:
            st.closing = None
            return
        if now - st.closing_since_us < CLOSE_ALL_WAIT_MS * 1000:
            return
        if st.closing_tries >= CLOSE_ALL_TRIES:
            self._stop("close_all_failed", f"{st.symbol}：closeAllPositions 发了 {st.closing_tries} 次还没平掉，"
                                           "停止程序（停止时会再撤单全平一次）")
            return
        self.actions.reconcile_now()
        self._close_all(st, st.closing, now)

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
        order.first_push_us = order.first_push_us or now
        self._count_fill(st, order, row, now)
        order.status = row.status
        if row.block is not None:
            order.block = row.block
        if row.status == "Rejected" and order.state != "final":
            self._reject(st, order, now, f"{order.oid} 被拒：{row.cancel_reason}")
        if row.is_final and order.state not in ("final", "rejected"):
            gave_up = order.state == "timeout"
            order.state = "final"
            order.final_us = now
            st.open_orders.pop(order.oid, None)
            if order.rpc_us or gave_up or order.purpose in (CLOSE_ALL, OUTSIDE):
                self._log_order(order)  # else when the RPC answer comes (the push can be first)
            self.look(st.symbol)  # the next entry may have waited for this one, and so may the exit

    def _count_fill(self, st: SymbolState, order: Order, row: AccountOrder, now: int) -> None:
        """The pushes carry the filled quantity, value and fee so far: count what is new."""
        filled = Decimal(row.filled_qty or "0")
        fee = Decimal(row.fee) if row.fee is not None else order.fee
        if filled != order.filled:
            value = self._filled_value(row, filled, order)
            ended = st.fill(order.side, filled - order.filled, value - order.filled_value, fee - order.fee, now,
                            lambda: self._id("T", st, now))
            order.filled, order.filled_value = filled, value
            if ended is not None:
                ended.exit_reason = order.reason or order.purpose
                self._end_round(ended, now)
            if order.is_entry and not order.first_fill_us:
                order.first_fill_us = now
                self.counts["filled"] += 1
                self.markouts_due += [(now + int(h * 1_000_000), order.oid, h) for h in self.horizons]
            if order.done:  # a fill after we gave up on this order
                self._set_unclear(st, "late_fill", now)
        elif st.round is not None:
            st.round.fees += fee - order.fee
        order.fee = fee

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
        order = Order(oid=f"sys:{row.order_id}", symbol=st.symbol,
                      side=BUY if row.side.lower() == "buy" else SELL, qty=Decimal(row.qty or "0"),
                      limit=Decimal(row.price or "0"), reduce_only=row.reduce_only,
                      purpose=CLOSE_ALL if st.closing else OUTSIDE, created_us=now, state="accepted")
        self.orders[order.oid] = order
        if not row.is_final:
            st.open_orders[order.oid] = order
        if not st.closing:
            self.actions.alert("outside_order", f"{st.symbol}：收到一个不是本程序下的订单 "
                                                f"{row.client_oid or row.order_id}（{row.side} {row.qty}）",
                               symbol=st.symbol, oid=order.oid)
            self._set_unclear(st, "outside_order", now)
        return order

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

    def on_receipt(self, oid: str, info: dict) -> None:
        """Background receipt check: block, transactionIndex, OrderCreate.succeeded and code."""
        order = self.orders.get(oid)
        if order is None:
            return
        self.actions.log({"type": "receipt", "oid": oid, "symbol": order.symbol, **info})
        if info.get("succeeded") is False:  # no order was made, so no push will come for it
            self._refused(self.states[order.symbol], order, self.clock(),
                          f"{oid} OrderCreate 失败 code={info.get('code')}", count=True)

    def _refused(self, st: SymbolState, order: Order, now: int, why: str, count: bool) -> None:
        if order.done:
            return
        order.state = "rejected"
        order.final_us = now
        st.open_orders.pop(order.oid, None)
        self._log_order(order, error=why)
        if count:
            self._reject(st, order, now, why)

    def _reject(self, st: SymbolState, order: Order, now: int, why: str) -> None:
        self.actions.log({"type": "reject", "oid": order.oid, "why": why})
        if order.reduce_only and st.position == 0:
            return  # an exit that came after another one had closed the position: normal
        self.counts["rejects"] += 1
        if self.risk.note_reject(now):
            self._stop("too_many_rejects", f"{self.cfg.risk.reject_window_s:g} 秒内被拒超过 "
                                           f"{self.cfg.risk.reject_limit} 次：停止。请把日志给我看")

    # ---- REST checks ----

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
            quiet = now - st.last_activity_us >= REST_LAG_MS * 1000
            if st.unclear or st.closing:
                recent = any(now - o.created_us <= ORDER_TIMEOUT_MS * 1000 for o in st.open_orders.values())
                if recent or not quiet:
                    continue  # let orders finish and REST catch up; the next check decides
                for o in list(st.open_orders.values()):
                    o.state = "timeout"
                    st.open_orders.pop(o.oid)
                if st.unclear or rest != st.position:
                    self._take_rest(st, rest, now, st.unclear or "close_all")
                continue
            if st.open_orders or not quiet or rest == st.position:
                st.rest_mismatches = 0
                continue
            st.rest_mismatches += 1
            if st.rest_mismatches >= 2:
                self.actions.alert("rest_mismatch", f"{sym}：REST 仓位 {rest}，程序记的是 {st.position}，以 REST 为准",
                                   symbol=sym, rest=rest, ours=st.position)
                self._take_rest(st, rest, now, "rest_mismatch")

    def _take_rest(self, st: SymbolState, rest: Decimal, now: int, why: str) -> None:
        self.actions.log({"type": "reconcile", "symbol": st.symbol, "ours": st.position, "rest": rest, "why": why})
        changed = rest != st.position
        st.position = rest
        st.unclear = None
        st.rest_mismatches = 0
        st.pushed_position = None  # an old push must not make it unclear again
        if not changed:
            return
        if st.round is not None:
            ended, st.round = st.round, None
            self._end_round(ended, now, note=f"rest:{why}")
        if rest != 0:  # the exit rule takes it from here; what it cost is not known
            st.round = Round(self._id("T", st, now), st.symbol, BUY if rest > 0 else SELL, now, in_qty=abs(rest),
                             price_known=False, note=why)
            self.actions.alert("adopt", f"{st.symbol}：有一个程序没跟踪到的仓位 {rest}（{why}），按平仓规则平掉",
                               symbol=st.symbol, position=rest, why=why)

    def on_equity(self, equity: Decimal) -> None:
        if self.risk.note_equity(equity):
            self._stop("daily_loss", f"今天的盈亏 {self.risk.day_pnl()} USDT，达到每日亏损上限 {self.risk.loss_limit}："
                                     "撤单、全平、停止。确认后删掉 HALT 文件才能再启动", halt=True)

    # ---- the clock ----

    def tick(self) -> None:
        if self.frozen:
            return
        now = self.clock()
        self.market.sample(now)
        for st in self.states.values():
            self._check_timeouts(st, now)
            if st.closing:
                self._check_closing(st, now)
            elif st.unclear and st.busy and now - st.unclear_since_us > UNCLEAR_MAX_MS * 1000:
                self._close_all(st, f"unclear_{st.unclear}", now)
            elif st.position and st.no_book_since_us and now - st.no_book_since_us > NO_BOOK_MAX_MS * 1000:
                self._close_all(st, "no_book", now)
            elif st.round is not None and now - st.round.opened_us > (self.cfg.exits.hold_max_ms + STUCK_MS) * 1000:
                self._close_all(st, "stuck", now)
            elif st.position:
                self.look(st.symbol)  # the time limit does not wait for the next price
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

    # ---- markouts (1/5/30 s results of each filled entry) and the markout guard (PROMPT 4.4) ----

    def _run_markouts(self, now: int) -> None:
        due = [m for m in self.markouts_due if m[0] <= now]
        if not due:
            return
        self.markouts_due = [m for m in self.markouts_due if m[0] > now]
        for _, oid, h in due:
            order = self.orders.get(oid)
            book = self.market.books.get(order.symbol) if order is not None else None
            avg = order.avg_price if order is not None else None
            if book is None or avg is None:
                continue
            long = order.side == BUY
            px = book.best_bid if long else book.best_ask
            if px is None:
                continue
            bp = ((px - avg) if long else (avg - px)) / avg / BP - 2 * self.fee_bp
            self.actions.log({"type": "markout", "oid": oid, "symbol": order.symbol, "horizon_s": h, "price": px,
                              "bp": bp})
            if h == float(self.cfg.risk.markout_horizon_s):
                self._markout_guard(self.states[order.symbol], bp)

    def _markout_guard(self, st: SymbolState, bp: Decimal) -> None:
        st.markouts.append(bp)
        n = st.markouts.maxlen
        if self.cfg.risk.markout_guard_n <= 0 or st.disabled or len(st.markouts) < n:
            return
        mean = sum(st.markouts, ZERO) / n
        if mean < 0:
            st.disabled = "markout"
            self.actions.alert("symbol_off", f"{st.symbol}：最近 {n} 笔开仓的 {self.cfg.risk.markout_horizon_s:g} 秒结果"
                                             f"（扣费后）平均 {mean:.2f} bp，是负的，关掉这个品种",
                               symbol=st.symbol, mean_bp=mean)

    def _prune(self, now: int) -> None:
        if now - self._last_prune_us < 5_000_000:
            return
        self._last_prune_us = now
        cutoff = now - KEEP_ORDERS_S * 1_000_000
        for oid in [oid for oid, o in self.orders.items() if o.final_us and o.final_us < cutoff]:
            del self.orders[oid]

    # ---- stopping ----

    def freeze(self) -> None:
        """The runner closes everything itself now (cancelAll + closeAll): the engine sends
        nothing more, and the closeAll fills that come back still count."""
        self.stopping = self.frozen = True
        for st in self.states.values():
            if st.busy:
                st.closing = st.closing or "stop"

    def finish(self) -> None:
        """Log the rounds that are still open after the final kill."""
        now = self.clock()
        for st in self.states.values():
            if st.round is not None:
                ended, st.round = st.round, None
                self._end_round(ended, now, note="open_at_stop")

    def _stop(self, code: str, text: str, halt: bool = False) -> None:
        if self.stopping:
            return
        self.stopping = True
        self.actions.alert(code, text)
        self.actions.stop(code, halt)

    # ---- log rows ----

    def _seen(self, st: SymbolState, sig: Signal, book: Book, fair: Fair | None) -> dict:
        quote = self.market.quotes.get(st.symbol)
        if quote is None:  # an exit while Binance is silent
            quote = Quote(ZERO, ZERO, 0, 0, 0)
        return {
            "bn": {"bid": quote.bid, "ask": quote.ask, "T": quote.T, "E": quote.E, "recv_us": quote.recv_us},
            "pd": {"bid": book.best_bid, "ask": book.best_ask, "block": book.block, "ts": book.engine_ts,
                   "recv_us": book.recv_us},
            "fair": {"bid": fair.bid, "ask": fair.ask} if fair is not None else None,
            "edge_bp": sig.edge_bp, "take_usd": sig.take_usd,
            "decide_us": self.clock() - max(quote.recv_us, book.recv_us),
        }

    def _log_skip(self, st: SymbolState, sig: Signal, why: str, book: Book, fair: Fair, now: int) -> None:
        key = (st.symbol, sig.side, why)
        if now - self._skip_logged.get(key, 0) < SKIP_LOG_US:
            return
        self._skip_logged[key] = now
        self.counts["skipped"] += 1
        self.actions.log({"type": "signal", "symbol": st.symbol, "side": _side_text(sig.side), "decision": why,
                          "limit": sig.limit, **self._seen(st, sig, book, fair)})

    def _log_order(self, order: Order, error: str | None = None) -> None:
        def ms(t: int) -> float | None:
            return round((t - order.sent_us) / 1000, 2) if t and order.sent_us else None

        order.logged = True
        saw_us = max(order.seen["bn"]["recv_us"], order.seen["pd"]["recv_us"]) if order.seen else 0
        self.actions.log({
            "type": "order", "oid": order.oid, "symbol": order.symbol, "purpose": order.purpose, "reason": order.reason,
            "side": _side_text(order.side), "qty": order.qty, "limit": order.limit, "reduce_only": order.reduce_only,
            "state": order.state, "status": order.status, "filled": order.filled, "avg": order.avg_price,
            "fee": order.fee, "block": order.block, "tx": order.tx, "created_us": order.created_us,
            "sent_us": order.sent_us, "rpc_ms": ms(order.rpc_us), "first_push_ms": ms(order.first_push_us),
            "final_ms": ms(order.final_us), "send_after_seen_us": order.sent_us - saw_us if saw_us and order.sent_us else None,
            "seen": order.seen or None, "error": error,
        })

    def _end_round(self, rnd: Round, now: int, note: str | None = None) -> None:
        rnd.closed_us = rnd.closed_us or now
        rnd.note = note or rnd.note
        self.counts["rounds"] += 1
        pnl = rnd.pnl()
        self.actions.log({
            "type": "trade", "trade": rnd.id, "symbol": rnd.symbol, "side": "long" if rnd.side == BUY else "short",
            "opened_us": rnd.opened_us, "closed_us": rnd.closed_us,
            "hold_ms": round((rnd.closed_us - rnd.opened_us) / 1000),
            "entry_qty": rnd.in_qty, "entry_avg": rnd.in_value / rnd.in_qty if rnd.in_qty and rnd.price_known else None,
            "exit_qty": rnd.out_qty, "exit_avg": rnd.out_value / rnd.out_qty if rnd.out_qty else None,
            "fees": rnd.fees, "pnl_usd": pnl, "pnl_bp": pnl / rnd.in_value / BP if pnl is not None else None,
            "exit_orders": rnd.exit_orders, "exit_reason": rnd.exit_reason, "note": rnd.note,
        })

    def status(self) -> dict:
        now = self.clock()
        return {
            "ready": {s: self.market.ready(s, now) for s in self.states},
            "positions": {s: st.position for s, st in self.states.items() if st.position},
            "closing": {s: st.closing for s, st in self.states.items() if st.closing},
            "unclear": {s: st.unclear for s, st in self.states.items() if st.unclear},
            "disabled": {s: st.disabled for s, st in self.states.items() if st.disabled},
            "counts": dict(self.counts), "write_quota": self.risk.write_quota, "weight_used": self.risk.weight_used,
            "day_pnl": self.risk.day_pnl(),
        }
