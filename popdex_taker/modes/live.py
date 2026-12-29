"""live mode (M4): real orders. Only you start it (PROMPT.md 6.4):

    python3 -m popdex_taker [--network testnet] live --live [--confirm-account 0x…] [--duration S]

Before anything is sent: live.enabled is true, --live is given, there is no HALT file, the
agent key exists and is approved for account.address, and you typed that address (or gave
--confirm-account). Then: the account must have no position and no open order on the traded
symbols; one-way mode and the leverage are set.

Stopping: Ctrl-C, SIGTERM, SIGHUP (unless started with nohup), --duration, or a risk stop.
The program stops opening, cancels all orders and closes all positions of its symbols
(cancelAllOrders + closeAllPositions), checks with REST that the account is flat, and
exits. The daily loss limit also writes the HALT file: delete it to start again.

The daily loss is counted in USDT: the account's USDT equity (balance + unrealized PnL) now,
minus at the first start of the UTC day on this network. Fees and PnL settle in USDT; the
USD accountEquity also moves with the price of USDT itself, so it is not used.
"""

from __future__ import annotations

import asyncio
import json
import logging
import signal
import sys
import time
import traceback
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable

import aiohttp

from ..chain import encode as E
from ..chain.client import Blocked, PopdexHttp, RateLimited, RestError, RpcError
from ..chain.orders import ORDER_GAS_LIMIT, OrderSender, account_is_flat, kill, signed_position
from ..chain.signer import AgentKey
from ..config import Config
from ..feeds.binance import BinanceFeed
from ..feeds.models import BinanceQuote, PopdexBook
from ..feeds.popdex import PopdexPublicFeed
from ..journal import Journal, utc_day
from ..loop_lag import LoopLag, settle_memory
from ..risk import Risk
from ..strategy.engine import TICK_MS, Engine
from ..strategy.position import Order
from ..strategy.signal import Book, Quote
from ..symbols import SymbolSpec, fetch_symbols
from ..tools.trading import ToolError, agent_info_sync, agent_problem, load_agent, trading_account, wait_flat
from ..util import iso_utc, mono_ns, now_us

log = logging.getLogger("live")

RECEIPT_FIRST_S = 0.3
RECEIPT_POLLS = 4
RECEIPT_BUSY_WEIGHT = 300  # this much of the request budget used (1,200 in 60 s): the rest is for the orders
GAS_REFRESH_S = 30.0
WARM_CONNECTIONS = 10  # orders overlap: this many are kept open, so none waits for a new handshake
STATUS_EVERY_S = 60.0
FEED_DOWN_ALERT_S = 10.0
MIN_RECONCILE_GAP_S = 1.0
KILL_ROUNDS = 3
HALT_FILE = "HALT"
SETTLE_TOKEN = "USDT"  # PopDEX perps are USDT-margined: fees and PnL settle in USDT
REST_ERRORS = (RestError, RpcError, aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError, TypeError)


class SetupError(Exception):
    """Something to fix before trading can start (printed without a traceback)."""


# ---- the HALT file and the start-of-day equity (in live.state_dir) ----

def halt_path(cfg: Config) -> Path:
    return Path(cfg.live.state_dir) / HALT_FILE


def halt_reason(cfg: Config) -> str | None:
    path = halt_path(cfg)
    if not path.exists():
        return None
    return path.read_text(encoding="utf-8").strip() or "(没写原因)"


def write_halt(cfg: Config, reason: str) -> None:
    path = halt_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{iso_utc(now_us())} {reason}\n", encoding="utf-8")


def usdt_equity(overview: dict | None) -> Decimal | None:
    """The USDT equity (balance + unrealized PnL) from /overview's balances, or None."""
    for row in (overview or {}).get("balances") or []:
        if isinstance(row, dict) and row.get("token") == SETTLE_TOKEN and row.get("equity") is not None:
            return Decimal(str(row["equity"]))
    return None


def start_equity(cfg: Config, day: str, equity: Decimal) -> Decimal:
    """The USDT equity at the first start of this UTC day on this network (saved, so a restart
    does not reset the loss). Each network has its own file; the older day_<day>.json files held
    the USD equity and are not read."""
    network = cfg.account.network
    path = Path(cfg.live.state_dir) / f"day_{network}_{day}.json"
    if path.exists():
        return Decimal(json.loads(path.read_text(encoding="utf-8"))["start_equity"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"day": day, "network": network, "token": SETTLE_TOKEN, "start_equity": str(equity),
                                "set_at": iso_utc(now_us())}), encoding="utf-8")
    return equity


