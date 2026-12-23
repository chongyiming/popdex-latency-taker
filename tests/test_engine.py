"""The trading engine with a fake clock: entries, the 3.4 filters, resends, exits, closeAll,
REST checks and the risk stops. No network: orders go to a recorder, pushes are made here."""

import itertools
import unittest
from decimal import Decimal as D

from popdex_taker.chain.client import RateLimited, SendResult
from popdex_taker.chain.encode import BUY, SELL
from popdex_taker.config import load_config
from popdex_taker.feeds.models import AccountOrder, AccountPosition
from popdex_taker.strategy.engine import Engine
from popdex_taker.strategy.position import CLOSING_ALL, HOLDING
from popdex_taker.strategy.signal import Book, Quote
from popdex_taker.symbols import SymbolSpec

BTC = SymbolSpec("BTCUSDT", 20000, "Trading", D("1"), D("0.0001"), D("0.0001"), D("10"), None, 20)
T0 = 1_800_000_000_000_000  # µs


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
    def __init__(self, **risk):
        self.cfg = load_config(None)
        self.cfg.strategy.symbols = ["BTCUSDT"]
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

    def book(self, bid="88000", ask="88010", size="1", ts_ms=None, bids=None, asks=None):
        self.block += 1
        self.engine.on_book("BTCUSDT", Book(bids or [(D(bid), D(size))], asks or [(D(ask), D(size))], self.block,
                                            ts_ms if ts_ms is not None else self.t // 1000, self.t))

    def warm(self, steps=200):
        """Binance and PopDEX at the same prices for 50 s: both ratios are 1."""
        self.book()
        for _ in range(steps):
            self.quote("88000", "88010")
            self.engine.tick()
            self.advance(250)
        assert self.engine.ready("BTCUSDT")

    def jump(self, bid="88300", ask="88310"):
        self.quote("88000", "88010")
        self.advance(50)
        self.quote(bid, ask)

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
               "feeDetail": [{"fee": str((filled * price * D("0.00032")).quantize(D("0.000001")))}]}
        self.engine.on_order_push(AccountOrder.from_push(row, self.block, None, self.t))

    def filled_long(self):
        """A buy entry that filled 0.0022 at 88010."""
        self.warm()
        self.jump()
        entry = self.rec.placed[-1]
        self.sent(entry)
        self.push(entry, "FullyFilled", entry.qty, "88010")
        return entry

    @property
    def st(self):
        return self.engine.states["BTCUSDT"]


class EntryTest(unittest.TestCase):
    def test_entry_hold_exit_and_trade_row(self):
        h = Harness()
        entry = h.filled_long()
        self.assertEqual((entry.side, entry.limit, entry.qty, entry.reduce_only, entry.purpose),
                         (BUY, D("88211"), D("0.0022"), False, "entry"))
        self.assertTrue(entry.oid.startswith("e20000x") and len(entry.oid) <= 32)
        sig = h.rec.of("signal")[-1]
        self.assertEqual((sig["decision"], sig["side"], sig["limit"]), ("enter", "buy", D("88211")))
        self.assertEqual(h.st.position, D("0.0022"))
        self.assertEqual(h.st.trade.state, HOLDING)

        h.advance(1500)
        h.engine.tick()
        self.assertEqual(len(h.rec.placed), 1)  # still inside the 2 s hold
        h.advance(600)
        h.engine.tick()
        exit_ = h.rec.placed[-1]
        self.assertEqual((exit_.side, exit_.limit, exit_.qty, exit_.reduce_only, exit_.purpose),
                         (SELL, D("87956"), D("0.0022"), True, "exit"))
        h.sent(exit_)
        h.push(exit_, "FullyFilled", "0.0022", "88000")
        self.assertEqual(h.st.position, 0)
        self.assertIsNone(h.st.trade)
        trade = h.rec.of("trade")[-1]
        fees = (D("0.0022") * D("88010") * D("0.00032")).quantize(D("0.000001")) + \
            (D("0.0022") * D("88000") * D("0.00032")).quantize(D("0.000001"))
        self.assertEqual(trade["exit_reason"], "hold")
        self.assertEqual(trade["pnl_usd"], D("0.0022") * D("-10") - fees)
        self.assertEqual(trade["state"], "closed")
        self.assertEqual(len(h.rec.of("order")), 2)

    def test_a_short_entry(self):
        h = Harness()
        h.warm()
        h.jump("87700", "87710")
        order = h.rec.placed[-1]
        self.assertEqual((order.side, order.limit), (SELL, D("87798")))  # ceil(87710 × 1.001 = 87797.71)

    def test_filters_say_why_they_skipped(self):
        cases = {
            "lag": lambda h: h.quote("88300", "88310", lag_ms=150),
            "gap": lambda h: (h.advance(600), h.quote("88300", "88310")),
            "small": lambda h: (h.book(size="0.001"), h.jump()),
            "crossed": lambda h: (h.book(bid="88020", ask="88010"), h.jump()),
            "warmup": lambda h: (setattr(h, "health", "warmup"), h.jump()),
            "stopping": lambda h: (setattr(h.engine, "stopping", True), h.jump()),
            "disabled": lambda h: (setattr(h.st, "disabled", "markout"), h.jump()),
            "unclear": lambda h: (setattr(h.st, "unclear", "test"), h.jump()),
        }
        for reason, act in cases.items():
            with self.subTest(reason):
                h = Harness()
                h.warm()
                act(h)
                self.assertEqual(h.rec.placed, [])
                self.assertEqual(h.rec.of("signal")[-1]["decision"], reason)

    def test_only_new_signals(self):
        h = Harness()
        h.warm()
        h.health = "warmup"
        h.jump()
        h.health = None
        h.advance(50)
        h.quote("88300", "88310")  # it already held with the previous quote: not new
        self.assertEqual(h.rec.placed, [])
        self.assertEqual(h.engine.counts["not_new"], 1)
        h.cfg.strategy.require_new_signal = False
        h.advance(50)
        h.quote("88300", "88310")
        self.assertEqual(len(h.rec.placed), 1)

    def test_size_limits_count_open_orders(self):
        h = Harness(order_notional_usd=200.0, max_pos_notional_usd=300.0)
        h.warm()
        h.jump()
        first = h.rec.placed[-1]
        h.sent(first)
        self.assertEqual(first.qty, D("0.0022"))
        h.advance(150)
        h.book(ts_ms=h.t // 1000)  # one block later the stale ask is still there: resend
        resend = h.rec.placed[-1]
        self.assertEqual(resend.purpose, "resend")
        # the first order counts as filled: 300 − 0.0022 × 88211 = 105.9 USD left
        self.assertEqual(resend.qty, D("0.0012"))
        h.advance(150)
        h.book(ts_ms=h.t // 1000)
        self.assertEqual(len(h.rec.placed), 2)  # at most one resend
        h.push(first, "Cancelled")
        h.push(resend, "Cancelled")
        self.assertIsNone(h.st.trade)
        self.assertEqual(h.rec.of("trade")[-1]["state"], "missed")

    def test_no_resend_from_a_book_of_the_same_block(self):
        h = Harness()
        h.warm()
        h.jump()
        h.sent(h.rec.placed[-1])
        h.advance(150)
        h.book(ts_ms=h.t // 1000 - 100)  # block time is only 50 ms after our send
        self.assertEqual(len(h.rec.placed), 1)
        h.push(h.rec.placed[-1], "Cancelled")
        self.assertIsNotNone(h.st.trade)  # a resend may still come
        h.advance(350)
        h.engine.tick()
        self.assertIsNone(h.st.trade)
        self.assertEqual(h.rec.of("trade")[-1]["state"], "missed")


class ExitTest(unittest.TestCase):
    def test_caught_up(self):
        h = Harness()
        h.filled_long()
        h.advance(100)
        h.quote("88300", "88310")
        h.book(bid="88300", ask="88310")
        exit_ = h.rec.placed[-1]
        self.assertEqual((exit_.purpose, exit_.limit), ("exit", D("88255")))  # floor(88300 × 0.9995 = 88255.85)
        self.assertEqual(h.st.trade.exit_reason, "caught_up")

    def test_reverse_signal_exits_at_its_limit(self):
        h = Harness()
        h.filled_long()
        h.advance(100)
        h.quote("87700", "87710")  # PopDEX bid 88000 is now a sell signal
        exit_ = h.rec.placed[-1]
        self.assertEqual((exit_.side, exit_.limit, exit_.reduce_only), (SELL, D("87798"), True))
        self.assertEqual(h.st.trade.exit_reason, "reverse")

    def test_stop_loss(self):
        h = Harness()
        h.filled_long()
        h.advance(100)
        h.book(bid="87650", ask="87660")
        h.quote("87700", "87710")  # E_bid 87700: 35 bp under our 88010
        self.assertEqual(h.st.trade.exit_reason, "stop")
        self.assertEqual(h.rec.placed[-1].limit, D("87606"))  # floor(87650 × 0.9995 = 87606.175)

    def test_failed_exits_then_close_all(self):
        h = Harness()
        h.filled_long()
        h.advance(2100)
        h.engine.tick()
        for i in range(5):
            exit_ = h.rec.placed[-1]
            self.assertEqual(exit_.purpose, "exit")
            h.sent(exit_)
            h.push(exit_, "Cancelled")
            self.assertEqual(h.st.trade.exit_failures, i + 1)
            h.advance(100)
            h.engine.tick()
        self.assertEqual(h.rec.close_alls, ["BTCUSDT"])
        self.assertEqual(h.st.trade.state, CLOSING_ALL)
        self.assertIn("close_all", h.rec.alerts)
        h.push(None, "FullyFilled", "0.0022", "87990", oid="", order_id="777", side="Sell")  # closeAll: no clientOid
        self.assertEqual(h.st.position, 0)
        trade = h.rec.of("trade")[-1]
        self.assertEqual((trade["state"], trade["exit_reason"]), ("closed", "hold"))
        self.assertIsNotNone(trade["pnl_usd"])
        self.assertNotIn("outside_order", h.rec.alerts)

    def test_a_rest_under_the_minimum_value_goes_to_close_all_after_one_try(self):
        for refused in (True, False):
            h = Harness()
            h.warm()
            h.jump()
            entry = h.rec.placed[-1]
            h.sent(entry)
            h.push(entry, "PartiallyFilledCancelled", "0.0001", "88010")  # 8.80 USDT; the minimum is 10
            h.advance(2100)
            h.engine.tick()
            exit_ = h.rec.placed[-1]
            self.assertEqual((exit_.purpose, exit_.qty, exit_.reduce_only), ("exit", D("0.0001"), True))
            if refused:
                h.sent(exit_, error_code=13005)  # "Order value below minimum"
                self.assertEqual((h.rec.close_alls, len(h.rec.placed)), (["BTCUSDT"], 2))
                self.assertEqual(h.st.trade.state, CLOSING_ALL)
                self.assertEqual(h.rec.stops, [])
            else:
                h.sent(exit_)
                h.push(exit_, "FullyFilled", "0.0001", "88000")
                self.assertEqual((h.st.position, h.rec.close_alls), (0, []))

    def test_close_all_that_does_not_flatten_stops_the_program(self):
        h = Harness()
        h.filled_long()
        h.engine.on_popdex_down()
        h.engine.tick()
        self.assertEqual(h.rec.close_alls, ["BTCUSDT"])  # no book to exit at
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
        trade = h.rec.of("trade")[-1]
        self.assertEqual((trade["state"], trade["exit_reason"]), ("closed", "stop"))
        h.engine.finish()
        self.assertEqual(len(h.rec.of("trade")), 1)


class StateTest(unittest.TestCase):
    def test_order_without_push_asks_rest(self):
        h = Harness()
        h.warm()
        h.jump()
        h.sent(h.rec.placed[-1])
        h.advance(3100)
        h.engine.tick()
        self.assertEqual(h.st.unclear, "order_timeout")
        self.assertGreaterEqual(h.rec.reconciles, 1)
        h.engine.on_reconcile({"BTCUSDT": D("0.0022")})  # it did fill
        self.assertIsNone(h.st.unclear)
        self.assertEqual(h.st.position, D("0.0022"))
        self.assertEqual(h.st.trade.state, HOLDING)
        h.engine.tick()
        exit_ = h.rec.placed[-1]  # it filled when it was sent, more than 2 s ago
        self.assertEqual((exit_.purpose, exit_.qty, exit_.reduce_only), ("exit", D("0.0022"), True))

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
        self.assertEqual(h.st.trade.note, "outside_order")  # adopted, so the exits close it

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
            h.sent(h.rec.placed[-1], error_code=-32000)
            h.advance(400)
            h.engine.tick()
        self.assertEqual(h.rec.stops, [("too_many_rejects", False)])
        self.assertEqual(h.engine.counts["rejects"], 2)

    def test_429_pauses_sending(self):
        h = Harness()
        h.warm()
        h.jump()
        h.engine.on_send_error(h.rec.placed[-1].oid, RateLimited(5))
        self.assertIn("rate_limited", h.rec.alerts)
        h.advance(400)
        h.engine.tick()
        h.jump()
        self.assertEqual(len(h.rec.placed), 1)
        self.assertEqual(h.rec.of("signal")[-1]["decision"], "sends_paused")

    def test_used_up_quota_means_exits_only(self):
        h = Harness()
        h.warm()
        h.jump()
        h.sent(h.rec.placed[-1], error_code=-32001)
        self.assertIn("quota", h.rec.alerts)
        h.advance(10_100)
        h.engine.tick()
        h.warm(steps=4)
        h.jump()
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
            entry = h.rec.placed[-1]
            h.sent(entry)
            h.push(entry, "FullyFilled", entry.qty, "88010")
            for _ in range(9):  # 2.25 s: the hold exit goes out
                h.advance(250)
                h.quote("88000", "88010")
                h.engine.tick()
            exit_ = h.rec.placed[-1]
            h.sent(exit_)
            h.push(exit_, "FullyFilled", exit_.qty, "88000")
            for _ in range(12):  # 3 s more: the 5 s result of this entry is in
                h.advance(250)
                h.quote("88000", "88010")
                h.engine.tick()
        marks = [r for r in h.rec.of("markout") if r["horizon_s"] == 5.0]
        self.assertEqual(len(marks), 2)
        self.assertLess(marks[0]["bp"], 0)  # bid 88000 vs 88010 paid, minus 2 × 3.2 bp
        self.assertEqual(h.st.disabled, "markout")
        self.assertIn("symbol_off", h.rec.alerts)
        h.jump()
        self.assertEqual(h.rec.of("signal")[-1]["decision"], "disabled")


if __name__ == "__main__":
    unittest.main()
