"""landing: the summary (block after the send, k as the backtest counts it), the limits on
how often a noop goes out, and a run against the fake Binance and the fake PopDEX in which
nothing but noops is sent."""

import asyncio
import contextlib
import io
import tempfile
import time
import unittest
from collections import deque
from pathlib import Path

from popdex_taker.__main__ import main
from popdex_taker.config import apply_network, load_config
from popdex_taker.journal import Journal, read_journal, utc_day
from popdex_taker.symbols import parse_symbols
from popdex_taker.tools.landing import (MAX_PER_MIN, LandingProbe, format_summary, landing_log, landing_preflight,
                                        shot_landing, summarize)
from popdex_taker.tools.trading import ToolError
from popdex_taker.util import mono_ns, now_us
from tests.fake_binance import FakeBinance
from tests.fake_popdex import SYMBOLS, FakePopdex
from tests.test_trading_tools import FakeExchangeCase

try:
    import coincurve  # the agent signs; not installed on Python 3.14
except ImportError:
    coincurve = None

T0 = 1797900000000  # ms; blocks are 108 ms apart in these rows
SPECS = parse_symbols({"code": "200", "data": list(SYMBOLS.values())})


def head(block: int, ts: int, recv_ms: float) -> dict:
    return {"block": block, "ts": ts, "recv_us": int(recv_ms * 1000)}


ROWS = [
    {"type": "start", "network": "mainnet"},
    {"type": "check", "ok": True, "block": 990},
    # sent 20 ms after block 1000's book came; landed in 1002, whose book says it was made at T0 + 216
    {"type": "landing", "symbol": "BTCUSDT", "decision": "sent", "head": head(1000, T0, T0 + 40),
     "bn": {"T": T0 + 30, "E": T0 + 38, "recv_us": (T0 + 41) * 1000}, "loop_lag_ms": 0.0,
     "sent_us": (T0 + 60) * 1000, "rpc_ms": 25.0, "ok": True, "block": 1002, "status": "0x1", "block_ts": T0 + 216},
    {"type": "landing", "symbol": "ETHUSDT", "decision": "small", "head": head(1050, T0 + 5400, T0 + 5440)},
    # no book of its block: its time is counted from block 1100 (8 ms after the send: the first block)
    {"type": "landing", "symbol": "ETHUSDT", "decision": "sent", "head": head(1100, T0 + 10800, T0 + 10840),
     "bn": {"T": T0 + 10830, "E": T0 + 10835, "recv_us": (T0 + 10840) * 1000}, "loop_lag_ms": 2.0,
     "sent_us": (T0 + 10900) * 1000, "rpc_ms": 30.0, "ok": True, "block": 1101, "status": "0x1"},
    {"type": "landing", "symbol": "BTCUSDT", "decision": "busy", "head": head(1101, T0 + 10908, T0 + 10950)},
    # accepted, but no receipt came
    {"type": "landing", "symbol": "BTCUSDT", "decision": "sent", "head": head(1150, T0 + 16200, T0 + 16240),
     "sent_us": (T0 + 16250) * 1000, "rpc_ms": 100.0, "ok": True, "loop_lag_ms": 0.0},
    {"type": "status", "head": head(1200, T0 + 21600, T0 + 21640),
     "loop_lag": {"n": 6000, "max_ms": 7.5, "over_10ms": 0, "over_50ms": 0}},
    {"type": "stop", "code": "duration", "loop_lag": {"n": 100, "max_ms": 12.0, "over_10ms": 1, "over_50ms": 0}},
]


