"""report: chances and rounds, the Binance delay split, our own stalls, and where each entry
landed (block after the send, and k as the backtest counts it). Blocks are 114 ms apart in
these rows."""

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


def seen(block: int, ts: int, recv_ms: float, bn: dict | None = None, lag: float | None = None) -> dict:
    return {"pd": {"block": block, "ts": ts, "recv_us": int(recv_ms * 1000)}, "bn": bn, "loop_lag_ms": lag}


def order(oid: str, symbol: str, purpose: str, sent_ms: float, what: dict | None = None, filled: str = "0",
          block: int | None = None) -> dict:
    return {"type": "order", "oid": oid, "symbol": symbol, "side": "sell" if purpose == "exit" else "buy",
            "purpose": purpose, "created_us": int(sent_ms * 1000) - 300, "sent_us": int(sent_ms * 1000),
            "filled": filled, "block": block, "rpc_ms": 50.0, "first_push_ms": 150.0, "seen": what}


ROWS = [
    # the book of block 1000 came 40 ms after its block; we sent 60 ms after it; landed in 1002
    order("eA", "BTCUSDT", "entry", T0 + 60, filled="0.001", what=seen(
        1000, T0, T0 + 40, {"T": T0 + 10, "E": T0 + 38, "recv_us": (T0 + 41) * 1000 + 500}, 0.4)),
    {"type": "receipt", "oid": "eA", "block": 1002, "index": 7},
    # the price was still there one block later: sent again, landed in 1003 and got nothing. The same chance
    order("eA2", "BTCUSDT", "entry", T0 + 170, seen(1001, T0 + 114, T0 + 160)),
    {"type": "receipt", "oid": "eA2", "block": 1003},
    {"type": "markout", "oid": "eA", "symbol": "BTCUSDT", "horizon_s": "5.0", "bp": "3.5"},
    order("xA", "BTCUSDT", "exit", T0 + 2260, filled="0.001", block=1021),
    {"type": "trade", "trade": "TA", "symbol": "BTCUSDT", "entry_qty": "0.001", "entry_avg": "88000",
     "pnl_usd": "0.01", "pnl_bp": "1.1", "fees": "0.0056", "hold_ms": 2300, "exit_reason": "fair"},
    # sent 50 ms after the block of 1100 was made: landed in the next one; not filled
    order("eB", "ETHUSDT", "entry", T0 + 11450, seen(
        1100, T0 + 11400, T0 + 11445, {"T": T0 + 11440, "E": T0 + 11444, "recv_us": (T0 + 11447) * 1000}, 45.0)),
    {"type": "receipt", "oid": "eB", "block": 1101},
    {"type": "signal", "symbol": "ETHUSDT", "side": "buy", "decision": "thin", **seen(1110, T0 + 12540, T0 + 12580)},
    # the book was 10 s old (88 blocks): rough; the block comes from the order push here
    order("eC", "BTCUSDT", "entry", T0 + 44200, seen(1300, T0 + 34200, T0 + 34240), block=1388),
    {"type": "status", "loop_lag": {"n": 6000, "max_ms": 12.5, "over_10ms": 2, "over_50ms": 0}},
    {"type": "stop", "code": "duration", "flat": True,
     "loop_lag": {"n": 300, "max_ms": 61.0, "over_10ms": 1, "over_50ms": 1}},
]


