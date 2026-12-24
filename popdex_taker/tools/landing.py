"""landing: where does a transaction sent at a signal land? On the mainnet, without trading.

At a would-be entry (the live strategy's signal and its market-data filters) a noop is sent
instead of the order (no order, no position, no fee) and its receipt is read:

  block  the block after the send it went into: 1 = the first block made after sending
  k      its block − the newest block we had seen when sending, counting the blocks made
         since that one came: the backtest's k

    python3 -m popdex_taker --network mainnet landing [--duration S] [--symbols A,B] [--yes]
    python3 -m popdex_taker --network mainnet landing --report [--date YYYY-MM-DD]

A noop is the lightest transaction there is: if noops land late, orders will not land
sooner. One noop right at the start checks the agent and the account (it does not count).
Only noops are sent: one per symbol a second at most (BUSY_S), MAX_PER_MIN a minute and
--max-sends in all. It stops on HTTP 429 or 403, on a rejected noop, and when the IP weight
passes WEIGHT_STOP. The rows go to logs/landing_<network>_YYYY-MM-DD.jsonl: one per noop, and
at most one a second for the same reason not to send one. The summary is printed at the end,
and by --report.
"""

from __future__ import annotations

import asyncio
import logging
import math
import signal
import traceback
from collections import deque
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable

import aiohttp

from ..chain.client import Blocked, PopdexHttp, RateLimited, RestError, RpcError
from ..chain.encode import BUY, SELL
from ..chain.orders import OrderSender
from ..chain.signer import AgentKey
from ..config import Config
from ..feeds.binance import BinanceFeed
from ..feeds.models import BinanceQuote, PopdexBook
from ..feeds.popdex import PopdexPublicFeed
from ..journal import Journal, read_journal, utc_day
from ..loop_lag import LoopLag
from ..strategy.engine import TICK_MS
from ..strategy.market import Market
from ..strategy.signal import BP, Book, Quote, find_signal, market_block
from ..symbols import SymbolSpec, fetch_symbols
from ..util import mono_ns, now_us
from .report import BLOCK_MS_FALLBACK, block_interval_ms, counts, histogram, landing, spread, spread_text
from .trading import ToolError, agent_info_sync, agent_problem, confirm, load_agent, ms_text, trading_account

log = logging.getLogger("landing")

BUSY_S = 1.0  # after a noop, that symbol's signals wait this long
SKIP_LOG_S = 1.0  # at most one row in this time for the same reason not to send
MAX_PER_MIN = 20  # noops a minute, all symbols together
MAX_SENDS = 500
RECEIPT_FIRST_S = 0.3
RECEIPT_POLL_S = 0.3
RECEIPT_POLLS = 6  # eth_getTransactionReceipt has weight 2
WEIGHT_STOP = 900  # of 1,200 a minute per IP
STATUS_EVERY_S = 600.0
KEEP_BLOCKS = 5000  # block -> time it was made, from the books (about 9 minutes)
STOP_WAIT_S = 3.0  # at the end, receipts still being read get this long
NET_ERRORS = (RestError, RpcError, aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError)


def landing_preflight(cfg: Config, symbols: list[str], yes: bool, max_sends: int = MAX_SENDS,
                      ask: Callable[[str], bool] = confirm) -> tuple[AgentKey, dict[str, SymbolSpec]]:
    """The agent and the symbols, then what will happen; nothing is sent before 'yes'."""
    account = trading_account(cfg)
    key = load_agent(cfg)
    info = agent_info_sync(cfg, key.address)
    problem = agent_problem(cfg, info)
    if problem:
        raise ToolError(f"代理 {key.address} 现在不能用：{problem}")
    specs_all = fetch_symbols(cfg.endpoints.popdex_rest, use_proxy=cfg.endpoints.use_system_proxy)
    missing = [s for s in symbols if s not in specs_all]
    if missing:
        raise ToolError(f"PopDEX 上没有这些品种：{missing}")
    s = cfg.strategy
    print(f"\n落块测试（{cfg.account.network.upper()}）：账户 {account}（代理 {key.address}，到期 "
          f"{ms_text(info.get('expiresAt'))}）")
    print(f"  品种 {', '.join(symbols)}；门槛 {s.entry_margin_bp:g} bp；出信号时发一笔空交易"
          "（noop：不下单、不动仓位、不收手续费），不下任何订单")
    print(f"  开头先发 1 笔检查账户；之后每个品种每秒最多 1 笔，每分钟最多 {MAX_PER_MIN} 笔，一共最多 {max_sends} 笔")
    if not yes and not ask("输入 yes 开始："):
        raise ToolError("已取消，什么都没发")
    return key, {sym: specs_all[sym] for sym in symbols}


