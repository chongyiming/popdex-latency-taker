"""Network and machine measurements for the latency probe.

Everything here is read-only: TCP/TLS handshakes, public GET requests, and JSON-RPC reads
(eth_blockNumber, eth_chainId, eth_gasPrice). It never sends a transaction.

Rate limits (PopDEX docs, "Rate Limits"): REST and RPC reads share 1,200 weight per IP per
60 s. The probe watches X-RateLimit-Weight-Used, pauses when it gets high, waits Retry-After
on 429, and stops for good on 403 or a Cloudflare challenge. It never tries to get around one.
"""

from __future__ import annotations

import asyncio
import http.client
import json
import re
import shutil
import socket
import ssl
import subprocess
import urllib.request
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

from ..util import Reservoir, mono_ns, now_us, summarize, url_opener

USER_AGENT = "popdex-taker/0.1"


# ---------------------------------------------------------------- handshakes

async def time_handshakes(host: str, port: int = 443, rounds: int = 5, timeout_s: float = 5.0) -> dict:
    """DNS lookup, TCP connect and TLS handshake times to one host, a few rounds."""
    loop = asyncio.get_running_loop()
    ctx = ssl.create_default_context()
    dns, tcp, tls, ips, errors = [], [], [], set(), []
    for _ in range(rounds):
        writer = None
        try:
            t0 = mono_ns()
            infos = await asyncio.wait_for(loop.getaddrinfo(host, port, type=socket.SOCK_STREAM), timeout_s)
            t1 = mono_ns()
            ip = infos[0][4][0]
            ips.add(ip)
            _, writer = await asyncio.wait_for(asyncio.open_connection(ip, port), timeout_s)
            t2 = mono_ns()
            await asyncio.wait_for(writer.start_tls(ctx, server_hostname=host), timeout_s)
            t3 = mono_ns()
            dns.append((t1 - t0) / 1e6)
            tcp.append((t2 - t1) / 1e6)
            tls.append((t3 - t2) / 1e6)
        except Exception as exc:
            errors.append(repr(exc)[:200])
        finally:
            if writer is not None:
                writer.close()
                try:
                    await asyncio.wait_for(writer.wait_closed(), 1.0)
                except Exception:
                    pass
        await asyncio.sleep(0.2)
    return {
        "host": host,
        "ips": sorted(ips),
        "dns_ms": summarize(dns),
        "tcp_connect_ms": summarize(tcp),
        "tls_handshake_ms": summarize(tls),
        "errors": errors,
    }


# ---------------------------------------------------------------- kept-alive HTTPS

@dataclass
class HttpResult:
    status: int
    headers: dict[str, str]  # lower-case names
    body: bytes
    rtt_ms: float  # from sending the request to the last byte of the body
    sent_us: int
    recv_us: int


class KeepAliveHTTPS:
    """One kept-alive HTTPS connection (stdlib http.client, no proxy, TCP_NODELAY on).
    Blocking: call it from a worker thread (asyncio.to_thread)."""

    def __init__(self, base_url: str, timeout_s: float = 5.0) -> None:
        parts = urlsplit(base_url)
        self.host = parts.hostname or ""
        self.port = parts.port or 443
        self.timeout_s = timeout_s
        self.conn: http.client.HTTPSConnection | None = None
        self.connects = 0
        self.connect_ms: list[float] = []

    def _connection(self) -> http.client.HTTPSConnection:
        if self.conn is None:
            conn = http.client.HTTPSConnection(self.host, self.port, timeout=self.timeout_s)
            t0 = mono_ns()
            conn.connect()
            self.connect_ms.append((mono_ns() - t0) / 1e6)
            conn.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.conn = conn
            self.connects += 1
        return self.conn

    def request(self, method: str, path: str, body: bytes | None = None) -> HttpResult:
        conn = self._connection()
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        sent_us, t0 = now_us(), mono_ns()
        try:
            conn.request(method, path, body=body, headers=headers)
            response = conn.getresponse()
            data = response.read()
        except Exception:
            self.close()
            raise
        rtt_ms = (mono_ns() - t0) / 1e6
        result = HttpResult(response.status, {k.lower(): v for k, v in response.getheaders()},
                            data, rtt_ms, sent_us, now_us())
        if response.will_close:
            self.close()
        return result

    def close(self) -> None:
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass
        self.conn = None


