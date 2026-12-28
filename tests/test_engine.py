"""The trading engine with a fake clock: entries and when they are sent again, the filters,
exits (back at the fair price, the time limit, the stop), closeAll, REST checks and the risk
stops. No network: orders go to a recorder, pushes are made here."""

import itertools
import unittest
from dataclasses import replace
from decimal import Decimal as D

from popdex_taker.chain.client import RateLimited, SendResult
from popdex_taker.chain.encode import BUY, SELL
from popdex_taker.config import load_config
from popdex_taker.feeds.models import AccountOrder, AccountPosition
from popdex_taker.strategy.engine import Engine
from popdex_taker.strategy.signal import Book, Quote
from popdex_taker.symbols import SymbolSpec

BTC = SymbolSpec("BTCUSDT", 20000, "Trading", D("1"), D("0.0001"), D("0.0001"), D("10"), None, 20)
T0 = 1_800_000_000_000_000  # µs
FEE = D("0.00032")


class Recorder:
    def __init__(self):
        self.placed, self.close_alls, self.stops, self.rows, self.alerts = [], [], [], [], []
        self.reconciles = 0

    def place(self, order):
        self.placed.append(order)

    def close_all(self, symbol):
        self.close_alls.append(symbol)

    def reconcile_now(self):
        self.reconciles += 1

    def stop(self, reason, halt):
        self.stops.append((reason, halt))

    def log(self, row):
        self.rows.append(row)

    def alert(self, code, text, **fields):
        self.alerts.append(code)

    def of(self, kind):
        return [r for r in self.rows if r.get("type") == kind]


