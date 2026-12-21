"""backtest: replaying recorded data at a given order speed (modes/backtest.py)."""

import contextlib
import io
import random
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from popdex_taker.__main__ import main
from popdex_taker.chain.encode import BUY, SELL
from popdex_taker.config import load_config
from popdex_taker.modes.backtest import (BLOCK_US, Backtest, format_backtest, in_both, minus_ours, run_backtest,
                                         walk)
from popdex_taker.storage import Recorder
from popdex_taker.strategy.fair import Fair
from popdex_taker.strategy.signal import Book, find_signal
from popdex_taker.symbols import parse_symbols
from popdex_taker.util import dumps
from tests.fake_popdex import SYMBOLS

D = Decimal
T0 = int(datetime(2026, 12, 19, tzinfo=timezone.utc).timestamp()) * 1_000_000
JUMP_US = 40_000_000  # Binance moves 40 s in: the fair price has its 120 samples by then
PUSH_US = 40_000  # a PopDEX book arrives 40 ms after its block
HEAD = 1000 + (JUMP_US - PUSH_US) // BLOCK_US  # the newest block seen when Binance moves
SPECS = parse_symbols({"code": "200", "data": list(SYMBOLS.values())})
LONG_PNL = D("0.446316992")  # 0.0019 BTC bought at 100001, sold at 100300, 3.2 bp fee on each side
SHORT_PNL = D("0.47019136")  # 0.0020 BTC sold at 100000, bought back at 99701


