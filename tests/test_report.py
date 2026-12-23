"""report: the Binance delay split, our own stalls, and where each entry landed (block after
the send, and k as the backtest counts it). Blocks are 114 ms apart in these rows."""

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from popdex_taker.__main__ import main
from popdex_taker.tools.report import block_interval_ms, build_report, format_report, landing, report_for_day
from popdex_taker.util import dumps

T0 = 1797800000000  # ms


def signal(trade: str, symbol: str, block: int, ts: int, recv_ms: float, bn: dict | None = None,
           lag: float | None = None) -> dict:
    row = {"type": "signal", "trade": trade, "symbol": symbol, "decision": "enter",
           "pd": {"block": block, "ts": ts, "recv_us": int(recv_ms * 1000)}}
    if bn is not None:
        row["bn"] = bn
    if lag is not None:
        row["loop_lag_ms"] = lag
    return row


def order(oid: str, trade: str, purpose: str, sent_ms: float, filled: str = "0", block: int | None = None) -> dict:
    return {"type": "order", "oid": oid, "trade": trade, "purpose": purpose, "sent_us": int(sent_ms * 1000),
            "filled": filled, "block": block, "rpc_ms": 50.0, "first_push_ms": 150.0}


ROWS = [
    # the book of block 1000 came 40 ms after its block; we sent 60 ms after it; landed in 1002
    signal("TA", "BTCUSDT", 1000, T0, T0 + 40, {"T": T0 + 10, "E": T0 + 38, "recv_us": (T0 + 41) * 1000 + 500}, 0.4),
    order("eA", "TA", "entry", T0 + 60, filled="0.001"),
    {"type": "receipt", "oid": "eA", "block": 1002},
    order("xA", "TA", "exit", T0 + 2260, filled="0.001", block=1021),
    {"type": "trade", "trade": "TA", "symbol": "BTCUSDT", "state": "closed", "entry_qty": "0.001",
     "entry_avg": "88000", "pnl_usd": "0.01", "pnl_bp": "1.1", "fees": "0.0056", "exit_reason": "hold"},
    # sent 50 ms after the block of 1100 was made: landed in the next one; not filled
    signal("TB", "ETHUSDT", 1100, T0 + 11400, T0 + 11445,
           {"T": T0 + 11440, "E": T0 + 11444, "recv_us": (T0 + 11447) * 1000}, 45.0),
    order("eB", "TB", "entry", T0 + 11450),
    {"type": "receipt", "oid": "eB", "block": 1101},
    # the book was 10 s old (88 blocks): rough; the block comes from the order push here
    signal("TC", "BTCUSDT", 1300, T0 + 34200, T0 + 34240),
    order("eC", "TC", "entry", T0 + 44200, block=1388),
    {"type": "status", "loop_lag": {"n": 6000, "max_ms": 12.5, "over_10ms": 2, "over_50ms": 0}},
    {"type": "stop", "code": "duration", "flat": True,
     "loop_lag": {"n": 300, "max_ms": 61.0, "over_10ms": 1, "over_50ms": 1}},
]