class ReportTest(unittest.TestCase):
    def test_block_interval_from_the_books_we_saw(self):
        self.assertEqual(block_interval_ms([r["seen"] for r in ROWS if r.get("seen")]), 114.0)
        self.assertIsNone(block_interval_ms([ROWS[0]["seen"]]))

    def test_one_entry(self):
        self.assertEqual(landing(ROWS[0], ROWS[0]["seen"], ROWS[1], 114.0),
                         {"land_ms": 168.0, "nth": 2, "k": 2, "rough": False})
        self.assertIsNone(landing(ROWS[0], None, ROWS[1], 114.0))  # nothing to measure from

    def test_report(self):
        rep = build_report(ROWS)
        self.assertEqual((rep["chances"], rep["filled_chances"], rep["fill_rate"]), (3, 1, 0.333))
        self.assertEqual((rep["entries"], rep["filled"], rep["exits"], rep["skipped"]), (4, 1, 1, {"thin": 1}))
        self.assertEqual((rep["total"]["rounds"], rep["total"]["pnl_usd"], rep["total"]["wins"]), (1, 0.01, 1))
        btc = rep["per_symbol"]["BTCUSDT"]
        self.assertEqual((btc["chances"], btc["entries"], btc["filled"], btc["rounds"]), (2, 3, 1, 1))
        self.assertEqual(btc["markout_5s_bp"]["mean"], 3.5)
        self.assertEqual(rep["landing"], {
            "block_ms": 114.0, "n": 4,
            "filled_nth": {"2": 1}, "missed_nth": {"1": 2, "2": 1}, "k": {"1": 2, "2": 2},
            "fills_by_k": {"1": {"sent": 2, "filled": 0}, "2": {"sent": 2, "filled": 1}},
            "land_ms": {"n": 4, "p10": 32.0, "p50": 168.0, "p90": 172.0, "max": 172.0, "mean": 109.0},
            "rough": 1,
        })
        lat = rep["latency"]
        self.assertEqual((lat["binance_inside_ms"]["n"], lat["binance_inside_ms"]["mean"]), (2, 16.0))
        self.assertEqual((lat["binance_to_us_ms"]["n"], lat["binance_to_us_ms"]["max"]), (2, 3.5))
        self.assertEqual((lat["loop_lag_at_signal_ms"]["n"], lat["loop_lag_at_signal_ms"]["max"]), (2, 45.0))
        self.assertEqual(rep["loop_lag"], {"n": 6300, "over_10ms": 3, "over_50ms": 1, "max_ms": 61.0})
        first = rep["entry_orders"][0]
        self.assertEqual((first["oid"], first["landing"]["nth"], first["receipt_block"], first["tx_index"],
                          first["markout_bp"]), ("eA", 2, 1002, 7, {"5s": 3.5}))
        self.assertEqual(json.loads(dumps(rep))["landing"], rep["landing"])  # the --out file

        text = format_report(rep, "test")
        self.assertIn("机会 3 次（同一个币同一边连着发的单算一次），抢到 1 次，成交率 33.3%；开仓单 4 笔（成交 1），平仓单 1 笔", text)
        self.assertIn("做完 1 轮，扣费后盈亏 +0.0100 USDT", text)
        self.assertIn("平仓原因：回到平时的价 1", text)
        self.assertIn("旧价位不到最小金额 1", text)
        self.assertIn("币安到我们（收到−E）平均 3.25 ms", text)
        self.assertIn("程序卡顿：信号时 平均 22.7 ms", text)
        self.assertIn("≥10 ms 3 次、≥50 ms 1 次，最长 61 ms", text)
        self.assertIn("开仓落块（1 = 发出后的第一个块）：成交的 {'2': 1}，没成交的 {'1': 2, '2': 1}", text)
        self.assertIn("{'1': 2, '2': 2}（区块间隔 114 ms；其中 1 笔信号时的盘口太旧，估得粗）", text)
        self.assertIn("各 k 的成交（成交/开仓单）：k=1 0/2，k=2 1/2", text)

    def test_stalls_of_ours_and_of_the_machine(self):
        new = {"type": "status", "loop_lag": {"n": 6000, "max_ms": 14.0, "over_10ms": 5, "over_50ms": 0, "busy_10ms": 2}}
        rep = build_report(ROWS + [new])
        self.assertEqual(rep["loop_lag"], {"n": 12300, "over_10ms": 8, "over_50ms": 1, "max_ms": 61.0,
                                           "busy_10ms": 2, "woken_late_10ms": 3})  # the older rows cannot tell
        self.assertIn("≥10 ms 里程序在忙 2 次，机器没按时叫醒 3 次", format_report(rep, "test"))

    def test_request_budget(self):
        rows = [{"type": "status", "t": (T0 + ms) * 1000, "weight_used": w}
                for ms, w in ((30_000, 240), (60_100, 905), (90_000, 300))]
        rep = build_report(ROWS + rows)
        self.assertEqual(rep["ip_weight"], {"max": 905, "t": (T0 + 60_100) * 1000, "entries": 3})  # eA is older
        self.assertIn("60 秒里用掉的请求额度（上限 1200）：最多 905（12-20 20:54 UTC，那 60 秒里开仓单 3 笔）",
                      format_report(rep, "test"))

    def test_too_few_books_and_an_empty_log(self):
        rep = build_report(ROWS[:2])
        self.assertIsNone(rep["landing"]["block_ms"])
        self.assertEqual(rep["landing"]["n"], 1)  # measured with the mainnet block time
        self.assertIn("区块间隔从日志估不出，按 108.7 ms 算", format_report(rep, "test"))
        empty = format_report(build_report([]), "test")
        self.assertIn("抢到 0 次，成交率 —", empty)
        self.assertIn("币安到我们（收到−E）—", empty)
        self.assertIn("程序卡顿：信号时 —；整段 —", empty)
        self.assertIn("各 k 的成交（成交/开仓单）：—", empty)
        self.assertIn("60 秒里用掉的请求额度（上限 1200）：—", empty)

    def test_a_log_of_the_old_rule(self):
        def signal(trade, decision, what):
            return {"type": "signal", "trade": trade, "symbol": "BTCUSDT", "side": "buy", "decision": decision, **what}

        def old(oid, trade, purpose, sent_ms, filled="0"):
            row = {**order(oid, "BTCUSDT", purpose, sent_ms, filled=filled), "trade": trade, "send_after_bn_us": 900}
            del row["seen"]
            return row

        rep = build_report([
            signal("T1", "enter", seen(1000, T0, T0 + 40)), old("e1", "T1", "entry", T0 + 60),
            {"type": "receipt", "oid": "e1", "trade": "T1", "block": 1002},
            old("r1", "T1", "resend", T0 + 170, filled="0.001"),
            {"type": "markout", "trade": "T1", "horizon_s": 5.0, "bp": "-2"},
            {"type": "trade", "trade": "T1", "symbol": "BTCUSDT", "state": "closed", "entry_qty": "0.001",
             "entry_avg": "88000", "pnl_usd": "-0.02", "pnl_bp": "-2.3", "fees": "0.0056", "exit_reason": "hold"},
            signal(None, "small", seen(1050, T0 + 5700, T0 + 5740)),
            signal("T2", "enter", seen(1100, T0 + 11400, T0 + 11440)), old("e2", "T2", "entry", T0 + 11450),
            {"type": "trade", "trade": "T2", "symbol": "BTCUSDT", "state": "missed", "entry_qty": "0"},
        ])
        self.assertEqual((rep["chances"], rep["filled_chances"], rep["entries"], rep["filled"]), (2, 1, 3, 1))
        self.assertEqual((rep["total"]["rounds"], rep["total"]["pnl_usd"], rep["skipped"]), (1, -0.02, {"small": 1}))
        self.assertEqual((rep["landing"]["n"], rep["markout_bp"]["5s"]["mean"]), (1, -2.0))
        self.assertEqual(rep["latency"]["send_after_seen_us"]["n"], 3)
        self.assertIn("平仓原因：hold 1", format_report(rep, "test"))


class DaysTest(unittest.TestCase):
    """A run over UTC midnight has two logs; --days 2 puts them together."""

    def test_two_days_in_one_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            rows = [{**r, "net": "mainnet"} for r in ROWS]
            for day, part in (("2026-12-24", rows[:1]), ("2026-12-25", rows[1:])):  # the first round spans midnight
                Path(tmp, f"live_{day}.jsonl").write_text("".join(dumps(r) + "\n" for r in part), encoding="utf-8")
            path, rep = report_for_day(tmp, "2026-12-25", "mainnet", days=2)
            self.assertEqual((path.name, rep["days"]), ("live_2026-12-25.jsonl", ["2026-12-24", "2026-12-25"]))
            self.assertEqual((rep["entries"], rep["filled"], rep["total"]["rounds"]), (4, 1, 1))
            self.assertEqual(rep["landing"]["fills_by_k"]["2"], {"sent": 2, "filled": 1})
            self.assertEqual(report_for_day(tmp, "2026-12-25", "mainnet")[1]["entries"], 3)  # one day only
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
