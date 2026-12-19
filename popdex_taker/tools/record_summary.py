"""Check recorded data (M1 acceptance: 24 hours in a row, with every gap written down).

    python3 -m popdex_taker summary --data-dir data [--date 2026-12-20]

Reports, per stream: files, size and rows per hour. Then connection outages (from the
events stream), gaps longer than 2 s per symbol, and the same feed statistics the latency
probe prints (receive lags, pushes per block, block coverage, unchanged pushes).
"""

from __future__ import annotations

from collections import Counter, defaultdict
from pathlib import Path

from ..feed_stats import BinanceStats, BookStats, TradeStats
from ..feeds.models import BinanceQuote, PopdexBook, PopdexTrade
from ..storage import read_rows, stream_files
from ..util import iso_utc

STREAMS = ("bn_bbo", "pd_books1", "pd_books5", "pd_books50", "pd_trade", "events")


def hour_of(path: Path) -> str:
    """'bn_bbo_2026-12-20T03.jsonl.gz' -> '2026-12-20T03'"""
    return path.name.rsplit("_", 1)[1].split(".", 1)[0]


def summarize_events(files: list[Path]) -> dict:
    """Outages per feed (disconnected → connected again) and recorder restarts.
    Disconnects marked stopping=True are the recorder shutting down, not outages."""
    counts: Counter = Counter()
    down_since: dict[str, int] = {}
    outages: dict[str, list] = defaultdict(list)
    last_recorder_event = None
    recorder_stopped_at = None
    unclean_restarts = 0
    for f in files:
        for row in read_rows(f):
            if not isinstance(row, dict):
                continue
            feed, event, t = row.get("feed"), row.get("event"), row.get("recv_us")
            counts[f"{feed}.{event}"] += 1
            if feed == "recorder":
                if event == "stopped":
                    recorder_stopped_at = t
                elif event == "started":
                    if last_recorder_event == "started":
                        unclean_restarts += 1  # the previous run ended without "stopped": a crash or kill
                    elif recorder_stopped_at is not None and t is not None:
                        outages["recorder"].append((recorder_stopped_at, (t - recorder_stopped_at) / 1e6))
                    recorder_stopped_at = None
                    down_since.clear()  # a new process: the old connections are gone anyway
                last_recorder_event = event
                continue
            if event == "disconnected" and t is not None and not row.get("stopping"):
                down_since[feed] = t
            elif event == "connected" and feed in down_since and t is not None:
                start = down_since.pop(feed)
                outages[feed].append((start, (t - start) / 1e6))
    report = {
        "counts": dict(sorted(counts.items())),
        "outages": {},
        "still_down": sorted(down_since),
        "recorder_starts": counts.get("recorder.started", 0),
        "unclean_restarts": unclean_restarts,
    }
    for feed, items in outages.items():
        longest = sorted(items, key=lambda x: -x[1])[:10]
        report["outages"][feed] = {
            "count": len(items),
            "total_s": round(sum(s for _, s in items), 1),
            "max_s": round(max(s for _, s in items), 1),
            "longest": [[iso_utc(t), round(s, 1)] for t, s in longest],
        }
    return report


def summarize_recording(root: str | Path, date: str | None = None) -> dict:
    root = Path(root)
    report: dict = {"kind": "record_summary", "data_dir": str(root.resolve()), "date": date, "streams": {}}
    rows_per_hour: dict[str, Counter] = defaultdict(Counter)

    for stream in STREAMS:
        files = stream_files(root, stream, date)
        if files:
            report["streams"][stream] = {
                "files": len(files),
                "mb": round(sum(f.stat().st_size for f in files) / 1e6, 3),
                "first_hour": hour_of(files[0]),
                "last_hour": hour_of(files[-1]),
            }

    binance = BinanceStats()
    for f in stream_files(root, "bn_bbo", date):
        hour = hour_of(f)
        for row in read_rows(f):
            binance.add(BinanceQuote.from_record(row))
            rows_per_hour["bn_bbo"][hour] += 1
    report["binance"] = binance.report()

    report["popdex_books"] = {}
    for topic in ("books1", "books5", "books50"):
        stream = f"pd_{topic}"
        files = stream_files(root, stream, date)
        if not files:
            continue
        books = BookStats()
        for f in files:
            hour = hour_of(f)
            for row in read_rows(f):
                books.add(PopdexBook.from_record(row, topic))
                rows_per_hour[stream][hour] += 1
        report["popdex_books"][topic] = books.report()

    trades = TradeStats()
    for f in stream_files(root, "pd_trade", date):
        hour = hour_of(f)
        for row in read_rows(f):
            trades.add(PopdexTrade.from_record(row))
            rows_per_hour["pd_trade"][hour] += 1
    report["popdex_trades"] = trades.report()

    report["events"] = summarize_events(stream_files(root, "events", date))
    for stream, per_hour in rows_per_hour.items():
        if stream in report["streams"]:
            report["streams"][stream]["rows"] = sum(per_hour.values())
            report["streams"][stream]["rows_per_hour"] = dict(sorted(per_hour.items()))
    hours = sorted({h for per_hour in rows_per_hour.values() for h in per_hour})
    report["hours_with_data"] = len(hours)
    report["missing_hours"] = _missing_hours(hours)
    return report


