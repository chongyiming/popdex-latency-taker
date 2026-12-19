"""Latency probe (M1). Run it for about 10 minutes in each candidate AWS Tokyo zone
(apne1-az1, apne1-az2, apne1-az4) and compare the reports:

    python3 -m popdex_taker probe --duration 600

Measures from this machine:
  - Binance bookTicker: receive time − T (matching time) and − E (event time), per symbol
  - PopDEX books1: receive time − data.ts (engine time) and − ts, block interval, pushes per
    block, whether unchanged books are pushed, block coverage
  - PopDEX publicTrade: receive time − createdAt
  - DNS / TCP / TLS handshake times to each host
  - PopDEX RPC over one kept-alive connection: eth_blockNumber round trip, and the RPC's block
    compared with the WebSocket's
  - clocks: chrony status, and Binance's and PopDEX's server clocks compared with ours
  - where it runs: EC2 zone id and instance type, when on EC2

Read-only: no keys, no transactions. Every "receive − exchange time" number includes this
machine's clock error, which is why the clock lines matter.
"""

from __future__ import annotations

import asyncio
import logging
import platform
import statistics
import sys
from pathlib import Path
from urllib.parse import urlsplit

from ..config import Config
from ..feed_stats import BinanceStats, BookStats, TradeStats
from ..feeds.binance import BinanceFeed
from ..feeds.popdex import PopdexPublicFeed
from ..util import dumps, install_stop_signals, iso_utc, mono_ns, now_us, summarize
from . import netinfo

log = logging.getLogger("probe")

PROGRESS_EVERY_S = 30.0


async def run_probe(
    cfg: Config,
    duration_s: float = 600.0,
    symbols: list[str] | None = None,
    rpc_hz: float = 2.0,
    http_checks: bool = True,
    handle_signals: bool = True,
) -> dict:
    """Run every measurement for duration_s seconds and return the report (a dict)."""
    symbols = list(symbols or cfg.record.symbols)
    ep = cfg.endpoints
    stop = asyncio.Event()
    if handle_signals:
        install_stop_signals(stop)
    started_us, t_start = now_us(), mono_ns()

    log.info("checking machine, clocks and handshakes ...")
    machine = {
        "platform": platform.platform(),
        "python": sys.version.split()[0],
        "event_loop": type(asyncio.get_running_loop()).__module__.split(".")[0],
        "ec2": await asyncio.to_thread(netinfo.ec2_placement),
        "chrony": await asyncio.to_thread(netinfo.chrony_tracking),
    }
    hosts = [urlsplit(ep.binance_ws).hostname, urlsplit(ep.popdex_ws).hostname, urlsplit(ep.popdex_rpc).hostname]
    if http_checks:
        hosts.append(urlsplit(ep.binance_rest).hostname)
    hosts = list(dict.fromkeys(h for h in hosts if h))
    handshakes = await asyncio.gather(*(netinfo.time_handshakes(h) for h in hosts))
    binance_clock = await asyncio.to_thread(netinfo.binance_clock, ep.binance_rest) if http_checks else None

    # keep about 35 minutes of blocks, to match /api/v1/time samples with WebSocket pushes
    bn_stats, book_stats, trade_stats = BinanceStats(), BookStats(recent_blocks=20_000), TradeStats()
    events: list[dict] = []
    first_connect_ms: dict[str, float] = {}
    feeds_t0 = mono_ns()

    def on_event(feed: str, event: str, fields: dict) -> None:
        events.append({"time": iso_utc(now_us(), "milliseconds"), "feed": feed, "event": event, **fields})
        if event == "connected":
            first_connect_ms.setdefault(feed, round((mono_ns() - feeds_t0) / 1e6, 1))
        if event != "reconnect_wait":
            log.info("%s %s %s", feed, event, fields or "")

    def on_trades(trades) -> None:
        for trade in trades:
            trade_stats.add(trade)

    binance = BinanceFeed(cfg, symbols, bn_stats.add, on_event)
    popdex = PopdexPublicFeed(cfg, symbols, ["books1", "publicTrade"], book_stats.add, on_trades, on_event)
    http_probe = None
    if http_checks:
        http_probe = netinfo.PopdexHttpProbe(
            ep.popdex_rest, ep.popdex_rpc, rpc_hz, cfg.risk.max_ip_weight_used,
            ws_block=lambda: popdex.last_block, expected_chain_id=ep.popdex_chain_id,
        )

    log.info("measuring for %.0f s: %s", duration_s, ", ".join(symbols))
    t_measure = mono_ns()
    tasks = [
        asyncio.create_task(binance.run(stop)),
        asyncio.create_task(popdex.run(stop)),
        asyncio.create_task(_progress(stop, bn_stats, book_stats, trade_stats, http_probe)),
    ]
    if http_probe:
        tasks.append(asyncio.create_task(_http_job(http_probe, stop)))
    await _sleep_or_stop(stop, duration_s)
    stop.set()
    await asyncio.gather(*tasks, return_exceptions=True)

    report = {
        "kind": "latency_probe",
        "version": 1,
        "started": iso_utc(started_us),
        "duration_s": round((mono_ns() - t_measure) / 1e9, 1),
        "setup_s": round((t_measure - t_start) / 1e9, 1),
        "symbols": symbols,
        "machine": machine,
        "clocks": {"binance": binance_clock},
        "handshakes": {h["host"]: h for h in handshakes},
        "ws_first_connect_ms": first_connect_ms,
        "binance": bn_stats.report(),
        "popdex_books1": book_stats.report(),
        "popdex_trades": trade_stats.report(),
        "popdex_http": http_probe.report() if http_probe else None,
        "events": events[-100:],
    }
    if http_probe:
        report["clocks"]["popdex"] = report["popdex_http"]["clock"]
        report["block_time_check"] = compare_block_times(http_probe.time_samples, book_stats)
    report["headline"] = headline(report)
    return report