def counts_text(c: dict) -> str:
    return (f"开仓单 {c.get('entries', 0)}（成交 {c.get('filled', 0)}），平仓单 {c.get('exits', 0)}，"
            f"做完 {c.get('rounds', 0)} 轮，被拒 {c.get('rejects', 0)}")


def lag_text(lag: dict) -> str:
    """The stalls of one minute (loop_lag.py) for the status line."""
    text = f"程序卡顿 ≥10 ms {lag['over_10ms']} 次（最长 {lag['max_ms']} ms"
    if lag["over_10ms"]:
        text += f"；{lag['busy_10ms']} 次是程序在忙，{lag['over_10ms'] - lag['busy_10ms']} 次是机器没按时叫醒"
    return text + "）"


def ready_text(ready: dict[str, bool]) -> str:
    """How many coins have enough data, and which ones are still missing."""
    missing = [s for s, ok in ready.items() if not ok]
    return f"{len(ready) - len(missing)}/{len(ready)}" + (f"（还差 {','.join(missing)}）" if missing else "")


def _one_way(mode: str) -> bool:
    return mode.lower().replace("-", "").replace("_", "") == "oneway"


async def _read_until(read, done, timeout_s: float = 3.0, poll_s: float = 0.3):
    """REST lags the chain a little: read again until done(value) or the time is up."""
    deadline = time.monotonic() + timeout_s
    while True:
        value = await read()
        if done(value) or time.monotonic() >= deadline:
            return value
        await asyncio.sleep(poll_s)


def receipt_info(receipt: dict) -> dict:
    def number(value: Any) -> int | None:
        try:
            return int(str(value), 16)
        except (TypeError, ValueError):
            return None

    info: dict[str, Any] = {"status": receipt.get("status"), "block": number(receipt.get("blockNumber")),
                            "index": number(receipt.get("transactionIndex"))}
    for event in E.decode_order_events(receipt):
        if event.name == "OrderCreate":
            info.update(succeeded=event.succeeded, code=event.code, order_status=event.status)
            break
    if str(receipt.get("status")) != "0x1":
        info["succeeded"] = False
    return info


# ---- checks before the event loop starts ----

