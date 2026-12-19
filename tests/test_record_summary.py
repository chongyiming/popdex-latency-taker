import tempfile
import unittest
from pathlib import Path

from popdex_taker.feeds.models import BinanceQuote, PopdexBook, PopdexTrade
from popdex_taker.modes.record import STREAM_FIELDS
from popdex_taker.storage import HOUR_US, Recorder
from popdex_taker.tools.record_summary import format_summary, summarize_recording

T0 = 1_766_102_400_000_000  # 2025-12-19T00:00:00Z, µs


class RecordSummaryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        rec = Recorder(self.root, fields_by_stream=STREAM_FIELDS)
        # hour 00 and hour 02 have data; hour 01 is missing
        for hour in (0, 2):
            base = T0 + hour * HOUR_US
            for i in range(50):
                t = base + i * 100_000  # every 100 ms
                ms = t // 1000
                rec.write("bn_bbo", BinanceQuote("BTCUSDT", "1", "1", "2", "1", ms - 5, ms - 4, i, t).record(), t)
                rec.write("pd_books1", PopdexBook("books1", "BTCUSDT", 1000 + hour * 36000 + i, ms - 30, ms - 20,
                                                  [["1", "1"]], [["2", "1"]], t).record(), t)
            rec.write("pd_trade", PopdexTrade("BTCUSDT", 1000, base // 1000, "1", "100", "2", "Buy",
                                              base // 1000 - 40, base).record(), base)
        events = [
            (0.5, "recorder", "started", {}),
            (1, "binance", "disconnected", {"stopping": False}),  # a real outage of 3 s
            (4, "binance", "connected", {}),
            (5, "popdex", "error", {"error": "x"}),
            (6, "binance", "disconnected", {"stopping": True}),  # normal shutdown: not an outage
            (6, "popdex", "disconnected", {"stopping": True}),
            (6, "recorder", "stopped", {}),
            (66, "recorder", "started", {}),  # restarted 60 s later
            (70, "recorder", "started", {}),  # started again without "stopped": a crash
        ]
        for seconds, feed, event, fields in events:
            t = T0 + int(seconds * 1_000_000)
            rec.write("events", {"recv_us": t, "feed": feed, "event": event, **fields}, t)
        rec.close_all()

    def tearDown(self):
        self.tmp.cleanup()

    def test_summary(self):
        r = summarize_recording(self.root)
        self.assertEqual(r["streams"]["bn_bbo"]["files"], 2)
        self.assertEqual(r["streams"]["bn_bbo"]["rows"], 100)
        self.assertEqual(r["streams"]["bn_bbo"]["rows_per_hour"], {"2025-12-19T00": 50, "2025-12-19T02": 50})
        self.assertEqual(r["missing_hours"], ["2025-12-19T01"])
        self.assertEqual(r["hours_with_data"], 2)
        self.assertEqual(r["binance"]["BTCUSDT"]["recv_minus_T_ms"]["p50"], 5.0)
        self.assertEqual(r["binance"]["BTCUSDT"]["gaps_over_alert"], 1)  # the two-hour hole
        books = r["popdex_books"]["books1"]["symbols"]["BTCUSDT"]
        self.assertEqual(books["recv_minus_engine_ts_ms"]["p50"], 30.0)
        self.assertEqual(books["pushes_per_block"], 1.0)
        self.assertEqual(r["popdex_trades"]["BTCUSDT"]["trades"], 2)
        ev = r["events"]
        self.assertEqual(ev["outages"]["binance"]["count"], 1)
        self.assertEqual(ev["outages"]["binance"]["max_s"], 3.0)
        self.assertNotIn("popdex", ev["outages"])
        self.assertEqual(ev["still_down"], [])  # shutdown disconnects are not outages
        self.assertEqual(ev["outages"]["recorder"]["max_s"], 60.0)
        self.assertEqual(ev["recorder_starts"], 3)
        self.assertEqual(ev["unclean_restarts"], 1)
        self.assertEqual(ev["counts"]["popdex.error"], 1)
        chain = r["popdex_books"]["books1"]["chain"]
        self.assertGreater(chain["max_gap_any_symbol_s"], 3600)  # the missing hour
        self.assertEqual(chain["gaps_any_symbol_over_alert"], 1)
        text = format_summary(r)
        self.assertIn("缺整小时：2025-12-19T01", text)
        self.assertIn("断线：binance 1 次", text)
        self.assertIn("录制程序停过 1 次", text)
        self.assertIn("异常重启 1 次", text)
        self.assertNotIn("仍断开", text)

    def test_date_filter_and_empty_dir(self):
        self.assertEqual(summarize_recording(self.root, "2025-12-20")["streams"], {})
        empty = summarize_recording(self.root / "nothing")
        self.assertEqual(empty["hours_with_data"], 0)
        format_summary(empty)  # must not fail


if __name__ == "__main__":
    unittest.main()