def shot_landing(row: dict, block_ms: float) -> dict | None:
    """nth and k of one noop (report.landing, from the newest block seen at the send); the
    exact time of its block when a book of that block came."""
    land = landing({"block": row.get("block"), "sent_us": row.get("sent_us")}, {"pd": row.get("head")}, None,
                   block_ms)
    if land is not None and row.get("block_ts"):
        land_ms = row["block_ts"] - row["sent_us"] / 1000
        land.update(land_ms=round(land_ms, 1), nth=math.ceil(land_ms / block_ms))
    return land


def summarize(rows: list[dict]) -> dict:
    signals = [r for r in rows if r.get("type") == "landing"]
    shots = [r for r in signals if r.get("decision") == "sent"]
    block_ms = block_interval_ms([{"pd": r["head"]} for r in rows if isinstance(r.get("head"), dict)])
    results = []
    for r in shots:
        land = shot_landing(r, block_ms or BLOCK_MS_FALLBACK)
        if land is not None:
            results.append((r, land))
    lags = [r["loop_lag"] for r in rows if r.get("type") in ("status", "stop") and isinstance(r.get("loop_lag"), dict)]
    bns = [r["bn"] for r in shots if isinstance(r.get("bn"), dict) and r["bn"].get("E") and r["bn"].get("recv_us")]
    per_symbol = {}
    for sym in sorted({r.get("symbol") for r in shots}):
        per_symbol[sym] = {"sent": sum(1 for r in shots if r.get("symbol") == sym),
                           "k": histogram(land["k"] for r, land in results if r.get("symbol") == sym)}
    return {
        "signals": len(signals),
        "decisions": counts(r.get("decision") for r in signals),
        "sent": len(shots),
        "accepted": sum(1 for r in shots if r.get("ok")),
        "landed": len(results),
        "errors": counts(r.get("error") for r in shots if r.get("error")),
        "failed_receipts": sum(1 for r in shots if r.get("status") not in (None, "0x1")),
        "block_ms": block_ms,
        "nth": histogram(land["nth"] for _, land in results),
        "k": histogram(land["k"] for _, land in results),
        "rough": sum(1 for _, land in results if land["rough"]),
        "land_ms": spread(land["land_ms"] for _, land in results),
        "rpc_ms": spread(r.get("rpc_ms") for r in shots),
        "binance_to_us_ms": spread(b["recv_us"] / 1000 - b["E"] for b in bns),
        "loop_lag_at_signal_ms": spread(r.get("loop_lag_ms") for r in shots),
        "loop_lag": {"n": sum(x.get("n", 0) for x in lags), "over_10ms": sum(x.get("over_10ms", 0) for x in lags),
                     "over_50ms": sum(x.get("over_50ms", 0) for x in lags),
                     "max_ms": max(x.get("max_ms", 0) for x in lags)} if lags else None,
        "per_symbol": per_symbol,
        "stops": [r.get("code") for r in rows if r.get("type") == "stop"],
    }


