"""Send-speed test: is a transaction slow when it is the first one after a quiet spell?

In the 8-hour testnet run the entries (sent after minutes without a transaction) took 176 ms
(median) to send, the exits (sent seconds after their entry) 47 ms. This tool sends
Order.noop() transactions (no order, no position, no fee) after quiet spells of different
lengths and times each one. Run it on the server:

    python3 -m popdex_taker --network testnet send-speed [--repeat 3] [--yes]

The first noop of the run, then these groups in turn, `repeat` times (about 6 minutes for 3):
  back to back    0.2 s after the previous noop
  rpc 1/3/10/30   no transaction for that long, one eth_blockNumber a second (RPC kept warm)
  live-like 30    no transaction for 30 s, REST positions + overview every 5 s, as live does
  quiet 30        no request at all for 30 s
(eth_estimateGas is no use for keeping warm: weight 10, and PopDEX answers a fixed 50,000,000.)

For every noop: the eth_sendRawTransaction round trip, whether a new connection was opened, the
receipt's block, and when that block was made. GET /api/v1/time right after the receipt gives
the newest block and its time; counting back at the block interval gives the noop's block
time, so "block" = 1 means it went into the first block made after the send.

Only noops are sent; it stops on 429 or 403, and when the IP weight passes WEIGHT_STOP.
The report goes to reports/send_speed_<time>.json; the printed summary is what to paste back.
"""

from __future__ import annotations

import asyncio
import math
import statistics
import time
import traceback
from dataclasses import asdict, dataclass
from pathlib import Path

from ..chain.client import Blocked, PopdexHttp, RateLimited, RestError, RpcError
from ..chain.orders import OrderSender
from ..config import Config
from ..util import dumps, iso_utc, now_us
from .trading import agent_problem, confirm, load_agent, ms_text, trading_account

RECEIPT_WAIT_S = 3.0
RECEIPT_POLL_S = 0.1
WEIGHT_STOP = 900  # of 1,200 a minute per IP: stop before PopDEX does it for us
BLOCK_MS_GUESS = 108.7  # used only when the run saw too few blocks to measure it


@dataclass(frozen=True)
class Group:
    name: str
    gap_s: float  # wait this long after the previous noop's last answer
    reads: str = ""  # meanwhile: "" (nothing), "rpc" (eth_blockNumber) or "rest" (positions + overview)
    every_s: float = 1.0  # one read this often, the first after half of it


FIRST = Group("开头第一笔", 0.0)
GROUPS = (
    Group("连发（隔 0.2 秒）", 0.2),
    Group("闲 1 秒，每秒读一次链", 1.0, "rpc"),
    Group("闲 3 秒，每秒读一次链", 3.0, "rpc"),
    Group("闲 10 秒，每秒读一次链", 10.0, "rpc"),
    Group("闲 30 秒，每秒读一次链", 30.0, "rpc"),
    Group("闲 30 秒，像 live 每 5 秒查账户", 30.0, "rest", 5.0),
    Group("闲 30 秒，完全不动", 30.0),
)


def build_plan(repeat: int = 3, groups: tuple[Group, ...] = GROUPS) -> list[Group]:
    """The first noop, then every group in turn, `repeat` times. Taking the groups in turn keeps
    one slow minute on the chain from landing on a single group."""
    return [FIRST] + [group for _ in range(repeat) for group in groups]


@dataclass
class Shot:
    n: int
    group: str
    reads: str
    gap_s: float
    idle_s: float  # since the previous noop's last answer
    sent_us: int = 0
    send_ms: float | None = None
    new_connections: int = 0  # opened during the send
    ok: bool = False
    error: str | None = None
    tx: str | None = None
    receipt_ms: float | None = None  # until the receipt could be read (polled every 0.1 s)
    block: int | None = None
    index: int | None = None
    head_block: int | None = None  # GET /api/v1/time right after the receipt
    head_ts: int | None = None
    block_ms: float | None = None  # the noop's block time − send time
    blocks: int | None = None  # 1 = the first block made after the send


class StopTest(Exception):
    pass