def _missing_hours(hours: list[str]) -> list[str]:
    """Hours between the first and the last recorded hour that have no rows at all."""
    from datetime import datetime, timedelta

    if len(hours) < 2:
        return []
    fmt = "%Y-%m-%dT%H"
    have = set(hours)
    t, end, missing = datetime.strptime(hours[0], fmt), datetime.strptime(hours[-1], fmt), []
    while t <= end:
        if t.strftime(fmt) not in have:
            missing.append(t.strftime(fmt))
        t += timedelta(hours=1)
    return missing


def _p50(stats: dict) -> str:
    return f"{stats['p50']:.1f}" if stats.get("n") else "?"


def _num(value, digits: int = 1) -> str:
    return "?" if value is None else f"{value:.{digits}f}"


def format_summary(report: dict) -> str:
    lines = []
    add = lines.append
    add("=" * 16 + " 录制数据检查 " + "=" * 16)
    add(f"目录 {report['data_dir']}，日期 {report['date'] or '全部'}，有数据的小时 {report['hours_with_data']} 个")
    if report["missing_hours"]:
        add(f"缺整小时：{', '.join(report['missing_hours'])}")
    add("")
    add(f"{'数据流':<11}{'文件':>5}{'MB':>10}{'行数':>13}   时间范围（UTC 小时）")
    for stream, v in report["streams"].items():
        rows = v.get("rows")
        add(f"{stream:<11}{v['files']:>6}{v['mb']:>11.2f}{(f'{rows:,}' if rows is not None else '-'):>14}"
            f"   {v['first_hour']} → {v['last_hour']}")

    ev = report["events"]
    add("")
    feeds_down = {k: v for k, v in ev["outages"].items() if k != "recorder"}
    if not feeds_down:
        add("断线：没有")
    for feed, o in feeds_down.items():
        worst = o["longest"][0]
        add(f"断线：{feed} {o['count']} 次，共 {o['total_s']} 秒，最长 {o['max_s']} 秒（{worst[0]}）")
    rec = ev["outages"].get("recorder")
    if rec:
        add(f"录制程序停过 {rec['count']} 次，共 {rec['total_s']} 秒，最长 {rec['max_s']} 秒（{rec['longest'][0][0]}）")
    if ev["unclean_restarts"]:
        add(f"录制程序异常重启 {ev['unclean_restarts']} 次（上一次没有正常退出，停了多久看下面的缺口）")
    if ev["still_down"]:
        add(f"最后一条记录时仍断开：{', '.join(ev['still_down'])}")
    errors = {k: v for k, v in ev["counts"].items() if k.split(".")[-1] in ("error", "silent", "handler_error", "server_error")}
    if errors:
        add(f"错误事件：{errors}")

    add("")
    add("币安（收到 − T 的 p50；超过 2 秒没消息的缺口）")
    for s, v in report["binance"].items():
        add(f"  {s:<9} p50 {_p50(v['recv_minus_T_ms'])} ms  缺口 {v['gaps_over_alert']} 次  最长 {v['max_gap_s']:.1f} 秒  每秒 {v['per_second']} 条")
    for topic, books in report["popdex_books"].items():
        chain = books["chain"]
        add(f"PopDEX {topic}（盘口有变化才推送，所以单个品种几秒没推送是正常的）")
        add(f"  整条连接：最长 {_num(chain['max_gap_any_symbol_s'])} 秒没有任何推送，超过 2 秒 {chain['gaps_any_symbol_over_alert']} 次；"
            f"区块间隔平均 {_num(chain['avg_block_ms'])} ms")
        for s, v in books["symbols"].items():
            add(f"  {s:<9} 收到 − data.ts p50 {_p50(v['recv_minus_engine_ts_ms'])} ms  有推送的区块 {v['block_coverage_pct']}%"
                f"  相同 {v['unchanged_pushes_pct']}%  最长 {v['max_gap_s']:.1f} 秒没推送")
    add("PopDEX 成交")
    for s, v in report["popdex_trades"].items():
        add(f"  {s:<9} {v['trades']} 笔，${v['notional_usd']:,.0f}，收到 − createdAt p50 {_p50(v['recv_minus_created_ms'])} ms")
    return "\n".join(lines)