async def _http_job(probe: netinfo.PopdexHttpProbe, stop: asyncio.Event) -> None:
    try:
        await _sleep_or_stop(stop, 3.0)  # let the WebSocket feeds connect first
        if not stop.is_set():
            await probe.run(stop)
        if probe.stopped:
            log.warning("PopDEX HTTP checks stopped: %s", probe.stopped)
    except Exception:
        log.exception("PopDEX HTTP checks failed")
    finally:
        await asyncio.to_thread(probe.close)


async def _sleep_or_stop(stop: asyncio.Event, seconds: float) -> None:
    if seconds <= 0:
        return
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        pass


async def _progress(stop, bn: BinanceStats, books: BookStats, trades: TradeStats, http_probe) -> None:
    while not stop.is_set():
        await _sleep_or_stop(stop, PROGRESS_EVERY_S)
        if stop.is_set():
            return
        rpc = f", rpc {len(http_probe.rtt.values)}" if http_probe else ""
        log.info("so far: binance %d, books1 %d (block %s), trades %d%s",
                 sum(bn.count.values()), sum(books.count.values()), books.head, sum(trades.count.values()), rpc)


def compare_block_times(samples: list[dict], books: BookStats) -> dict:
    """Match GET /api/v1/time samples (block number + block timestamp) with WebSocket book
    pushes of the same block, to see what data.ts and ts are: 0 ms means 'the block time'."""
    engine_min, engine_max, push, server = [], [], [], []
    for s in samples:
        server.append(s["system_ts"] - s["block_ts"])
        entry = books.recent.get(s["block"])
        if not entry:
            continue
        lo, hi, push_ts, _ = entry
        if lo is not None:
            engine_min.append(lo - s["block_ts"])
            engine_max.append(hi - s["block_ts"])
        if push_ts is not None:
            push.append(push_ts - s["block_ts"])
    return {
        "samples": len(samples),
        "matched_blocks": len(engine_min),
        "engine_ts_minus_block_ts_ms": summarize(engine_min),
        "engine_ts_max_minus_block_ts_ms": summarize(engine_max),
        "push_ts_minus_block_ts_ms": summarize(push),
        "server_time_minus_block_ts_ms": summarize(server),
    }


