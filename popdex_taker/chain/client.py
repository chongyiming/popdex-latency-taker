"""HTTP to PopDEX: JSON-RPC (send transactions, receipts) and the public REST API.

- PopdexHttp (async, aiohttp) keeps connections open (aiohttp turns on TCP_NODELAY). The
  trading program and the order check use it.
- rpc_sync / rest_sync (urllib) serve the one-off agent tools.

Every response's rate-limit headers are read. HTTP 429 means stop: RateLimited is raised and
no further request goes out until Retry-After has passed. HTTP 403 (the WAF) raises Blocked:
stop and tell the user (PROMPT.md rule 5).
"""

from __future__ import annotations

import asyncio
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any

from ..util import dumps, loads, now_us, url_opener

USER_AGENT = "popdex-taker/0.2"
DEFAULT_RETRY_AFTER_S = 15.0
QUOTA_ERRORS = {-32001: "order write quota used up", -32002: "cancel quota used up"}


class RateLimited(Exception):
    """HTTP 429: wait retry_after_s before sending anything again."""

    def __init__(self, retry_after_s: float) -> None:
        super().__init__(f"rate limited (HTTP 429): wait {retry_after_s:.0f} s")
        self.retry_after_s = retry_after_s


class Blocked(Exception):
    """HTTP 403 from the WAF: stop and ask a person."""


class RpcError(Exception):
    def __init__(self, code: int | None, message: str) -> None:
        super().__init__(f"RPC error {code}: {message}")
        self.code = code
        self.message = message


class RestError(Exception):
    def __init__(self, code: str, msg: str) -> None:
        super().__init__(f"REST error {code}: {msg}")
        self.code = code
        self.msg = msg


def _int_header(headers: Any, name: str) -> int | None:
    value = headers.get(name)
    try:
        return int(float(value)) if value is not None else None
    except (TypeError, ValueError):
        return None


@dataclass
class Limits:
    """Rate-limit headers of one response (None when the header was absent)."""

    weight_used: int | None = None
    write_quota: int | None = None
    cancel_quota: int | None = None
    retry_after_s: float | None = None

    @classmethod
    def from_headers(cls, headers: Any) -> Limits:
        retry = headers.get("Retry-After")
        try:
            retry_s = float(retry) if retry is not None else None
        except ValueError:
            retry_s = None
        return cls(_int_header(headers, "X-RateLimit-Weight-Used"), _int_header(headers, "X-RateLimit-WriteQuota"),
                   _int_header(headers, "X-RateLimit-CancelQuota"), retry_s)


@dataclass
class SendResult:
    """What eth_sendRawTransaction answered. ok: the node accepted the transaction (the order
    itself can still fail later: read OrderCreate.succeeded in the receipt or the order push).
    uncertain: the answer was lost (timeout, broken connection, server error), so the node may
    or may not have the transaction; look it up by tx_hash before assuming either."""

    tx_hash: str | None
    accepted: bool = False
    uncertain: bool = False
    error_code: int | None = None
    error_message: str | None = None
    http_status: int = 0
    limits: Limits = field(default_factory=Limits)
    sent_us: int = 0
    elapsed_us: int = 0
    nonce: int = 0

    @property
    def ok(self) -> bool:
        return self.accepted

    @property
    def quota_exhausted(self) -> bool:
        return self.error_code in QUOTA_ERRORS


def _rpc_body(method: str, params: list, request_id: int) -> bytes:
    return dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}).encode()


def _rest_data(payload: Any) -> Any:
    """The data of a REST envelope. Envelope code 50009 (rate limit) and 50010 (IP blocked)
    are handled like HTTP 429 and 403."""
    code = str(payload.get("code")) if isinstance(payload, dict) else ""
    if code == "50009":
        raise RateLimited(DEFAULT_RETRY_AFTER_S)
    if code == "50010":
        raise Blocked("PopDEX says this IP is blocked (50010): stop and check")
    if not isinstance(payload, dict) or code != "200":
        code = payload.get("code") if isinstance(payload, dict) else "?"
        msg = payload.get("msg") if isinstance(payload, dict) else str(payload)[:200]
        raise RestError(str(code), str(msg))
    return payload.get("data")


