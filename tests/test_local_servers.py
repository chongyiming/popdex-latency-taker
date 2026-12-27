"""End-to-end tests against WebSocket servers on 127.0.0.1: no internet needed."""

import asyncio
import json
import tempfile
import time
import unittest

from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from popdex_taker.config import Config
from popdex_taker.feeds.binance import BinanceFeed
from popdex_taker.feeds.popdex import PopdexPublicFeed
from popdex_taker.modes.record import run_record
from popdex_taker.tools.latency_probe import format_report, run_probe
from popdex_taker.tools.record_summary import summarize_recording
from tests.test_parsers import BINANCE_MSG, BOOK_MSG, TRADE_MSG


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def book_msg(block: int, topic: str = "books1") -> str:
    msg = json.loads(json.dumps(BOOK_MSG))
    msg["blockNumber"] = str(block)
    msg["arg"]["topic"] = topic
    msg["data"]["ts"] = str(now_ms() - 5)
    msg["ts"] = str(now_ms())
    return json.dumps(msg)


async def wait_until(condition, timeout_s: float) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while not condition():
        if loop.time() > deadline:
            raise AssertionError("timed out waiting")
        await asyncio.sleep(0.02)


async def binance_server(ws) -> None:
    """Sends a bookTicker update every 20 ms."""
    try:
        for i in range(10_000):
            t = now_ms()
            data = dict(BINANCE_MSG["data"], u=i, T=t - 2, E=t - 1)
            await ws.send(json.dumps({"stream": "btcusdt@bookTicker", "data": data}))
            await asyncio.sleep(0.02)
    except ConnectionClosed:
        pass


async def popdex_server(ws) -> None:
    """Answers subscriptions, then pushes books every 50 ms (one 'block') and a trade every 5 blocks."""
    try:
        sub = json.loads(await ws.recv())
        for arg in sub["args"]:
            await ws.send(json.dumps({"event": "subscribe", "arg": dict(arg, symbolId="20000")}))
        topics = {arg["topic"] for arg in sub["args"]}
        block = 1000
        while True:
            block += 1
            for topic in ("books1", "books5"):
                if topic in topics:
                    await ws.send(book_msg(block, topic))
            if "publicTrade" in topics and block % 5 == 0:
                trade = json.loads(json.dumps(TRADE_MSG))
                trade["blockNumber"] = str(block)
                trade["ts"] = str(now_ms())
                for item in trade["data"]:
                    item["createdAt"] = str(now_ms() - 10)
                await ws.send(json.dumps(trade))
            await asyncio.sleep(0.05)
    except ConnectionClosed:
        pass