def market(bn_after=(100300, 100301), stale_blocks=2, stale_size="0.01", seconds=46, events=(), every_block=True):
    """Rows of a BTC market: a Binance quote every 20 ms and a PopDEX book every block
    (every_block=False: only when it changes, as PopDEX does). At JUMP_US Binance moves;
    PopDEX keeps its old book for stale_blocks more blocks after the newest one seen then,
    and then shows Binance's prices."""
    rows = [(T0, "event", {"recv_us": T0, "feed": feed, "event": "connected"}) for feed in ("binance", "popdex")]
    rows += [(T0 + t, "event", {"recv_us": T0 + t, "feed": feed, "event": event}) for t, feed, event in events]
    end = T0 + seconds * 1_000_000
    for u, t in enumerate(range(T0, end, 20_000)):
        bid, ask = (100000, 100001) if t - T0 < JUMP_US else bn_after
        rows.append((t, "bn", [t, "BTCUSDT", f"{bid}.0", "1.5", f"{ask}.0", "2.5", t // 1000 - 2, t // 1000 - 2, u]))
    old = ([["100000.0", "0.05"], ["99999.0", "0.05"]], [["100001.0", stale_size], ["100250.0", "0.05"]])
    bid, ask = bn_after
    new = ([[f"{bid}.0", "0.05"], [f"{bid - 1}.0", "0.05"]], [[f"{ask}.0", "0.05"], [f"{ask + 1}.0", "0.05"]])
    for i in range((end - T0) // BLOCK_US):
        block, t = 1000 + i, T0 + i * BLOCK_US
        bids, asks = old if block <= HEAD + stale_blocks else new
        if not every_block and block not in (1000, HEAD + stale_blocks + 1):
            continue
        rows.append((t + PUSH_US, "book", [t + PUSH_US, "BTCUSDT", block, t // 1000, t // 1000 + 5, bids, asks]))
    rows.sort(key=lambda r: r[0])
    return rows


def replay(rows, blocks=(1, 2, 3), thresholds=(10.0,)) -> Backtest:
    bt = Backtest(load_config(None), SPECS, ["BTCUSDT"], list(blocks), list(thresholds), 200.0)
    bt.run(rows)
    return bt


def combo(bt: Backtest, k: int, rule: str, th: float = 10.0):
    return next(c for c in bt.combos if c.k == k and c.rule == rule and c.th_bp == th)


class FillTest(unittest.TestCase):
    def test_stale_price_for_two_blocks(self):
        for every_block in (True, False):
            with self.subTest(every_block=every_block):
                self._two_blocks(replay(market(stale_blocks=2, every_block=every_block)), every_block)

    def _two_blocks(self, bt: Backtest, every_block: bool):
        for k in (1, 2, 3):
            for rule in ("optimistic", "conservative"):
                c = combo(bt, k, rule)
                self.assertEqual(c.decisions, {"enter": 1}, (k, rule))
                if (k, rule) == (3, "conservative"):  # its block is the one where the price went
                    self.assertEqual(c.closed, [])
                    self.assertEqual(c.counts["missed"], 1)
                    continue
                self.assertEqual(len(c.closed), 1, (k, rule))
                trade = c.closed[0]
                self.assertTrue(trade["long"])
                self.assertEqual(trade["qty"], D("0.0019"))
                self.assertEqual(trade["pnl"], LONG_PNL)
                self.assertEqual(trade["exit_reason"], "caught_up")
        self.assertEqual(combo(bt, 1, "conservative").counts["resend"], 0)  # filled before a newer book came
        if every_block:  # a newer book still showed the price and the fill was not known yet: sent again
            self.assertEqual(combo(bt, 2, "conservative").counts["resend"], 1)
        self.assertEqual(bt.active["BTCUSDT"], 0)
        self.assertEqual(sum(bt.pending.values(), []), [])

    def test_stale_price_gone_in_the_next_block(self):
        bt = replay(market(stale_blocks=0))
        filled = {(c.k, c.rule) for c in bt.combos if c.closed}
        self.assertEqual(filled, {(1, "optimistic")})  # only if we were first in the very next block
        for c in bt.combos:
            self.assertEqual(c.decisions, {"enter": 1})

    def test_short(self):
        bt = replay(market(bn_after=(99700, 99701)), blocks=(1,))
        trade = combo(bt, 1, "conservative").closed[0]
        self.assertFalse(trade["long"])
        self.assertEqual(trade["qty"], D("0.0020"))
        self.assertEqual(trade["pnl"], SHORT_PNL)

    def test_price_never_catches_up_exits_on_time(self):
        bt = replay(market(stale_blocks=10_000))
        for c in bt.combos:
            self.assertEqual([t["exit_reason"] for t in c.closed], ["hold"])  # once: the same stale price is not new
            self.assertLess(c.closed[0]["pnl"], 0)
            self.assertGreater(c.counts["not_new"], 0)

    def test_data_ends_with_a_position(self):
        bt = replay(market(stale_blocks=10_000, seconds=41), blocks=(1,))
        trade = combo(bt, 1, "conservative").closed[0]
        self.assertEqual(trade["exit_reason"], "end_of_data")
        self.assertLess(trade["pnl"], 0)


class FilterTest(unittest.TestCase):
    def test_too_little_at_the_stale_price(self):
        bt = replay(market(stale_size="0.001"))  # 100 USDT < 300
        for c in bt.combos:
            self.assertEqual(c.decisions, {"small": 1})
            self.assertGreater(c.counts["not_new"], 0)
            self.assertEqual(c.closed, [])

    def test_just_over_the_threshold(self):
        bt = replay(market(bn_after=(100102, 100103)), blocks=(1,), thresholds=(10.0, 15.0))
        self.assertEqual(combo(bt, 1, "conservative", 10.0).decisions, {"enter": 1})  # 10.1 bp
        self.assertEqual(len(combo(bt, 1, "conservative", 10.0).closed), 1)
        self.assertEqual(combo(bt, 1, "conservative", 15.0).decisions, {})

    def test_waits_after_a_reconnect(self):
        down = JUMP_US - 5_000_000
        bt = replay(market(events=[(down, "popdex", "disconnected"), (down + 1000, "popdex", "connected")]))
        for c in bt.combos:
            self.assertEqual(c.decisions, {"feeds": 1})
            self.assertGreater(c.counts["not_new"], 0)
            self.assertEqual(c.closed, [])

    def test_a_drop_clears_the_books(self):
        bt = Backtest(load_config(None), SPECS, ["BTCUSDT"], [1], [10.0], 200.0)
        for t, kind, row in market(seconds=2):
            if kind == "book":
                bt.on_book(row)
        self.assertIn("BTCUSDT", bt.books)
        bt.on_event({"recv_us": T0 + 2_000_000, "feed": "popdex", "event": "disconnected"})
        self.assertEqual(bt.books, {})
        self.assertEqual(bt._health(T0 + 2_000_000), "feeds")

    def test_fast_check_never_hides_a_signal(self):
        bt = Backtest(load_config(None), SPECS, ["BTCUSDT"], [1], [10.0], 200.0)
        rng = random.Random(7)
        tick, th = SPECS["BTCUSDT"].tick_size, D("0.001")
        found = 0
        for i in range(3000):
            r_bid, r_ask = (D(str(round(rng.uniform(0.997, 1.003), 6))) for _ in range(2))
            bn_bid = D(rng.randrange(90_000, 110_000))
            bn_ask = bn_bid + rng.randrange(1, 5)
            e_bid, e_ask = bn_bid * r_bid, bn_ask * r_ask
            near = D(str(rng.uniform(-0.0003, 0.0003)))  # around the threshold
            if i % 2:
                pd_bid = (e_ask * (1 + th + near)).to_integral_value()
                pd_ask = pd_bid + rng.randrange(1, 30)
            else:
                pd_ask = (e_bid * (1 - th + near)).to_integral_value()
                pd_bid = pd_ask - rng.randrange(1, 30)
            book = Book([(pd_bid, D(1))], [(pd_ask, D(1))], 1, 0, 0)
            fair = Fair(r_bid, r_ask, e_bid, e_ask)
            bt.r["BTCUSDT"] = (float(r_bid), float(r_ask))
            bt.best["BTCUSDT"] = (float(pd_bid), float(pd_ask))
            row = [0, "BTCUSDT", str(bn_bid), "1", str(bn_ask), "1", 0, 0, 0]
            if any(find_signal(side, book, fair.e_bid, fair.e_ask, th, tick) for side in (BUY, SELL)):
                found += 1
                self.assertTrue(bt._promising("BTCUSDT", row), (r_bid, r_ask, bn_bid, bn_ask, pd_bid, pd_ask))
        self.assertGreater(found, 500)


class LevelsTest(unittest.TestCase):
    def test_walk(self):
        asks = [(D(100), D(1)), (D(101), D(2)), (D(102), D(5))]
        self.assertEqual(walk(asks, D(101), D("2.5"), True), (D("2.5"), D("251.5"), [(D(100), D(1)), (D(101), D("1.5"))]))
        self.assertEqual(walk(asks, None, D(10), True)[:2], (D(8), D(812)))
        bids = [(D(99), D(1)), (D(98), D(2))]
        self.assertEqual(walk(bids, D(99), D(5), False)[:2], (D(1), D(99)))

    def test_in_both_and_minus_ours(self):
        self.assertEqual(in_both([(D(100), D(1)), (D(101), D(2))], [(D(101), D(1)), (D(102), D(3))]),
                         [(D(101), D(1))])
        used = {D(100): (D(1), D("0.4")), D(101): (D(3), D(1))}  # 101 has changed since: forgotten
        self.assertEqual(minus_ours([(D(100), D(1)), (D(101), D(2))], used), [(D(100), D("0.6")), (D(101), D(2))])
        self.assertEqual(minus_ours([(D(100), D(1))], {D(100): (D(1), D(1))}), [])


class FilesTest(unittest.TestCase):
    def test_from_recorded_files_and_command_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rec = Recorder(root)
            streams = {"bn": "bn_bbo", "book": "pd_books5", "event": "events"}
            for t, kind, row in market():
                rec.write(streams[kind], row, t)
            rec.close_all()
            (root / "meta").mkdir()
            (root / "meta" / "symbols_20261219T000000Z.json").write_text(
                dumps({"code": "200", "data": list(SYMBOLS.values())}), encoding="utf-8")

            rep = run_backtest(load_config(None), root, symbols=["BTCUSDT"], thresholds=[10.0])
            by = {(c["k"], c["rule"]): c for c in rep["combos"]}
            self.assertEqual(by[(2, "conservative")]["filled"], 1)
            self.assertEqual(by[(2, "conservative")]["pnl_usd"], round(float(LONG_PNL), 4))
            self.assertEqual(by[(3, "conservative")]["filled"], 0)
            self.assertEqual(rep["base"], {"th_bp": 10.0, "k": 2, "rule": "conservative"})
            self.assertAlmostEqual(rep["data"]["block_ms"], BLOCK_US / 1000, places=1)
            text = format_backtest(rep)
            self.assertIn("门槛 10 bp：", text)
            self.assertIn("晚 2 个区块，保守：下单 1，成交 1（100%），每笔扣费后 +23.5 bp", text)
            self.assertIn("晚 3 个区块，保守：下单 1，成交 0（0%）", text)
            self.assertIn("BTCUSDT：下单 1，成交 1", text)
            self.assertIn("平仓原因：价格追上 1", text)

            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = main(["backtest", "--data-dir", tmp, "--symbols", "BTCUSDT", "--blocks", "2",
                             "--thresholds", "10"])
                missing = main(["backtest", "--data-dir", tmp, "--date", "2020-01-01"])
            self.assertEqual(code, 0, err.getvalue())
            self.assertIn("晚 2 个区块，保守：下单 1，成交 1", out.getvalue())
            self.assertEqual(missing, 2)
            self.assertIn("没有2020-01-01 的录制数据", err.getvalue())


if __name__ == "__main__":
    unittest.main()