def retry_after_s(headers: dict[str, str], default: float = 10.0) -> float:
    try:
        return max(1.0, float(headers.get("retry-after", default)))
    except ValueError:
        return default


def blocked_reason(result: HttpResult) -> str | None:
    """A reason to stop for good (403 or a Cloudflare challenge), else None."""
    if result.headers.get("cf-mitigated"):
        return f"HTTP {result.status}: Cloudflare challenge (cf-mitigated={result.headers['cf-mitigated']})"
    if result.status == 403:
        return "HTTP 403: request blocked (WAF)"
    return None


async def _sleep_or_stop(stop: asyncio.Event, seconds: float) -> None:
    if seconds <= 0:
        return
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        pass


# ---------------------------------------------------------------- PopDEX REST + RPC

def _rpc_body(method: str, params: list | None = None, request_id: int = 1) -> bytes:
    return json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or []}).encode()


class PopdexHttpProbe:
    """Measures api.popdex.xyz over one kept-alive connection:
      - eth_blockNumber round trips (weight 1 each), at most rpc_hz per second
      - the RPC's block minus the latest block the WebSocket has shown (ws_block())
      - eth_chainId and eth_gasPrice once (weight 1 each)
      - GET /api/v1/time every time_every_s seconds instead of one eth_blockNumber
        (weight 1): server clock, and the block's timestamp to compare with the WebSocket's ts
    X-RateLimit-Weight-Used is recorded on every response: our own use is about 2 per
    second, so much higher values mean someone else shares the counter (the same IP).
    """

    def __init__(
        self,
        rest_base: str,
        rpc_url: str,
        rpc_hz: float,
        max_weight_used: int,
        ws_block: Callable[[], int | None],
        expected_chain_id: int | None = None,
        time_every_s: float = 10.0,
    ) -> None:
        rpc_parts = urlsplit(rpc_url)
        self.rpc_path = rpc_parts.path or "/"
        self.time_path = urlsplit(rest_base).path.rstrip("/") + "/api/v1/time"
        self.rpc = KeepAliveHTTPS(rpc_url)
        same_host = urlsplit(rest_base).netloc == rpc_parts.netloc
        self.rest = self.rpc if same_host else KeepAliveHTTPS(rest_base)
        self.rpc_hz = max(0.1, min(rpc_hz, 5.0))  # the spec allows at most 5 per second
        self.max_weight_used = max_weight_used
        self.ws_block = ws_block
        self.expected_chain_id = expected_chain_id
        self.time_every_s = time_every_s
        # results
        self.rtt = Reservoir(50_000)
        self.weights = Reservoir(50_000)
        self.block_diff: Counter = Counter()
        self.status: Counter = Counter()
        self.errors: Counter = Counter()
        self.max_weight_seen = 0
        self.pauses = 0
        self.stopped: str | None = None
        self.edge: str | None = None
        self.server: str | None = None
        self.chain_id: int | None = None
        self.gas_price_wei: int | None = None
        self.time_samples: list[dict] = []

    def _check(self, result: HttpResult) -> float:
        """Record status and headers. Returns seconds to pause (0 = go on); sets self.stopped
        when we must stop for good."""
        self.status[str(result.status)] += 1
        ray = result.headers.get("cf-ray", "")
        if "-" in ray:
            self.edge = ray.rsplit("-", 1)[1]  # Cloudflare data centre code, such as NRT
        self.server = result.headers.get("server", self.server)
        reason = blocked_reason(result)
        if reason:
            self.stopped = reason
            return 0.0
        weight = result.headers.get("x-ratelimit-weight-used", "")
        if weight.isdigit():
            self.weights.add(int(weight))
            self.max_weight_seen = max(self.max_weight_seen, int(weight))
            if int(weight) > self.max_weight_used:
                return 10.0
        if result.status == 429:
            return retry_after_s(result.headers)
        return 0.0

    async def _rpc(self, method: str, params: list | None = None) -> tuple[HttpResult, dict | None]:
        result = await asyncio.to_thread(self.rpc.request, "POST", self.rpc_path, _rpc_body(method, params))
        payload = None
        if result.status == 200:
            try:
                payload = json.loads(result.body)
            except ValueError:
                self.errors["bad_json"] += 1
        return result, payload

    async def _once(self, stop: asyncio.Event) -> None:
        for method in ("eth_chainId", "eth_gasPrice"):
            if stop.is_set() or self.stopped:
                return
            try:
                result, payload = await self._rpc(method)
            except Exception as exc:
                self.errors[f"{method}:{type(exc).__name__}"] += 1
                continue
            pause = self._check(result)
            if payload and isinstance(payload.get("result"), str):
                value = int(payload["result"], 16)
                if method == "eth_chainId":
                    self.chain_id = value
                else:
                    self.gas_price_wei = value
            elif payload and payload.get("error"):
                self.errors[f"{method}:rpc_error"] += 1
            if pause:
                self.pauses += 1
                await _sleep_or_stop(stop, pause)

    async def run(self, stop: asyncio.Event) -> None:
        """Until stop is set: eth_blockNumber at rpc_hz, with a GET /api/v1/time every
        time_every_s seconds in its place. Every wait ends as soon as stop is set."""
        await self._once(stop)
        loop = asyncio.get_running_loop()
        interval = 1.0 / self.rpc_hz
        next_at = loop.time()
        next_time_sample = loop.time() + min(2.0, self.time_every_s)
        while not stop.is_set() and not self.stopped:
            if loop.time() >= next_time_sample:
                next_time_sample = loop.time() + self.time_every_s
                pause = await self._time_sample()
            else:
                pause = await self._block_number()
            if self.stopped:
                break
            if pause < 0:  # network error: wait a second and start the schedule again
                await _sleep_or_stop(stop, 1.0)
                next_at = loop.time()
                continue
            if pause > 0:
                self.pauses += 1
                await _sleep_or_stop(stop, pause)
                next_at = loop.time()
            next_at += interval
            await _sleep_or_stop(stop, next_at - loop.time())

    async def _block_number(self) -> float:
        """One eth_blockNumber. Returns seconds to pause, or -1 after a network error."""
        try:
            result, payload = await self._rpc("eth_blockNumber")
        except Exception as exc:
            self.errors[type(exc).__name__] += 1
            return -1.0
        pause = self._check(result)
        if payload is not None:
            if isinstance(payload.get("result"), str):
                self.rtt.add(result.rtt_ms)
                ws_block = self.ws_block()
                if ws_block is not None:
                    self.block_diff[max(-5, min(5, int(payload["result"], 16) - ws_block))] += 1
            else:
                self.errors["rpc_error"] += 1
        return pause

    async def _time_sample(self) -> float:
        """One GET /api/v1/time. Returns seconds to pause, or -1 after a network error."""
        try:
            result = await asyncio.to_thread(self.rest.request, "GET", self.time_path)
        except Exception as exc:
            self.errors[f"time:{type(exc).__name__}"] += 1
            return -1.0
        pause = self._check(result)
        if result.status == 200:
            try:
                data = json.loads(result.body)["data"]
                mid_ms = (result.sent_us + result.recv_us) / 2000.0
                self.time_samples.append({
                    "rtt_ms": round(result.rtt_ms, 3),
                    "server_minus_local_ms": round(int(data["systemTs"]) - mid_ms, 3),
                    "block": int(data["blockNumber"]),
                    "block_ts": int(data["blockTs"]),
                    "system_ts": int(data["systemTs"]),
                })
            except (KeyError, TypeError, ValueError):
                self.errors["time:bad_body"] += 1
        return pause

    def close(self) -> None:
        self.rpc.close()
        self.rest.close()

    def report(self) -> dict:
        best = min(self.time_samples, key=lambda s: s["rtt_ms"]) if self.time_samples else None
        return {
            "edge": self.edge,
            "server": self.server,
            "connects": self.rpc.connects,
            "connect_ms": [round(v, 3) for v in self.rpc.connect_ms],
            "eth_blockNumber_rtt_ms": summarize(self.rtt.values),
            # biased upwards: the WebSocket pushes books only when they change, so its
            # "latest block" is often a few blocks old even when nothing is late
            "rpc_block_minus_last_ws_block": {str(k): v for k, v in sorted(self.block_diff.items())},
            "weight_used": summarize(self.weights.values, digits=1),
            "chain_id": self.chain_id,
            "chain_id_ok": (self.chain_id == self.expected_chain_id) if self.chain_id is not None else None,
            "gas_price_wei": self.gas_price_wei,
            "http_status": dict(self.status),
            "errors": dict(self.errors),
            "max_weight_used_seen": self.max_weight_seen,
            "pauses": self.pauses,
            "stopped": self.stopped,
            "clock": {
                "server_minus_local_ms": best["server_minus_local_ms"] if best else None,
                "error_bound_ms": round(best["rtt_ms"] / 2, 3) if best else None,
            },
            "time_samples": self.time_samples,
        }


