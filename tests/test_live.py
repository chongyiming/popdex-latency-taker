"""live mode end to end against the fake Binance and the fake PopDEX (127.0.0.1 only):
start-up gates, one full trade, the stop with cancelAll + closeAll, the daily loss HALT
(counted in USDT, one start-of-day file per network), and the report per network."""

import asyncio
import contextlib
import io
import json
import tempfile
import time
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock
from pathlib import Path

from popdex_taker.chain import encode as E
from popdex_taker.chain.signer import AgentKey
from popdex_taker.config import apply_network, load_config
from popdex_taker.journal import Journal, read_journal, utc_day
from popdex_taker.modes.live import (LiveRunner, halt_path, lag_text, preflight, ready_text, start_equity,
                                      usdt_equity, write_halt)
from popdex_taker.symbols import parse_symbols
from popdex_taker.tools.report import build_report, format_report, report_for_day
from popdex_taker.tools.trading import ToolError
from popdex_taker.util import dumps
from tests.fake_binance import FakeBinance
from tests.fake_popdex import SYMBOLS, FakePopdex

try:
    import coincurve  # the agent signs; not installed on Python 3.14
except ImportError:
    coincurve = None


async def wait_until(check, timeout_s: float, what: str) -> None:
    deadline = time.monotonic() + timeout_s
    while not check():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        await asyncio.sleep(0.02)


class PreflightTest(unittest.TestCase):
    """The gates that need no exchange."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = load_config(None)
        self.cfg.live.enabled = True
        self.cfg.live.state_dir = str(Path(self.tmp.name) / "state")
        self.cfg.risk.daily_loss_limit_usd = 50.0

    def tearDown(self):
        self.tmp.cleanup()

    def refused(self, live_flag=True) -> str:
        with self.assertRaises(ToolError) as ctx, contextlib.redirect_stdout(io.StringIO()):
            preflight(self.cfg, live_flag, "0x" + "ab" * 20)
        return str(ctx.exception)

    def test_gates(self):
        self.assertIn("--live", self.refused(live_flag=False))
        write_halt(self.cfg, "daily_loss")
        self.assertIn("HALT", self.refused())
        halt_path(self.cfg).unlink()
        self.cfg.live.enabled = False
        self.assertIn("live.enabled", self.refused())


class StatusLineTest(unittest.TestCase):
    def test_stalls(self):
        lag = {"n": 5700, "max_ms": 8.1, "over_10ms": 0, "over_50ms": 0, "busy_10ms": 0}
        self.assertEqual(lag_text(lag), "程序卡顿 ≥10 ms 0 次（最长 8.1 ms）")
        lag.update(max_ms=14.2, over_10ms=3, busy_10ms=1)
        self.assertEqual(lag_text(lag), "程序卡顿 ≥10 ms 3 次（最长 14.2 ms；1 次是程序在忙，2 次是机器没按时叫醒）")

    def test_coins_that_are_ready(self):
        self.assertEqual(ready_text({"BTCUSDT": True, "ETHUSDT": True}), "2/2")
        self.assertEqual(ready_text({"BTCUSDT": True, "ETHUSDT": False}), "1/2（还差 ETHUSDT）")


class ReceiptTest(unittest.TestCase):
    """The look-ups for the log leave the request budget to the orders."""

    def polls(self, weight_used, done: bool) -> int:
        """How often a receipt that never comes is asked for."""
        rpc = mock.AsyncMock(return_value=None)
        engine = SimpleNamespace(risk=SimpleNamespace(weight_used=weight_used), orders={"e1": SimpleNamespace(done=done)})
        runner = SimpleNamespace(cfg=load_config(None), http=SimpleNamespace(rpc=rpc), engine=engine)
        with mock.patch("popdex_taker.modes.live.RECEIPT_FIRST_S", 0):
            asyncio.run(LiveRunner._receipt(runner, "e1", "0x1"))
        return rpc.await_count

    def test_fewer_look_ups_when_busy(self):
        self.assertEqual(self.polls(None, done=True), 4)
        self.assertEqual(self.polls(299, done=True), 4)
        self.assertEqual(self.polls(300, done=True), 0)  # its push has told us what we need
        self.assertEqual(self.polls(300, done=False), 4)  # no push: it may never have been made
        self.assertEqual(self.polls(900, done=False), 0)  # what is left is for getting out


class DayEquityTest(unittest.TestCase):
    """The daily loss counts USDT, with one start-of-day file per network."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = load_config(None)
        self.cfg.live.state_dir = str(Path(self.tmp.name) / "state")

    def tearDown(self):
        self.tmp.cleanup()

    def test_usdt_equity_is_read_not_the_usd_equity(self):
        overview = {"accountEquity": "499.72", "balances": [
            {"token": "BTC", "equity": "0.1"}, {"token": "USDT", "equity": "499.97675", "usdExchangeRate": "0.9994"}]}
        self.assertEqual(usdt_equity(overview), Decimal("499.97675"))
        self.assertIsNone(usdt_equity({"accountEquity": "499.72"}))
        self.assertIsNone(usdt_equity(None))

    def test_start_equity_is_kept_per_network(self):
        day = "2026-12-21"
        state = Path(self.cfg.live.state_dir)
        state.mkdir(parents=True)
        (state / f"day_{day}.json").write_text(json.dumps({"day": day, "start_equity": "499.65"}))  # old file, USD
        self.cfg.account.network = "testnet"
        self.assertEqual(start_equity(self.cfg, day, Decimal("499.98")), Decimal("499.98"))
        self.assertEqual(start_equity(self.cfg, day, Decimal("480")), Decimal("499.98"))  # a restart keeps it
        self.cfg.account.network = "mainnet"
        self.assertEqual(start_equity(self.cfg, day, Decimal("1000")), Decimal("1000"))
        saved = json.loads((state / f"day_testnet_{day}.json").read_text())
        self.assertEqual((saved["network"], saved["token"], saved["start_equity"]), ("testnet", "USDT", "499.98"))