def format_summary(rep: dict, network: str, day: str) -> str:
    sp = spread_text
    lag = rep["loop_lag"]
    lag_text = (f"整段 ≥10 ms {lag['over_10ms']} 次、≥50 ms {lag['over_50ms']} 次，最长 {lag['max_ms']:g} ms"
                if lag else "整段 —")
    interval = (f"区块间隔 {rep['block_ms']:g} ms" if rep["block_ms"]
                else f"区块间隔估不出，按 {BLOCK_MS_FALLBACK:g} ms 算")
    rough = f"；其中 {rep['rough']} 笔估得粗" if rep["rough"] else ""
    skipped = {k: n for k, n in rep["decisions"].items() if k != "sent"}
    problems = (f"；出错 {rep['errors']}" if rep["errors"] else "") + \
               (f"；回执不是成功 {rep['failed_receipts']} 笔" if rep["failed_receipts"] else "")
    lines = [
        f"== 落块测试 {day}（UTC，{network}）==",
        f"信号 {rep['signals']}：发空交易 {rep['sent']}；没发的原因 {skipped or '—'}",
        f"空交易：被接受 {rep['accepted']}，算出落块 {rep['landed']}{problems}",
        f"发出后第几块（1 = 发出后的第一个块）：{rep['nth'] or '—'}",
        f"k（落块 − 发出时见到的最新块，就是回测里的 k）：{rep['k'] or '—'}（{interval}{rough}）",
        f"发出到落块 {sp(rep['land_ms'], ' ms')}",
        f"RPC 返回 {sp(rep['rpc_ms'], ' ms')}",
        f"币安到我们（收到−E）{sp(rep['binance_to_us_ms'], ' ms')}",
        f"程序卡顿：信号时 {sp(rep['loop_lag_at_signal_ms'], ' ms')}；{lag_text}",
    ]
    for sym, s in rep["per_symbol"].items():
        lines.append(f"  {sym:<10} 发 {s['sent']}，k {s['k'] or '—'}")
    if rep["stops"]:
        lines.append(f"停止：{'、'.join(str(c) for c in rep['stops'])}")
    return "\n".join(lines)


def landing_log(log_dir: str | Path, network: str, day: str | None = None) -> tuple[Path, list[dict]]:
    day = day or utc_day(now_us())
    path = Path(log_dir) / f"landing_{network}_{day}.jsonl"
    if not path.exists():
        raise FileNotFoundError(f"没有这一天的落块测试日志：{path}")
    return path, list(read_journal(path))


