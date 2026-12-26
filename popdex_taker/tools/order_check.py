"""Order check: a few real orders of the smallest size prove that signing, sending, the account
pushes, the settings and the kill switch work, and time each one. Run it on the server.

    python3 -m popdex_taker --network testnet check [--symbol BTCUSDT] [--yes]

Steps (it stops at the first failure):
  agent     the agent is approved for account.address and not expired
  flat      no position and no open order on the symbol
  prepare   chain id, gas price, gas estimates
  settings  one-way position mode and risk.leverage on the symbol (changed if needed)
  noop      one Order.noop(): time to send, time to receipt
  ioc-miss  IOC buy 2% under the best bid: accepted, nothing filled, ended
  ioc-fill  IOC buy at the best ask + 0.2%: the smallest size and one lot more fill
  close     IOC sell reduce-only: all but that one lot
  dust      close the lot that is left. It is worth less than minNotional, as a small partial fill
            can be, and PopDEX refuses such orders even when they are reduce-only (13005). Tried as
            live does it: reduce-only for the whole position, then closeAllPositions. If neither
            works, a normal buy makes the position big enough to sell, and the check fails
  kill      IOC buy again, then cancelAllOrders + closeAllPositions: time until flat
Cost on mainnet: two tiny round trips (about $20 each) pay taker fees and the spread, a few cents.
The report goes to reports/check_<time>.json; the printed summary is what to paste back.
"""

from __future__ import annotations

import asyncio
import time
import traceback
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from pathlib import Path

from ..chain import encode as E
from ..chain.client import Blocked, PopdexHttp, RateLimited, RestError, RpcError, SendResult
from ..chain.orders import OrderSender, account_is_flat, kill, signed_position
from ..config import Config
from ..feeds.models import AccountOrder
from ..feeds.popdex import PopdexPublicFeed
from ..symbols import SymbolSpec, ceil_to_step, fetch_symbols, floor_to_step
from ..util import dumps, iso_utc, now_us
from .trading import ToolError, agent_problem, confirm, load_agent, ms_text, plain, trading_account, wait_flat

PUSH_WAIT_S = 8.0


class StepFailed(Exception):
    pass


@dataclass
class Step:
    name: str
    ok: bool
    detail: str
    ms: dict = field(default_factory=dict)


class AccountWatch:
    """Collects the account pushes so a step can wait for one order to end."""

    def __init__(self) -> None:
        self.orders: dict[str, list[AccountOrder]] = defaultdict(list)
        self.first_push_ns: dict[str, int] = {}
        self.final_push_ns: dict[str, int] = {}
        self.fills: dict[str, list] = defaultdict(list)
        self.positions: dict[str, Decimal] = {}
        self.position_ns: dict[str, int] = {}
        self._events: dict[str, asyncio.Event] = {}

    def _event(self, client_oid: str) -> asyncio.Event:
        return self._events.setdefault(client_oid, asyncio.Event())

    def on_account(self, kind: str, rows: list) -> None:
        now = time.perf_counter_ns()
        for row in rows:
            if kind == "order":
                self.orders[row.client_oid].append(row)
                self.first_push_ns.setdefault(row.client_oid, now)
                if row.is_final:
                    self.final_push_ns.setdefault(row.client_oid, now)
                    self._event(row.client_oid).set()
            elif kind == "fill":
                self.fills[row.client_oid].append(row)
            elif kind == "position":
                self.positions[row.symbol] = row.signed_qty
                self.position_ns[row.symbol] = now

    async def wait_final(self, client_oid: str, timeout_s: float = PUSH_WAIT_S) -> AccountOrder | None:
        try:
            await asyncio.wait_for(self._event(client_oid).wait(), timeout_s)
        except asyncio.TimeoutError:
            pass
        rows = self.orders.get(client_oid)
        return rows[-1] if rows else None

    def fees(self) -> Decimal:
        return sum((Decimal(f.fee) for rows in self.fills.values() for f in rows if f.fee), Decimal(0))


def smallest_qty(spec: SymbolSpec, price: Decimal) -> Decimal:
    """Smallest size that passes minQty and minNotional at this price, with 5% to spare."""
    by_notional = ceil_to_step(spec.min_notional * Decimal("1.05") / price, spec.lot_size)
    return max(spec.min_qty, by_notional)


def dust_qty(spec: SymbolSpec, price: Decimal) -> Decimal:
    """The smallest quantity, if it is worth less than minNotional at this price; else 0."""
    qty = max(spec.min_qty, spec.lot_size)
    return qty if qty * price < spec.min_notional else Decimal(0)