class PopdexHttp:
    def __init__(self, rest_url: str, rpc_url: str, *, timeout_s: float = 5.0, use_proxy: bool = False,
                 count_connections: bool = False) -> None:
        self.rest_url = rest_url.rstrip("/")
        self.rpc_url = rpc_url
        self.timeout_s = timeout_s
        self.use_proxy = use_proxy
        self.count_connections = count_connections
        self.connections_opened = 0  # new connections (not kept-alive ones), when count_connections
        self.limits = Limits()  # the latest headers seen
        self.pause_until = 0.0  # time.monotonic() before which nothing may be sent
        self.blocked = False
        self._session = None
        self._id = 0

    async def __aenter__(self) -> PopdexHttp:
        import aiohttp

        traces = []
        if self.count_connections:
            trace = aiohttp.TraceConfig()
            trace.on_connection_create_end.append(self._connection_opened)
            traces.append(trace)
        connector = aiohttp.TCPConnector(limit=16, ttl_dns_cache=300, keepalive_timeout=60)
        self._session = aiohttp.ClientSession(
            connector=connector,
            timeout=aiohttp.ClientTimeout(total=self.timeout_s),
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            trust_env=self.use_proxy,
            trace_configs=traces,
        )
        return self

    async def _connection_opened(self, session: Any, context: Any, params: Any) -> None:
        self.connections_opened += 1

    async def __aexit__(self, *exc: Any) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    def _check_allowed(self) -> None:
        if self.blocked:
            raise Blocked("PopDEX answered 403 earlier; stopped")
        wait = self.pause_until - time.monotonic()
        if wait > 0:
            raise RateLimited(wait)

    def _note(self, status: int, headers: Any) -> Limits:
        limits = Limits.from_headers(headers)
        if limits.weight_used is not None:
            self.limits.weight_used = limits.weight_used
        if limits.write_quota is not None:
            self.limits.write_quota = limits.write_quota
        if limits.cancel_quota is not None:
            self.limits.cancel_quota = limits.cancel_quota
        if status == 429:
            wait = limits.retry_after_s or DEFAULT_RETRY_AFTER_S
            self.pause_until = time.monotonic() + wait
            raise RateLimited(wait)
        if status == 403:
            self.blocked = True
            raise Blocked("PopDEX answered 403 (blocked by the WAF): stop and check")
        return limits

    async def _post_rpc(self, method: str, params: list) -> tuple[int, Limits, Any]:
        self._check_allowed()
        self._id += 1
        async with self._session.post(self.rpc_url, data=_rpc_body(method, params, self._id),
                                      headers={"Content-Type": "application/json"}) as resp:
            limits = self._note(resp.status, resp.headers)
            body = await resp.read()
        try:
            payload = loads(body)
        except ValueError:
            raise RpcError(None, f"HTTP {resp.status}: not JSON") from None
        return resp.status, limits, payload

    async def rpc(self, method: str, params: list) -> Any:
        status, _, payload = await self._post_rpc(method, params)
        if not isinstance(payload, dict):
            raise RpcError(None, f"HTTP {status}: unexpected answer")
        if payload.get("error"):
            err = payload["error"]
            raise RpcError(err.get("code"), str(err.get("message")))
        return payload.get("result")

    async def send_raw(self, raw: bytes) -> SendResult:
        """eth_sendRawTransaction. Business errors (quota, nonce...) and lost answers come back
        in the result, not as exceptions; 429 and 403 still raise (nothing was accepted)."""
        import aiohttp

        sent_us = now_us()
        t0 = time.perf_counter_ns()
        try:
            status, limits, payload = await self._post_rpc("eth_sendRawTransaction", ["0x" + raw.hex()])
        except (RateLimited, Blocked):
            raise
        except (RpcError, aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            return SendResult(tx_hash=None, uncertain=True, error_message=f"{type(exc).__name__}: {exc}"[:300],
                              sent_us=sent_us, elapsed_us=(time.perf_counter_ns() - t0) // 1000)
        result = SendResult(tx_hash=None, http_status=status, limits=limits, sent_us=sent_us,
                            elapsed_us=(time.perf_counter_ns() - t0) // 1000)
        if isinstance(payload, dict) and payload.get("error"):
            result.error_code = payload["error"].get("code")
            result.error_message = str(payload["error"].get("message"))[:300]
        elif isinstance(payload, dict) and isinstance(payload.get("result"), str):
            result.tx_hash = payload["result"]
            result.accepted = True
        else:
            result.uncertain = True
            result.error_message = f"HTTP {status}: unexpected answer"
        return result

    async def rest(self, path: str, query: dict | None = None) -> Any:
        self._check_allowed()
        url = self.rest_url + path + (("?" + urllib.parse.urlencode(query)) if query else "")
        async with self._session.get(url) as resp:
            self._note(resp.status, resp.headers)
            body = await resp.read()
        try:
            payload = loads(body)
        except ValueError:
            raise RestError(str(resp.status), "not JSON") from None
        try:
            return _rest_data(payload)
        except RateLimited as exc:
            self.pause_until = time.monotonic() + exc.retry_after_s
            raise
        except Blocked:
            self.blocked = True
            raise

    async def sleep_until_allowed(self) -> None:
        wait = self.pause_until - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)


# ---- synchronous versions for the one-off tools ----

def _open(request: urllib.request.Request, timeout_s: float, use_proxy: bool) -> tuple[int, Any, bytes]:
    try:
        with url_opener(use_proxy).open(request, timeout=timeout_s) as resp:
            return resp.status, resp.headers, resp.read()
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            raise RateLimited(Limits.from_headers(exc.headers).retry_after_s or DEFAULT_RETRY_AFTER_S) from None
        if exc.code == 403:
            raise Blocked("PopDEX answered 403 (blocked by the WAF): stop and check") from None
        return exc.code, exc.headers, exc.read()


def rpc_sync(rpc_url: str, method: str, params: list, *, timeout_s: float = 15.0, use_proxy: bool = False) -> Any:
    request = urllib.request.Request(rpc_url, data=_rpc_body(method, params, 1), method="POST",
                                     headers={"Content-Type": "application/json", "User-Agent": USER_AGENT})
    status, _, body = _open(request, timeout_s, use_proxy)
    try:
        payload = loads(body)
    except ValueError:
        raise RpcError(None, f"HTTP {status}: not JSON") from None
    if not isinstance(payload, dict):
        raise RpcError(None, f"HTTP {status}: unexpected answer")
    if payload.get("error"):
        raise RpcError(payload["error"].get("code"), str(payload["error"].get("message")))
    return payload.get("result")


def rest_sync(rest_url: str, path: str, query: dict | None = None, *, timeout_s: float = 15.0,
              use_proxy: bool = False) -> Any:
    url = rest_url.rstrip("/") + path + (("?" + urllib.parse.urlencode(query)) if query else "")
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    status, _, body = _open(request, timeout_s, use_proxy)
    try:
        payload = loads(body)
    except ValueError:
        raise RestError(str(status), "not JSON") from None
    return _rest_data(payload)