class LandingTest(unittest.TestCase):
    def test_block_interval_from_the_signal_books(self):
        self.assertEqual(block_interval_ms([r for r in ROWS if r["type"] == "signal"]), 114.0)
        self.assertIsNone(block_interval_ms(ROWS[:1]))

    def test_one_entry(self):
        self.assertEqual(landing(ROWS[1], ROWS[0], ROWS[2], 114.0),
                         {"land_ms": 168.0, "nth": 2, "k": 2, "rough": False})
        self.assertIsNone(landing(ROWS[1], None, ROWS[2], 114.0))  # no signal: nothing to measure from

    def test_report(self):
        rep = build_report(ROWS)
        self.assertEqual(rep["landing"], {
            "block_ms": 114.0, "n": 3,
            "filled_nth": {"2": 1}, "missed_nth": {"1": 2}, "k": {"1": 2, "2": 1},
            "fills_by_k": {"1": {"sent": 2, "filled": 0}, "2": {"sent": 1, "filled": 1}},
            "land_ms": {"n": 3, "p10": 32.0, "p50": 64.0, "p90": 168.0, "max": 168.0, "mean": 88.0},
            "rough": 1,
        })
        lat = rep["latency"]
        self.assertEqual((lat["binance_inside_ms"]["n"], lat["binance_inside_ms"]["mean"]), (2, 16.0))
        self.assertEqual((lat["binance_to_us_ms"]["n"], lat["binance_to_us_ms"]["max"]), (2, 3.5))
        self.assertEqual((lat["loop_lag_at_signal_ms"]["n"], lat["loop_lag_at_signal_ms"]["max"]), (2, 45.0))
        self.assertEqual(rep["loop_lag"], {"n": 6300, "over_10ms": 3, "over_50ms": 1, "max_ms": 61.0})
        entry = rep["trades"][0]["orders"][0]
        self.assertEqual((entry["oid"], entry["landing"]["nth"]), ("eA", 2))
        self.assertNotIn("landing", rep["trades"][0]["orders"][1])  # exits are not counted
        self.assertEqual(json.loads(dumps(rep))["landing"], rep["landing"])  # the --out file

        text = format_report(rep, "test")
        self.assertIn("币安到我们（收到−E）平均 3.25 ms", text)
        self.assertIn("程序卡顿：信号时 平均 22.7 ms", text)
        self.assertIn("≥10 ms 3 次、≥50 ms 1 次，最长 61 ms", text)
        self.assertIn("开仓落块（1 = 发出后的第一个块）：成交的 {'2': 1}，没成交的 {'1': 2}", text)
        self.assertIn("{'1': 2, '2': 1}（区块间隔 114 ms；其中 1 笔信号时的盘口太旧，估得粗）", text)
        self.assertIn("各 k 的成交（成交/下单，含补发）：k=1 0/2，k=2 1/1", text)

    def test_too_few_books_and_an_empty_log(self):
        rep = build_report(ROWS[:3])
        self.assertIsNone(rep["landing"]["block_ms"])
        self.assertEqual(rep["landing"]["n"], 1)  # measured with the mainnet block time
        self.assertIn("区块间隔从日志估不出，按 108.7 ms 算", format_report(rep, "test"))
        empty = format_report(build_report([]), "test")
        self.assertIn("币安到我们（收到−E）—", empty)
        self.assertIn("程序卡顿：信号时 —；整段 —", empty)
        self.assertIn("各 k 的成交（成交/下单，含补发）：—", empty)


class DaysTest(unittest.TestCase):
    """A run over UTC midnight has two logs; --days 2 puts them together."""

    def test_two_days_in_one_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            rows = [{**r, "net": "mainnet"} for r in ROWS]
            for day, part in (("2026-12-24", rows[:2]), ("2026-12-25", rows[2:])):  # trade TA spans midnight
                Path(tmp, f"live_{day}.jsonl").write_text("".join(dumps(r) + "\n" for r in part), encoding="utf-8")
            path, rep = report_for_day(tmp, "2026-12-25", "mainnet", days=2)
            self.assertEqual((path.name, rep["days"]), ("live_2026-12-25.jsonl", ["2026-12-24", "2026-12-25"]))
            self.assertEqual((rep["entries"], rep["filled_trades"]), (3, 1))
            self.assertEqual(rep["landing"]["fills_by_k"]["2"], {"sent": 1, "filled": 1})
            self.assertEqual(report_for_day(tmp, "2026-12-25", "mainnet")[1]["entries"], 2)  # one day only
            self.assertEqual(report_for_day(tmp, "2026-12-26", "mainnet", days=2)[1]["days"], ["2026-12-25"])
            for day, days in (("2026-12-28", 2), ("12-25", 1)):  # no log; not a date
                with self.assertRaises(FileNotFoundError):
                    report_for_day(tmp, day, "mainnet", days=days)

            config = Path(tmp) / "config.yaml"
            config.write_text(f"live:\n  log_dir: {tmp}\n", encoding="utf-8")
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                code = main(["--config", str(config), "report", "--date", "2026-12-25", "--days", "2"])
            self.assertEqual(code, 0)
            self.assertIn("== live 日报 2026-12-24 到 2026-12-25（UTC，mainnet） ==", out.getvalue())


if __name__ == "__main__":
    unittest.main()