def preflight(cfg: Config, live_flag: bool, confirm_account: str | None,
              ask: Callable[[str], str] | None = None) -> tuple[AgentKey, dict[str, SymbolSpec]]:
    """All the gates of PROMPT 6.4. Raises ToolError with what to fix."""
    if not cfg.live.enabled:
        raise ToolError("config 里 live.enabled 不是 true。实盘开关只能由你自己在 config/local.yaml 里打开。")
    if not live_flag:
        raise ToolError("要加 --live 才会真实下单。")
    if not cfg.strategy.symbols:
        raise ToolError("strategy.symbols 是空的。")
    reason = halt_reason(cfg)
    if reason:
        raise ToolError(f"有 HALT 文件 {halt_path(cfg)}：{reason}\n确认没问题后删掉它再启动：rm {halt_path(cfg)}")
    account = trading_account(cfg)
    key = load_agent(cfg)
    problem = agent_problem(cfg, agent_info_sync(cfg, key.address))
    if problem:
        raise ToolError(f"代理 {key.address} 现在不能交易：{problem}")
    specs_all = fetch_symbols(cfg.endpoints.popdex_rest, use_proxy=cfg.endpoints.use_system_proxy)
    missing = [s for s in cfg.strategy.symbols if s not in specs_all]
    if missing:
        raise ToolError(f"PopDEX 上没有这些品种：{missing}")
    specs = {s: specs_all[s] for s in cfg.strategy.symbols}
    not_trading = [s for s, spec in specs.items() if spec.status.lower() != "trading"]
    if not_trading:
        raise ToolError(f"这些品种现在不能交易：{not_trading}")
    not_usdt = [s for s in specs if not s.endswith(SETTLE_TOKEN)]
    if not_usdt:
        raise ToolError(f"每日盈亏按 {SETTLE_TOKEN} 算，只能交易 {SETTLE_TOKEN} 结算的品种：{not_usdt}")
    r, s, x = cfg.risk, cfg.strategy, cfg.exits
    print(f"\n即将在 {cfg.account.network.upper()} 真实下单：")
    print(f"  账户 {account}（代理 {key.address}）")
    print(f"  品种 {len(specs)} 个：{', '.join(specs)}")
    print(f"  开仓：能比 PopDEX 平时的中间价（按币安现价和最近 {s.ratio_window_s:g} 秒的比例算）好 {s.entry_margin_bp:g} bp 就吃单"
          + (f"（单独设置 {s.entry_margin_bp_by_symbol}）" if s.entry_margin_bp_by_symbol else "")
          + f"；平时价差宽的币要好得更多，扣掉价差和手续费至少还剩 {s.min_gain_bp:g} bp")
    print(f"  平仓：PopDEX 的报价回到平时的位置就平；最多拿 {x.hold_max_ms / 1000:g} 秒，或者亏 {x.stop_bp:g} bp，就按市价平")
    print(f"  每笔 {r.order_notional_usd:g} USD；每个品种最多 {r.pos_limit_usd:g}；合计最多 {r.gross_limit_usd:g}；"
          f"杠杆 {r.leverage}")
    one, every = Risk(cfg).sizes(one_symbol=True), Risk(cfg).sizes(one_symbol=False)
    print(f"  价格好得多的时候，同一个币同时最多发 {min(s.max_orders_at_once, len(one))} 单；"
          f"全部币加起来同时最多 {len(every)} 单")
    print(f"  每单一样大，额度快用完时才会小一点：{'、'.join(f'{usd:.0f}' for usd in every[:4])}{'……' if len(every) > 4 else ''}")
    print(f"  每日亏损上限 {r.daily_loss_limit_usd:g} {SETTLE_TOKEN}")
    if confirm_account is None:
        if ask is None:
            if not sys.stdin.isatty():
                raise ToolError("没有终端可以输入确认。在后台运行时用 --confirm-account 0x… 确认账户。")
            ask = input
        try:
            confirm_account = ask("输入交易账户地址确认（和上面的账户一样）：")
        except EOFError:
            confirm_account = ""
    if confirm_account.strip().lower() != account.lower():
        raise ToolError("输入的地址和 account.address 不一样，没有启动。")
    return key, specs


# ---- the runner ----

