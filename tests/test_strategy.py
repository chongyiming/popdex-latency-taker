"""Fair price, signals, exit prices and the risk limits (no network)."""

import unittest
from decimal import Decimal as D

from popdex_taker.chain.client import Limits
from popdex_taker.chain.encode import BUY, SELL
from popdex_taker.config import load_config
from popdex_taker.risk import Risk
from popdex_taker.strategy.fair import FairPrice, RatioWindow
from popdex_taker.strategy.signal import (BP, Book, Quote, Sent, fair_exit, find_signal, market_block, market_exit,
                                          send_again)

S = 1_000_000  # µs


def book(bids, asks, block=1):
    return Book([(D(p), D(q)) for p, q in bids], [(D(p), D(q)) for p, q in asks], block, 0, 0)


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
        same = fair.fair(q, 1_000_000)
        self.assertEqual((same.bid, same.ask), (D("100.2"), D("100.4")))  # exactly, not a last digit off
        self.assertEqual(same.mid, D("100.3"))
        self.assertEqual((same.out(BUY), same.out(SELL)), (same.bid, same.ask))  # a long is sold at the bid
        up = fair.fair(Quote(D("200"), D("202"), 1000, 1000, 1_000_000), 1_000_000)  # Binance mid 100.1 -> 201
        self.assertAlmostEqual(float(up.bid), 201 * 100.2 / 100.1, places=9)
        self.assertAlmostEqual(float(up.ask), 201 * 100.4 / 100.1, places=9)

    def test_skips_crossed_books_and_old_quotes(self):
        fair = FairPrice(self.cfg)
        crossed = book([("101", "1")], [("100", "1")])
        self.assertFalse(fair.maybe_sample(S, crossed, Quote(D(100), D(100), 1000, 1000, S), S))
        good = book([("100", "1")], [("101", "1")])
        old = Quote(D(100), D(101), 0, 0, 0)
        self.assertFalse(fair.maybe_sample(3 * S, good, old, S))  # 3 s old
        self.assertFalse(fair.maybe_sample(3 * S, None, old, S))
        self.assertFalse(fair.ready(3 * S))
        self.assertIsNone(fair.fair(old, 3 * S))


