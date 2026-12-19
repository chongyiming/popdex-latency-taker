import asyncio
import json
import time
import unittest

from popdex_taker.feed_stats import BookStats
from popdex_taker.feeds.models import PopdexBook
from popdex_taker.tools.latency_probe import compare_block_times
from popdex_taker.tools.netinfo import HttpResult, PopdexHttpProbe, blocked_reason, parse_chrony_tracking, retry_after_s

CHRONY_TEXT = """Reference ID    : A9FEA97B (169.254.169.123)
Stratum         : 4
Ref time (UTC)  : Sat Dec 19 03:00:00 2026
System time     : 0.000012345 seconds slow of NTP time
Last offset     : -0.000001234 seconds
RMS offset      : 0.000023456 seconds
Frequency       : 1.234 ppm fast
Leap status     : Normal
"""


def result(status=200, headers=None, body=b"{}"):
    return HttpResult(status, headers or {}, body, 1.5, 0, 1500)


class NetinfoTest(unittest.TestCase):
    def test_parse_chrony(self):
        info = parse_chrony_tracking(CHRONY_TEXT)
        self.assertEqual(info["reference"], "169.254.169.123")
        self.assertAlmostEqual(info["system_minus_ntp_ms"], -0.0123, places=4)
        self.assertAlmostEqual(info["rms_offset_ms"], 0.0235, places=4)
        self.assertEqual(info["leap_status"], "Normal")
        self.assertIsNone(parse_chrony_tracking("chronyc: command failed"))

    def test_blocked_and_retry_after(self):
        self.assertIsNone(blocked_reason(result()))
        self.assertIn("403", blocked_reason(result(403)))
        self.assertIn("Cloudflare", blocked_reason(result(200, {"cf-mitigated": "challenge"})))
        self.assertEqual(retry_after_s({"retry-after": "7"}), 7.0)
        self.assertEqual(retry_after_s({}), 10.0)
        self.assertEqual(retry_after_s({"retry-after": "soon"}), 10.0)

    def test_probe_backs_off_and_stops(self):
        probe = PopdexHttpProbe("https://api.popdex.xyz", "https://api.popdex.xyz/api/v1/web3/rpc",
                                rpc_hz=50, max_weight_used=900, ws_block=lambda: None)
        self.assertEqual(probe.rpc_hz, 5.0)  # capped at 5 per second
        self.assertIs(probe.rest, probe.rpc)  # same host: one connection
        self.assertEqual(probe._check(result(200, {"x-ratelimit-weight-used": "120", "cf-ray": "abc-NRT"})), 0.0)
        self.assertEqual(probe.edge, "NRT")
        self.assertEqual(probe._check(result(200, {"x-ratelimit-weight-used": "950"})), 10.0)
        self.assertEqual(probe._check(result(429, {"retry-after": "3"})), 3.0)
        self.assertIsNone(probe.stopped)
        probe._check(result(403))
        self.assertIn("403", probe.stopped)
        self.assertEqual(probe.max_weight_seen, 950)


class FakeHTTPS:
    """Stands in for KeepAliveHTTPS: answers like api.popdex.xyz, or with a fixed status."""

    def __init__(self, status: int = 200, weight: str = "10") -> None:
        self.status = status
        self.weight = weight
        self.calls: list[str] = []
        self.connects = 1
        self.connect_ms = [1.0]

    def request(self, method, path, body=None):
        if path.endswith("/api/v1/time"):
            self.calls.append("time")
            data = {"code": "200", "data": {"blockNumber": "100", "blockTs": "1000", "systemTs": "1050"}}
            return HttpResult(self.status, {"x-ratelimit-weight-used": self.weight}, json.dumps(data).encode(), 2.0, 0, 2000)
        rpc_method = json.loads(body)["method"]
        self.calls.append(rpc_method)
        value = {"eth_chainId": "0x888", "eth_gasPrice": "0x0", "eth_blockNumber": "0x64"}[rpc_method]
        payload = {"jsonrpc": "2.0", "id": 1, "result": value}
        return HttpResult(self.status, {"x-ratelimit-weight-used": self.weight}, json.dumps(payload).encode(), 2.0, 0, 2000)

    def close(self):
        pass