def _median_of(values) -> float | None:
    values = [v for v in values if v is not None]
    return round(statistics.median(values), 3) if values else None


def headline(report: dict) -> dict:
    """The few numbers to compare between zones."""
    bn = _median_of(v["recv_minus_T_ms"].get("p50") for v in report["binance"].values())
    books = _median_of(v["recv_minus_engine_ts_ms"].get("p50") for v in report["popdex_books1"]["symbols"].values())
    http = report.get("popdex_http") or {}
    rtt = http.get("eth_blockNumber_rtt_ms", {}).get("p50")
    tcp = {h: v["tcp_connect_ms"].get("p50") for h, v in report["handshakes"].items()}
    return {
        "binance_recv_minus_T_p50_ms": bn,
        "popdex_books1_recv_minus_engine_ts_p50_ms": books,
        "popdex_rpc_rtt_p50_ms": rtt,
        "tcp_connect_p50_ms": tcp,
        "score_ms": round(bn + rtt / 2, 3) if bn is not None and rtt is not None else None,
    }


def default_report_path(report: dict, directory: str | Path = "reports") -> Path:
    stamp = report["started"].replace("-", "").replace(":", "")
    zone = ((report["machine"].get("ec2") or {}).get("availability-zone-id")) or "local"
    return Path(directory) / f"probe_{stamp}_{zone}.json"