def chain_timing(sent_us: int, block: int, head_block: int, head_ts_ms: int, interval_ms: float
                 ) -> tuple[float, int]:
    """(block_ms, blocks): when the noop's block was made, counted back from a later block whose
    time is known, minus the send time; and which block after the send that was (1 = first)."""
    block_ts = head_ts_ms - (head_block - block) * interval_ms
    block_ms = block_ts - sent_us / 1000
    return round(block_ms, 1), math.ceil(block_ms / interval_ms)


def block_interval_ms(samples: list[dict]) -> float:
    if len(samples) >= 2 and samples[-1]["block"] > samples[0]["block"]:
        return (samples[-1]["block_ts"] - samples[0]["block_ts"]) / (samples[-1]["block"] - samples[0]["block"])
    return BLOCK_MS_GUESS


def _number(value) -> int | None:
    try:
        return int(str(value), 16)
    except (TypeError, ValueError):
        return None


def _median(values: list[float]) -> float | None:
    return round(statistics.median(values), 1) if values else None


def _values(values: list) -> str:
    """'21 / 19 / 22（中位 21）', or one value alone; '?' where there is none."""
    shown = " / ".join("?" if v is None else f"{v:.0f}" for v in values)
    known = [v for v in values if v is not None]
    return shown if len(values) < 2 or not known else f"{shown}（中位 {statistics.median(known):.0f}）"


