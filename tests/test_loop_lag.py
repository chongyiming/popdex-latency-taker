"""loop_lag.py: our own stalls, measured as how late a 10 ms timer wakes."""

import asyncio
import time
import unittest

from popdex_taker.loop_lag import LoopLag

MS = 1_000_000  # ns


class FakeClock:
    def __init__(self) -> None:
        self.ns = 1_000 * MS

    def __call__(self) -> int:
        return self.ns


class LoopLagTest(unittest.TestCase):
    def test_nothing_before_the_first_wake_up(self):
        self.assertIsNone(LoopLag(clock=FakeClock()).stall_ms())

    def test_a_stall_that_just_ended_and_one_going_on(self):
        clock = FakeClock()
        lag = LoopLag(clock=clock)
        lag.note(clock.ns, 0.3)  # on time
        clock.ns += 5 * MS
        self.assertEqual(lag.stall_ms(), 0.0)
        clock.ns += 5 * MS
        lag.note(clock.ns, 42.0)  # woke 42 ms late
        clock.ns += 1 * MS
        self.assertEqual(lag.stall_ms(), 42.0)  # ended 1 ms ago
        clock.ns += 250 * MS
        self.assertEqual(lag.stall_ms(), 241.0)  # the timer is 241 ms overdue: stuck right now
        self.assertEqual(lag.take_period(), {"n": 2, "max_ms": 42.0, "over_10ms": 1, "over_50ms": 0})
        lag.note(clock.ns, 241.0)
        self.assertEqual(lag.take_period(), {"n": 1, "max_ms": 241.0, "over_10ms": 1, "over_50ms": 1})
        self.assertEqual(lag.take_period()["n"], 0)  # counting starts again

    def test_old_stalls_are_dropped(self):
        clock = FakeClock()
        lag = LoopLag(clock=clock)
        lag.note(clock.ns, 30.0)
        clock.ns += 3_000 * MS
        lag.note(clock.ns, 2.0)
        self.assertEqual(len(lag.recent), 1)

    def test_a_stuck_event_loop_is_seen(self):
        async def scenario():
            lag = LoopLag()
            stop = asyncio.Event()
            task = asyncio.create_task(lag.run(stop))
            await asyncio.sleep(0.05)
            time.sleep(0.08)  # the loop is stuck for 80 ms
            during = lag.stall_ms()
            await asyncio.sleep(0.03)  # the timer wakes up about 70 ms late
            after = lag.stall_ms()
            stop.set()
            await task
            return during, after, lag.take_period()

        during, after, period = asyncio.run(scenario())
        self.assertGreaterEqual(during, 50)
        self.assertGreaterEqual(after, 50)
        self.assertGreaterEqual(period["max_ms"], 50)
        self.assertGreaterEqual(period["over_50ms"], 1)
        self.assertGreaterEqual(period["n"], 2)


if __name__ == "__main__":
    unittest.main()