class SummaryTest(unittest.TestCase):
    def test_one_noop(self):
        self.assertEqual(shot_landing(ROWS[2], 108.0), {"land_ms": 156.0, "nth": 2, "k": 2, "rough": False})
        self.assertEqual(shot_landing(ROWS[4], 108.0), {"land_ms": 8.0, "nth": 1, "k": 1, "rough": False})
        self.assertIsNone(shot_landing(ROWS[6], 108.0))  # no block: nothing to count

    def test_summary(self):
        rep = summarize(ROWS)
        self.assertEqual((rep["signals"], rep["sent"], rep["accepted"], rep["landed"]), (5, 3, 3, 2))
        self.assertEqual(rep["decisions"], {"sent": 3, "small": 1, "busy": 1})
        self.assertEqual(rep["block_ms"], 108.0)
        self.assertEqual((rep["nth"], rep["k"]), ({"1": 1, "2": 1}, {"1": 1, "2": 1}))
        self.assertEqual((rep["land_ms"]["n"], rep["land_ms"]["max"]), (2, 156.0))
        self.assertEqual(rep["binance_to_us_ms"]["mean"], 4.0)
        self.assertEqual(rep["rpc_ms"]["max"], 100.0)
        self.assertEqual(rep["per_symbol"], {"BTCUSDT": {"sent": 2, "k": {"2": 1}}, "ETHUSDT": {"sent": 1, "k": {"1": 1}}})
        self.assertEqual(rep["loop_lag"], {"n": 6100, "over_10ms": 1, "over_50ms": 0, "max_ms": 12.0})
        self.assertEqual(rep["stops"], ["duration"])

        text = format_summary(rep, "mainnet", "2026-12-23")
        self.assertIn("== 落块测试 2026-12-23（UTC，mainnet）==", text)
        self.assertIn("新信号 5：发空交易 3；没发的原因 {'small': 1, 'busy': 1}", text)
        self.assertIn("空交易：被接受 3，算出落块 2", text)
        self.assertIn("发出后第几块（1 = 发出后的第一个块）：{'1': 1, '2': 1}", text)
        self.assertIn("就是回测里的 k）：{'1': 1, '2': 1}（区块间隔 108 ms）", text)
        self.assertIn("  BTCUSDT    发 2，k {'2': 1}", text)
        self.assertIn("整段 ≥10 ms 1 次、≥50 ms 0 次，最长 12 ms", text)
        self.assertIn("停止：duration", text)

    def test_empty(self):
        text = format_summary(summarize([]), "testnet", "2026-12-23")
        self.assertIn("新信号 0：发空交易 0；没发的原因 —", text)
        self.assertIn("k（落块 − 发出时见到的最新块，就是回测里的 k）：—（区块间隔估不出，按 108.7 ms 算）", text)
        self.assertIn("程序卡顿：信号时 —；整段 —", text)

    def test_the_log_of_one_network_and_day(self):
        t = now_us()
        with tempfile.TemporaryDirectory() as tmp:
            journal = Journal(tmp, prefix="landing_mainnet", tags={"net": "mainnet"})
            journal.write({"type": "landing", "symbol": "BTCUSDT", "decision": "small", "t": t})
            journal.flush()
            path, rows = landing_log(tmp, "mainnet", utc_day(t))
            self.assertEqual((path.name, len(rows)), (f"landing_mainnet_{utc_day(t)}.jsonl", 1))
            with self.assertRaises(FileNotFoundError):
                landing_log(tmp, "testnet", utc_day(t))


class ReportCommandTest(unittest.TestCase):
    """landing --report reads the log of the configured network; it needs no key and sends nothing."""

    def test_report_command(self):
        t = now_us()
        with tempfile.TemporaryDirectory() as tmp:
            journal = Journal(tmp, prefix="landing_mainnet", tags={"net": "mainnet"})
            for row in ROWS:
                journal.write({**row, "t": t})
            journal.flush()
            config = Path(tmp) / "config.yaml"
            config.write_text(f"live:\n  log_dir: {tmp}\n", encoding="utf-8")
            argv = ["--config", str(config), "--network", "mainnet", "landing", "--report", "--date", utc_day(t)]
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = main(argv)
                missing = main(argv[:3] + ["testnet"] + argv[4:])
            self.assertEqual(code, 0, err.getvalue())
            self.assertIn(f"== 落块测试 {utc_day(t)}（UTC，mainnet）==", out.getvalue())
            self.assertIn("算出落块 2", out.getvalue())
            self.assertEqual(missing, 2)
            self.assertIn("没有这一天的落块测试日志", err.getvalue())


class PreflightTest(FakeExchangeCase):
    def test_checks_the_agent_and_asks_first(self):
        asked = []
        with contextlib.redirect_stdout(io.StringIO()) as out:
            key, specs = landing_preflight(self.cfg, ["BTCUSDT", "ETHUSDT"], False, ask=lambda q: asked.append(q) or True)
        self.assertEqual((key.address, list(specs)), (self.key.address, ["BTCUSDT", "ETHUSDT"]))
        self.assertEqual(len(asked), 1)
        self.assertIn("不下任何订单", out.getvalue())
        with self.assertRaises(ToolError), contextlib.redirect_stdout(io.StringIO()):
            landing_preflight(self.cfg, ["BTCUSDT"], False, ask=lambda q: False)  # not "yes": nothing happens
        with self.assertRaises(ToolError) as ctx, contextlib.redirect_stdout(io.StringIO()):
            landing_preflight(self.cfg, ["NOPEUSDT"], True)
        self.assertIn("NOPEUSDT", str(ctx.exception))
        self.fake.agents.clear()
        with self.assertRaises(ToolError) as ctx, contextlib.redirect_stdout(io.StringIO()):
            landing_preflight(self.cfg, ["BTCUSDT"], True)
        self.assertIn("没有授权", str(ctx.exception))
        self.assertEqual(self.fake.calls, [])  # nothing was sent


