"""Fair price, signals, exit prices and the risk limits (no network)."""

import unittest
from decimal import Decimal as D

from popdex_taker.chain.client import Limits
from popdex_taker.chain.encode import BUY, SELL
from popdex_taker.config import load_config
from popdex_taker.risk import Risk
from popdex_taker.strategy.fair import FairPrice, RatioWindow
from popdex_taker.strategy.signal import BP, Book, Quote, exit_limit, find_signal

S = 1_000_000  # µs


def book(bids, asks):
    return Book([(D(p), D(q)) for p, q in bids], [(D(p), D(q)) for p, q in asks], 1, 0, 0)


class RatioWindowTest(unittest.TestCase):
    def test_median_leaves_out_the_newest_sample(self):
        w = RatioWindow(window_us=120 * S, max_samples=480)
        for i, v in enumerate(["1", "3", "2"]):
            w.add(i * S, D(v))
        self.assertEqual(w.count(2 * S), 2)
        self.assertEqual(w.median(2 * S), D(2))  # (1 + 3) / 2; the newest "2" is left out
        w.add(3 * S, D("100"))  # a jump: not used until the next sample
        self.assertEqual(w.median(3 * S), D(2))

    def test_old_samples_and_too_many_samples_drop_out(self):
        w = RatioWindow(window_us=10 * S, max_samples=480)
        w.add(0, D(5))
        w.add(1 * S, D(1))
        w.add(2 * S, D(1))
        self.assertEqual(w.median(2 * S), D(3))  # 5 and 1
        self.assertEqual(w.count(10_500_000), 1)  # the sample of t=0 is older than 10 s
        self.assertEqual(w.median(10_500_000), D(1))
        small = RatioWindow(window_us=100 * S, max_samples=3)
        for i in range(10):
            small.add(i * S, D(i))
        self.assertEqual(small.count(9 * S), 2)  # 3 samples in all, the newest left out
        self.assertEqual(small.median(9 * S), D("7.5"))


class FairPriceTest(unittest.TestCase):
    def setUp(self):
        self.cfg = load_config(None).strategy
        self.cfg.ratio_min_samples = 3

    def test_samples_every_250_ms_and_needs_enough_samples(self):
        fair = FairPrice(self.cfg)
        b = book([("100.2", "1")], [("100.4", "1")])
        q = Quote(D("100"), D("100.2"), 0, 0, 0)
        taken = 0
        for t_ms in range(0, 1100, 50):
            taken += fair.maybe_sample(t_ms * 1000, b, Quote(q.bid, q.ask, t_ms, t_ms, t_ms * 1000), S)
        self.assertEqual(taken, 5)  # 0, 250, 500, 750, 1000 ms
        self.assertIsNotNone(fair.ratios(1_000_000))
        f = fair.fair(Quote(D("200"), D("200"), 1000, 1000, 1_000_000), 1_000_000)
        self.assertEqual(f.r_bid, D("1.002"))
        self.assertEqual(f.e_bid, D("200.400"))
        self.assertEqual(f.e_ask, D("200") * (D("100.4") / D("100.2")))

    def test_skips_crossed_books_and_old_quotes(self):
        fair = FairPrice(self.cfg)
        crossed = book([("101", "1")], [("100", "1")])
        self.assertFalse(fair.maybe_sample(S, crossed, Quote(D(100), D(100), 1000, 1000, S), S))
        good = book([("100", "1")], [("101", "1")])
        old = Quote(D(100), D(101), 0, 0, 0)
        self.assertFalse(fair.maybe_sample(3 * S, good, old, S))  # 3 s old
        self.assertFalse(fair.maybe_sample(3 * S, None, old, S))
        self.assertIsNone(fair.ratios(3 * S))