def make_probe(fake: FakeHTTPS, **kwargs) -> PopdexHttpProbe:
    probe = PopdexHttpProbe("https://api.popdex.xyz", "https://api.popdex.xyz/api/v1/web3/rpc", rpc_hz=5,
                            max_weight_used=900, ws_block=lambda: 99, expected_chain_id=2184, **kwargs)
    probe.rpc = probe.rest = fake
    return probe


async def run_for(probe: PopdexHttpProbe, seconds: float) -> float:
    stop = asyncio.Event()
    started = time.monotonic()
    task = asyncio.create_task(probe.run(stop))
    await asyncio.sleep(seconds)
    stop.set()
    await asyncio.wait_for(task, 2)
    return time.monotonic() - started


class ProbeLoopTest(unittest.IsolatedAsyncioTestCase):
    async def test_schedule_and_results(self):
        fake = FakeHTTPS()
        probe = make_probe(fake, time_every_s=0.3)
        elapsed = await run_for(probe, 1.0)
        self.assertLess(elapsed, 1.5)
        self.assertEqual(fake.calls[:2], ["eth_chainId", "eth_gasPrice"])
        self.assertIn("time", fake.calls)
        self.assertGreaterEqual(fake.calls.count("eth_blockNumber"), 2)
        r = probe.report()
        self.assertEqual((r["chain_id"], r["chain_id_ok"], r["gas_price_wei"]), (2184, True, 0))
        self.assertEqual(r["clock"]["server_minus_local_ms"], 1049.0)  # 1050 − midpoint 1 ms
        self.assertEqual(r["clock"]["error_bound_ms"], 1.0)
        self.assertEqual(r["rpc_block_minus_last_ws_block"], {"1": r["eth_blockNumber_rtt_ms"]["n"]})
        self.assertEqual(r["weight_used"]["max"], 10.0)
        self.assertEqual(r["pauses"], 0)

    async def test_high_weight_pauses_but_stop_still_ends_it(self):
        probe = make_probe(FakeHTTPS(weight="1000"))
        elapsed = await run_for(probe, 0.5)
        self.assertLess(elapsed, 1.0)  # the 10 s pause ends when stop is set
        self.assertGreaterEqual(probe.pauses, 1)

    async def test_403_stops_for_good(self):
        fake = FakeHTTPS(status=403)
        probe = make_probe(fake)
        stop = asyncio.Event()
        await asyncio.wait_for(probe.run(stop), 2)  # returns by itself
        self.assertIn("403", probe.stopped)
        self.assertEqual(fake.calls, ["eth_chainId"])


class BlockTimeCheckTest(unittest.TestCase):
    def test_matches_samples_with_pushed_blocks(self):
        books = BookStats()
        books.add(PopdexBook("books1", "BTCUSDT", 100, 1000, 1030, [["1", "1"]], [["2", "1"]], 1_100_000))
        books.add(PopdexBook("books1", "ETHUSDT", 100, 1000, 1031, [["1", "1"]], [["2", "1"]], 1_101_000))
        samples = [
            {"block": 100, "block_ts": 1000, "system_ts": 1060, "rtt_ms": 1, "server_minus_local_ms": 0},
            {"block": 101, "block_ts": 1108, "system_ts": 1150, "rtt_ms": 1, "server_minus_local_ms": 0},
        ]
        check = compare_block_times(samples, books)
        self.assertEqual((check["samples"], check["matched_blocks"]), (2, 1))
        self.assertEqual(check["engine_ts_minus_block_ts_ms"]["p50"], 0.0)
        self.assertEqual(check["push_ts_minus_block_ts_ms"]["p50"], 30.0)
        self.assertEqual(check["server_time_minus_block_ts_ms"]["p50"], 51.0)


if __name__ == "__main__":
    unittest.main()