class SpeedTest:
    def __init__(self, cfg: Config, plan: list[Group]) -> None:
        self.cfg = cfg
        self.plan = plan
        self.key = load_agent(cfg)
        self.account = trading_account(cfg)
        self.http: PopdexHttp | None = None
        self.sender: OrderSender | None = None
        self.shots: list[Shot] = []
        self.reads: dict[str, list[float]] = {"rpc": [], "rest": []}  # round trips while waiting, ms
        self.read_errors = 0
        self.clock: list[dict] = []  # GET /api/v1/time samples
        self.prepared: dict = {}
        self.last_answer = time.monotonic()
        self.max_weight = 0
        self.stopped: str | None = None
        self.interval_ms = BLOCK_MS_GUESS

    async def run(self, yes: bool) -> None:
        cfg = self.cfg
        info = await self.http.rest(f"/api/v1/account/{cfg.account.main}/agents/{self.key.address}") or {}
        problem = agent_problem(cfg, info)
        if problem:
            raise StopTest(problem)
        print(f"代理 {self.key.address} 替 {self.account} 发交易，到期 {ms_text(info.get('expiresAt'))}", flush=True)
        self.prepared = await self.sender.prepare()
        print(f"chain {self.prepared['chain_id']}，gasPrice {self.prepared['gas_price']}，"
              f"noop 估算 {self.prepared['gas_estimates'].get('noop')} → gasLimit {self.prepared['gas_limit']}", flush=True)
        minutes = (sum(g.gap_s for g in self.plan) + 0.7 * len(self.plan)) / 60
        print(f"\n接下来会在 {cfg.account.network.upper()} 发 {len(self.plan)} 笔空交易（noop：不下单、不动仓位、"
              f"不收手续费），大约 {math.ceil(minutes)} 分钟。", flush=True)
        if not yes and not confirm("输入 yes 继续："):
            raise StopTest("用户取消")
        self.last_answer = time.monotonic()
        for n, group in enumerate(self.plan, 1):
            await self.wait(group)
            shot = await self.shoot(n, group)
            print(f"{n:>3}/{len(self.plan)} {group.name}：发送 {shot.send_ms:.0f} ms"
                  + (f"（新开连接 {shot.new_connections}）" if shot.new_connections else "")
                  + (f"，回执 {shot.receipt_ms:.0f} ms，区块 {shot.block}" if shot.block is not None else "，没有回执")
                  + (f"，{shot.error}" if shot.error else ""), flush=True)

    async def wait(self, group: Group) -> None:
        """Wait gap_s after the previous noop's last answer, reading meanwhile if the group says so
        (every_s 1: at 0.5 s, 1.5 s, ...)."""
        end = self.last_answer + group.gap_s
        if group.reads:
            at = self.last_answer + group.every_s / 2
            while at < end:
                await asyncio.sleep(max(0.0, at - time.monotonic()))
                await self.read(group.reads)
                at += group.every_s
        await asyncio.sleep(max(0.0, end - time.monotonic()))

    async def read(self, kind: str) -> None:
        t0 = time.perf_counter_ns()
        try:
            if kind == "rpc":
                await self.http.rpc("eth_blockNumber", [])
            else:  # what live mode's reconcile loop reads every 5 s
                await self.http.rest(f"/api/v1/account/{self.account}/positions")
                await self.http.rest(f"/api/v1/account/{self.account}/overview")
            self.reads[kind].append((time.perf_counter_ns() - t0) / 1e6)
        except (RateLimited, Blocked):
            raise
        except Exception:  # noqa: BLE001 - a failed read is one sample less, not a reason to stop
            self.read_errors += 1
        self.check_weight()

    async def shoot(self, n: int, group: Group) -> Shot:
        shot = Shot(n, group.name, group.reads, group.gap_s, idle_s=round(time.monotonic() - self.last_answer, 2))
        self.shots.append(shot)
        opened = self.http.connections_opened
        result = await self.sender.noop()
        shot.new_connections = self.http.connections_opened - opened
        shot.sent_us, shot.tx, shot.ok = result.sent_us, result.tx_hash, result.ok
        shot.send_ms = round(result.elapsed_us / 1000, 1)
        if not result.ok:
            shot.error = ("发送结果不明" if result.uncertain else "被拒") + f"：{result.error_code} {result.error_message}"
        if result.ok or (result.uncertain and result.tx_hash):
            receipt = await self.sender.receipt(result.tx_hash, timeout_s=RECEIPT_WAIT_S, poll_s=RECEIPT_POLL_S)
            if receipt:
                shot.receipt_ms = round((now_us() - result.sent_us) / 1000, 1)
                shot.block, shot.index = _number(receipt.get("blockNumber")), _number(receipt.get("transactionIndex"))
                if str(receipt.get("status")) != "0x1":
                    shot.error = f"回执 status={receipt.get('status')}"
                sample = await self.time_sample()
                if sample:
                    shot.head_block, shot.head_ts = sample["block"], sample["block_ts"]
        self.last_answer = time.monotonic()
        self.check_weight()
        if not result.ok and not result.uncertain:
            raise StopTest(f"第 {n} 笔{shot.error}")
        return shot

    async def time_sample(self) -> dict | None:
        sent = now_us()
        try:
            data = await self.http.rest("/api/v1/time") or {}
        except (RestError, OSError):
            return None  # this noop gets no block time; the run goes on
        recv = now_us()
        try:
            sample = {"local_mid_us": (sent + recv) // 2, "rtt_ms": round((recv - sent) / 1000, 1),
                      "block": int(data["blockNumber"]), "block_ts": int(data["blockTs"]),
                      "system_ts": int(data["systemTs"])}
        except (KeyError, TypeError, ValueError):
            return None
        self.clock.append(sample)
        return sample

    def check_weight(self) -> None:
        used = self.http.limits.weight_used
        if used is not None:
            self.max_weight = max(self.max_weight, used)
            if used > WEIGHT_STOP:
                raise StopTest(f"IP 权重用量 {used}/1200 太高，先停下（这台机器上可能还有别的程序在用 PopDEX 接口）")

    def finish(self) -> None:
        """Place every noop on the chain's clock, now that the run's block interval is known."""
        self.interval_ms = block_interval_ms(self.clock)
        for shot in self.shots:
            if None not in (shot.block, shot.head_block, shot.head_ts):
                shot.block_ms, shot.blocks = chain_timing(shot.sent_us, shot.block, shot.head_block,
                                                          shot.head_ts, self.interval_ms)

    def clock_offset_ms(self) -> float | None:
        return _median([s["system_ts"] - s["local_mid_us"] / 1000 for s in self.clock])

    def summary(self) -> str:
        lines = [f"\n=== 发送测速（{self.cfg.account.network.upper()}，{iso_utc(now_us(), 'minutes')}）===",
                 "发送 = eth_sendRawTransaction 往返；上链 = 交易所在区块的出块时间 − 发出时间；"
                 "第几块：1 = 发出后的第一个块（单位：毫秒）"]
        names = [FIRST.name] + [g.name for g in GROUPS] + [g.name for g in self.plan]
        for name in dict.fromkeys(names):
            shots = [s for s in self.shots if s.group == name]
            if not shots:
                continue
            blocks = " / ".join("?" if s.blocks is None else str(s.blocks) for s in shots)
            line = (f"{name}：发送 {_values([s.send_ms for s in shots])}；上链 {_values([s.block_ms for s in shots])}，"
                    f"第 {blocks} 块")
            opened = sum(s.new_connections for s in shots)
            failed = sum(1 for s in shots if s.error)
            lines.append(line + (f"；新开连接 {opened}" if opened else "") + (f"；出错 {failed} 笔" if failed else ""))
        names = {"rpc": "读链 eth_blockNumber", "rest": "查仓位+权益（两次 REST）"}
        reads = "，".join(f"{names[k]} {_median(v):.0f}（{len(v)} 次）" for k, v in self.reads.items() if v)
        lines.append(f"等待时的读取往返（中位）：{reads or '没有'}" + (f"；读出错 {self.read_errors} 次" if self.read_errors else ""))
        offset = self.clock_offset_ms()
        lines.append(f"区块间隔 {self.interval_ms:.1f}；PopDEX 服务器时间 − 本机 ≈ "
                     + ("?" if offset is None else f"{offset:+.0f}")
                     + "（超过 ±20 的话，上链时间和第几块不准）")
        lines.append(f"整个过程新开连接 {self.http.connections_opened if self.http else '?'} 个；"
                     f"IP 权重最高 {self.max_weight}/1200；写入额度 {self.http.limits.write_quota if self.http else '?'}")
        if self.stopped:
            lines.append(f"提前停下：{self.stopped}")
        return "\n".join(lines)

    def report(self) -> dict:
        return {
            "time": iso_utc(now_us()),
            "network": self.cfg.account.network,
            "account": self.account,
            "agent": self.key.address,
            "prepared": self.prepared,
            "block_interval_ms": round(self.interval_ms, 2),
            "server_minus_local_ms": self.clock_offset_ms(),
            "shots": [asdict(s) for s in self.shots],
            "reads_ms": {m: [round(v, 1) for v in values] for m, values in self.reads.items()},
            "read_errors": self.read_errors,
            "clock": self.clock,
            "connections_opened": self.http.connections_opened if self.http else None,
            "max_weight": self.max_weight,
            "limits": asdict(self.http.limits) if self.http else None,
            "stopped": self.stopped,
        }