class OrderCheck:
    def __init__(self, cfg: Config, symbol: str) -> None:
        self.cfg = cfg
        self.symbol = symbol
        self.steps: list[Step] = []
        self.watch = AccountWatch()
        self.key = load_agent(cfg)
        self.account = trading_account(cfg)
        specs = fetch_symbols(cfg.endpoints.popdex_rest, use_proxy=cfg.endpoints.use_system_proxy)
        if symbol not in specs:
            raise ToolError(f"PopDEX 上没有 {symbol}")
        self.spec = specs[symbol]
        self.ids = {symbol: self.spec.symbol_id}
        self.http: PopdexHttp | None = None
        self.sender: OrderSender | None = None
        self.receipts: list[dict] = []
        self.orders_sent = False  # after the first real order, a failure triggers kill
        self.quota_log: list[tuple[str, int]] = []  # write quota after each order

    # -- small helpers --

    def record(self, name: str, ok: bool, detail: str, **ms: float) -> None:
        step = Step(name, ok, detail, {k: round(v, 1) for k, v in ms.items()})
        self.steps.append(step)
        timing = "  ".join(f"{k}={v:.0f}ms" for k, v in step.ms.items())
        print(f"{'OK  ' if ok else 'FAIL'} {name:<9} {detail}  {timing}".rstrip(), flush=True)
        if not ok:
            raise StepFailed(name)

    async def prices(self) -> tuple[Decimal, Decimal]:
        rows = await self.http.rest("/api/v1/market/tickers", {"category": "Futures", "symbol": self.symbol}) or []
        row = next((r for r in rows if r.get("symbol") == self.symbol), None)
        if not row or not row.get("bid1Price") or not row.get("ask1Price"):
            raise StepFailed(f"{self.symbol} 没有买一或卖一价")
        return Decimal(row["bid1Price"]), Decimal(row["ask1Price"])

    async def position(self) -> Decimal:
        rows = await self.http.rest(f"/api/v1/account/{self.account}/positions") or []
        return sum((signed_position(r) for r in rows if r.get("symbol") == self.symbol), Decimal(0))

    @staticmethod
    async def read_until(read, done, timeout_s: float = 3.0, poll_s: float = 0.3):
        """REST can lag a block or two behind the chain and the pushes: read again until
        done(value) or the time is up, then return the last value."""
        deadline = time.monotonic() + timeout_s
        while True:
            value = await read()
            if done(value) or time.monotonic() >= deadline:
                return value
            await asyncio.sleep(poll_s)

    async def position_mode(self) -> str:
        data = await self.http.rest(f"/api/v1/account/{self.account}/settings/position-mode") or {}
        return str(data.get("positionMode"))

    async def leverage(self) -> int | None:
        rows = await self.http.rest(f"/api/v1/account/{self.account}/settings/futures-leverage",
                                    {"symbol": self.symbol}) or []
        return next((int(Decimal(str(r.get("leverage")))) for r in rows if r.get("symbol") == self.symbol), None)

    async def receipt_events(self, result: SendResult) -> str:
        receipt = await self.sender.receipt(result.tx_hash, timeout_s=6.0, poll_s=0.5)
        if receipt is None:
            return "回执：6 秒内没有"
        self.receipts.append({"tx": result.tx_hash, "status": receipt.get("status"),
                              "block": receipt.get("blockNumber")})
        events = E.decode_order_events(receipt)
        parts = [f"{e.name}(succeeded={e.succeeded}, code={e.code}" + (f", {e.status}" if e.status else "") + ")"
                 for e in events]
        if str(receipt.get("status")) != "0x1":
            parts.append(f"失败原因：{await self.sender.failure_reason(result.tx_hash)}")
        return "回执：" + ("; ".join(parts) or f"status={receipt.get('status')}，没有订单事件")

    async def order(self, tag: str, side: int, price: Decimal, qty: Decimal, reduce_only: bool = False
                    ) -> tuple[AccountOrder | None, SendResult, dict]:
        oid = self.sender.client_oid(tag, self.spec.symbol_id)
        t0 = time.perf_counter_ns()
        result = await self.sender.place(self.spec.symbol_id, oid, side, E.IOC, price, qty, reduce_only=reduce_only)
        if not result.ok:
            what = "发送结果不明" if result.uncertain else "发送被拒"
            raise StepFailed(f"{what}：{result.error_code} {result.error_message}")
        final = await self.watch.wait_final(oid)
        ms = {"send": result.elapsed_us / 1000}
        if result.limits.write_quota is not None:
            self.quota_log.append((tag, result.limits.write_quota))
        if oid in self.watch.first_push_ns:
            ms["first_push"] = (self.watch.first_push_ns[oid] - t0) / 1e6
        if oid in self.watch.final_push_ns:
            ms["final_push"] = (self.watch.final_push_ns[oid] - t0) / 1e6
        return final, result, ms

    # -- steps --

    async def run(self, yes: bool) -> None:
        cfg = self.cfg
        info = await self.http.rest(f"/api/v1/account/{cfg.account.main}/agents/{self.key.address}") or {}
        problem = agent_problem(cfg, info)
        self.record("agent", problem is None,
                    problem or f"{self.key.address} 替 {self.account} 下单，到期 {ms_text(info.get('expiresAt'))}")

        flat, positions, orders = await account_is_flat(self.http, self.account, self.ids)
        self.record("flat", flat, "没有仓位和挂单" if flat else
                    f"有 {len(positions)} 个仓位、{len(orders)} 个挂单：先运行 kill 或手动平掉")
        overview = await self.http.rest(f"/api/v1/account/{self.account}/overview") or {}
        equity_before = overview.get("accountEquity")
        print(f"     账户权益 {equity_before}，可用保证金 {overview.get('availableMargin')}", flush=True)

        bid, ask = await self.prices()
        qty = smallest_qty(self.spec, ask)
        miss_price = floor_to_step(bid * Decimal("0.98"), self.spec.tick_size)
        sample = E.place_order_call(self.account, "estimate", self.spec.symbol_id, E.order_params(E.BUY, E.IOC),
                                    miss_price, qty)
        prep = await self.sender.prepare({"placeOrder": (E.ORDER_CONTRACT, sample)})
        self.record("prepare", True, f"chain {prep['chain_id']}，gasPrice {prep['gas_price']}，"
                    f"估算 {prep['gas_estimates']} → gasLimit {prep['gas_limit']}，下单用 {prep['order_gas_limit']}")

        print(f"\n接下来会在 {cfg.account.network.upper()} 用账户 {self.account} 真实下单：{self.symbol} "
              f"每笔约 {plain(qty)}（约 {plain((qty * ask).quantize(Decimal('0.01')))} USD），开平各两次。", flush=True)
        if not yes and not confirm("输入 yes 继续："):
            raise StepFailed("用户取消")

        self.orders_sent = True
        await self.settings()

        quota_before = self.http.limits.write_quota
        t0 = time.perf_counter_ns()
        result = await self.sender.noop()
        if not result.ok:
            self.record("noop", False, f"{result.error_code} {result.error_message}")
        receipt = await self.sender.receipt(result.tx_hash, timeout_s=6.0, poll_s=0.2)
        self.record("noop", receipt is not None and str(receipt.get("status")) == "0x1",
                    f"status={receipt.get('status') if receipt else '无回执'}，"
                    f"写入额度 {quota_before} → {result.limits.write_quota}",
                    send=result.elapsed_us / 1000, receipt=(time.perf_counter_ns() - t0) / 1e6)

        bid, ask = await self.prices()
        price = floor_to_step(bid * Decimal("0.98"), self.spec.tick_size)
        final, result, ms = await self.order("m", E.BUY, price, qty)
        events = await self.receipt_events(result)
        ok = final is not None and final.is_final and Decimal(final.filled_qty) == 0
        self.record("ioc-miss", ok, f"买 {plain(qty)} @ {plain(price)} → "
                    f"{final.status if final else '没有订单推送'}；{events}", **ms)

        bid, ask = await self.prices()
        price = ceil_to_step(ask * Decimal("1.002"), self.spec.tick_size)
        dust = dust_qty(self.spec, ask)
        final, result, ms = await self.order("f", E.BUY, price, qty + dust)
        events = await self.receipt_events(result)
        held = await self.read_until(self.position, lambda q: q > 0)
        ok = final is not None and Decimal(final.filled_qty) > 0 and held > 0
        self.record("ioc-fill", ok, f"买 {plain(qty + dust)} @ {plain(price)} → {final.status if final else '没有订单推送'} "
                    f"成交 {final.filled_qty if final else '?'} 均价 {final.avg_price if final else '?'}，"
                    f"仓位 {plain(held)}；{events}", **ms)

        bid, ask = await self.prices()
        price = floor_to_step(bid * Decimal("0.998"), self.spec.tick_size)
        final, result, ms = await self.order("c", E.SELL, price, held - dust, reduce_only=True)
        events = await self.receipt_events(result)
        held = await self.read_until(self.position, lambda q: q == dust)
        self.record("close", held == dust, f"只减仓卖 @ {plain(price)} → {final.status if final else '没有订单推送'}，"
                    f"仓位 {plain(held)}{'（故意留的，下一步平）' if dust else ''}；{events}", **ms)

        if dust:
            await self.close_dust(dust, qty)

        bid, ask = await self.prices()
        price = ceil_to_step(ask * Decimal("1.002"), self.spec.tick_size)
        final, result, ms = await self.order("k", E.BUY, price, qty)
        if final is None or Decimal(final.filled_qty) == 0:
            self.record("kill", False, "开仓没成交，测不了 kill")
        t0 = time.perf_counter_ns()
        results = await kill(self.sender, [self.spec.symbol_id])
        sent_ms = (time.perf_counter_ns() - t0) / 1e6
        bad = [f"{n}: {r}" for n, _, r in results if isinstance(r, Exception) or not r.ok]
        flat = False
        while not flat and (time.perf_counter_ns() - t0) / 1e9 < 10:
            await asyncio.sleep(0.25)
            flat = await self.position() == 0
        flat_ms = (time.perf_counter_ns() - t0) / 1e6
        push_ms = None
        if self.watch.position_ns.get(self.symbol, 0) > t0 and self.watch.positions.get(self.symbol) == 0:
            push_ms = (self.watch.position_ns[self.symbol] - t0) / 1e6
        timings = {"send_both": sent_ms, "flat_rest": flat_ms}
        if push_ms is not None:
            timings["flat_push"] = push_ms
        self.record("kill", flat and not bad, ("已平" if flat else "10 秒内没平") + (f"；发送问题 {bad}" if bad else ""),
                    **timings)

        flat, positions, orders = await account_is_flat(self.http, self.account, self.ids)
        overview = await self.http.rest(f"/api/v1/account/{self.account}/overview") or {}
        print(f"     结束：{'没有仓位和挂单' if flat else '还有仓位或挂单！'}；账户权益 {equity_before} → "
              f"{overview.get('accountEquity')}；推送里的手续费合计 {plain(self.watch.fees())}", flush=True)

    async def close_dust(self, dust: Decimal, qty: Decimal) -> None:
        """Close a long position worth less than minNotional the way live does; qty is a normal size."""
        def is_flat(position: Decimal) -> bool:
            return position == 0

        async def sell_all(tag: str, held: Decimal) -> tuple[str, dict]:
            bid, _ = await self.prices()
            price = floor_to_step(bid * Decimal("0.998"), self.spec.tick_size)
            final, result, ms = await self.order(tag, E.SELL, price, held, reduce_only=True)
            return f"{final.status if final else '没有订单推送'}；{await self.receipt_events(result)}", ms

        bid, _ = await self.prices()
        text, ms = await sell_all("d", dust)
        story = (f"剩 {plain(dust)}（约 {dust * bid:.2f} USD，低于最小金额 {plain(self.spec.min_notional)}）。"
                 f"只减仓卖出全部 → {text}")
        if is_flat(await self.read_until(self.position, is_flat)):
            self.record("dust", True, f"{story} → 已平。live 能处理", **ms)
            return

        t0 = time.perf_counter_ns()
        results = await kill(self.sender, [self.spec.symbol_id])
        close = next(result for name, _, result in results if name == "closeAllPositions")
        if isinstance(close, Exception):
            text = repr(close)
        else:
            text = await self.receipt_events(close) if close.ok else f"{close.error_code} {close.error_message}"
        story += f" → 没平掉。closeAll → {text}"
        if is_flat(await self.read_until(self.position, is_flat, timeout_s=5.0)):
            self.record("dust", True, f"{story} → 已平。live 能处理", close_all=(time.perf_counter_ns() - t0) / 1e6)
            return

        _, ask = await self.prices()
        await self.order("t", E.BUY, ceil_to_step(ask * Decimal("1.002"), self.spec.tick_size), qty)
        text, _ = await sell_all("u", await self.read_until(self.position, lambda q: q > dust))
        flat = is_flat(await self.read_until(self.position, is_flat))
        self.record("dust", False, f"{story} → 也没平掉。补买 {plain(qty)} 再一起卖出 → {text} → "
                    f"{'已平' if flat else '还有仓位！'}。live 还处理不了这种小仓位：先别开 live，把输出贴给我")

    async def settings(self) -> None:
        def one_way(mode: str) -> bool:
            return mode.lower().replace("-", "").replace("_", "") == "oneway"

        mode = await self.position_mode()
        if not one_way(mode):
            result = await self.sender.set_position_mode(E.ONEWAY)
            if result.ok:
                await self.sender.receipt(result.tx_hash, timeout_s=6.0)
            mode_after = await self.read_until(self.position_mode, one_way)
            self.record("settings", one_way(mode_after),
                        f"持仓模式 {mode} → {mode_after}" + ("" if result.ok else f"（{result.error_message}）"))
        want = self.cfg.risk.leverage
        have = await self.leverage()
        if have != want:
            result = await self.sender.set_leverage(self.spec.symbol_id, want)
            events = await self.receipt_events(result) if result.ok else result.error_message
            have_after = await self.read_until(self.leverage, lambda value: value == want)
            self.record("settings", have_after == want, f"{self.symbol} 杠杆 {have} → {have_after}（要 {want}）；{events}")
        else:
            self.record("settings", True, f"单向持仓，{self.symbol} 杠杆 {have}")

    def report(self) -> dict:
        limits = self.http.limits if self.http else None
        return {
            "time": iso_utc(now_us()),
            "network": self.cfg.account.network,
            "account": self.account,
            "agent": self.key.address,
            "symbol": self.symbol,
            "steps": [asdict(s) for s in self.steps],
            "receipts": self.receipts,
            "gas_limit": self.sender.gas_limit if self.sender else None,
            "limits": asdict(limits) if limits else None,
            "write_quota_after_each_order": self.quota_log,
        }