# ---------------------------------------------------------------- Binance server clock

def binance_clock(rest_base: str, rounds: int = 5) -> dict:
    """GET /fapi/v1/time a few times on one connection (weight 1 each). Estimates Binance's
    clock minus ours from the lowest-latency sample; the error is at most half its round trip."""
    client = KeepAliveHTTPS(rest_base)
    samples, errors = [], []
    try:
        for _ in range(rounds):
            try:
                result = client.request("GET", "/fapi/v1/time")
            except Exception as exc:
                errors.append(repr(exc)[:200])
                continue
            reason = blocked_reason(result)
            if reason:
                errors.append(reason)
                break
            if result.status != 200:
                errors.append(f"HTTP {result.status}")
                if result.status in (418, 429):
                    break
                continue
            try:
                server_ms = int(json.loads(result.body)["serverTime"])
            except (KeyError, TypeError, ValueError):
                errors.append("bad body")
                continue
            mid_ms = (result.sent_us + result.recv_us) / 2000.0
            samples.append((result.rtt_ms, server_ms - mid_ms))
    finally:
        client.close()
    if not samples:
        return {"server_minus_local_ms": None, "error_bound_ms": None, "samples": 0, "errors": errors}
    rtt, offset = min(samples)
    return {
        "server_minus_local_ms": round(offset, 3),
        "error_bound_ms": round(rtt / 2, 3),
        "samples": len(samples),
        "errors": errors,
    }