class ReportNetworkTest(unittest.TestCase):
    """report counts only the rows of the configured network."""

    def test_rows_of_the_other_network_are_left_out(self):
        t = 1797820000000000
        day = utc_day(t)
        with tempfile.TemporaryDirectory() as tmp:
            old = {"type": "signal", "symbol": "ETHUSDT", "decision": "lag", "t": t}  # written before the tag
            (Path(tmp) / f"live_{day}.jsonl").write_text(json.dumps(old) + "\n")
            for net in ("testnet", "mainnet", "mainnet"):
                journal = Journal(tmp, tags={"net": net})
                journal.write({"type": "signal", "symbol": "ETHUSDT", "decision": "lag", "t": t + 1})
                journal.flush()
            testnet = report_for_day(tmp, day, "testnet")[1]
            mainnet = report_for_day(tmp, day, "mainnet")[1]
            everything = report_for_day(tmp, day)[1]
        self.assertEqual((testnet["skipped"], testnet["other_network_rows"]), ({"lag": 2}, 2))
        self.assertEqual((mainnet["skipped"], mainnet["other_network_rows"]), ({"lag": 2}, 2))
        self.assertEqual((everything["skipped"], everything["other_network_rows"]), ({"lag": 4}, 0))
        text = format_report(mainnet, day, "mainnet")
        self.assertIn("mainnet", text.splitlines()[0])
        self.assertIn("另有 2 行是 testnet 的记录", text)
        self.assertIn("--network testnet report", text)


