"""live mode end to end against the fake Binance and the fake PopDEX (127.0.0.1 only):
start-up gates, one full trade, the stop with cancelAll + closeAll, the daily loss HALT."""

import asyncio
import contextlib
import io
import json
import tempfile
import time
import unittest
from decimal import Decimal
from pathlib import Path

from popdex_taker.chain import encode as E
from popdex_taker.chain.signer import AgentKey
from popdex_taker.config import apply_network, load_config
from popdex_taker.journal import read_journal
from popdex_taker.modes.live import LiveRunner, halt_path, preflight, write_halt
from popdex_taker.symbols import parse_symbols
from popdex_taker.tools.report import build_report, format_report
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
        self.cfg.exits.exit_mode = "maker_then_taker"
        self.assertIn("taker", self.refused())
        self.cfg.exits.exit_mode = "taker"
        write_halt(self.cfg, "daily_loss")
        self.assertIn("HALT", self.refused())
        halt_path(self.cfg).unlink()
        self.cfg.live.enabled = False
        self.assertIn("live.enabled", self.refused())


@unittest.skipIf(coincurve is None, "coincurve is not installed")
class LiveTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.key = AgentKey.generate()
        self.key.save(base / "agent_testnet.key")
        self.account = "0x" + "ab" * 20
        self.pd = FakePopdex(self.key.address, self.account).start()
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
        cfg.exits.hold_ms = 400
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
        with self.assertRaises(ToolError), contextlib.redirect_stdout(io.StringIO()):
            preflight(self.cfg, True, "0x" + "cd" * 20)
        self.assertEqual(self.pd.calls, [])  # nothing was sent

    def test_one_trade_then_stop_flat(self):
        async def scenario():
            runner = self.runner()
            task = asyncio.create_task(runner.run(handle_signals=False))
            await wait_until(lambda: runner.engine.ready("BTCUSDT") and runner.health() is None, 15, "warm-up")
            self.bn.set_quote("BTCUSDT", "88300", "88310")  # Binance jumps, the PopDEX ask 88010 is stale
            await wait_until(lambda: runner.engine.counts["closed"] == 1, 10, "the trade to close")
            runner.request_stop("signal_SIGINT")
            return runner, await asyncio.wait_for(task, 20)

        runner, code = asyncio.run(scenario())
        self.assertEqual(code, 0, "\n".join(self.lines))
        self.assertTrue(runner.flat_at_end)
        self.assertEqual(self.pd.position_mode, "OneWay")
        self.assertEqual(self.pd.leverage["BTCUSDT"], self.cfg.risk.leverage)
        entry, exit_ = self.pd.placed[0], self.pd.placed[1]
        self.assertEqual((entry["side"], entry["price"], entry["qty"], entry["reduce_only"]),
                         ("Buy", Decimal("88211"), Decimal("0.0022"), False))
        self.assertTrue(entry["clientOid"].startswith("e20000x"))
        self.assertEqual((exit_["side"], exit_["price"], exit_["reduce_only"]), ("Sell", Decimal("87956"), True))
        self.assertTrue(all(o["tif"] == E.IOC and o["stp"] == E.STP_CANCEL_TAKER for o in self.pd.placed))
        self.assertEqual(len(self.pd.placed), 2)  # the same stale level is not a new signal
        self.assertEqual(self.pd.positions.get("BTCUSDT", 0), 0)
        self.assertIn("cancelAllOrders", self.pd.calls)
        self.assertIn("closeAllPositions", self.pd.calls)

        rows = self.rows()
        types = [r["type"] for r in rows]
        for kind in ("start", "day", "signal", "order", "trade", "kill", "stop"):
            self.assertIn(kind, types)
        trade = next(r for r in rows if r["type"] == "trade")
        self.assertEqual((trade["state"], trade["exit_reason"], trade["entry_qty"]), ("closed", "hold", "0.0022"))
        self.assertLess(Decimal(trade["pnl_usd"]), 0)  # bought 88010, sold 88000, paid two fees
        orders = [r for r in rows if r["type"] == "order"]
        self.assertTrue(all(o["tx"] and o["rpc_ms"] is not None for o in orders))
        self.assertTrue(rows[-1]["flat"])

        report = build_report(rows)
        self.assertEqual((report["entries"], report["filled_trades"], report["fill_rate"]), (1, 1, 1.0))
        self.assertEqual(report["exit_reasons"], {"hold": 1})
        self.assertIn("开仓 1", format_report(report, "test"))
        self.assertEqual(json.loads(dumps(report))["blocks_late"], report["blocks_late"])  # the --out file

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
        self.assertEqual(json.loads(day_files[0].read_text())["start_equity"], "100.00")
        with self.assertRaises(ToolError) as ctx, contextlib.redirect_stdout(io.StringIO()):
            preflight(self.cfg, True, self.account)
        self.assertIn("HALT", str(ctx.exception))

    def test_refuses_to_start_when_not_flat(self):
        self.pd.positions["BTCUSDT"] = Decimal("0.01")
        code = asyncio.run(self.runner().run(handle_signals=False))
        self.assertEqual(code, 2)
        self.assertEqual(self.pd.calls, [])  # no order, no setting, no kill
        self.assertIn("kill", "\n".join(self.lines))


if __name__ == "__main__":
    unittest.main()