async def _clean_up(check: OrderCheck) -> None:
    """After a failure with real orders sent: make sure nothing is left open."""
    try:
        flat, _, _ = await account_is_flat(check.http, check.account, check.ids)
        if flat:
            return
        print("账户上还有仓位或挂单，自动 kill……", flush=True)
        await kill(check.sender, [check.spec.symbol_id])
        flat, positions, orders = await wait_flat(check.http, check.account, check.ids, timeout_s=10.0)
        print("✅ 已清空" if flat else f"❌ 还有 {len(positions)} 个仓位、{len(orders)} 个挂单：再运行 kill，"
              "或到 PopDEX 网页手动平仓", flush=True)
    except Exception as exc:  # noqa: BLE001 - report and let the user act
        print(f"❌ 自动 kill 出错：{type(exc).__name__}: {exc}。请运行 kill 或到网页手动平仓。", flush=True)


async def run_check(cfg: Config, symbol: str, yes: bool, out_dir: str = "reports") -> int:
    check = OrderCheck(cfg, symbol)
    stop = asyncio.Event()
    events: list[str] = []
    feed = PopdexPublicFeed(cfg, [], [], wallet=check.account, account_topics=["order", "fill", "position"],
                            on_account=check.watch.on_account,
                            on_event=lambda feed_name, event, fields: events.append(event),
                            app_ping_interval_s=0.5, max_silence_s=5.0)
    feed_task = asyncio.create_task(feed.run(stop))
    code = 1
    try:
        async with PopdexHttp(cfg.endpoints.popdex_rest, cfg.endpoints.popdex_rpc,
                              use_proxy=cfg.endpoints.use_system_proxy) as http:
            check.http = http
            check.sender = OrderSender(http, check.key, check.account, cfg.endpoints.popdex_chain_id)
            for _ in range(100):  # up to 10 s for the account channels
                if feed.subscribed:
                    break
                await asyncio.sleep(0.1)
            print(f"账户推送：{'已订阅' if feed.subscribed else '10 秒内没订阅上（继续，但推送时间会缺）'}", flush=True)
            try:
                await check.run(yes)
                code = 0
                print("\n全部通过。", flush=True)
            except StepFailed as exc:
                print(f"\n停在这一步：{exc}。没有继续下单。", flush=True)
            except (RateLimited, Blocked) as exc:
                print(f"\n被 PopDEX 限流或拦截，已停止：{exc}", flush=True)
            except (RestError, RpcError, OSError) as exc:
                print(f"\n出错，已停止：{type(exc).__name__}: {exc}", flush=True)
            except Exception as exc:  # noqa: BLE001 - a bug: show it, then still clean up below
                traceback.print_exc()
                print(f"\n程序出错，已停止：{type(exc).__name__}: {exc}", flush=True)
            finally:
                if code != 0 and check.orders_sent:
                    await _clean_up(check)
                report = check.report()
                report["feed_events"] = events[-50:]
                path = Path(out_dir) / f"check_{time.strftime('%Y%m%d_%H%M%S', time.gmtime())}.json"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(dumps(report), encoding="utf-8")
                print(f"报告文件：{path}", flush=True)
    finally:
        stop.set()
        feed_task.cancel()
        await asyncio.gather(feed_task, return_exceptions=True)
    return code