@unittest.skipIf(coincurve is None, "coincurve is not installed")
class LiveTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.key = AgentKey.generate()
        self.key.save(base / "agent_testnet.key")
        self.account = "0x" + "ab" * 20
        self.pd = FakePopdex(self.key.address, self.account).start()
        self.pd.usdt_rate = Decimal("0.9994")  # the USD equity is 99.94; the daily loss must use the 100 USDT
        self.pd.set_book("BTCUSDT", [["88000", "1"]], [["88010", "1"]])
        self.bn = FakeBinance().start()
        self.bn.set_quote("BTCUSDT", "88000", "88010")
        cfg = load_config(None)
        apply_network(cfg, "testnet")
        self.pd.point(cfg)
        self.bn.point(cfg)
        cfg.use_uvloop = False
        cfg.account.address = self.account
        cfg.account.agent_key_file = str(base / "agent_{network}.key")
        cfg.live.enabled = True
        cfg.live.log_dir = str(base / "logs")
        cfg.live.state_dir = str(base / "state")
        cfg.strategy.symbols = ["BTCUSDT"]
        cfg.strategy.ratio_min_samples = 8  # 2 s of samples instead of 30 s
        cfg.strategy.reconnect_warmup_s = 0.3
        cfg.risk.max_pos_notional_usd = 200.0  # room for one order at a time
        cfg.risk.daily_loss_limit_usd = 50.0
        self.cfg = cfg
        self.specs = {"BTCUSDT": parse_symbols({"code": "200", "data": list(SYMBOLS.values())})["BTCUSDT"]}
        self.lines: list[str] = []

    def tearDown(self):
        self.bn.stop()
        self.pd.stop()
        self.tmp.cleanup()

    def runner(self) -> LiveRunner:
        return LiveRunner(self.cfg, self.key, self.specs, ws_options={"base_backoff_s": 0.1},
                          out=self.lines.append)

    def rows(self) -> list[dict]:
        rows = []
        for path in sorted(Path(self.cfg.live.log_dir).glob("live_*.jsonl")):
            rows += list(read_journal(path))
        return rows

    def test_preflight_checks_the_agent_and_the_typed_account(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            key, specs = preflight(self.cfg, True, None, ask=lambda _: self.account.upper().replace("0X", "0x"))
        self.assertEqual(key.address, self.key.address)
        self.assertEqual(list(specs), ["BTCUSDT"])
        self.assertIn("每日亏损上限 50", out.getvalue())
        self.assertIn("同时最多发 1 单", out.getvalue())  # 200 USD an order, 200 a symbol
        self.assertIn("品种 1 个：BTCUSDT", out.getvalue())
        self.assertIn("全部币加起来同时最多 3 单", out.getvalue())  # 600 USD in all
        self.assertIn("每单一样大，额度快用完时才会小一点：200、200、200\n", out.getvalue())
        with self.assertRaises(ToolError), contextlib.redirect_stdout(io.StringIO()):
            preflight(self.cfg, True, "0x" + "cd" * 20)
        self.assertEqual(self.pd.calls, [])  # nothing was sent

    def test_in_and_out_then_stop_flat(self):
        async def scenario():
            runner = self.runner()
            task = asyncio.create_task(runner.run(handle_signals=False))
            await wait_until(lambda: runner.engine.ready("BTCUSDT") and runner.health() is None, 15, "warm-up")
            self.bn.set_quote("BTCUSDT", "88300", "88310")  # Binance jumps, the PopDEX ask 88010 is stale
            await wait_until(lambda: runner.engine.counts["filled"] == 1, 10, "the entry to fill")
            self.pd.set_book("BTCUSDT", [["88301", "1"]], [["88311", "1"]])  # PopDEX catches up
            await wait_until(lambda: runner.engine.counts["rounds"] == 1, 10, "the position to be closed")
            runner.request_stop("signal_SIGINT")
            return runner, await asyncio.wait_for(task, 20)

        with mock.patch("popdex_taker.modes.live.STATUS_EVERY_S", 0.5), self.assertLogs("live", "INFO") as logs:
            runner, code = asyncio.run(scenario())
        self.assertEqual(code, 0, "\n".join(self.lines))
        self.assertTrue(any("程序卡顿 ≥10 ms" in line for line in logs.output))  # the status line
        self.assertTrue(runner.flat_at_end)
        self.assertEqual(self.pd.position_mode, "OneWay")
        self.assertEqual(self.pd.leverage["BTCUSDT"], self.cfg.risk.leverage)
        entry, exit_ = self.pd.placed[0], self.pd.placed[1]
        self.assertEqual((entry["side"], entry["price"], entry["qty"], entry["reduce_only"]),
                         ("Buy", Decimal("88216"), Decimal("0.0022"), False))
        self.assertTrue(entry["clientOid"].startswith("e20000x"))
        self.assertEqual((exit_["side"], exit_["price"], exit_["reduce_only"]), ("Sell", Decimal("88300"), True))
        self.assertTrue(all(o["tif"] == E.IOC and o["stp"] == E.STP_CANCEL_TAKER for o in self.pd.placed))
        self.assertEqual(len(self.pd.placed), 2)
        self.assertEqual(self.pd.positions.get("BTCUSDT", 0), 0)
        self.assertIn("cancelAllOrders", self.pd.calls)
        self.assertIn("closeAllPositions", self.pd.calls)
        # entry and exit alike; tried with a noop before anything else
        self.assertEqual((self.pd.gas_limits["placeOrder"], self.pd.gas_prices["placeOrder"]), ({21_000}, {1_000_000}))
        self.assertEqual((self.pd.calls[0], self.pd.gas_prices["noop"]), ("noop", {1_000_000}))
        self.assertIn("每张单写的 gas：上限 21000，价格 1000000（刚发了一笔空交易试过", "\n".join(self.lines))
        # the rest: twice the estimate and the node's price, as before
        self.assertEqual((self.pd.gas_limits["closeAllPositions"], self.pd.gas_prices["closeAllPositions"]),
                         ({180_000}, {0}))

        rows = self.rows()
        types = [r["type"] for r in rows]
        for kind in ("start", "day", "order", "receipt", "trade", "kill", "stop"):
            self.assertIn(kind, types)
        trade = next(r for r in rows if r["type"] == "trade")
        self.assertEqual((trade["exit_reason"], trade["entry_qty"], trade["exit_orders"]), ("fair", "0.0022", 1))
        self.assertGreater(Decimal(trade["pnl_usd"]), 0)  # bought 88010, sold 88301, paid two fees
        orders = [r for r in rows if r["type"] == "order"]
        self.assertTrue(all(o["tx"] and o["rpc_ms"] is not None for o in orders))
        self.assertTrue(rows[-1]["flat"])
        self.assertTrue(all(r["net"] == "testnet" for r in rows))
        day = next(r for r in rows if r["type"] == "day")
        self.assertEqual((day["start_equity"], day["equity"]), ("100.00", "100.00"))  # USDT, not the USD 99.94
        self.assertIn("今天开始时 USDT 权益 100.00", "\n".join(self.lines))

        self.assertIsInstance(orders[0]["seen"]["loop_lag_ms"], float)  # our own stall when the price came
        self.assertTrue(any(r["type"] == "status" and r["loop_lag"]["n"] > 0 for r in rows))
        self.assertGreater(rows[-1]["loop_lag"]["n"], 0)  # the stop row sums up the rest

        report = build_report(rows)
        self.assertEqual((report["entries"], report["filled"], report["fill_rate"], report["total"]["rounds"]),
                         (1, 1, 1.0, 1))
        self.assertEqual(report["exit_reasons"], {"fair": 1})
        self.assertEqual(report["landing"]["n"], 1)  # the entry's block against the signal's book
        self.assertIsNotNone(report["loop_lag"])
        text = format_report(report, "test")
        self.assertIn("开仓单 1 笔（成交 1）", text)
        self.assertIn("开仓落块", text)
        self.assertEqual(json.loads(dumps(report))["landing"], report["landing"])  # the --out file

    def test_orders_go_back_to_gas_price_0_when_the_chain_refuses_ours(self):
        self.pd.max_gas_price = 0

        async def scenario():
            runner = self.runner()
            task = asyncio.create_task(runner.run(handle_signals=False))
            await wait_until(lambda: runner.engine.ready("BTCUSDT") and runner.health() is None, 15, "warm-up")
            self.bn.set_quote("BTCUSDT", "88300", "88310")
            await wait_until(lambda: runner.engine.counts["filled"] == 1, 10, "the entry to fill")
            runner.request_stop("signal_SIGINT")
            return await asyncio.wait_for(task, 20)

        with self.assertLogs("live", "WARNING") as logs:
            asyncio.run(scenario())
        self.assertIn("链不接受我们写的 gas 价格（-32000 gas price too high）", "\n".join(logs.output))
        self.assertEqual((self.pd.gas_limits["placeOrder"], self.pd.gas_prices["placeOrder"]), ({21_000}, {0}))
        self.assertIn("每张单写的 gas：上限 21000，价格 0", "\n".join(self.lines))

    def test_a_fill_too_small_to_sell_is_closed_with_close_all_and_live_goes_on(self):
        async def scenario():
            runner = self.runner()
            task = asyncio.create_task(runner.run(handle_signals=False))
            await wait_until(lambda: runner.engine.ready("BTCUSDT") and runner.health() is None, 15, "warm-up")
            # another taker is first: 8.8 USDT of the stale ask is left (we still see 1 BTC)
            self.pd.books["BTCUSDT"]["asks"] = [[Decimal("88010"), Decimal("0.0001")], [Decimal("88400"), Decimal(1)]]
            self.bn.set_quote("BTCUSDT", "88300", "88310")
            await wait_until(lambda: runner.engine.counts["filled"] == 1, 10, "the entry to fill")
            self.pd.set_book("BTCUSDT", [["88301", "1"]], [["88311", "1"]])  # PopDEX catches up
            await wait_until(lambda: runner.engine.counts["rounds"] == 1, 10, "the position to be closed")
            self.assertFalse(task.done())
            runner.request_stop("signal_SIGINT")
            return runner, await asyncio.wait_for(task, 20)

        runner, code = asyncio.run(scenario())
        self.assertEqual(code, 0, "\n".join(self.lines))
        self.assertTrue(runner.flat_at_end)
        self.assertEqual([(o["side"], o["qty"]) for o in self.pd.placed], [("Buy", Decimal("0.0022"))])
        self.assertEqual(self.pd.positions["BTCUSDT"], 0)
        rows = self.rows()
        self.assertEqual([(r["purpose"], r["status"]) for r in rows if r["type"] == "order"],
                         [("entry", "PartiallyFilledCancelled"), ("close_all", "FullyFilled")])  # under 10 USDT
        trade = next(r for r in rows if r["type"] == "trade")
        self.assertEqual((trade["entry_qty"], trade["exit_qty"], trade["exit_reason"]), ("0.0001", "0.0001", "close_all"))

    def test_daily_loss_stops_and_writes_halt(self):
        self.cfg.risk.reconcile_s = 0.3

        async def scenario():
            runner = self.runner()
            task = asyncio.create_task(runner.run(handle_signals=False))
            await wait_until(lambda: runner.engine.risk.start_equity is not None, 10, "start equity")
            self.pd.equity = Decimal("49")  # 100 at the start of the day: −51
            return runner, await asyncio.wait_for(task, 20)

        runner, code = asyncio.run(scenario())
        self.assertEqual(code, 1)
        self.assertEqual(runner.stop_code, "daily_loss")
        self.assertTrue(halt_path(self.cfg).exists())
        self.assertIn("closeAllPositions", self.pd.calls)
        day_files = list(Path(self.cfg.live.state_dir).glob("day_*.json"))
        self.assertEqual(len(day_files), 1)
        self.assertTrue(day_files[0].name.startswith("day_testnet_"))
        saved = json.loads(day_files[0].read_text())
        self.assertEqual((saved["token"], saved["start_equity"]), ("USDT", "100.00"))
        with self.assertRaises(ToolError) as ctx, contextlib.redirect_stdout(io.StringIO()):
            preflight(self.cfg, True, self.account)
        self.assertIn("HALT", str(ctx.exception))

    def test_the_coins_we_hold_are_closed_first(self):
        self.specs = parse_symbols({"code": "200", "data": list(SYMBOLS.values())})
        runner = self.runner()
        runner.engine.states["ETHUSDT"].position = Decimal("0.5")
        asked = []

        async def fake_kill(sender, ids):
            asked.append(ids)
            return []

        async def flat(*args, **kwargs):
            return True, [], []

        async def scenario():
            runner.http = mock.AsyncMock()
            return await runner._kill_all()

        with mock.patch("popdex_taker.modes.live.kill", fake_kill), \
                mock.patch("popdex_taker.modes.live.wait_flat", flat):
            self.assertTrue(asyncio.run(scenario()))
        self.assertEqual(asked, [[20001, 20000]])

    def test_refuses_to_start_when_not_flat(self):
        self.pd.positions["BTCUSDT"] = Decimal("0.01")
        code = asyncio.run(self.runner().run(handle_signals=False))
        self.assertEqual(code, 2)
        self.assertEqual(self.pd.calls, [])  # no order, no setting, no kill
        self.assertIn("kill", "\n".join(self.lines))


if __name__ == "__main__":
    unittest.main()