class LimitsTest(unittest.TestCase):
    """How often a noop may go out: as live, plus one per symbol a second and MAX_PER_MIN a minute."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        cfg = load_config(None)
        cfg.live.log_dir = self.tmp.name
        self.probe = LandingProbe(cfg, None, {s: SPECS[s] for s in ("BTCUSDT", "ETHUSDT")}, max_sends=3)
        self.probe.health = lambda: None

    def tearDown(self):
        self.tmp.cleanup()

    def test_limits(self):
        p = self.probe
        self.assertIsNone(p._not_now("BTCUSDT"))
        p.busy_until["BTCUSDT"] = mono_ns() + 1_000_000_000
        self.assertEqual(p._not_now("BTCUSDT"), "busy")
        self.assertIsNone(p._not_now("ETHUSDT"))
        p.recent = deque([mono_ns() - 61_000_000_000] + [mono_ns()] * MAX_PER_MIN)
        self.assertEqual(p._not_now("ETHUSDT"), "per_minute")
        self.assertEqual(len(p.recent), MAX_PER_MIN)  # the one older than a minute was dropped
        p.recent.clear()
        p._count_send("ETHUSDT")  # counted when decided, before its task runs
        self.assertEqual((p._not_now("ETHUSDT"), p.sent, len(p.recent)), ("busy", 1, 1))
        p.sent = 3
        self.assertEqual(p._not_now("SOLUSDT"), "max_sends")
        p.health = lambda: "warmup"
        self.assertEqual(p._not_now("ETHUSDT"), "warmup")
        p.stop_code = "duration"
        self.assertEqual(p._not_now("ETHUSDT"), "stopping")


async def wait_until(check, timeout_s: float, what: str) -> None:
    deadline = time.monotonic() + timeout_s
    while not check():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        await asyncio.sleep(0.02)


@unittest.skipIf(coincurve is None, "coincurve is not installed")
class LandingRunTest(unittest.TestCase):
    def setUp(self):
        from popdex_taker.chain.signer import AgentKey

        self.tmp = tempfile.TemporaryDirectory()
        self.key = AgentKey.generate()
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
        cfg.live.log_dir = str(Path(self.tmp.name) / "logs")
        cfg.strategy.ratio_min_samples = 8  # 2 s of samples instead of 30 s
        cfg.strategy.reconnect_warmup_s = 0.3
        self.cfg = cfg
        self.lines: list[str] = []

    def tearDown(self):
        self.bn.stop()
        self.pd.stop()
        self.tmp.cleanup()

    def probe(self) -> LandingProbe:
        return LandingProbe(self.cfg, self.key, {"BTCUSDT": SPECS["BTCUSDT"]}, ws_options={"base_backoff_s": 0.1},
                            out=self.lines.append)

    def test_a_noop_at_the_signal_and_nothing_else(self):
        async def scenario():
            probe = self.probe()
            task = asyncio.create_task(probe.run(handle_signals=False))
            await wait_until(lambda: probe.fair["BTCUSDT"].ratios(now_us()) is not None and probe.health() is None,
                             15, "warm-up")
            self.bn.set_quote("BTCUSDT", "88300", "88310")  # Binance jumps, the PopDEX ask 88010 is stale
            await wait_until(lambda: any(r.get("decision") == "sent" and "block" in r for r in probe.rows), 10,
                             "the noop's receipt")
            probe.request_stop("signal_SIGINT")
            return probe, await asyncio.wait_for(task, 20)

        probe, code = asyncio.run(scenario())
        self.assertEqual(code, 0, "\n".join(self.lines))
        self.assertEqual(self.pd.calls, ["noop", "noop"])  # the check, then the signal's: no order at all
        self.assertEqual(self.pd.placed, [])
        sent = [r for r in probe.rows if r.get("decision") == "sent"]
        self.assertEqual(len(sent), 1)
        row = sent[0]
        self.assertEqual((row["symbol"], row["side"], row["ok"], row["status"]), ("BTCUSDT", "buy", True, "0x1"))
        self.assertIsInstance(row["block"], int)
        self.assertGreaterEqual(row["block"], row["head"]["block"])
        self.assertIsNotNone(row["loop_lag_ms"])
        text = "\n".join(self.lines)
        self.assertIn("✅ 开头检查", text)
        self.assertIn("发空交易 1", text)
        logs = list(Path(self.cfg.live.log_dir).glob("landing_testnet_*.jsonl"))
        self.assertEqual(len(logs), 1)
        types = [r["type"] for r in read_journal(logs[0])]
        self.assertEqual((types[0], types[1], types[-1]), ("start", "check", "stop"))
        self.assertIn("landing", types)
        self.assertTrue(all(r.get("net") == "testnet" for r in read_journal(logs[0])))

    def test_a_rejected_check_stops_before_the_feeds(self):
        self.pd.agents.clear()  # the agent is not approved: PopDEX rejects every transaction
        probe = self.probe()
        code = asyncio.run(asyncio.wait_for(probe.run(handle_signals=False), 20))
        self.assertEqual(code, 2)
        self.assertIsNone(probe.bn)  # the feeds never started
        self.assertEqual(self.pd.calls, [])
        self.assertIn("❌ 开头检查的空交易被拒", "\n".join(self.lines))
