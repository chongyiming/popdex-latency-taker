"""A fake Binance bookTicker stream for tests, on 127.0.0.1 only, in its own thread.
It sends the current quote of every subscribed symbol every 20 ms, in the combined-stream
shape ({"stream", "data"}) of wss://fstream.binance.com/public/stream."""

from __future__ import annotations

import asyncio
import itertools
import json
import threading
import time

from aiohttp import web


class FakeBinance:
    def __init__(self, interval_s: float = 0.02) -> None:
        self.interval_s = interval_s
        self.quotes: dict[str, tuple[str, str]] = {}
        self.updates = itertools.count(1)
        self.connections = 0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._runner: web.AppRunner | None = None
        self._thread: threading.Thread | None = None
        self._sockets: list[web.WebSocketResponse] = []
        self.port = 0

    def set_quote(self, symbol: str, bid: str, ask: str) -> None:
        self.quotes[symbol] = (bid, ask)

    def start(self) -> FakeBinance:
        ready = threading.Event()

        def main() -> None:
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)
            self._loop.run_until_complete(self._start())
            ready.set()
            self._loop.run_forever()

        self._thread = threading.Thread(target=main, daemon=True)
        self._thread.start()
        ready.wait(10)
        return self

    def stop(self) -> None:
        async def shutdown() -> None:
            for ws in list(self._sockets):
                await ws.close()
            await self._runner.cleanup()

        asyncio.run_coroutine_threadsafe(shutdown(), self._loop).result(10)
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(10)
        self._loop.close()

    async def _start(self) -> None:
        app = web.Application()
        app.router.add_get("/public/stream", self.h_stream)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]

    def point(self, cfg) -> None:
        cfg.endpoints.binance_ws = f"ws://127.0.0.1:{self.port}/public/stream"

    async def h_stream(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.connections += 1
        self._sockets.append(ws)
        symbols = [s.split("@")[0].upper() for s in request.query.get("streams", "").split("/") if s]

        async def drain() -> None:  # read, so a close from the client is noticed
            async for _ in ws:
                pass

        reader = asyncio.create_task(drain())
        try:
            while not ws.closed and not reader.done():
                now = int(time.time() * 1000)
                for sym in symbols:
                    quote = self.quotes.get(sym)
                    if quote is None:
                        continue
                    data = {"e": "bookTicker", "u": next(self.updates), "s": sym, "b": quote[0], "B": "1.5",
                            "a": quote[1], "A": "2.5", "T": now, "E": now}
                    await ws.send_str(json.dumps({"stream": f"{sym.lower()}@bookTicker", "data": data}))
                await asyncio.sleep(self.interval_s)
        except (ConnectionError, RuntimeError):
            pass
        finally:
            reader.cancel()
            self._sockets.remove(ws)
        return ws
