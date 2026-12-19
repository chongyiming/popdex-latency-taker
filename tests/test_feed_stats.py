import unittest

from popdex_taker.feed_stats import BinanceStats, BookStats, TradeStats
from popdex_taker.feeds.models import BinanceQuote, PopdexBook, PopdexTrade

T0_MS = 1_766_102_400_000


def book(symbol, block, recv_ms, engine_ms, bid="100", ask="101"):
    return PopdexBook("books1", symbol, block, engine_ms, engine_ms + 3, [[bid, "1"]], [[ask, "1"]], int(recv_ms * 1000))


class BookStatsTest(unittest.TestCase):
    def test_every_block_pushed_including_unchanged_books(self):
        stats = BookStats()
        for i in range(10):  # blocks 100..109, one push each, 100 ms apart, never changing
            stats.add(book("BTCUSDT", 100 + i, T0_MS + 100 * i + 20, T0_MS + 100 * i))
        r = stats.report()
        s = r["symbols"]["BTCUSDT"]
        self.assertEqual(s["messages"], 10)
        self.assertEqual(s["pushes_per_block"], 1.0)
        self.assertEqual(s["block_coverage_pct"], 100.0)
        self.assertEqual(s["unchanged_pushes_pct"], 100.0)
        self.assertEqual(s["recv_minus_engine_ts_ms"]["p50"], 20.0)
        self.assertEqual(s["push_ts_minus_engine_ts_ms"]["p50"], 3.0)
        chain = r["chain"]
        self.assertEqual(chain["avg_block_ms"], 100.0)
        self.assertEqual(chain["recv_interval_ms"]["p50"], 100.0)
        self.assertEqual(chain["engine_ts_interval_ms"]["p50"], 100.0)
        self.assertEqual(chain["head_jumps"], {"1": 9})

    def test_pushes_only_on_change(self):
        stats = BookStats()
        # BTC changes every block; ETH only on blocks 100, 104, 108
        for i in range(10):
            stats.add(book("BTCUSDT", 100 + i, T0_MS + 100 * i, T0_MS + 100 * i, bid=str(100 + i)))
            if i % 4 == 0:
                stats.add(book("ETHUSDT", 100 + i, T0_MS + 100 * i, T0_MS + 100 * i, bid=str(200 + i)))
        eth = stats.report()["symbols"]["ETHUSDT"]
        self.assertEqual(eth["messages"], 3)
        self.assertEqual(eth["block_coverage_pct"], round(100 * 3 / 9, 2))
        self.assertEqual(eth["unchanged_pushes_pct"], 0.0)
        btc = stats.report()["symbols"]["BTCUSDT"]
        self.assertEqual(btc["block_coverage_pct"], 100.0)

    def test_two_pushes_in_one_block(self):
        stats = BookStats()
        stats.add(book("BTCUSDT", 100, T0_MS, T0_MS))
        stats.add(book("BTCUSDT", 100, T0_MS + 10, T0_MS + 10, bid="99"))
        stats.add(book("BTCUSDT", 101, T0_MS + 100, T0_MS + 100))
        s = stats.report()["symbols"]["BTCUSDT"]
        self.assertEqual(s["pushes_per_block"], 1.5)

    def test_gaps_and_skipped_blocks(self):
        stats = BookStats(gap_alert_ms=2000)
        stats.add(book("BTCUSDT", 100, T0_MS, T0_MS))
        stats.add(book("BTCUSDT", 101, T0_MS + 100, T0_MS + 100))
        stats.add(book("BTCUSDT", 151, T0_MS + 5100, T0_MS + 5100))  # 5 s outage
        r = stats.report()
        s = r["symbols"]["BTCUSDT"]
        self.assertEqual(s["gaps_over_alert"], 1)
        self.assertEqual(s["max_gap_s"], 5.0)
        self.assertEqual(s["gap_examples"][0][1], 5.0)
        self.assertEqual(r["chain"]["head_jumps"], {"1": 1, "10+": 1})

    def test_recent_blocks_keep_engine_time_range(self):
        stats = BookStats(recent_blocks=3)
        stats.add(book("BTCUSDT", 100, T0_MS, T0_MS))
        stats.add(book("ETHUSDT", 100, T0_MS + 1, T0_MS - 40))
        for b in (101, 102, 103):
            stats.add(book("BTCUSDT", b, T0_MS + b, T0_MS + b))
        self.assertNotIn(100, stats.recent)  # only the last 3 blocks are kept
        stats2 = BookStats()
        stats2.add(book("BTCUSDT", 100, T0_MS, T0_MS))
        stats2.add(book("ETHUSDT", 100, T0_MS + 1, T0_MS - 40))
        self.assertEqual(stats2.recent[100][:2], [T0_MS - 40, T0_MS])


class BinanceStatsTest(unittest.TestCase):
    def test_lags_rate_and_gaps(self):
        stats = BinanceStats(gap_alert_ms=2000)
        for i in range(5):
            t = T0_MS + 100 * i
            stats.add(BinanceQuote("BTCUSDT", "1", "1", "2", "1", t, t + 1, 10 + i, (t + 4) * 1000))
        stats.add(BinanceQuote("BTCUSDT", "1", "1", "2", "1", T0_MS + 3400, T0_MS + 3401, 9, (T0_MS + 3404) * 1000))
        r = stats.report()["BTCUSDT"]
        self.assertEqual(r["messages"], 6)
        self.assertEqual(r["recv_minus_T_ms"]["p50"], 4.0)
        self.assertEqual(r["recv_minus_E_ms"]["p50"], 3.0)
        self.assertEqual(r["gaps_over_alert"], 1)
        self.assertEqual(r["update_id_backwards"], 1)


class TradeStatsTest(unittest.TestCase):
    def test_lags_and_notional(self):
        stats = TradeStats()
        stats.add(PopdexTrade("BTCUSDT", 5, T0_MS + 30, "1", "100000", "0.5", "Buy", T0_MS, (T0_MS + 50) * 1000))
        stats.add(PopdexTrade("BTCUSDT", 5, T0_MS + 30, "2", "bad", "0.5", "Buy", T0_MS, (T0_MS + 70) * 1000))
        r = stats.report()["BTCUSDT"]
        self.assertEqual(r["trades"], 2)
        self.assertEqual(r["notional_usd"], 50000.0)
        self.assertEqual(r["recv_minus_created_ms"]["p50"], 60.0)
        self.assertEqual(r["push_ts_minus_created_ms"]["p50"], 30.0)


if __name__ == "__main__":
    unittest.main()