class Harness:
    """BTC on both exchanges at 88000 / 88010. After jump() Binance is at 88300 / 88310 and so are
    the prices PopDEX normally has then: its ask of 88010 is a buy with the limit 88216 (10 bp
    under the normal mid of 88305), and its bid is back where it belongs at 88300."""

    def __init__(self, **risk):
        self.cfg = load_config(None)
        self.cfg.strategy.symbols = ["BTCUSDT"]
        self.cfg.strategy.max_orders_at_once = 1  # most tests follow one order; SeveralAtOnceTest does not
        self.cfg.risk.daily_loss_limit_usd = 50.0
        for name, value in risk.items():
            assert hasattr(self.cfg.risk, name), name
            setattr(self.cfg.risk, name, value)
        self.t = T0
        self.rec = Recorder()
        self.health = None
        self.engine = Engine(self.cfg, {"BTCUSDT": BTC}, self.rec, clock=lambda: self.t, health=lambda: self.health)
        self.ids = itertools.count(1)
        self.block = 100

    def advance(self, ms):
        self.t += int(ms * 1000)

    def quote(self, bid, ask, lag_ms=0):
        T = self.t // 1000 - lag_ms
        self.engine.on_quote("BTCUSDT", Quote(D(bid), D(ask), T, T, self.t))

    def book(self, bid="88000", ask="88010", size="1", bids=None, asks=None):
        self.block += 1
        self.engine.on_book("BTCUSDT", Book(bids or [(D(bid), D(size))], asks or [(D(ask), D(size))], self.block,
                                            self.t // 1000, self.t))

    def warm(self, steps=200, **book):
        """Binance and PopDEX at the same prices for 50 s: the ratio is 1."""
        self.book(**book)
        for _ in range(steps):
            self.quote("88000", "88010")
            self.engine.tick()
            self.advance(250)
        assert self.engine.ready("BTCUSDT")

    def jump(self, bid="88300", ask="88310"):
        self.quote("88000", "88010")
        self.advance(50)
        self.quote(bid, ask)

    def run(self, ms, bid="88300", ask="88310"):
        """Time passes: Binance quotes and ticks every 50 ms."""
        for _ in range(int(ms // 50)):
            self.advance(50)
            self.quote(bid, ask)
            self.engine.tick()

    def sent(self, order, error_code=None):
        result = SendResult(tx_hash=None if error_code else "0xabc", accepted=error_code is None,
                            error_code=error_code, error_message="refused" if error_code else None,
                            sent_us=self.t, elapsed_us=20_000)
        self.engine.on_send_result(order.oid, result)

    def push(self, order, status, filled="0", price=None, oid=None, order_id=None, side=None):
        filled = D(filled)
        price = D(price) if price is not None else order.limit
        row = {"orderId": order_id or str(next(self.ids)), "clientOid": order.oid if oid is None else oid,
               "symbol": "BTCUSDT", "side": side or ("Buy" if order.side == BUY else "Sell"), "status": status,
               "price": str(price), "qty": str(order.qty if order else filled), "filledQty": str(filled),
               "filledQuoteQty": str(filled * price), "avgDealPrice": str(price) if filled else None,
               "reduceOnly": order.reduce_only if order else True, "timeInForce": "IOC",
               "feeDetail": [{"fee": str(filled * price * FEE)}]}
        self.engine.on_order_push(AccountOrder.from_push(row, self.block, None, self.t))

    def done(self, order, status, filled="0", price=None):
        self.sent(order)
        self.push(order, status, filled, price)

    def filled_long(self):
        """A buy entry that filled 0.0022 at 88010; the stale ask is gone."""
        self.warm()
        self.jump()
        entry = self.last
        self.done(entry, "FullyFilled", entry.qty, "88010")
        self.book(bid="88000", ask="88400")
        return entry

    @property
    def last(self):
        return self.rec.placed[-1]

    @property
    def st(self):
        return self.engine.states["BTCUSDT"]


class EntryTest(unittest.TestCase):
    def test_in_and_out_with_its_log_rows(self):
        h = Harness()
        entry = h.filled_long()
        self.assertEqual((entry.side, entry.limit, entry.qty, entry.reduce_only, entry.purpose),
                         (BUY, D("88216"), D("0.0022"), False, "entry"))
        self.assertTrue(entry.oid.startswith("e20000x") and len(entry.oid) <= 32)
        self.assertEqual(h.st.position, D("0.0022"))

        h.run(1500)
        h.book(bid="88301", ask="88311")  # PopDEX has caught up
        exit_ = h.last
        self.assertEqual((exit_.side, exit_.limit, exit_.qty, exit_.reduce_only, exit_.purpose, exit_.reason),
                         (SELL, D("88300"), D("0.0022"), True, "exit", "fair"))
        h.done(exit_, "FullyFilled", "0.0022", "88301")
        self.assertEqual((h.st.position, h.st.round, h.st.open_orders), (0, None, {}))

        trade = h.rec.of("trade")[-1]
        qty = D("0.0022")
        self.assertEqual(trade["pnl_usd"], qty * D("291") - qty * (D("88010") + D("88301")) * FEE)
        self.assertEqual((trade["side"], trade["hold_ms"], trade["exit_reason"], trade["exit_orders"]),
                         ("long", 1500, "fair", 1))
        rows = h.rec.of("order")
        self.assertEqual([(r["purpose"], r["reason"], r["status"]) for r in rows],
                         [("entry", None, "FullyFilled"), ("exit", "fair", "FullyFilled")])
        seen = rows[0]["seen"]
        self.assertEqual((seen["pd"]["ask"], seen["take_usd"]), (D("88010"), D("88010")))
        self.assertEqual((round(seen["fair"]["bid"]), round(seen["fair"]["ask"])), (88300, 88310))
        self.assertAlmostEqual(float(seen["edge_bp"]), 33.41, places=2)

    def test_a_short_entry(self):
        h = Harness()
        h.warm()
        h.jump("87700", "87710")
        self.assertEqual((h.last.side, h.last.limit), (SELL, D("87793")))  # ceil(87705 × 1.001 = 87792.705)
        h.done(h.last, "FullyFilled", h.last.qty, "88000")
        h.book(bid="87600", ask="87704")  # PopDEX has caught up: buy it back
        self.assertEqual((h.last.side, h.last.limit, h.last.reason), (BUY, D("87710"), "fair"))

    def test_a_wide_spread(self):
        """In from the normal mid, out at the normal bid. Where the usual spread is 33 bp, 10 bp under
        the mid would be a loss: it takes half that spread, both fees and 1 bp (16.5 + 6.4 + 1)."""
        h = Harness()
        h.warm(bid="87860", ask="88150")  # around Binance's mid
        h.jump()
        self.assertEqual(h.rec.placed, [])  # 17.6 bp under the normal mid of 88305
        h.jump("88400", "88410")
        self.assertEqual((h.last.side, h.last.limit), (BUY, D("88193")))  # 28.8 bp under 88405
        h.done(h.last, "FullyFilled", h.last.qty, "88150")
        h.book(bid="88258", ask="88511")
        self.assertEqual(len(h.rec.placed), 1)
        h.book(bid="88259", ask="88511")  # the normal bid
        self.assertEqual((h.last.side, h.last.limit, h.last.reason), (SELL, D("88259"), "fair"))

    def test_sent_again_while_the_price_is_there(self):
        h = Harness(max_pos_notional_usd=2000.0, max_gross_notional_usd=2000.0)
        h.warm()
        h.jump()
        self.assertEqual(len(h.rec.placed), 1)
        h.advance(10)
        h.quote("88300", "88310")  # the same price, only the sizes changed
        h.quote("88310", "88320")  # the limit moves by 10: under 2 bp (17.6)
        self.assertEqual(len(h.rec.placed), 1)
        h.quote("88330", "88340")
        self.assertEqual((len(h.rec.placed), h.last.limit), (2, D("88246")))  # the first answer is not in yet
        h.advance(50)
        h.book()  # a newer block still shows the old ask
        self.assertEqual(len(h.rec.placed), 3)
        h.book(ask="88320")  # gone
        self.assertEqual(len(h.rec.placed), 3)

    def test_size_limits_count_open_orders(self):
        h = Harness(order_notional_usd=200.0, max_pos_notional_usd=300.0)
        h.warm()
        h.jump()
        first = h.last
        self.assertEqual(first.qty, D("0.0022"))
        h.advance(110)
        h.book()
        # the first order counts as filled: 300 − 0.0022 × 88216 = 105.9 USD left
        self.assertEqual(h.last.qty, D("0.0012"))
        h.advance(110)
        h.book()
        self.assertEqual(len(h.rec.placed), 2)  # nothing left
        self.assertEqual(h.rec.of("signal")[-1]["decision"], "size")
        h.done(first, "Cancelled")  # got nothing: its room is free again
        self.assertEqual(h.last.qty, D("0.0018"))  # 158.8 USD at once: 106 of the 600 in all are taken
        h.advance(110)
        h.book()
        self.assertEqual((len(h.rec.placed), h.last.qty), (4, D("0.0004")))  # and the 35.3 the coin has left
        self.assertLessEqual(sum(o.qty * o.limit for o in h.rec.placed[1:]), 300)

    def test_filters_say_why_they_skipped(self):
        cases = {
            "lag": lambda h: h.quote("88300", "88310", lag_ms=151),
            "thin": lambda h: (h.book(size="0.0001"), h.jump()),  # 8.80 USDT: too small to sell again
            "crossed": lambda h: (h.book(bid="88020", ask="88010"), h.jump()),
            "warmup": lambda h: (setattr(h, "health", "warmup"), h.jump()),
            "stopping": lambda h: (setattr(h.engine, "stopping", True), h.jump()),
            "disabled": lambda h: (setattr(h.st, "disabled", "markout"), h.jump()),
        }
        for reason, act in cases.items():
            with self.subTest(reason):
                h = Harness()
                h.warm()
                act(h)
                self.assertEqual(h.rec.placed, [])
                self.assertEqual(h.rec.of("signal")[-1]["decision"], reason)
                n = len(h.rec.of("signal"))
                h.advance(100)
                h.book(size="0.0001" if reason == "thin" else "1", bid="88020" if reason == "crossed" else "88000")
                self.assertEqual(len(h.rec.of("signal")), n)  # at most one line a second

    def test_nothing_while_the_position_is_unclear(self):
        h = Harness()
        h.warm()
        h.st.unclear = "test"
        h.jump()
        self.assertEqual(h.rec.placed, [])

    def test_entries_per_minute(self):
        h = Harness(max_entries_per_min=2)
        h.warm()
        for _ in range(3):
            h.jump()
            h.advance(110)
            h.book()
            h.jump("88000", "88010")
        self.assertEqual(len(h.rec.placed), 2)
        self.assertEqual(h.rec.of("signal")[-1]["decision"], "entry_rate")


class SeveralAtOnceTest(unittest.TestCase):
    """The better the price, the more orders at the same moment: one for every 2 bp over the margin."""

    def harness(self, at_once=4, **risk):
        h = Harness(**{"max_pos_notional_usd": 2000.0, "max_gross_notional_usd": 2000.0, **risk})
        h.cfg.strategy.max_orders_at_once = at_once
        h.warm()
        return h

    def limits(self, h):
        return [o.limit for o in h.rec.placed]

    def test_one_order_for_every_step_the_price_is_better(self):
        cases = {
            ("88095", "88105"): ["88011"],  # the ask of 88010 is 10.2 bp under the normal mid: one order
            ("88115", "88125"): ["88031", "88014"],  # 12.5 bp
            ("88135", "88145"): ["88051", "88034", "88016"],  # 14.8 bp
            ("88300", "88310"): ["88216", "88199", "88181", "88163"],  # 33 bp: four at most
        }
        sizes = [D("0.0022"), D("0.0020"), D("0.0018"), D("0.0016")]  # 200 USD, then less and less of the 2000 is free
        for (bid, ask), limits in cases.items():
            with self.subTest(bid):
                h = self.harness()
                h.jump(bid, ask)
                self.assertEqual(self.limits(h), [D(x) for x in limits])
                self.assertEqual(len({o.oid for o in h.rec.placed}), len(limits))
                self.assertEqual([o.qty for o in h.rec.placed], sizes[:len(limits)])
                self.assertEqual({o.purpose for o in h.rec.placed}, {"entry"})

    def test_the_steps_start_where_a_wide_spread_puts_the_margin(self):
        h = Harness(max_pos_notional_usd=2000.0, max_gross_notional_usd=2000.0)
        h.cfg.strategy.max_orders_at_once = 4
        h.warm(bid="87860", ask="88150")  # 23.9 bp are needed instead of 10
        h.jump("88400", "88410")  # the ask of 88150 is 28.8 bp under
        self.assertEqual(self.limits(h), [D("88193"), D("88176"), D("88158")])

    def test_shorts_step_the_other_way(self):
        h = self.harness(at_once=3)
        h.jump("87700", "87710")
        self.assertEqual([o.side for o in h.rec.placed], [SELL] * 3)
        self.assertEqual(self.limits(h), [D("87793"), D("87811"), D("87828")])

    def test_the_position_limit_still_holds(self):
        h = self.harness(max_pos_notional_usd=400.0)  # twice the order size, as in the example config
        h.jump()
        self.assertEqual(self.limits(h), [D("88216"), D("88199"), D("88181")])  # the third only gets what is left
        self.assertEqual(h.rec.of("signal")[-1]["decision"], "size")  # there was no room for a fourth
        self.assertLessEqual(sum(o.qty * o.limit for o in h.rec.placed), 400)

    def test_the_rate_limit_still_holds(self):
        h = self.harness(max_entries_per_min=3)
        h.jump()
        self.assertEqual(len(h.rec.placed), 3)

    def test_sent_again_only_when_the_first_limit_moves(self):
        h = self.harness(at_once=2)
        h.jump()
        self.assertEqual(self.limits(h), [D("88216"), D("88199")])
        h.quote("88310", "88320")  # the first limit moves by 10: under 2 bp (17.6)
        self.assertEqual(len(h.rec.placed), 2)
        h.quote("88330", "88340")
        self.assertEqual(self.limits(h)[2:], [D("88246"), D("88228")])
        h.advance(100)
        h.book()  # a newer block still shows the old ask
        self.assertEqual(len(h.rec.placed), 6)

    def test_both_fill_and_one_exit_sells_everything(self):
        h = self.harness(at_once=2)
        h.jump()
        for order in list(h.rec.placed):
            h.done(order, "FullyFilled", order.qty, "88010")
        self.assertEqual(h.st.position, D("0.0042"))
        h.book(bid="88301", ask="88311")
        self.assertEqual((h.last.purpose, h.last.qty), ("exit", D("0.0042")))
        h.done(h.last, "FullyFilled", "0.0042", "88301")
        self.assertEqual((h.st.position, h.engine.counts["rounds"]), (0, 1))


class ManyCoinsTest(unittest.TestCase):
    def test_the_first_orders_leave_room_for_the_other_coins(self):
        h = Harness(order_notional_usd=500.0, max_pos_notional_usd=1500.0, max_gross_notional_usd=2000.0)
        coins = [f"C{i}USDT" for i in range(6)]  # all like BTC
        h.cfg.strategy.symbols = coins
        h.engine = Engine(h.cfg, {c: replace(BTC, symbol=c, symbol_id=20100 + i) for i, c in enumerate(coins)}, h.rec,
                          clock=lambda: h.t, health=lambda: None)

        def quotes(bid, ask):
            for c in coins:
                h.engine.on_quote(c, Quote(D(bid), D(ask), h.t // 1000, h.t // 1000, h.t))

        for c in coins:
            h.engine.on_book(c, Book([(D("88000"), D(1))], [(D("88010"), D(1))], 100, h.t // 1000, h.t))
        for _ in range(200):
            quotes("88000", "88010")
            h.engine.tick()
            h.advance(250)
        quotes("88300", "88310")
        self.assertEqual([o.symbol for o in h.rec.placed], coins)  # at 500 each, four would have taken it all
        self.assertEqual([round(o.qty * o.limit) for o in h.rec.placed], [494, 371, 282, 212, 159, 115])
        self.assertLess(sum(o.qty * o.limit for o in h.rec.placed), 2000)


class ExitTest(unittest.TestCase):
    def test_waits_until_popdex_is_back_where_it_belongs(self):
        h = Harness()
        h.filled_long()
        h.run(1000)
        h.book(bid="88299", ask="88309")
        self.assertEqual(len(h.rec.placed), 1)  # one tick short
        h.quote("88298", "88308")  # Binance comes down by 2
        self.assertEqual((h.last.purpose, h.last.limit), ("exit", D("88298")))

    def test_one_exit_order_at_a_time_until_nothing_is_left(self):
        h = Harness()
        h.filled_long()
        h.run(300)
        h.book(bid="88301", ask="88311")
        first = h.last
        h.advance(100)
        h.book(bid="88302", ask="88312")
        self.assertIs(h.last, first)  # its answer is not in yet
        h.done(first, "PartiallyFilledCancelled", "0.0010", "88301")
        self.assertEqual(h.st.position, D("0.0012"))
        h.advance(60)
        h.book(bid="88301", ask="88311")
        self.assertIs(h.last, first)  # 160 ms after it: too soon
        h.advance(50)
        h.engine.tick()  # does not wait for a new price
        second = h.last
        self.assertEqual((second.qty, second.limit, second.reason), (D("0.0012"), D("88300"), "fair"))
        h.done(second, "FullyFilled", "0.0012", "88301")
        self.assertEqual(h.rec.of("trade")[-1]["exit_orders"], 2)

    def test_out_at_the_market_when_the_time_is_up(self):
        h = Harness()
        h.filled_long()
        h.run(9900)
        self.assertEqual(len(h.rec.placed), 1)
        h.run(100)
        first = h.last
        self.assertEqual((first.side, first.limit, first.qty, first.reduce_only, first.reason),
                         (SELL, D("87956"), D("0.0022"), True, "time"))  # floor(88000 × 0.9995)
        h.done(first, "Cancelled")
        h.run(200)
        second = h.last
        self.assertIsNot(second, first)
        h.done(second, "FullyFilled", "0.0022", "88000")
        self.assertEqual(h.st.position, 0)
        trade = h.rec.of("trade")[-1]
        self.assertEqual((trade["exit_reason"], trade["exit_orders"]), ("time", 2))
        self.assertLess(trade["pnl_usd"], 0)

    def test_exits_that_never_fill_end_in_close_all(self):
        h = Harness()
        h.filled_long()
        for _ in range(420):
            h.run(50)
            for order in list(h.st.open_orders.values()):
                h.done(order, "Cancelled")
            if h.rec.close_alls:
                break
        self.assertEqual(h.st.closing, "stuck")
        self.assertAlmostEqual((h.t - h.st.round.opened_us) / 1e6, 20, delta=0.2)
        tries = h.st.round.exit_orders
        self.assertAlmostEqual(tries, 50, delta=3)  # one every 200 ms for the last 10 s
        h.run(1000)
        self.assertEqual(h.st.round.exit_orders, tries)  # waits for closeAll now

    def test_no_new_entry_on_a_side_we_are_leaving(self):
        h = Harness()
        h.filled_long()
        h.run(10_000)
        self.assertEqual(h.last.reason, "time")
        h.book(bid="87990", ask="88010")  # the old ask is back
        self.assertEqual(h.last.reason, "time")
        self.assertEqual(h.rec.of("signal")[-1]["decision"], "leaving")

    def test_the_time_limit_needs_no_binance_price(self):
        h = Harness()
        h.filled_long()
        h.advance(10_100)  # Binance is silent
        h.engine.tick()
        self.assertEqual((h.last.purpose, h.last.reason), ("exit", "time"))
        self.assertIsNone(h.last.seen["fair"])

    def test_stop_loss(self):
        h = Harness()
        h.filled_long()
        h.advance(100)
        h.book(bid="87700", ask="88400")  # 35 bp under the 88010 we paid, but Binance has not moved
        h.quote("87792", "87802")  # the normal bid is down 24.8 bp now
        self.assertEqual(len(h.rec.placed), 1)
        h.quote("87789", "87799")  # 25.1 bp
        self.assertEqual((h.last.reason, h.last.limit), ("stop", D("87656")))  # floor(87700 × 0.9995 = 87656.15)

    def test_stop_loss_without_a_binance_price(self):
        h = Harness()
        h.filled_long()
        h.advance(1100)  # Binance is silent: PopDEX's own best price counts
        h.book(bid="87792", ask="88400")
        self.assertEqual(len(h.rec.placed), 1)
        h.book(bid="87789", ask="88400")
        self.assertEqual((h.last.reason, h.last.limit), ("stop", D("87745")))  # floor(87789 × 0.9995 = 87745.1)

    def test_the_other_side_opens_while_we_leave(self):
        h = Harness()
        h.filled_long()
        h.advance(300)
        h.quote("87700", "87710")  # the bid of 88000 is now 34 bp too high
        exit_, short = h.rec.placed[-2:]
        self.assertEqual((exit_.purpose, exit_.side, exit_.limit, exit_.reduce_only), ("exit", SELL, D("87700"), True))
        self.assertEqual((short.purpose, short.side, short.limit, short.reduce_only), ("entry", SELL, D("87793"), False))
        h.done(short, "FullyFilled", "0.0022", "88000")  # lands first: it closes the long
        self.assertEqual(h.rec.of("trade")[-1]["exit_reason"], "entry")
        h.done(exit_, "Rejected")  # nothing left to reduce
        self.assertEqual((h.st.position, h.engine.counts["rejects"]), (0, 0))

    def test_a_fill_too_small_to_sell_goes_to_close_all(self):
        h = Harness()
        h.warm()
        h.jump()
        h.done(h.last, "PartiallyFilledCancelled", "0.0001", "88010")  # 8.80 USDT; the minimum is 10
        h.book(bid="88301", ask="88311")
        self.assertEqual((h.rec.close_alls, len(h.rec.placed)), (["BTCUSDT"], 1))
        self.assertNotIn("close_all", h.rec.alerts)  # nothing is wrong
        h.push(None, "FullyFilled", "0.0001", "88301", oid="", order_id="777", side="Sell")  # closeAll: no clientOid
        self.assertEqual(h.st.position, 0)
        self.assertEqual(h.rec.of("trade")[-1]["exit_reason"], "close_all")
        self.assertNotIn("outside_order", h.rec.alerts)
        h.engine.tick()
        self.assertIsNone(h.st.closing)

    def test_the_next_order_goes_as_soon_as_an_earlier_one_has_ended(self):
        h = Harness(max_pos_notional_usd=300.0)
        h.warm()
        h.jump()
        first = h.last
        for _ in range(2):  # two more blocks still show the old price
            h.advance(110)
            h.book()
        self.assertEqual(len(h.rec.placed), 2)  # an order of 200 and what is left of the 300 a coin may have
        self.assertEqual(h.rec.of("signal")[-1]["decision"], "size")
        h.done(first, "Cancelled")
        self.assertEqual((len(h.rec.placed), h.last.purpose), (3, "entry"))

    def test_a_small_fill_waits_for_the_orders_still_on_their_way(self):
        h = Harness()
        h.warm()
        h.jump()
        first = h.last
        h.advance(110)
        h.book()  # the next block still shows the old price: sent again
        second = h.last
        self.assertIsNot(first, second)
        h.done(first, "PartiallyFilledCancelled", "0.0001", "88010")  # 8.80 USDT
        h.book(bid="88301", ask="88311")
        self.assertEqual((h.rec.close_alls, len(h.rec.placed)), ([], 2))
        h.done(second, "FullyFilled", "0.0022", "88010")
        h.engine.tick()
        self.assertEqual((h.rec.close_alls, h.last.purpose, h.last.reason, h.last.qty), ([], "exit", "fair", D("0.0023")))

    def test_no_popdex_prices_then_close_all_then_stop(self):
        h = Harness()
        h.filled_long()
        h.advance(2100)
        h.engine.on_popdex_down()
        self.assertEqual(h.st.unclear, "popdex_down")
        h.engine.on_reconcile({"BTCUSDT": D("0.0022")})
        self.assertIsNone(h.st.unclear)
        h.advance(10_100)
        h.engine.tick()
        self.assertEqual(h.rec.close_alls, ["BTCUSDT"])
        h.advance(5100)
        h.engine.tick()
        self.assertEqual(h.rec.close_alls, ["BTCUSDT", "BTCUSDT"])
        h.advance(5100)
        h.engine.tick()
        self.assertEqual(h.rec.stops, [("close_all_failed", False)])

    def test_freeze_counts_the_final_close_all(self):
        h = Harness()
        h.filled_long()
        h.engine.freeze()
        h.push(None, "FullyFilled", "0.0022", "88000", oid="", order_id="900", side="Sell")
        self.assertEqual(h.rec.of("trade")[-1]["exit_reason"], "close_all")
        h.engine.finish()
        self.assertEqual(len(h.rec.of("trade")), 1)


class StateTest(unittest.TestCase):
    def test_order_without_push_asks_rest(self):
        h = Harness()
        h.warm()
        h.jump()
        h.sent(h.last)
        h.advance(3100)
        h.engine.tick()
        self.assertEqual(h.st.unclear, "order_timeout")
        self.assertGreaterEqual(h.rec.reconciles, 1)
        h.engine.on_reconcile({"BTCUSDT": D("0.0022")})  # it did fill
        self.assertIsNone(h.st.unclear)
        self.assertEqual(h.st.position, D("0.0022"))
        h.book(bid="88000", ask="88400")
        h.run(10_000)
        self.assertEqual((h.last.purpose, h.last.qty, h.last.reason), ("exit", D("0.0022"), "time"))
        h.done(h.last, "FullyFilled", "0.0022", "88000")
        self.assertIsNone(h.rec.of("trade")[-1]["pnl_usd"])  # what it cost is not known

    def test_an_order_we_did_not_send(self):
        h = Harness()
        h.warm()
        h.push(None, "FullyFilled", "0.01", "88000", oid="someone-else", order_id="55", side="Buy")
        self.assertIn("outside_order", h.rec.alerts)
        self.assertEqual(h.st.unclear, "outside_order")
        h.jump()
        self.assertEqual(h.rec.placed, [])
        h.advance(2100)
        h.engine.on_reconcile({"BTCUSDT": D("0.01")})
        self.assertIsNone(h.st.unclear)
        h.quote("88000", "88010")
        h.book(bid="88006", ask="88016")
        self.assertEqual((h.last.purpose, h.last.qty), ("exit", D("0.01")))  # the exits close it

    def test_rest_mismatch_needs_two_checks(self):
        h = Harness()
        h.warm()
        h.engine.on_reconcile({"BTCUSDT": D("0.5")})
        self.assertEqual(h.st.position, 0)
        h.engine.on_reconcile({"BTCUSDT": D("0.5")})
        self.assertEqual(h.st.position, D("0.5"))
        self.assertIn("rest_mismatch", h.rec.alerts)

    def test_position_push_mismatch(self):
        h = Harness()
        h.warm()
        h.engine.on_position_push(AccountPosition("BTCUSDT", "Long", "0.3", None, None, None, None, h.t))
        h.engine.tick()
        self.assertEqual(h.st.unclear, "position_push_mismatch")
        h.engine.on_reconcile({})
        self.assertIsNone(h.st.unclear)
        h.engine.tick()
        self.assertIsNone(h.st.unclear)  # the old push does not count again

    def test_rejects_stop_the_program(self):
        h = Harness(reject_limit=1)
        h.warm()
        for _ in range(2):
            h.jump()
            h.sent(h.last, error_code=-32000)
            h.advance(400)
            h.book()
            h.sent(h.last, error_code=-32000)
        self.assertEqual(h.rec.stops, [("too_many_rejects", False)])

    def test_429_pauses_sending(self):
        h = Harness()
        h.warm()
        h.jump()
        h.engine.on_send_error(h.last.oid, RateLimited(5))
        self.assertIn("rate_limited", h.rec.alerts)
        h.advance(400)
        h.book()
        self.assertEqual(len(h.rec.placed), 1)
        self.assertEqual(h.rec.of("signal")[-1]["decision"], "sends_paused")

    def test_used_up_quota_means_exits_only(self):
        h = Harness()
        h.filled_long()
        h.advance(300)
        h.book()
        h.sent(h.last, error_code=-32001)
        self.assertIn("quota", h.rec.alerts)
        h.run(1000)
        n = len(h.rec.placed)
        h.book(bid="88301", ask="88311")
        self.assertEqual(len(h.rec.placed), n)  # writes wait 10 s
        h.run(9100)
        self.assertEqual(h.last.purpose, "exit")
        h.done(h.last, "FullyFilled", "0.0022", "88301")
        h.book()
        self.assertEqual(h.rec.of("signal")[-1]["decision"], "quota_low")

    def test_daily_loss_stops_and_halts(self):
        h = Harness()
        h.engine.risk.start_day("2026-12-21", D("1000"))
        h.engine.on_equity(D("960"))
        self.assertEqual(h.rec.stops, [])
        h.engine.on_equity(D("949.99"))
        self.assertEqual(h.rec.stops, [("daily_loss", True)])
        self.assertTrue(h.engine.stopping)

    def test_markout_guard_turns_a_symbol_off(self):
        h = Harness(markout_guard_n=2)
        h.warm()
        for _ in range(2):
            h.jump()
            h.done(h.last, "FullyFilled", h.last.qty, "88010")
            h.book(bid="87990", ask="88400")
            h.run(6000, "88000", "88010")  # Binance is back down: no profit, and the 5 s result is in
            h.book(bid="88000", ask="88400")
            h.done(h.last, "FullyFilled", h.last.qty, "88000")
            h.book()
            h.run(1000, "88000", "88010")
        marks = [r for r in h.rec.of("markout") if r["horizon_s"] == 5.0]
        self.assertEqual(len(marks), 2)
        self.assertAlmostEqual(float(marks[0]["bp"]), -8.67, places=2)  # bid 87990, paid 88010, 2 × 3.2 bp of fees
        self.assertEqual(marks[0]["oid"], h.rec.placed[0].oid)
        self.assertEqual(h.st.disabled, "markout")
        self.assertIn("symbol_off", h.rec.alerts)
        h.jump()
        self.assertEqual(h.rec.of("signal")[-1]["decision"], "disabled")


if __name__ == "__main__":
    unittest.main()
