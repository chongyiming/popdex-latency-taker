"""loop_lag.py: our own stalls, measured as how late a 10 ms timer wakes."""

import asyncio
import gc
import time
import unittest

from popdex_taker.loop_lag import LoopLag, settle_memory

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
        self.assertEqual(lag.take_period(), {"n": 2, "max_ms": 42.0, "over_10ms": 1, "over_50ms": 0,
                                             "busy_10ms": 0})
        lag.note(clock.ns, 241.0)
        self.assertEqual(lag.take_period(), {"n": 1, "max_ms": 241.0, "over_10ms": 1, "over_50ms": 1,
                                             "busy_10ms": 0})
        self.assertEqual(lag.take_period()["n"], 0)  # counting starts again

    def test_old_stalls_are_dropped(self):
        clock = FakeClock()
        lag = LoopLag(clock=clock)
        lag.note(clock.ns, 30.0)
        clock.ns += 3_000 * MS
        lag.note(clock.ns, 2.0)
        self.assertEqual(len(lag.recent), 1)

    def test_were_we_busy_or_did_the_machine_wake_us_late(self):
        clock = FakeClock()
        lag = LoopLag(clock=clock)
        lag.note(clock.ns, 12.0, 11.5)  # our own code ran nearly all the time
        lag.note(clock.ns, 30.0, 0.2)  # nothing of ours was running
        lag.note(clock.ns, 9.0, 9.0)  # under 10 ms: not counted
        period = lag.take_period()
        self.assertEqual((period["over_10ms"], period["busy_10ms"]), (2, 1))

    def test_a_stuck_event_loop_is_seen(self):
        during, after, period = asyncio.run(self.stuck(lambda: time.sleep(0.08)))
        self.assertGreaterEqual(during, 50)
        self.assertGreaterEqual(after, 50)
        self.assertGreaterEqual(period["max_ms"], 50)
        self.assertGreaterEqual(period["over_50ms"], 1)
        self.assertGreaterEqual(period["n"], 2)
        self.assertEqual(period["busy_10ms"], 0)  # asleep, not working

    def test_our_own_work_is_told_apart(self):
        def work():
            end = time.thread_time() + 0.06  # CPU time: the same on a loaded machine
            while time.thread_time() < end:
                pass

        _, _, period = asyncio.run(self.stuck(work))
        self.assertGreaterEqual(period["busy_10ms"], 1)

    async def stuck(self, hold_up):
        lag = LoopLag()
        stop = asyncio.Event()
        task = asyncio.create_task(lag.run(stop))
        await asyncio.sleep(0.05)
        hold_up()  # nothing else runs meanwhile
        during = lag.stall_ms()
        await asyncio.sleep(0.03)  # the timer wakes up late
        after = lag.stall_ms()
        stop.set()
        await task
        return during, after, lag.take_period()


class SettleMemoryTest(unittest.TestCase):
    def test_what_is_loaded_is_not_searched_again(self):
        self.addCleanup(gc.unfreeze)
        keep = [[i] for i in range(20_000)]
        settle_memory()
        self.assertGreater(gc.get_freeze_count(), len(keep))
        self.assertLess(len(gc.get_objects()), 1_000)


if __name__ == "__main__":
    unittest.main()