class SignalTest(unittest.TestCase):
    margin = 10 * BP

    def test_buy_when_the_popdex_ask_is_stale(self):
        b = book([("88000", "1")], [("88010", "0.5"), ("88100", "1"), ("88300", "2")])
        sig = find_signal(BUY, b, D("88305"), self.margin, D(1))
        self.assertEqual((sig.side, sig.limit), (BUY, D("88216")))  # floor(88305 × 0.999 = 88216.695)
        self.assertEqual(sig.take_usd, D("44005") + D("88100"))  # 88300 is past the limit
        self.assertAlmostEqual(float(sig.edge_bp), 33.41, places=2)
        self.assertIsNone(find_signal(SELL, b, D("88305"), self.margin, D(1)))

    def test_sell_when_the_popdex_bid_is_stale(self):
        b = book([("3000.0", "2"), ("2995.0", "1"), ("2990", "1")], [("3000.5", "1")])
        sig = find_signal(SELL, b, D("2990.25"), self.margin, D("0.1"))
        self.assertEqual((sig.side, sig.limit), (SELL, D("2993.3")))  # ceil(2990.25 × 1.001 = 2993.24025)
        self.assertEqual(sig.take_usd, D("6000") + D("2995"))

    def test_no_signal_inside_the_margin(self):
        b = book([("88000", "1")], [("88010", "1")])
        self.assertIsNone(find_signal(BUY, b, D("88098"), self.margin, D(1)))  # 88010 > 88009.902
        self.assertIsNotNone(find_signal(BUY, b, D("88099"), self.margin, D(1)))  # 88010 <= 88010.901
        self.assertIsNone(find_signal(BUY, book([("1", "1")], []), D("88100"), self.margin, D(1)))

    def test_what_speaks_against_an_entry(self):
        now, good = Quote(D(88300), D(88310), 1000, 1000, 1_050_000), book([("88000", "1")], [("88010", "1")])
        late = Quote(D(88300), D(88310), 1000, 1000, 1_101_000)
        sig = find_signal(BUY, good, D("88305"), self.margin, D(1))
        self.assertIsNone(market_block(now, good, sig, 100, D(10)))
        self.assertEqual(market_block(late, good, sig, 100, D(10)), "lag")  # Binance's message took 101 ms
        self.assertEqual(market_block(now, book([("88020", "1")], [("88010", "1")]), sig, 100, D(10)), "crossed")
        small = find_signal(BUY, book([("88000", "1")], [("88010", "0.0001")]), D("88305"), self.margin, D(1))
        self.assertEqual(market_block(now, good, small, 100, D(10)), "thin")  # 8.80 USDT

    def test_out_once_the_price_is_back(self):
        b = book([("88005", "1"), ("88000", "1")], [("88015", "1")])
        sig = fair_exit(SELL, b, D("88005.4"), D(1))  # to the nearest tick: 88005
        self.assertEqual((sig.side, sig.limit, sig.take_usd), (SELL, D("88005"), D("88005")))
        self.assertIsNone(fair_exit(SELL, b, D("88005.6"), D(1)))  # one tick short
        self.assertEqual(fair_exit(BUY, b, D("88014.6"), D(1)).limit, D("88015"))
        self.assertIsNone(fair_exit(BUY, b, D("88014.4"), D(1)))
        self.assertIsNone(fair_exit(SELL, book([], [("1", "1")]), D(1), D(1)))

    def test_out_at_the_market(self):
        b = book([("88000", "1"), ("87950", "1")], [("88010", "1")])
        sig = market_exit(SELL, b, 5 * BP, D(1))
        self.assertEqual((sig.limit, sig.take_usd, sig.edge_bp), (D("87956"), D("88000"), None))  # floor(88000 × 0.9995)
        self.assertEqual(market_exit(BUY, b, 5 * BP, D(1)).limit, D("88055"))  # ceil(88010 × 1.0005 = 88054.005)
        self.assertIsNone(market_exit(SELL, book([], [("1", "1")]), 5 * BP, D(1)))

    def test_when_an_entry_is_sent_again(self):
        b = book([("88000", "1")], [("88010", "1")], block=7)
        sig = find_signal(BUY, b, D("88305"), self.margin, D(1))  # limit 88216
        step = 2 * BP  # 17.6
        self.assertTrue(send_again(None, sig, b, step))
        self.assertFalse(send_again(Sent(D("88216"), 7), sig, b, step))
        self.assertTrue(send_again(Sent(D("88216"), 6), sig, b, step))  # a newer block still shows the price
        self.assertTrue(send_again(Sent(D("88198"), 7), sig, b, step))  # the limit has moved up by 18
        self.assertFalse(send_again(Sent(D("88199"), 7), sig, b, step))
        self.assertFalse(send_again(Sent(D("88300"), 7), sig, b, step))  # moved back: the last order covers it
        down = find_signal(SELL, b, D("87700"), self.margin, D(1))  # limit 87788
        self.assertTrue(send_again(Sent(D("87806"), 7), down, b, step))
        self.assertFalse(send_again(Sent(D("87700"), 7), down, b, step))


class RiskTest(unittest.TestCase):
    def setUp(self):
        self.cfg = load_config(None)
        self.cfg.risk.daily_loss_limit_usd = 50.0
        self.risk = Risk(self.cfg)

    def test_allowance_uses_the_three_limits(self):
        self.assertEqual(self.risk.allowance(D(0), D(0)), D(200))
        self.assertEqual(self.risk.allowance(D(300), D(300)), D(100))  # symbol limit 400
        self.assertEqual(self.risk.allowance(D(0), D(350)), D(200))  # 250 of the 600 in all are free: a full order
        self.assertEqual(self.risk.allowance(D(0), D(550)), D(50))
        self.assertEqual(self.risk.allowance(D(0), D(585)), D(0))  # 15: not worth an order
        self.assertEqual(self.risk.allowance(D(500), D(500)), D(0))

    def test_every_order_has_the_full_size_while_there_is_room(self):
        self.cfg.risk.max_gross_notional_usd = 2000.0
        cases = {  # order, per symbol: the sizes on one symbol, and on several symbols
            (300.0, 300.0): ([300], [300] * 6 + [200]),
            (200.0, 200.0): ([200], [200] * 10),
            (500.0, 1500.0): ([500] * 3, [500] * 4),
        }
        for (self.cfg.risk.order_notional_usd, self.cfg.risk.max_pos_notional_usd), sizes in cases.items():
            with self.subTest(sizes):
                risk = Risk(self.cfg)
                self.assertEqual((risk.sizes(one_symbol=True), risk.sizes(one_symbol=False)), sizes)

    def test_rejects_entry_rate_and_quota(self):
        for i in range(10):
            self.assertFalse(self.risk.note_reject(i * S))
        self.assertTrue(self.risk.note_reject(10 * S))  # the 11th within 60 s
        self.assertFalse(Risk(self.cfg).note_reject(0))
        for i in range(120):
            self.risk.note_entry(i * S // 4)
        self.assertEqual(self.risk.entry_block(31 * S), "entry_rate")
        self.assertIsNone(self.risk.entry_block(60 * S))  # the first one is a minute old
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