class LandingProbe:
    """The live strategy's entry signals (without positions and risk limits: a noop cannot
    lose money), with a noop where live would send its entry order."""

    def __init__(self, cfg: Config, key: AgentKey, specs: dict[str, SymbolSpec], *, max_sends: int = MAX_SENDS,
                 ws_options: dict | None = None, out: Callable[[str], None] | None = None) -> None:
        self.cfg = cfg
        self.key = key
        self.account = cfg.account.address
        self.specs = specs
        self.max_sends = max_sends
        self.ws_options = ws_options or {}
        self.out = out or (lambda text: print(text, flush=True))
        self.market = Market(cfg.strategy, specs)
        self.margin = {sym: Decimal(str(cfg.strategy.entry_margin_for(sym))) * BP for sym in specs}
        self.skip_logged: dict[tuple, int] = {}  # (symbol, side, reason) -> mono ns of its last row
        self.head: Book | None = None  # the book of the newest block seen, on any symbol
        self.block_ts: dict[int, int] = {}  # block -> when it was made (ms), from the books
        self.busy_until: dict[str, int] = {}  # symbol -> mono ns
        self.recent: deque[int] = deque()  # mono ns of the noops of the last minute
        self.sent = 0
        self.rows: list[dict] = []  # everything written to the log, for the summary
        self.journal = Journal(cfg.live.log_dir, prefix=f"landing_{cfg.account.network}",
                               tags={"net": cfg.account.network})
        self.lag = LoopLag()
        self.http: PopdexHttp | None = None
        self.sender: OrderSender | None = None
        self.bn: BinanceFeed | None = None
        self.pd: PopdexPublicFeed | None = None
        self.stop_requested: asyncio.Event | None = None
        self.feeds_stop: asyncio.Event | None = None
        self.stop_code: str | None = None
        self._tasks: set[asyncio.Task] = set()

    # ---- the log ----

    def write(self, row: dict) -> None:
        self.journal.write(row)
        self.rows.append(row)

    def _head_point(self) -> dict | None:
        h = self.head
        return {"block": h.block, "ts": h.engine_ts, "recv_us": h.recv_us} if h is not None else None

    # ---- control ----

    def request_stop(self, reason: str) -> None:
        if self.stop_code is None:
            self.stop_code = reason
        if self.stop_requested is not None:
            self.stop_requested.set()

    def health(self) -> str | None:
        """As live (PROMPT 3.4 #5): both feeds heard from lately, warmed up after a (re)connect."""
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

    def _not_now(self, symbol: str) -> str | None:
        """Why no noop now: the feeds (as live), this symbol had one a moment ago, or the limits."""
        if self.stop_code is not None:
            return "stopping"
        why = self.health()
        if why:
            return why
        now = mono_ns()
        if now < self.busy_until.get(symbol, 0):
            return "busy"
        while self.recent and now - self.recent[0] > 60_000_000_000:
            self.recent.popleft()
        if len(self.recent) >= MAX_PER_MIN:
            return "per_minute"
        if self.sent >= self.max_sends:
            return "max_sends"
        return None

    def _spawn(self, coro) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # ---- market data ----

    def _on_quote(self, q: BinanceQuote) -> None:
        symbol = self.bn.to_popdex.get(q.symbol)
        if symbol is None:
            return
        quote, last = Quote.from_binance(q), self.market.quotes.get(symbol)
        self.market.quotes[symbol] = quote
        if last is None or quote.bid != last.bid or quote.ask != last.ask:
            self._look(symbol)

    def _look(self, symbol: str) -> None:
        """engine.look without positions and risk limits: a signal that passes the market-data
        filters gets a noop."""
        book, quote = self.market.books.get(symbol), self.market.quotes.get(symbol)
        fair = self.market.fair(symbol, now_us())
        if book is None or fair is None:
            return
        spec = self.specs[symbol]
        for side in (SELL, BUY):
            sig = find_signal(side, book, fair.mid, self.margin[symbol], spec.tick_size)
            if sig is None:
                continue
            why = (market_block(quote, book, sig, self.cfg.strategy.max_feed_lag_ms, spec.min_notional)
                   or self._not_now(symbol))
            if why == "busy" or (why is not None and self._just_logged(symbol, side, why)):
                return
            row = {"type": "landing", "symbol": symbol, "side": "sell" if side == SELL else "buy",
                   "edge_bp": sig.edge_bp, "take_usd": sig.take_usd, "decision": why or "sent",
                   "bn": {"T": quote.T, "E": quote.E, "recv_us": quote.recv_us},
                   "pd": {"block": book.block, "ts": book.engine_ts, "recv_us": book.recv_us},
                   "head": self._head_point() or {"block": book.block, "ts": book.engine_ts, "recv_us": book.recv_us},
                   "loop_lag_ms": self.lag.stall_ms()}
            if why is None:
                self._count_send(symbol)  # now, so the next signal sees it even before this task runs
                self._spawn(self._shoot(quote, row))
            else:
                self.write(row)
            return

    def _just_logged(self, symbol: str, side: int, why: str) -> bool:
        key, now = (symbol, side, why), mono_ns()
        if now - self.skip_logged.get(key, -10**18) < SKIP_LOG_S * 1e9:
            return True
        self.skip_logged[key] = now
        return False

    def _count_send(self, symbol: str) -> None:
        now = mono_ns()
        self.busy_until[symbol] = now + int(BUSY_S * 1e9)
        self.recent.append(now)
        self.sent += 1

    def _on_book(self, b: PopdexBook) -> None:
        if b.topic != "books5" or b.symbol not in self.specs:
            return
        book = Book.from_popdex(b)
        self.market.books[b.symbol] = book
        if book.block is not None:
            if book.engine_ts is not None:
                self.block_ts[book.block] = book.engine_ts
                if len(self.block_ts) > KEEP_BLOCKS:
                    self.block_ts.pop(next(iter(self.block_ts)))
            if self.head is None or book.block > self.head.block:
                self.head = book
        self._look(b.symbol)

    def _on_feed_event(self, feed: str, event: str, fields: dict) -> None:
        self.journal.write({"type": "feed", "feed": feed, "event": event, **fields})
        if event != "reconnect_wait":
            log.info("%s %s %s", feed, event, fields or "")

    # ---- sending ----

    async def _shoot(self, quote: Quote, row: dict) -> None:
        try:
            result = await self.sender.noop()
            row.update(sent_us=result.sent_us, rpc_ms=round(result.elapsed_us / 1000, 1), tx=result.tx_hash,
                       ok=result.ok, send_after_bn_us=result.sent_us - quote.recv_us)
            if not result.ok:
                row["error"] = f"{'结果不明' if result.uncertain else '被拒'}：{result.error_code} {result.error_message}"
            if result.ok or (result.uncertain and result.tx_hash):
                receipt = await self._receipt(result.tx_hash)
                if receipt:
                    block = _hex(receipt.get("blockNumber"))
                    row.update(block=block, status=receipt.get("status"), block_ts=self.block_ts.get(block))
            if not result.ok and not result.uncertain:
                self.request_stop("noop_rejected")
            used = self.http.limits.weight_used
            if used is not None and used > WEIGHT_STOP:
                self.request_stop("ip_weight")
        except RateLimited as exc:
            row["error"] = f"HTTP 429: {exc}"
            self.request_stop("rate_limited")
        except Blocked as exc:
            row["error"] = f"HTTP 403: {exc}"
            self.request_stop("blocked")
        except Exception as exc:  # a bug: stop instead of measuring wrong
            row["error"] = f"{type(exc).__name__}: {exc}"
            log.error("程序内部错误，停止：%s\n%s", exc, traceback.format_exc())
            self.request_stop("bug")
        finally:
            self.write(row)
            if self.sent >= self.max_sends:
                self.request_stop("max_sends")

    async def _receipt(self, tx: str) -> dict | None:
        await asyncio.sleep(RECEIPT_FIRST_S)
        for _ in range(RECEIPT_POLLS):
            used = self.http.limits.weight_used
            if used is not None and used >= WEIGHT_STOP:
                return None
            try:
                receipt = await self.http.rpc("eth_getTransactionReceipt", [tx])
            except NET_ERRORS:
                receipt = None
            if receipt:
                return receipt
            await asyncio.sleep(RECEIPT_POLL_S)
        return None

    async def _check(self) -> bool:
        """One noop before anything else: is the agent allowed to send for the account?"""
        result = await self.sender.noop()
        row = {"type": "check", "sent_us": result.sent_us, "rpc_ms": round(result.elapsed_us / 1000, 1),
               "ok": result.ok, "tx": result.tx_hash}
        if not result.ok:
            row["error"] = f"{result.error_code} {result.error_message}"
            self.write(row)
            self.out(f"❌ 开头检查的空交易{'结果不明' if result.uncertain else '被拒'}：{row['error']}")
            if "account not found" in str(result.error_message).lower():
                self.out("   PopDEX 账户要等第一笔入金到账才会建立：先给这个账户转一点钱（docs/LIVE.md 第 4 步）")
            return False
        receipt = await self._receipt(result.tx_hash)
        row.update(block=_hex((receipt or {}).get("blockNumber")), status=(receipt or {}).get("status"))
        self.write(row)
        if receipt is None:
            self.out(f"❌ 开头检查的空交易被接受了（{row['rpc_ms']:.0f} ms），但 2 秒内读不到回执，先不跑")
            return False
        if row["status"] != "0x1":
            reason = await self.sender.failure_reason(result.tx_hash)
            self.out(f"❌ 开头检查的空交易执行失败（status {row['status']}）：{reason}")
            return False
        self.out(f"✅ 开头检查：空交易被接受（{row['rpc_ms']:.0f} ms），落在区块 {row['block']}")
        return True

    # ---- background loops ----

    async def _tick_loop(self) -> None:
        """The fair prices' samples, every 50 ms as live."""
        while not self.feeds_stop.is_set():
            await asyncio.sleep(TICK_MS / 1000)
            self.market.sample(now_us())

    async def _status_loop(self) -> None:
        while not self.feeds_stop.is_set():
            try:
                await asyncio.wait_for(self.feeds_stop.wait(), STATUS_EVERY_S)
                return
            except asyncio.TimeoutError:
                pass
            lag = self.lag.take_period()
            self.write({"type": "status", "sent": self.sent, "head": self._head_point(), "loop_lag": lag})
            rep = summarize(self.rows)
            log.info("状态：行情 %s；信号 %d，发空交易 %d，算出落块 %d；第几块 %s；k %s；程序卡顿 ≥10 ms %d 次（最长 %s ms）",
                     self.health() or "正常", rep["signals"], rep["sent"], rep["landed"], rep["nth"] or "—",
                     rep["k"] or "—", lag["over_10ms"], lag["max_ms"])

    async def _stop_after(self, seconds: float) -> None:
        await asyncio.sleep(seconds)
        self.request_stop("duration")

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
        """0: stopped by you, --duration or --max-sends. 1: stopped by a problem (429, 403, a
        rejected noop, the IP weight, a bug). 2: did not start (nothing but the check was sent)."""
        self.stop_requested = asyncio.Event()
        self.feeds_stop = asyncio.Event()
        if handle_signals:
            self._install_signals()
        journal_stop = asyncio.Event()
        journal_task = asyncio.create_task(self.journal.run(journal_stop))
        try:
            async with PopdexHttp(self.cfg.endpoints.popdex_rest, self.cfg.endpoints.popdex_rpc,
                                  use_proxy=self.cfg.endpoints.use_system_proxy) as http:
                self.http = http
                self.sender = OrderSender(http, self.key, self.account, self.cfg.endpoints.popdex_chain_id)
                return await self._run(duration_s)
        except (RateLimited, Blocked) as exc:
            self.out(f"❌ 被 PopDEX 限流或拦截，已停止：{exc}")
            return 1
        finally:
            journal_stop.set()
            await journal_task

    async def _run(self, duration_s: float | None) -> int:
        cfg = self.cfg
        gas = await self.sender.prepare()
        self.write({"type": "start", "network": cfg.account.network, "account": self.account,
                    "agent": self.key.address, "symbols": list(self.specs), "gas": gas,
                    "strategy": vars(cfg.strategy), "max_sends": self.max_sends})
        if not await self._check():
            self.write({"type": "stop", "code": "check_failed"})
            return 2
        symbols = list(self.specs)
        self.bn = BinanceFeed(cfg, symbols, self._on_quote, self._on_feed_event, **self.ws_options)
        pd_options = {"app_ping_interval_s": 0.5, "max_silence_s": 5.0, **self.ws_options}
        self.pd = PopdexPublicFeed(cfg, symbols, ["books5"], self._on_book, None, self._on_feed_event, **pd_options)
        loops = [self.bn.run(self.feeds_stop), self.pd.run(self.feeds_stop), self._tick_loop(),
                 self._status_loop(), self.lag.run(self.feeds_stop)]
        if duration_s:
            loops.append(self._stop_after(duration_s))
        tasks = [asyncio.create_task(c) for c in loops]
        warmup = cfg.strategy.ratio_min_samples * cfg.strategy.ratio_sample_ms / 1000
        self.out(f"开始运行（{cfg.account.network}）：先收 {warmup:g} 秒行情算比例，然后出信号就发空交易。"
                 f"每 {STATUS_EVERY_S / 60:g} 分钟一行状态；Ctrl-C 或 kill -TERM <pid> 停止。")
        try:
            await self.stop_requested.wait()
        finally:
            pending = list(self._tasks)
            if pending:  # let the receipts being read come in
                await asyncio.wait(pending, timeout=STOP_WAIT_S)
            self.feeds_stop.set()
            for task in tasks + list(self._tasks):
                task.cancel()
            await asyncio.gather(*tasks, *self._tasks, return_exceptions=True)
            self.write({"type": "stop", "code": self.stop_code, "sent": self.sent, "head": self._head_point(),
                        "loop_lag": self.lag.take_period()})
            day = utc_day(now_us())
            self.out("\n" + format_summary(summarize(self.rows), cfg.account.network, day))
            self.out(f"日志：{self.journal.path(day)}（中途或之后再看：landing --report）")
        user_stop = self.stop_code in ("duration", "max_sends") or str(self.stop_code).startswith("signal_")
        return 0 if user_stop else 1


def _hex(value: Any) -> int | None:
    try:
        return int(str(value), 16)
    except (TypeError, ValueError):
        return None


async def run_landing(cfg: Config, key: AgentKey, specs: dict[str, SymbolSpec], duration_s: float | None = None,
                      max_sends: int = MAX_SENDS) -> int:
    return await LandingProbe(cfg, key, specs, max_sends=max_sends).run(duration_s)
