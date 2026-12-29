"""backtest: replaying recorded data at a given order speed (modes/backtest.py)."""

import contextlib
import io
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from popdex_taker.__main__ import main
from popdex_taker.config import load_config
from popdex_taker.modes.backtest import (BLOCK_US, Backtest, format_backtest, in_both, minus_ours, run_backtest,
                                         walk)
from popdex_taker.storage import Recorder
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


def market(bn_after=(100300, 100301), stale_blocks=2, stale_size="0.01", seconds=46, events=(), every_block=True,
           wider=0):
    """Rows of a BTC market: a Binance quote every 20 ms and a PopDEX book every block
    (every_block=False: only when it changes, as PopDEX does). At JUMP_US Binance moves;
    PopDEX keeps its old book for stale_blocks more blocks after the newest one seen then,
    and then shows Binance's prices. PopDEX's best prices are `wider` further out on both sides."""
    rows = [(T0, "event", {"recv_us": T0, "feed": feed, "event": "connected"}) for feed in ("binance", "popdex")]
    rows += [(T0 + t, "event", {"recv_us": T0 + t, "feed": feed, "event": event}) for t, feed, event in events]
    end = T0 + seconds * 1_000_000
    for u, t in enumerate(range(T0, end, 20_000)):
        bid, ask = (100000, 100001) if t - T0 < JUMP_US else bn_after
        rows.append((t, "bn", [t, "BTCUSDT", f"{bid}.0", "1.5", f"{ask}.0", "2.5", t // 1000 - 2, t // 1000 - 2, u]))
    old = ([[f"{100000 - wider}.0", "0.05"], [f"{99999 - wider}.0", "0.05"]],
           [[f"{100001 + wider}.0", stale_size], ["100250.0", "0.05"]])
    bid, ask = bn_after[0] - wider, bn_after[1] + wider
    new = ([[f"{bid}.0", "0.05"], [f"{bid - 1}.0", "0.05"]], [[f"{ask}.0", "0.05"], [f"{ask + 1}.0", "0.05"]])
    for i in range((end - T0) // BLOCK_US):
        block, t = 1000 + i, T0 + i * BLOCK_US
        bids, asks = old if block <= HEAD + stale_blocks else new
        if not every_block and block not in (1000, HEAD + stale_blocks + 1):
            continue
        rows.append((t + PUSH_US, "book", [t + PUSH_US, "BTCUSDT", block, t // 1000, t // 1000 + 5, bids, asks]))
    rows.sort(key=lambda r: r[0])
    return rows


def replay(rows, blocks=(1, 2, 3), margins=(10.0,), per_symbol=200.0) -> Backtest:
    """200 USDT an order; per_symbol=200 leaves no room for a second one."""
    cfg = load_config(None)
    cfg.risk.max_pos_notional_usd = per_symbol
    bt = Backtest(cfg, SPECS, ["BTCUSDT"], list(blocks), list(margins), 200.0)
    bt.run(rows)
    return bt


def combo(bt: Backtest, k: int, rule: str, margin: float = 10.0):
    return next(c for c in bt.combos if (c.k, c.rule, c.margin_bp) == (k, rule, margin))


class FillTest(unittest.TestCase):
    def test_stale_price_for_two_blocks(self):
        for every_block in (True, False):
            bt = replay(market(stale_blocks=2, every_block=every_block))
            for c in bt.combos:
                with self.subTest(every_block=every_block, k=c.k, rule=c.rule):
                    self.assertEqual((c.entries["BTCUSDT"], c.moments["BTCUSDT"]), (1, 1))
                    if (c.k, c.rule) == (3, "conservative"):  # its block is the one where the price went
                        self.assertEqual((c.trades, c.filled.total()), ([], 0))
                        continue
                    self.assertEqual(len(c.trades), 1)
                    trade = c.trades[0]
                    self.assertEqual((trade["side"], trade["entry_qty"], trade["entry_avg"], trade["exit_avg"]),
                                     ("long", D("0.0019"), 100001, 100300))
                    self.assertEqual((trade["pnl_usd"], trade["exit_reason"]), (LONG_PNL, "fair"))
                    self.assertEqual((c.pending, c.engine.states["BTCUSDT"].position), ([], 0))

    def test_stale_price_gone_in_the_next_block(self):
        bt = replay(market(stale_blocks=0))
        filled = {(c.k, c.rule) for c in bt.combos if c.trades}
        self.assertEqual(filled, {(1, "optimistic")})  # only if we were first in the very next block
        self.assertTrue(all(c.entries.total() == 1 for c in bt.combos))

    def test_short(self):
        bt = replay(market(bn_after=(99700, 99701)), blocks=(1,))
        trade = combo(bt, 1, "conservative").trades[0]
        self.assertEqual((trade["side"], trade["entry_qty"], trade["exit_reason"]), ("short", D("0.0020"), "fair"))
        self.assertEqual(trade["pnl_usd"], SHORT_PNL)

    def test_sends_again_while_the_price_is_there(self):
        """Two at a time, up to the limit per symbol; what we bought is gone from the level."""
        c = combo(replay(market(stale_blocks=2, stale_size="0.003"), blocks=(1,), per_symbol=400.0), 1, "conservative")
        # two of 190 USD, then the 90 that the symbol has left after their fills; that one gets nothing
        self.assertEqual((c.moments["BTCUSDT"], c.entries["BTCUSDT"], c.filled["BTCUSDT"]), (1, 3, 2))
        self.assertEqual([t["entry_qty"] for t in c.trades], [D("0.0030")])  # 0.0019 and the 0.0011 that was left
        self.assertGreater(c.trades[0]["pnl_usd"], LONG_PNL)

    def test_price_never_catches_up(self):
        bt = replay(market(stale_blocks=10_000, seconds=61))
        for c in bt.combos:
            self.assertGreaterEqual(len(c.trades), 1)
            for trade in c.trades[:1]:
                self.assertEqual(trade["exit_reason"], "time")
                self.assertAlmostEqual(trade["hold_ms"], 10_000, delta=450)
                self.assertLess(trade["pnl_usd"], 0)

    def test_data_ends_with_a_position(self):
        bt = replay(market(stale_blocks=10_000, seconds=41), blocks=(1,))
        trade = combo(bt, 1, "conservative").trades[0]
        self.assertEqual(trade["exit_reason"], "end_of_data")
        self.assertLess(trade["pnl_usd"], 0)


class FilterTest(unittest.TestCase):
    def test_too_little_at_the_stale_price(self):
        for c in replay(market(stale_size="0.0000999")).combos:  # 9.99 USDT < 10
            self.assertEqual((c.entries.total(), c.trades), (0, []))
            self.assertGreaterEqual(c.skipped["thin"], 1)

    def test_just_over_the_margin(self):
        bt = replay(market(bn_after=(100102, 100103)), blocks=(1,), margins=(10.0, 15.0))
        self.assertEqual(len(combo(bt, 1, "conservative", 10.0).trades), 1)  # 10.1 bp
        self.assertEqual(combo(bt, 1, "conservative", 15.0).entries.total(), 0)

    def test_the_margin_counts_from_the_middle(self):
        """Also in the quick check before the engines: 100031 is 10.9 bp under the normal mid of
        100140.5, but only 7.9 bp under the normal bid."""
        for margins, entries in (((10.0,), 1), ((11.0,), 0)):
            bt = replay(market(bn_after=(100140, 100141), wider=30), blocks=(1,), margins=margins)
            self.assertEqual(combo(bt, 1, "conservative", margins[0]).entries.total(), entries)

    def test_waits_after_a_reconnect(self):
        down = JUMP_US - 5_000_000
        bt = replay(market(events=[(down, "popdex", "disconnected"), (down + 1000, "popdex", "connected")]))
        for c in bt.combos:
            self.assertEqual((dict(c.skipped), c.entries.total()), ({"feeds": 1}, 0))

    def test_a_drop_clears_the_books(self):
        bt = Backtest(load_config(None), SPECS, ["BTCUSDT"], [1], [10.0], 200.0)
        bt.run(market(seconds=2))
        self.assertIn("BTCUSDT", bt.market.books)
        bt.on_event({"recv_us": T0 + 2_000_000, "feed": "popdex", "event": "disconnected"})
        self.assertEqual(bt.market.books, {})
        self.assertEqual(bt.health(), "feeds")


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

            cfg = load_config(None)
            cfg.risk.max_pos_notional_usd = 200.0
            rep = run_backtest(cfg, root, symbols=["BTCUSDT"], margins=[10.0])
            by = {(c["k"], c["rule"]): c for c in rep["combos"]}
            self.assertEqual(by[(2, "conservative")]["filled"], 1)
            self.assertEqual(by[(2, "conservative")]["pnl_usd"], round(float(LONG_PNL), 4))
            self.assertEqual(by[(3, "conservative")]["filled"], 0)
            self.assertEqual(rep["base"], {"margin_bp": 10.0, "k": 2, "rule": "conservative"})
            self.assertAlmostEqual(rep["data"]["block_ms"], BLOCK_US / 1000, places=1)
            text = format_backtest(rep)
            self.assertIn("门槛 10 bp：", text)
            self.assertIn("晚 2 个区块，保守：机会 1，下单 1，成交 1，做完 1 次，每次扣费后 +23.5 bp", text)
            self.assertIn("晚 3 个区块，保守：机会 1，下单 1，成交 0", text)
            self.assertIn("BTCUSDT：下单 1，成交 1", text)
            self.assertIn("平仓原因：回到平时的价 1", text)

            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = main(["backtest", "--data-dir", tmp, "--symbols", "BTCUSDT", "--blocks", "2",
                             "--margins", "10"])
                missing = main(["backtest", "--data-dir", tmp, "--date", "2020-01-01"])
            self.assertEqual(code, 0, err.getvalue())
            self.assertIn("晚 2 个区块，保守：机会 1，下单", out.getvalue())
            self.assertEqual(missing, 2)
            self.assertIn("没有2020-01-01 的录制数据", err.getvalue())


if __name__ == "__main__":
    unittest.main()