def save_report(report: dict, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(dumps(report), encoding="utf-8")
    return path


# ---------------------------------------------------------------- printing

def _p(stats: dict | None, keys=("p50", "p90", "p99")) -> str:
    if not stats or not stats.get("n"):
        return "无数据"
    return " / ".join(f"{k} {stats[k]:.1f}" for k in keys) + f"（{stats['n']} 个）"


def _num(value, unit: str = "", digits: int = 1) -> str:
    return "?" if value is None else f"{value:.{digits}f}{unit}"


def format_report(report: dict) -> str:
    """The report as readable text (Chinese labels)."""
    lines = []
    add = lines.append
    m = report["machine"]
    add("=" * 18 + " 测速报告 " + "=" * 18)
    add(f"开始 {report['started']}，测量 {report['duration_s']:.0f} 秒；Python {m['python']}，事件循环 {m['event_loop']}")
    ec2 = m.get("ec2")
    if ec2 and "error" not in ec2:
        add(f"机器：EC2 {ec2.get('availability-zone-id')}（{ec2.get('availability-zone')}，{ec2.get('instance-type')}）")
    else:
        add(f"机器：{m['platform']}（不在 EC2 上）" if not ec2 else f"机器：EC2，读不到可用区：{ec2['error']}")
    chrony = m.get("chrony")
    if chrony:
        add(f"时钟：chrony 偏差 {_num(chrony.get('system_minus_ntp_ms'), ' ms', 3)}，参考源 {chrony.get('reference', '?')}")
    else:
        add("时钟：没有 chrony，本机时钟准不准无法确认（下面两行是粗略估计）")
    for name, label in (("binance", "币安"), ("popdex", "PopDEX")):
        c = (report.get("clocks") or {}).get(name)
        if c and c.get("server_minus_local_ms") is not None:
            add(f"  {label}服务器时钟 − 本机时钟 ≈ {c['server_minus_local_ms']:+.1f} ms（误差 ±{c['error_bound_ms']:.1f} ms）")

    add("")
    add("连接握手 p50（毫秒）")
    for host, h in report["handshakes"].items():
        add(f"  {host:<22} DNS {_num(h['dns_ms'].get('p50'))}  TCP {_num(h['tcp_connect_ms'].get('p50'))}"
            f"  TLS {_num(h['tls_handshake_ms'].get('p50'))}  IP {','.join(h['ips']) or '?'}"
            + (f"  错误 {len(h['errors'])} 次" if h["errors"] else ""))

    add("")
    add("币安 bookTicker：收到时间 − T（毫秒）")
    for s, v in report["binance"].items():
        add(f"  {s:<9} {_p(v['recv_minus_T_ms'])}  每秒 {_num(v['per_second'])} 条  最长间隔 {v.get('max_gap_s', 0):.1f} 秒")

    books = report["popdex_books1"]
    add("")
    add("PopDEX books1：收到时间 − data.ts（毫秒）；有推送的区块占比；和上一条完全相同的推送占比")
    for s, v in books["symbols"].items():
        add(f"  {s:<9} {_p(v['recv_minus_engine_ts_ms'])}  每秒 {_num(v['per_second'])} 条"
            f"  有推送的区块 {_num(v['block_coverage_pct'], '%')}（每个最多 {_num(v['pushes_per_block'], '', 2)} 条）"
            f"  相同 {_num(v['unchanged_pushes_pct'], '%')}")
    chain = books["chain"]
    add(f"  区块间隔：平均 {_num(chain['avg_block_ms'], ' ms')}；相邻区块的 data.ts 之差 {_p(chain['engine_ts_interval_ms'], ('p50', 'p90'))}")
    add(f"  整条连接最长 {_num(chain['max_gap_any_symbol_s'], ' 秒')}没有任何盘口推送（单个品种没变化时不推，属正常）")
    check = report.get("block_time_check")
    if check:
        if check["matched_blocks"]:
            add(f"  和 /api/v1/time 的出块时间对比（{check['matched_blocks']}/{check['samples']} 个区块对上）："
                f"data.ts − 出块时间 {_p(check['engine_ts_minus_block_ts_ms'], ('p50',))}，"
                f"推送 ts − 出块时间 {_p(check['push_ts_minus_block_ts_ms'], ('p50',))}")
        else:
            add(f"  和 /api/v1/time 的出块时间对比：{check['samples']} 个样本，没有区块对上")

    add("")
    add("PopDEX 成交：收到时间 − createdAt（毫秒）")
    for s, v in report["popdex_trades"].items():
        add(f"  {s:<9} {_p(v['recv_minus_created_ms'])}  共 {v['trades']} 笔")

    http = report.get("popdex_http")
    if http:
        add("")
        add(f"PopDEX HTTP（{http.get('server') or '?'}，节点 {http.get('edge') or '?'}）")
        add(f"  eth_blockNumber 往返（毫秒）：{_p(http['eth_blockNumber_rtt_ms'])}")
        add(f"  chainId {http['chain_id']}（{'对' if http['chain_id_ok'] else '不对或没读到'}），gasPrice {http['gas_price_wei']} wei，"
            f"重连 {http['connects'] - 1 if http['connects'] else 0} 次")
        w = http.get("weight_used") or {}
        if w.get("n"):
            add(f"  IP 权重用量（60 秒内，上限 1200）：p50 {w['p50']:.0f}，最高 {w['max']:.0f}；我们自己约 125。"
                f"超过 900 时暂停 10 秒，共暂停 {http['pauses']} 次")
        if http.get("stopped"):
            add(f"  已停止：{http['stopped']}（没有重试，也没有绕过）")
        if http.get("errors"):
            add(f"  错误：{http['errors']}")

    h = report["headline"]
    add("")
    add(f"比较可用区看这个：币安延迟 p50 {_num(h['binance_recv_minus_T_p50_ms'], ' ms', 2)} + RPC 往返 p50 ÷ 2"
        f"（{_num(h['popdex_rpc_rtt_p50_ms'], ' ms', 2)} ÷ 2）= {_num(h['score_ms'], ' ms', 2)}，越小越好")
    return "\n".join(lines)