class SignalTest(unittest.TestCase):
    th = 10 * BP

    def test_buy_when_the_popdex_ask_is_stale(self):
        b = book([("88000", "1")], [("88010", "0.5"), ("88100", "1"), ("88300", "2")])
        sig = find_signal(BUY, b, D("88300"), D("88310"), self.th, D(1))
        self.assertEqual(sig.limit, D("88211"))  # floor(88300 × 0.999 = 88211.7)
        self.assertEqual(sig.take_qty, D("1.5"))  # 88010 and 88100 are inside the limit, 88300 is not
        self.assertEqual(sig.take_notional, D("44005") + D("88100"))
        self.assertGreater(sig.edge_bp, 32)
        self.assertIsNone(find_signal(SELL, b, D("88300"), D("88310"), self.th, D(1)))

    def test_sell_when_the_popdex_bid_is_stale(self):
        b = book([("3000.0", "2"), ("2995.0", "1")], [("3000.5", "1")])
        sig = find_signal(SELL, b, D("2990"), D("2990.5"), self.th, D("0.1"))
        self.assertEqual(sig.limit, D("2993.5"))  # ceil(2990.5 × 1.001 = 2993.4905)
        self.assertEqual(sig.take_qty, D("3"))
        self.assertEqual(sig.side, SELL)

    def test_no_signal_inside_the_threshold(self):
        b = book([("88000", "1")], [("88010", "1")])
        self.assertIsNone(find_signal(BUY, b, D("88090"), D("88100"), self.th, D(1)))  # 88010 > 88001.9
        self.assertIsNotNone(find_signal(BUY, b, D("88100"), D("88110"), self.th, D(1)))  # 88010 <= 88011.9
        self.assertIsNone(find_signal(BUY, book([("1", "1")], []), D("88100"), D("88110"), self.th, D(1)))

    def test_exit_limits(self):
        b = book([("88000", "1")], [("88010", "1")])
        self.assertEqual(exit_limit(True, b, 5 * BP, D(1)), D("87956"))  # floor(88000 × 0.9995)
        self.assertEqual(exit_limit(False, b, 5 * BP, D(1)), D("88055"))  # ceil(88010 × 1.0005 = 88054.005)
        self.assertIsNone(exit_limit(True, book([], [("1", "1")]), 5 * BP, D(1)))


class RiskTest(unittest.TestCase):
    def setUp(self):
        self.cfg = load_config(None)
        self.cfg.risk.daily_loss_limit_usd = 50.0
        self.risk = Risk(self.cfg)

    def test_allowance_uses_the_three_limits(self):
        self.assertEqual(self.risk.allowance(D(0), D(0)), D(200))
        self.assertEqual(self.risk.allowance(D(300), D(300)), D(100))  # symbol limit 400
        self.assertEqual(self.risk.allowance(D(0), D(550)), D(50))  # gross limit 600
        self.assertEqual(self.risk.allowance(D(500), D(500)), D(0))

    def test_rejects_entry_rate_and_quota(self):
        for i in range(10):
            self.assertFalse(self.risk.note_reject(i * S))
        self.assertTrue(self.risk.note_reject(10 * S))  # the 11th within 60 s
        self.assertFalse(Risk(self.cfg).note_reject(0))
        for i in range(30):
            self.risk.note_entry(i * S)
        self.assertEqual(self.risk.entry_block(31 * S), "entry_rate")
        self.assertIsNone(self.risk.entry_block(61 * S))  # the first ones are a minute old
        self.risk.note_limits(Limits(write_quota=1999))
        self.assertEqual(self.risk.entry_block(100 * S), "quota_low")
        self.risk.note_limits(Limits(write_quota=5000, weight_used=950))
        self.assertEqual(self.risk.entry_block(100 * S), "ip_weight")

    def test_pauses_after_429_and_used_up_quota(self):
        self.risk.note_rate_limited(0, 2.5)
        self.assertFalse(self.risk.can_send(2 * S))
        self.assertTrue(self.risk.can_send(3 * S))
        self.risk.note_quota_used_up(10 * S)
        self.assertEqual(self.risk.entry_block(15 * S), "sends_paused")
        self.assertTrue(self.risk.can_send(20 * S))
        self.assertEqual(self.risk.entry_block(20 * S), "quota_low")

    def test_daily_loss(self):
        self.risk.start_day("2026-12-21", D("1000"))
        self.assertFalse(self.risk.note_equity(D("960")))
        self.assertEqual(self.risk.day_pnl(), D("-40"))
        self.assertTrue(self.risk.note_equity(D("950")))


if __name__ == "__main__":
    unittest.main()