# ---------------------------------------------------------------- machine

def chrony_tracking() -> dict | None:
    """`chronyc -n tracking`, if chrony is installed."""
    exe = shutil.which("chronyc")
    if not exe:
        return None
    try:
        text = subprocess.run([exe, "-n", "tracking"], capture_output=True, text=True, timeout=3).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_chrony_tracking(text)


def parse_chrony_tracking(text: str) -> dict | None:
    """system_minus_ntp_ms > 0 means this machine's clock is ahead of true time."""
    info: dict = {}
    m = re.search(r"Reference ID\s*:\s*\S+\s*\(([^)]*)\)", text)
    if m:
        info["reference"] = m.group(1)
    m = re.search(r"System time\s*:\s*([\d.]+) seconds (fast|slow)", text)
    if m:
        value = float(m.group(1)) * 1000
        info["system_minus_ntp_ms"] = round(value if m.group(2) == "fast" else -value, 4)
    m = re.search(r"RMS offset\s*:\s*([\d.eE+-]+) seconds", text)
    if m:
        info["rms_offset_ms"] = round(float(m.group(1)) * 1000, 4)
    m = re.search(r"Leap status\s*:\s*(.+)", text)
    if m:
        info["leap_status"] = m.group(1).strip()
    return info or None


def _looks_like_ec2() -> bool:
    for path, marker in (("/sys/devices/virtual/dmi/id/sys_vendor", "Amazon"),
                         ("/sys/devices/virtual/dmi/id/bios_vendor", "Amazon"),
                         ("/sys/hypervisor/uuid", "ec2")):
        try:
            if Path(path).read_text().strip().startswith(marker):
                return True
        except OSError:
            continue
    return False


def ec2_placement(timeout_s: float = 0.5) -> dict | None:
    """Zone id (such as apne1-az4), zone name and instance type from the EC2 instance
    metadata service (IMDSv2). None when not on EC2. Zone names differ between AWS
    accounts; zone ids do not, so compare zones by id."""
    if not _looks_like_ec2():
        return None
    opener = url_opener(use_proxy=False)
    base = "http://169.254.169.254/latest"
    try:
        token_request = urllib.request.Request(
            f"{base}/api/token", method="PUT", headers={"X-aws-ec2-metadata-token-ttl-seconds": "60"}
        )
        token = opener.open(token_request, timeout=timeout_s).read().decode()
        out = {}
        for key in ("placement/availability-zone-id", "placement/availability-zone", "instance-type"):
            request = urllib.request.Request(f"{base}/meta-data/{key}", headers={"X-aws-ec2-metadata-token": token})
            out[key.rsplit("/", 1)[-1]] = opener.open(request, timeout=timeout_s).read().decode()
        return out
    except Exception as exc:
        return {"error": repr(exc)[:200]}
