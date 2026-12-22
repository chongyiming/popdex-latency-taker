"""The send-speed tool against the fake PopDEX (tests/fake_popdex.py): only noops are sent, the
quiet-spell groups do what they say, and a slow first send shows up in the numbers."""

import asyncio
import json
import unittest
from pathlib import Path

from popdex_taker.tools.send_speed import (FIRST, GROUPS, Group, block_interval_ms, build_plan, chain_timing,
                                           run_send_speed)
from tests.test_trading_tools import FakeExchangeCase, quiet


class PlanTest(unittest.TestCase):
    def test_first_noop_then_the_groups_in_turn(self):
        plan = build_plan(3)
        self.assertEqual(len(plan), 1 + 3 * len(GROUPS))
        self.assertEqual(plan[0], FIRST)
        self.assertEqual(plan[1:1 + len(GROUPS)], list(GROUPS))
        self.assertEqual(plan[1 + len(GROUPS)], GROUPS[0])

    def test_chain_timing(self):
        sent_us = 1_000_000_000  # 1,000,000 ms
        # block 100 is three blocks before the head (103, made at 1,000,400 ms): made at 1,000,100
        self.assertEqual(chain_timing(sent_us, 100, 103, 1_000_400, 100.0), (100.0, 1))
        self.assertEqual(chain_timing(sent_us, 100, 103, 1_000_450, 100.0), (150.0, 2))
        self.assertEqual(chain_timing(sent_us, 100, 100, 1_000_030, 100.0), (30.0, 1))

    def test_block_interval(self):
        samples = [{"block": 10, "block_ts": 1000}, {"block": 12, "block_ts": 1150}, {"block": 20, "block_ts": 2090}]
        self.assertAlmostEqual(block_interval_ms(samples), 109.0)
        self.assertAlmostEqual(block_interval_ms(samples[:1]), 108.7)  # too few: the usual value


class SendSpeedTest(FakeExchangeCase):
    def run_tool(self, plan, yes=True):
        return quiet(asyncio.run, run_send_speed(self.cfg, yes, out_dir=self.tmp.name, plan=plan))

    def report(self):
        files = list(Path(self.tmp.name).glob("send_speed_*.json"))
        self.assertEqual(len(files), 1)
        return json.loads(files[0].read_text(encoding="utf-8"))

    def test_slow_first_send_after_a_pause_shows_up(self):
        # the fake answers a send slowly when the previous send was more than 0.5 s before
        self.fake.cold_after_s, self.fake.cold_delay_s = 0.5, 0.2
        back_to_back = Group("连发", 0.05)
        plan = [FIRST, back_to_back, back_to_back, Group("读链", 1.2, "rpc", 0.5), Group("查账户", 1.2, "rest", 0.5),
                Group("不动", 0.8)]
        code, out = self.run_tool(plan)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.fake.calls, ["noop"] * 6)  # nothing but noops
        self.assertEqual(self.fake.placed, [])
        self.assertEqual(self.fake.rpc_methods["eth_blockNumber"], 2)  # at 0.25 s and 0.75 s of the 1.2 s
        self.assertEqual(self.fake.rest_paths[f"/api/v1/account/{self.account}/positions"], 2)
        self.assertEqual(self.fake.rest_paths[f"/api/v1/account/{self.account}/overview"], 2)
        self.assertEqual(self.fake.rest_paths["/api/v1/time"], 6)  # once after each receipt

        shots = self.report()["shots"]
        self.assertTrue(all(s["ok"] and s["block"] is not None and s["blocks"] is not None for s in shots), shots)
        send = {s["n"]: s["send_ms"] for s in shots}
        for n in (1, 4, 5, 6):  # first, and after 1.2 / 1.2 / 0.8 s without a send
            self.assertGreaterEqual(send[n], 190, shots)
        for n in (2, 3):  # back to back
            self.assertLess(send[n], 150, shots)
        self.assertGreaterEqual(shots[3]["idle_s"], 1.2)
        for name in ("开头第一笔", "连发", "读链", "查账户", "不动", "等待时的读取往返", "区块间隔", "报告文件"):
            self.assertIn(name, out)

    def test_stops_before_any_noop_when_the_agent_is_for_another_account(self):
        self.cfg.account.address = "0x" + "cd" * 20
        code, out = self.run_tool([FIRST])
        self.assertEqual(code, 1)
        self.assertIn("代理授权给的是", out)
        self.assertIn("一笔都没发", out)
        self.assertEqual(self.fake.calls, [])

    def test_stops_when_rate_limited(self):
        self.fake.status_override["/api/v1/time"] = 429
        code, out = self.run_tool([FIRST, Group("连发", 0.05)])
        self.assertEqual(code, 1)
        self.assertIn("限流", out)
        self.assertEqual(self.fake.calls, ["noop"])  # the second noop is never sent
        self.assertIn("限流", self.report()["stopped"])

    def test_asks_first(self):
        import builtins

        answers = iter(["no"])
        original = builtins.input
        builtins.input = lambda prompt="": next(answers)
        try:
            code, out = self.run_tool([FIRST], yes=False)
        finally:
            builtins.input = original
        self.assertEqual(code, 1)
        self.assertIn("用户取消", out)
        self.assertEqual(self.fake.calls, [])


if __name__ == "__main__":
    unittest.main()
