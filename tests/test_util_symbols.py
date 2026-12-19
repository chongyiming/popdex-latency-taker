import math
import unittest
from decimal import Decimal

from popdex_taker.symbols import ceil_to_step, floor_to_step, parse_symbols
from popdex_taker.util import Backoff, Reservoir, iso_utc, percentile, summarize

# two rows in the shape of GET /api/v1/config/symbols?category=Futures (values from 2026-12-19)
SYMBOLS_PAYLOAD = {
    "code": "200",
    "msg": "success",
    "data": [
        {"symbol": "BTCUSDT", "symbolId": "20000", "status": "Trading", "tickSize": "1", "lotSize": "0.0001",
         "minQty": "0.0001", "minNotional": "10", "maxNotional": "5000000", "defaultLeverage": "20"},
        {"symbol": "ETHUSDT", "symbolId": "20001", "status": "Trading", "tickSize": "0.1", "lotSize": "0.001",
         "minQty": "0.001", "minNotional": "10", "defaultLeverage": "20"},
        {"symbol": "BROKEN", "symbolId": "x"},
    ],
}


class UtilTest(unittest.TestCase):
    def test_percentile(self):
        values = [1.0, 2.0, 3.0, 4.0]
        self.assertEqual(percentile(values, 0), 1.0)
        self.assertEqual(percentile(values, 100), 4.0)
        self.assertAlmostEqual(percentile(values, 50), 2.5)
        self.assertTrue(math.isnan(percentile([], 50)))
        self.assertEqual(percentile([7.0], 99), 7.0)

    def test_summarize_ignores_missing_values(self):
        s = summarize([3, None, 1, float("nan"), 2])
        self.assertEqual((s["n"], s["min"], s["p50"], s["max"]), (3, 1.0, 2.0, 3.0))
        self.assertEqual(summarize([]), {"n": 0})

    def test_reservoir_keeps_a_fixed_size(self):
        r = Reservoir(size=100, seed=1)
        for i in range(10_000):
            r.add(i)
        self.assertEqual(len(r.values), 100)
        self.assertEqual(r.seen, 10_000)
        self.assertGreater(max(r.values), 5_000)  # later values do get in

    def test_backoff_grows_and_is_capped(self):
        b = Backoff(base_s=1.0, max_s=8.0)
        delays = [b.next_delay() for _ in range(8)]
        self.assertTrue(all(0.5 <= d <= 8.0 for d in delays))
        self.assertGreaterEqual(delays[-1], 4.0)
        b.reset()
        self.assertLessEqual(b.next_delay(), 1.0)

    def test_iso_utc(self):
        self.assertEqual(iso_utc(1_766_102_400_000_000), "2025-12-19T00:00:00Z")


class SymbolsTest(unittest.TestCase):
    def test_parse_symbols(self):
        specs = parse_symbols(SYMBOLS_PAYLOAD)
        self.assertEqual(sorted(specs), ["BTCUSDT", "ETHUSDT"])  # the broken row is skipped
        btc = specs["BTCUSDT"]
        self.assertEqual(btc.symbol_id, 20000)
        self.assertEqual(btc.tick_size, Decimal("1"))
        self.assertEqual(btc.lot_size, Decimal("0.0001"))
        self.assertEqual(btc.min_notional, Decimal("10"))
        self.assertIsNone(specs["ETHUSDT"].max_notional)

    def test_failed_response_raises(self):
        with self.assertRaises(RuntimeError):
            parse_symbols({"code": "500", "msg": "error"})

    def test_rounding_directions(self):
        tick = Decimal("0.1")
        self.assertEqual(floor_to_step(Decimal("3000.19"), tick), Decimal("3000.1"))  # buy limit: down
        self.assertEqual(ceil_to_step(Decimal("3000.11"), tick), Decimal("3000.2"))   # sell limit: up
        self.assertEqual(ceil_to_step(Decimal("3000.1"), tick), Decimal("3000.1"))    # already on a tick
        self.assertEqual(floor_to_step(Decimal("0.00379"), Decimal("0.001")), Decimal("0.003"))
        self.assertEqual(floor_to_step(Decimal("88123.9"), Decimal("1")), Decimal("88123"))


if __name__ == "__main__":
    unittest.main()
