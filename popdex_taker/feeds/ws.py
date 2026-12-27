"""A WebSocket client that reconnects by itself and keeps simple health numbers.

Every connection change is reported through on_event(feed, event, fields), so the recorder
can write gaps to disk and the strategy (later) can pause while a feed is down.
"""

from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed

from ..util import Backoff, mono_ns, now_us

MessageHandler = Callable[[Any, int], None]  # (raw message, receive time in µs)
EventHandler = Callable[[str, str, dict], None]  # (feed name, event, fields)
OpenHandler = Callable[[ClientConnection], Awaitable[None]]

USER_AGENT = "popdex-taker/0.1"


class ReconnectingWS:
    def __init__(
        self,
        name: str,
        url: str,
        on_message: MessageHandler,
        *,
        on_open: OpenHandler | None = None,
        on_event: EventHandler | None = None,
        newest_by: Callable[[Any], Any] | None = None,
        app_ping_text: str | None = None,
        app_ping_interval_s: float = 25.0,
        max_silence_s: float = 30.0,
        use_system_proxy: bool = False,
        open_timeout_s: float = 10.0,
        base_backoff_s: float = 1.0,
        max_backoff_s: float = 30.0,
        stable_after_s: float = 60.0,
    ) -> None:
        self.name = name
        self.url = url
        self.on_message = on_message
        self.on_open = on_open
        self.on_event = on_event
        # For prices: what came in one go is read one after the other without a break, hundreds of
        # messages when the market moves. With newest_by (message -> key) only the newest message of
        # each key is handled then; the older ones are out of date already and are left out.
        self.newest_by = newest_by
        self._waiting: dict[Any, tuple[Any, int]] = {}  # key -> its newest message, not handled yet
        self.app_ping_text = app_ping_text
        self.app_ping_interval_s = app_ping_interval_s
        self.max_silence_s = max_silence_s
        self.use_system_proxy = use_system_proxy
        self.open_timeout_s = open_timeout_s
        self.base_backoff_s = base_backoff_s
        self.max_backoff_s = max_backoff_s
        self.stable_after_s = stable_after_s
        # health
        self.connected = False
        self.connected_since_ns = 0
        self.last_msg_ns = 0
        self.connects = 0
        self.messages = 0
        self.handler_errors = 0

    def silence_s(self) -> float:
        """Seconds since the last message on the current connection (inf when down)."""
        if not self.connected:
            return float("inf")
        last = max(self.last_msg_ns, self.connected_since_ns)
        return (mono_ns() - last) / 1e9

    def emit(self, event: str, **fields: Any) -> None:
        if self.on_event is not None:
            self.on_event(self.name, event, fields)

    async def run(self, stop: asyncio.Event) -> None:
        """Connect, read until the connection drops, wait, reconnect; until stop is set."""
        backoff = Backoff(self.base_backoff_s, self.max_backoff_s)
        while not stop.is_set():
            started = mono_ns()
            try:
                async with connect(
                    self.url,
                    compression=None,  # no per-message deflate: less CPU and latency
                    open_timeout=self.open_timeout_s,
                    ping_interval=20,
                    ping_timeout=20,
                    close_timeout=2,
                    max_size=2**22,
                    proxy=True if self.use_system_proxy else None,
                    user_agent_header=USER_AGENT,
                ) as ws:
                    self.connected = True
                    self.connects += 1
                    self.connected_since_ns = mono_ns()
                    self.emit("connected", url=self.url)
                    if self.on_open is not None:
                        await self.on_open(ws)
                    await self._serve(ws, stop)
                    if not stop.is_set():
                        self.emit("closed", code=ws.close_code, reason=ws.close_reason)
            except asyncio.CancelledError:
                raise
            except ConnectionClosed as exc:
                self.emit("closed", error=repr(exc)[:300])
            except Exception as exc:  # DNS, TCP, TLS, handshake or timeout failures
                self.emit("error", error=repr(exc)[:300])
            finally:
                if self.connected:
                    self.connected = False
                    # stopping=True: we closed it ourselves because the program is stopping
                    self.emit("disconnected", up_s=round((mono_ns() - self.connected_since_ns) / 1e9, 3),
                              stopping=stop.is_set())
            if stop.is_set():
                break
            if (mono_ns() - started) / 1e9 >= self.stable_after_s:
                backoff.reset()
            delay = backoff.next_delay()
            self.emit("reconnect_wait", delay_s=round(delay, 2))
            try:
                await asyncio.wait_for(stop.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass

    async def _serve(self, ws: ClientConnection, stop: asyncio.Event) -> None:
        helpers = [
            asyncio.create_task(self._close_on_stop(ws, stop)),
            asyncio.create_task(self._watchdog(ws)),
        ]
        if self.app_ping_text:
            helpers.append(asyncio.create_task(self._app_ping(ws)))
        loop = asyncio.get_running_loop()
        try:
            async for message in ws:
                recv_us = now_us()
                self.last_msg_ns = mono_ns()
                self.messages += 1
                if self.newest_by is None:
                    self._handle(message, recv_us)
                    continue
                if not self._waiting:
                    loop.call_soon(self._handle_waiting)  # runs once everything that came has been read
                self._waiting[self.newest_by(message)] = (message, recv_us)
        finally:
            for task in helpers:
                task.cancel()

    def _handle(self, message: Any, recv_us: int) -> None:
        try:
            self.on_message(message, recv_us)
        except Exception as exc:  # a bad message must not kill the connection
            self.handler_errors += 1
            if self.handler_errors <= 20 or self.handler_errors % 1000 == 0:
                self.emit("handler_error", error=repr(exc)[:300], count=self.handler_errors)

    def _handle_waiting(self) -> None:
        waiting, self._waiting = self._waiting, {}
        for message, recv_us in waiting.values():
            self._handle(message, recv_us)

    async def _close_on_stop(self, ws: ClientConnection, stop: asyncio.Event) -> None:
        await stop.wait()
        await ws.close()

    async def _watchdog(self, ws: ClientConnection) -> None:
        """Close a connection that has gone quiet, so run() reconnects."""
        while True:
            await asyncio.sleep(1.0)
            silence = self.silence_s()
            if silence > self.max_silence_s:
                self.emit("silent", silence_s=round(silence, 1))
                await ws.close()
                return

    async def _app_ping(self, ws: ClientConnection) -> None:
        while True:
            await asyncio.sleep(self.app_ping_interval_s)
            try:
                await ws.send(self.app_ping_text)
            except ConnectionClosed:
                return