class LiveRunner:
    """Wires the feeds, the order sender and the engine; implements the engine's Actions."""

    def __init__(self, cfg: Config, key: AgentKey, specs: dict[str, SymbolSpec], *,
                 ws_options: dict | None = None, out: Callable[[str], None] | None = None) -> None:
        self.cfg = cfg
        self.key = key
        self.account = cfg.account.address
        self.specs = specs
        self.ids = {s: spec.symbol_id for s, spec in specs.items()}
        self.journal = Journal(cfg.live.log_dir, tags={"net": cfg.account.network})
        self.engine = Engine(cfg, specs, self, health=self.health)
        self.ws_options = ws_options or {}
        self.out = out or (lambda text: print(text, flush=True))
        self.http: PopdexHttp | None = None
        self.sender: OrderSender | None = None
        self.bn: BinanceFeed | None = None
        self.pd: PopdexPublicFeed | None = None
        self.stop_requested: asyncio.Event | None = None
        self.feeds_stop: asyncio.Event | None = None
        self.reconcile_event: asyncio.Event | None = None
        self.stop_code: str | None = None
        self.halted = False
        self.flat_at_end: bool | None = None
        self._tasks: set[asyncio.Task] = set()
        self._warned_symbols: set[str] = set()
        self.lag = LoopLag()  # our own stalls, written next to the Binance delay

    # ---- Actions (called by the engine) ----

    def place(self, order: Order) -> None:
        order.seen["loop_lag_ms"] = self.lag.stall_ms()  # was our program stuck when the price came?
        self._spawn(self._send_order(order))

    def close_all(self, symbol: str) -> None:
        self._spawn(self._close_symbol(symbol))

    def reconcile_now(self) -> None:
        if self.reconcile_event is not None:
            self.reconcile_event.set()

    def stop(self, reason: str, halt: bool) -> None:
        if halt:
            self.halted = True
            write_halt(self.cfg, reason)
        self.request_stop(reason)

    def log(self, row: dict) -> None:
        if row.get("type") == "signal":
            row["loop_lag_ms"] = self.lag.stall_ms()
        self.journal.write(row)

    def alert(self, code: str, text: str, **fields: Any) -> None:
        log.warning("⚠️ %s", text)
        self.journal.write({"type": "alert", "code": code, "text": text, **fields})

    # ---- control ----

    def request_stop(self, reason: str) -> None:
        if self.stop_code is None:
            self.stop_code = reason
        if self.stop_requested is not None:
            self.stop_requested.set()

    def health(self) -> str | None:
        """PROMPT 3.4 #5: both feeds heard from within feed_silence_ms, and warmed up after a
        (re)connect; the account channels subscribed."""
        if self.bn is None or self.pd is None:
            return "starting"
        silence_s = self.cfg.strategy.feed_silence_ms / 1000
        warm_ns = self.cfg.strategy.reconnect_warmup_s * 1e9
        now = mono_ns()
        for name, ws in (("binance", self.bn.ws), ("popdex", self.pd.ws)):
            if not ws.connected:
                return f"{name}_down"
            if ws.silence_s() > silence_s:
                return f"{name}_silent"
            if now - ws.connected_since_ns < warm_ns:
                return "warmup"
        if not self.pd.subscribed:
            return "not_subscribed"
        return None

    def _spawn(self, coro) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _guard(self, fn: Callable, *args: Any) -> None:
        """Run an engine call; a bug stops trading (and closes everything) instead of being swallowed."""
        try:
            fn(*args)
        except Exception as exc:
            text = traceback.format_exc()
            log.error("程序内部错误，停止：%s\n%s", exc, text)
            self.journal.write({"type": "alert", "code": "bug", "text": f"{type(exc).__name__}: {exc}",
                                "traceback": text[-3000:]})
            self.engine.stopping = True
            self.request_stop("bug")

    # ---- feed callbacks ----

    def _on_quote(self, q: BinanceQuote) -> None:
        symbol = self.bn.to_popdex.get(q.symbol)
        if symbol is not None:
            self._guard(self.engine.on_quote, symbol, Quote.from_binance(q))

    def _on_book(self, b: PopdexBook) -> None:
        if b.topic == "books5":
            self._guard(self.engine.on_book, b.symbol, Book.from_popdex(b))

    def _on_account(self, kind: str, rows: list) -> None:
        handler = {"order": self.engine.on_order_push, "position": self.engine.on_position_push}.get(kind)
        if handler is not None:
            for row in rows:
                self._guard(handler, row)

    def _on_feed_event(self, feed: str, event: str, fields: dict) -> None:
        self.journal.write({"type": "feed", "feed": feed, "event": event, **fields})
        if event != "reconnect_wait":
            log.info("%s %s %s", feed, event, fields or "")
        if feed == "popdex" and event == "disconnected" and not fields.get("stopping"):
            self._guard(self.engine.on_popdex_down)

    # ---- sending ----

    async def _send_order(self, order: Order) -> None:
        spec = self.specs[order.symbol]
        try:
            result = await self.sender.place(spec.symbol_id, order.oid, order.side, E.IOC, order.limit, order.qty,
                                             reduce_only=order.reduce_only)
        except Exception as exc:  # 429, 403 or a bug, before anything went out
            self._guard(self.engine.on_send_error, order.oid, exc)
            return
        self._guard(self.engine.on_send_result, order.oid, result)
        if result.ok and order.is_entry and result.tx_hash:
            await self._receipt(order.oid, result.tx_hash)

    async def _receipt(self, oid: str, tx: str) -> None:
        """Block, transactionIndex and OrderCreate.succeeded, for the log (weight 2 a poll, an order
        itself is 1). On 2026-12-27 the request budget ran out in the busiest minute, very likely through
        these look-ups, and no entry went out for 58 s. So when a lot is going on, only an order without
        its final push is looked up: that is how we learn that it was never made."""
        for _ in range(RECEIPT_POLLS):
            await asyncio.sleep(RECEIPT_FIRST_S)
            weight, order = self.engine.risk.weight_used or 0, self.engine.orders.get(oid)
            if weight >= self.cfg.risk.max_ip_weight_used:
                return
            if weight >= RECEIPT_BUSY_WEIGHT and (order is None or order.done):
                return
            try:
                receipt = await self.http.rpc("eth_getTransactionReceipt", [tx])
            except (RateLimited, Blocked, *REST_ERRORS):
                return
            if receipt:
                self._guard(self.engine.on_receipt, oid, receipt_info(receipt))
                return

    async def _close_symbol(self, symbol: str) -> None:
        results = await kill(self.sender, [self.ids[symbol]])
        for name, _, result in results:
            if isinstance(result, Exception):
                if isinstance(result, RateLimited):
                    self.engine.risk.note_rate_limited(now_us(), result.retry_after_s)
                self.journal.write({"type": "close_all_sent", "symbol": symbol, "call": name,
                                    "error": f"{type(result).__name__}: {result}"})
            else:
                self.journal.write({"type": "close_all_sent", "symbol": symbol, "call": name, "ok": result.ok,
                                    "tx": result.tx_hash, "error": result.error_message})
                self.engine.risk.note_limits(result.limits)
        await asyncio.sleep(1.0)
        self.reconcile_now()

    # ---- background loops ----

    async def _tick_loop(self) -> None:
        while not self.feeds_stop.is_set():
            await asyncio.sleep(TICK_MS / 1000)
            self._guard(self.engine.tick)

    async def _reconcile_loop(self) -> None:
        last_full = 0.0
        while not self.feeds_stop.is_set():
            try:
                await asyncio.wait_for(self.reconcile_event.wait(), self.cfg.risk.reconcile_s)
            except asyncio.TimeoutError:
                pass
            self.reconcile_event.clear()
            if self.feeds_stop.is_set() or self.engine.frozen:
                return
            full = time.monotonic() - last_full >= self.cfg.risk.reconcile_s
            await self._reconcile_once(with_equity=full)
            if full:
                last_full = time.monotonic()
            await asyncio.sleep(MIN_RECONCILE_GAP_S)

    async def _reconcile_once(self, with_equity: bool = True) -> None:
        """REST positions (weight 5) and, every reconcile_s, the USDT equity from /overview (weight 5)."""
        await self.http.sleep_until_allowed()  # after a 429: wait it out instead of asking again
        try:
            rows = await self.http.rest(f"/api/v1/account/{self.account}/positions") or []
            overview = {}
            if with_equity:
                overview = await self.http.rest(f"/api/v1/account/{self.account}/overview") or {}
        except RateLimited as exc:
            self.engine.risk.note_rate_limited(now_us(), exc.retry_after_s)
            self.alert("rate_limited", f"PopDEX 限流（HTTP 429）：{exc.retry_after_s:.0f} 秒内不发任何请求")
            return
        except Blocked:
            self.alert("blocked", "PopDEX 返回 403（被防火墙拦截）：停止")
            self.request_stop("blocked")
            return
        except REST_ERRORS as exc:
            log.warning("REST 对账失败（下次再试）：%s", exc)
            return
        self.engine.risk.note_limits(self.http.limits)
        positions: dict[str, Decimal] = {}
        for row in rows:
            symbol, qty = row.get("symbol"), signed_position(row)
            if symbol in self.specs:
                positions[symbol] = positions.get(symbol, Decimal(0)) + qty
            elif qty != 0 and symbol not in self._warned_symbols:
                self._warned_symbols.add(symbol)
                self.alert("other_symbol", f"账户在 {symbol} 上有仓位 {qty}，不是本程序交易的品种，程序不会管它")
        self._guard(self.engine.on_reconcile, positions)
        equity = usdt_equity(overview) if isinstance(overview, dict) else None
        if equity is not None:
            self._check_day(equity)

    def _check_day(self, equity: Decimal) -> None:
        day = utc_day(now_us())
        risk = self.engine.risk
        if risk.day != day:
            start = start_equity(self.cfg, day, equity)
            risk.start_day(day, start)
            self.journal.write({"type": "day", "day": day, "start_equity": start, "equity": equity})
        self._guard(self.engine.on_equity, equity)

    async def _gas_loop(self) -> None:
        """PROMPT 3.5: the gas price is refreshed in the background, never on the hot path. Asked
        WARM_CONNECTIONS times at once (weight 1 each), which also keeps that many connections open."""
        while not self.feeds_stop.is_set():
            answers = await asyncio.gather(*(self.http.rpc("eth_gasPrice", []) for _ in range(WARM_CONNECTIONS)),
                                           return_exceptions=True)
            prices = [int(a, 16) for a in answers if isinstance(a, str)]
            if prices:  # else keep the old value
                self.sender.gas_price = max(prices)
            try:
                await asyncio.wait_for(self.feeds_stop.wait(), GAS_REFRESH_S)
                return
            except asyncio.TimeoutError:
                pass

    async def _status_loop(self) -> None:
        while not self.feeds_stop.is_set():
            try:
                await asyncio.wait_for(self.feeds_stop.wait(), STATUS_EVERY_S)
                return
            except asyncio.TimeoutError:
                pass
            s = self.engine.status()
            c = s["counts"]
            lag = self.lag.take_period()
            log.info("状态：行情 %s；准备好的币 %s；%s；仓位 %s；"
                     "今天盈亏 %s USDT；写入额度 %s；权重 %s；%s%s",
                     self.health() or "正常", ready_text(s["ready"]), counts_text(c),
                     s["positions"] or "无", s["day_pnl"], s["write_quota"], s["weight_used"],
                     lag_text(lag), f"；关掉的品种 {s['disabled']}" if s["disabled"] else "")
            self.journal.write({"type": "status", **s, "loop_lag": lag})

    async def _watch_loop(self) -> None:
        """Alerts (PROMPT 7): a feed silent for more than 10 s; the write quota low."""
        down: set[str] = set()
        quota_low = False
        while not self.feeds_stop.is_set():
            try:
                await asyncio.wait_for(self.feeds_stop.wait(), 1.0)
                return
            except asyncio.TimeoutError:
                pass
            for name, ws in (("binance", self.bn.ws), ("popdex", self.pd.ws)):
                silent = ws.silence_s()
                if silent > FEED_DOWN_ALERT_S and name not in down:
                    down.add(name)
                    self.alert("feed_down", f"{name} 行情断了超过 {FEED_DOWN_ALERT_S:g} 秒：不开新仓", feed=name)
                elif name in down and silent <= self.cfg.strategy.feed_silence_ms / 1000:
                    down.discard(name)
                    self.alert("feed_back", f"{name} 行情恢复", feed=name)
            quota = self.engine.risk.write_quota
            low = quota is not None and quota < self.cfg.risk.write_quota_reserve
            if low and not quota_low:
                self.alert("quota_low", f"写入额度只剩 {quota}（低于 {self.cfg.risk.write_quota_reserve}）：只平仓，不开新仓")
            quota_low = low

    async def _stop_after(self, seconds: float) -> None:
        await asyncio.sleep(seconds)
        self.request_stop("duration")

    # ---- setup ----

    async def _order_gas(self) -> None:
        """Try the gas fields of our orders on a noop first; what the chain refuses is not used."""
        problem = await self.sender.try_order_gas()
        price = self.sender.order_gas_price
        self.journal.write({"type": "order_gas", "limit": ORDER_GAS_LIMIT, "price": price, "problem": problem})
        if problem:
            self.alert("order_gas", f"链不接受我们写的 gas 价格（{problem}），每张单改回写 0")
        self.out(f"OK   每张单写的 gas：上限 {ORDER_GAS_LIMIT}，价格 {price}"
                 + ("" if problem else "（刚发了一笔空交易试过，链接受，不收费）"))

    async def _settings(self) -> None:
        """One-way mode and the leverage (PROMPT 4.10), changed only when different, then read back."""
        mode = await self._position_mode()
        if not _one_way(mode):
            await self._setting_tx(f"持仓模式 {mode} → 单向", self.sender.set_position_mode(E.ONEWAY))
            mode = await _read_until(self._position_mode, _one_way)
            if not _one_way(mode):
                raise SetupError(f"持仓模式还是 {mode}，没改成单向")
        want = self.cfg.risk.leverage
        before = {symbol: await self._leverage(symbol) for symbol in self.specs}
        change = [symbol for symbol, have in before.items() if have != want]
        if len(change) > 3:
            self.out(f"有 {len(change)} 个币的杠杆还不是 {want}，正在一个一个改，每个约 1 秒……")
        for symbol in change:
            await self._setting_tx(f"{symbol} 杠杆 {before[symbol]} → {want}",
                                   self.sender.set_leverage(self.ids[symbol], want))
            have = await _read_until(lambda s=symbol: self._leverage(s), lambda value: value == want)
            if have != want:
                raise SetupError(f"{symbol} 杠杆还是 {have}，没改成 {want}")
        self.out(f"OK   单向持仓；杠杆 {want}")

    async def _position_mode(self) -> str:
        data = await self.http.rest(f"/api/v1/account/{self.account}/settings/position-mode") or {}
        return str(data.get("positionMode"))

    async def _leverage(self, symbol: str) -> int | None:
        rows = await self.http.rest(f"/api/v1/account/{self.account}/settings/futures-leverage",
                                    {"symbol": symbol}) or []
        return next((int(Decimal(str(r.get("leverage")))) for r in rows if r.get("symbol") == symbol), None)

    async def _setting_tx(self, what: str, send) -> None:
        result = await send
        if not result.ok:
            raise SetupError(f"{what}：发送失败 {result.error_code} {result.error_message}")
        receipt = await self.sender.receipt(result.tx_hash, timeout_s=6.0, poll_s=0.5)
        if receipt is None:
            raise SetupError(f"{what}：6 秒内没有回执")
        if str(receipt.get("status")) != "0x1":
            raise SetupError(f"{what}：失败（{await self.sender.failure_reason(result.tx_hash)}）")

    # ---- stopping ----

    async def _wait_open_orders(self, timeout_s: float) -> None:
        deadline = time.monotonic() + timeout_s
        while any(st.open_orders for st in self.engine.states.values()) and time.monotonic() < deadline:
            await asyncio.sleep(0.05)

    async def _kill_all(self) -> bool:
        """cancelAllOrders + closeAllPositions for every traded symbol (those we hold first), then
        REST until flat."""
        ids = [self.ids[s] for s in sorted(self.ids, key=lambda s: not self.engine.states[s].busy)]
        for attempt in range(1, KILL_ROUNDS + 1):
            await self.http.sleep_until_allowed()
            try:
                results = await kill(self.sender, ids)
            except Exception as exc:  # pragma: no cover - kill() gathers its own errors
                results = []
                log.error("kill 出错：%s", exc)
            for name, symbol_id, result in results:
                ok = not isinstance(result, Exception) and result.ok
                error = (f"{type(result).__name__}: {result}" if isinstance(result, Exception)
                         else result.error_message)
                self.journal.write({"type": "kill", "round": attempt, "call": name, "symbol_id": symbol_id,
                                    "ok": ok, "error": error})
            try:
                flat, positions, orders = await wait_flat(self.http, self.account, self.ids, timeout_s=5.0)
            except (RateLimited, Blocked, *REST_ERRORS) as exc:
                log.error("kill 后查不到仓位：%s", exc)
                continue
            if flat:
                self.out(f"✅ 已撤单全平，账户在这 {len(self.specs)} 个品种上没有仓位和挂单（第 {attempt} 轮）")
                return True
            self.out(f"第 {attempt} 轮 kill 后还有 {len(positions)} 个仓位、{len(orders)} 个挂单，再来一轮")
        self.out("❌ 没清空！请马上到 PopDEX 网页手动平仓，或者再运行：python3 -m popdex_taker kill")
        return False

    def _install_signals(self) -> None:
        loop = asyncio.get_running_loop()
        signals = [signal.SIGINT, signal.SIGTERM]
        hup = getattr(signal, "SIGHUP", None)
        if hup is not None and signal.getsignal(hup) is not signal.SIG_IGN:  # nohup ignores SIGHUP: keep that
            signals.append(hup)
        for sig in signals:
            try:
                loop.add_signal_handler(sig, self.request_stop, f"signal_{sig.name}")
            except (NotImplementedError, RuntimeError):
                pass

    # ---- main ----

    async def run(self, duration_s: float | None = None, handle_signals: bool = True) -> int:
        """0: stopped by you (Ctrl-C, SIGTERM, --duration) and flat. 1: a risk stop, or not
        flat at the end. 2: did not start (nothing was traded)."""
        self.stop_requested = asyncio.Event()
        self.feeds_stop = asyncio.Event()
        self.reconcile_event = asyncio.Event()
        if handle_signals:
            self._install_signals()
        journal_stop = asyncio.Event()
        journal_task = asyncio.create_task(self.journal.run(journal_stop))
        try:
            async with PopdexHttp(self.cfg.endpoints.popdex_rest, self.cfg.endpoints.popdex_rpc,
                                  use_proxy=self.cfg.endpoints.use_system_proxy) as http:
                self.http = http
                try:
                    return await self._run(duration_s)
                except SetupError as exc:
                    self.out(f"❌ 没有启动：{exc}")
                    self.journal.write({"type": "stop", "code": "setup", "text": str(exc)})
                    return 2
        finally:
            journal_stop.set()
            await journal_task

    async def _run(self, duration_s: float | None) -> int:
        cfg = self.cfg
        self.sender = OrderSender(self.http, self.key, self.account, cfg.endpoints.popdex_chain_id)
        first = next(iter(self.specs.values()))
        sample = E.place_order_call(self.account, "e1x1-1", first.symbol_id, E.order_params(E.BUY, E.IOC),
                                    first.tick_size, first.min_qty)
        gas = await self.sender.prepare({"placeOrder": (E.ORDER_CONTRACT, sample)})
        self.journal.write({"type": "start", "network": cfg.account.network, "account": self.account,
                            "agent": self.key.address, "symbols": list(self.specs), "gas": gas,
                            "strategy": vars(cfg.strategy), "exits": vars(cfg.exits), "risk": vars(cfg.risk)})
        flat, positions, orders = await account_is_flat(self.http, self.account, self.ids)
        if not flat:
            raise SetupError(f"账户在这些品种上还有 {len(positions)} 个仓位、{len(orders)} 个挂单。"
                             "先运行 kill 清空（python3 -m popdex_taker kill），再启动 live。")
        await self._order_gas()
        await self._settings()
        overview = await self.http.rest(f"/api/v1/account/{self.account}/overview") or {}
        equity = usdt_equity(overview)
        if equity is None:
            raise SetupError(f"读不到账户的 {SETTLE_TOKEN} 权益（overview.balances 里没有 {SETTLE_TOKEN}），算不了每日亏损")
        self._check_day(equity)
        self.out(f"今天开始时 {SETTLE_TOKEN} 权益 {self.engine.risk.start_equity}，现在 {equity}，"
                 f"每日亏损上限 {cfg.risk.daily_loss_limit_usd:g} {SETTLE_TOKEN}")
        symbols = list(self.specs)
        self.bn = BinanceFeed(cfg, symbols, self._on_quote, self._on_feed_event, newest_only=True, **self.ws_options)
        pd_options = {"app_ping_interval_s": 0.5, "max_silence_s": 5.0, **self.ws_options}
        self.pd = PopdexPublicFeed(cfg, symbols, ["books5"], self._on_book, None, self._on_feed_event,
                                   wallet=self.account, account_topics=["order", "position"],
                                   on_account=self._on_account, **pd_options)
        loops = [self.bn.run(self.feeds_stop), self.pd.run(self.feeds_stop), self._tick_loop(),
                 self._reconcile_loop(), self._gas_loop(), self._status_loop(), self._watch_loop(),
                 self.lag.run(self.feeds_stop)]
        if duration_s:
            loops.append(self._stop_after(duration_s))
        settle_memory()
        tasks = [asyncio.create_task(c) for c in loops]
        self.out(f"开始运行（{cfg.account.network}）。先收 {cfg.strategy.ratio_min_samples * cfg.strategy.ratio_sample_ms / 1000:g}"
                 " 秒行情算比例，然后才会下单。Ctrl-C 或 kill -TERM <pid> 停止（会先撤单全平）。")
        try:
            await self.stop_requested.wait()
        finally:
            self.engine.stopping = True
            self.out(f"停止中（{self.stop_code}）：不再开仓，撤单、全平……")
            await self._wait_open_orders(1.5)
            self._guard(self.engine.freeze)
            self.engine.frozen = True
            self.flat_at_end = await self._kill_all()
            await asyncio.sleep(0.5)  # the last fill pushes
            self._guard(self.engine.finish)
            self.feeds_stop.set()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            pending = list(self._tasks)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            s = self.engine.status()
            self.journal.write({"type": "stop", "code": self.stop_code, "flat": self.flat_at_end, **s,
                                "loop_lag": self.lag.take_period()})
            c = s["counts"]
            self.out(f"已停止（{self.stop_code}）。{counts_text(c)}；今天盈亏 {s['day_pnl']} {SETTLE_TOKEN}。"
                     f"日志：{self.journal.path(utc_day(now_us()))}")
            if self.halted:
                self.out(f"⛔ 已写入 {halt_path(cfg)}。确认原因后删掉它才能再启动。")
        user_stop = self.stop_code in ("duration",) or str(self.stop_code).startswith("signal_")
        return 0 if self.flat_at_end and user_stop else 1


async def run_live(cfg: Config, key: AgentKey, specs: dict[str, SymbolSpec], duration_s: float | None = None) -> int:
    return await LiveRunner(cfg, key, specs).run(duration_s)