async def run_send_speed(cfg: Config, yes: bool, repeat: int = 3, out_dir: str = "reports",
                         plan: list[Group] | None = None) -> int:
    test = SpeedTest(cfg, plan or build_plan(repeat))
    code = 1
    async with PopdexHttp(cfg.endpoints.popdex_rest, cfg.endpoints.popdex_rpc,
                          use_proxy=cfg.endpoints.use_system_proxy, count_connections=True) as http:
        test.http = http
        test.sender = OrderSender(http, test.key, test.account, cfg.endpoints.popdex_chain_id)
        try:
            await test.run(yes)
            code = 0
        except StopTest as exc:
            test.stopped = str(exc)
        except (RateLimited, Blocked) as exc:
            test.stopped = f"被 PopDEX 限流或拦截：{exc}"
        except (RestError, RpcError, OSError) as exc:
            test.stopped = f"出错：{type(exc).__name__}: {exc}"
        except Exception as exc:  # noqa: BLE001 - a bug: show it, still save what was measured
            traceback.print_exc()
            test.stopped = f"程序出错：{type(exc).__name__}: {exc}"
        finally:
            test.finish()
            if test.shots:
                print(test.summary(), flush=True)
            elif test.stopped:
                print(f"\n停下：{test.stopped}。一笔都没发。", flush=True)
            path = Path(out_dir) / f"send_speed_{time.strftime('%Y%m%d_%H%M%S', time.gmtime())}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(dumps(test.report()), encoding="utf-8")
            print(f"报告文件：{path}", flush=True)
    return code