class LocalServerTest(unittest.IsolatedAsyncioTestCase):
    async def test_popdex_feed_subscribes_pings_and_reconnects(self):
        subscriptions, pings, connections = [], [], []

        async def handler(ws):
            connections.append(1)
            sub = json.loads(await ws.recv())
            subscriptions.append(sub)
            for arg in sub["args"]:
                await ws.send(json.dumps({"event": "subscribe", "arg": dict(arg, symbolId="20000")}))
            await ws.send(book_msg(100 + len(connections)))
            if len(connections) == 1:
                return  # the server closes the first connection: the client must reconnect
            try:
                async for text in ws:
                    if text == "ping":
                        pings.append(text)
                        await ws.send("pong")
            except ConnectionClosed:
                pass

        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            cfg = Config()
            cfg.endpoints.popdex_ws = f"ws://127.0.0.1:{port}"
            books, events = [], []
            feed = PopdexPublicFeed(cfg, ["BTCUSDT"], ["books1"], on_book=books.append,
                                    on_event=lambda feed, event, fields: events.append(event),
                                    base_backoff_s=0.05, max_backoff_s=0.1, app_ping_interval_s=0.2)
            stop = asyncio.Event()
            task = asyncio.create_task(feed.run(stop))
            await wait_until(lambda: len(books) >= 2 and pings, 5)
            stop.set()
            await asyncio.wait_for(task, 5)

        self.assertEqual(len(connections), 2)
        self.assertEqual([b.block for b in books[:2]], [101, 102])
        self.assertEqual(subscriptions[0]["args"], [{"category": "Futures", "topic": "books1", "symbol": "BTCUSDT"}])
        self.assertEqual(events.count("subscribed"), 2)
        self.assertIn("disconnected", events)
        self.assertEqual(feed.last_block, 102)
        self.assertFalse(feed.ws.connected)

    async def burst(self, texts, count, **options):
        """All these messages arrive in one go; returns the quotes handed over, the feed, the events."""
        async def handler(ws):
            for text in texts:
                await ws.send(text)
            await ws.wait_closed()

        async with serve(handler, "127.0.0.1", 0, compression=None) as server:
            cfg = Config()
            cfg.endpoints.binance_ws = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/public/stream"
            quotes, events = [], []
            feed = BinanceFeed(cfg, ["BTCUSDT", "ETHUSDT", "kPEPEUSDT"], quotes.append,
                               on_event=lambda feed, event, fields: events.append((event, fields)), **options)
            stop = asyncio.Event()
            task = asyncio.create_task(feed.run(stop))
            await wait_until(lambda: feed.ws.messages == len(texts) and len(quotes) >= count, 5)
            await asyncio.sleep(0.05)
            stop.set()
            await asyncio.wait_for(task, 5)
        return quotes, feed, events

    async def test_of_quotes_that_come_in_one_go_only_the_newest_of_each_coin_count(self):
        def quote(symbol, u):
            data = dict(BINANCE_MSG["data"], s=symbol, u=u)
            return json.dumps({"stream": f"{symbol.lower()}@bookTicker", "data": data}, separators=(",", ":"))

        texts = [quote(s, u) for u in range(200) for s in ("BTCUSDT", "ETHUSDT", "1000PEPEUSDT")]
        quotes, feed, _ = await self.burst(texts, 3, newest_only=True)
        self.assertEqual(feed.ws.messages, 600)
        last = {q.symbol: q.u for q in quotes}
        self.assertEqual(last, {"BTCUSDT": 199, "ETHUSDT": 199, "1000PEPEUSDT": 199})
        self.assertEqual(feed.to_popdex["1000PEPEUSDT"], "kPEPEUSDT")
        self.assertLess(len(quotes), 100)  # the older ones are left out
        quotes, _, _ = await self.burst(texts, 600)  # the recorder and the probe want them all
        self.assertEqual(len(quotes), 600)

        # what is no quote is not left out, and a broken message does not hold up the others
        broken = '{"stream":"xrpusdt@bookTicker","data":{"e":"bookTicker","s":"XRPUSDT"}}'
        quotes, feed, events = await self.burst([quote("BTCUSDT", 1), "hello", broken, quote("ETHUSDT", 2)], 2,
                                                newest_only=True)
        self.assertEqual([(q.symbol, q.u) for q in quotes], [("BTCUSDT", 1), ("ETHUSDT", 2)])
        self.assertEqual(feed.ws.handler_errors, 2)
        self.assertEqual([e for e, _ in events].count("handler_error"), 2)

    async def test_silent_connection_is_dropped_and_reopened(self):
        paths = []

        async def handler(ws):
            paths.append(ws.request.path)
            await ws.wait_closed()  # say nothing

        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            cfg = Config()
            cfg.endpoints.binance_ws = f"ws://127.0.0.1:{port}/public/stream"
            events = []
            feed = BinanceFeed(cfg, ["BTCUSDT"], lambda q: None,
                               on_event=lambda feed, event, fields: events.append(event),
                               base_backoff_s=0.05, max_backoff_s=0.1)
            feed.ws.max_silence_s = 0.3
            stop = asyncio.Event()
            task = asyncio.create_task(feed.run(stop))
            await wait_until(lambda: len(paths) >= 2, 5)
            stop.set()
            await asyncio.wait_for(task, 5)

        self.assertIn("silent", events)
        self.assertEqual(paths[0], "/public/stream?streams=btcusdt@bookTicker")

    async def test_record_mode_writes_every_stream(self):
        async with serve(binance_server, "127.0.0.1", 0) as bn, serve(popdex_server, "127.0.0.1", 0) as pd:
            cfg = Config()
            cfg.endpoints.binance_ws = f"ws://127.0.0.1:{bn.sockets[0].getsockname()[1]}/public/stream"
            cfg.endpoints.popdex_ws = f"ws://127.0.0.1:{pd.sockets[0].getsockname()[1]}"
            cfg.endpoints.popdex_rest = "http://127.0.0.1:9"  # nothing listens: the symbol snapshot is skipped
            cfg.record.symbols = ["BTCUSDT"]
            cfg.record.flush_interval_s = 0.2
            cfg.record.stats_interval_s = 0.5
            with tempfile.TemporaryDirectory() as tmp:
                with self.assertLogs("record", level="WARNING"):
                    counts = await run_record(cfg, data_dir=tmp, duration_s=1.5, handle_signals=False)
                summary = summarize_recording(tmp)

        self.assertGreater(counts["bn_bbo"], 20)
        self.assertGreater(counts["pd_books1"], 10)
        self.assertGreater(counts["pd_books5"], 10)
        self.assertGreaterEqual(counts["pd_trade"], 2)
        self.assertGreaterEqual(counts["events"], 2)
        for stream in ("bn_bbo", "pd_books1", "pd_books5", "pd_trade"):
            self.assertEqual(summary["streams"][stream]["rows"], counts[stream])
        books1 = summary["popdex_books"]["books1"]["symbols"]["BTCUSDT"]
        self.assertEqual(books1["pushes_per_block"], 1.0)
        self.assertEqual(books1["block_coverage_pct"], 100.0)
        self.assertGreater(summary["binance"]["BTCUSDT"]["recv_minus_T_ms"]["p50"], 0)
        events = summary["events"]
        self.assertEqual(events["counts"]["recorder.started"], 1)
        self.assertEqual(events["counts"]["recorder.stopped"], 1)
        self.assertEqual(events["counts"]["popdex.subscribed"], 1)
        self.assertEqual(events["still_down"], [])
        self.assertEqual(events["outages"], {})

    async def test_probe_runs_offline(self):
        async with serve(binance_server, "127.0.0.1", 0) as bn, serve(popdex_server, "127.0.0.1", 0) as pd:
            cfg = Config()
            cfg.endpoints.binance_ws = f"ws://127.0.0.1:{bn.sockets[0].getsockname()[1]}/public/stream"
            cfg.endpoints.popdex_ws = f"ws://127.0.0.1:{pd.sockets[0].getsockname()[1]}"
            cfg.endpoints.popdex_rpc = "http://127.0.0.1:9/rpc"
            report = await run_probe(cfg, duration_s=2.0, symbols=["BTCUSDT"], http_checks=False, handle_signals=False)

        self.assertGreater(report["binance"]["BTCUSDT"]["messages"], 20)
        books = report["popdex_books1"]["symbols"]["BTCUSDT"]
        self.assertGreater(books["messages"], 10)
        self.assertEqual(books["pushes_per_block"], 1.0)
        self.assertGreater(report["popdex_trades"]["BTCUSDT"]["trades"], 0)
        self.assertIsNone(report["popdex_http"])
        self.assertIsNotNone(report["headline"]["binance_recv_minus_T_p50_ms"])
        self.assertIsNone(report["headline"]["score_ms"])
        self.assertIn("测速报告", format_report(report))


if __name__ == "__main__":
    unittest.main()
