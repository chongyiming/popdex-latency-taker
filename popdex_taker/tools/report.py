"""Daily report from the live log (PROMPT.md section 7):

    python3 -m popdex_taker report [--date YYYY-MM-DD] [--days N] [--log-dir logs] [--out file.json]

--days N puts N UTC days ending with --date in one report (a run over midnight has two logs).

Counts, fill rate, PnL after fees, fees, per symbol, exit reasons, 1/5/30 s results,
skipped signals by reason (the opportunities we passed on), alerts, and the latencies:
the Binance delay split into Binance's own part (E − T) and the way to us (receipt − E),
our own stalls (loop_lag.py), and where each entry landed: the block after the send
(1 = the first block made after sending) and "blocks late" k as the backtest counts it,
with the fill rate at each k, to compare with the backtest's optimistic and conservative ones.
The JSON (--out) also has one joined row per trade: signal, orders, receipt, landing, exit,
PnL and markouts together.
"""

from __future__ import annotations

import math
import statistics
from collections import Counter, defaultdict
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable

from ..journal import read_journal, utc_day
from ..util import now_us


def _num(value: Any) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _dec(value: Any) -> Decimal:
    try:
        return Decimal(str(value)) if value is not None else Decimal(0)
    except ArithmeticError:
        return Decimal(0)


def counts(values: Iterable[Any]) -> dict[str, int]:
    """How often each value occurs, most common first (keys as text, so the JSON file works)."""
    return {str(k): n for k, n in Counter(values).most_common()}


def spread(values: Iterable[Any]) -> dict | None:
    """n, p10, p50, p90, max of the numbers given (None values are skipped)."""
    xs = sorted(x for x in (_num(v) for v in values) if x is not None)
    if not xs:
        return None

    def pct(p: float) -> float:
        return xs[min(len(xs) - 1, int(p * (len(xs) - 1) + 0.5))]

    return {"n": len(xs), "p10": round(pct(0.10), 3), "p50": round(pct(0.50), 3), "p90": round(pct(0.90), 3),
            "max": round(xs[-1], 3), "mean": round(statistics.fmean(xs), 3)}


def histogram(values: Iterable[int]) -> dict[str, int] | None:
    """How often each value occurs, in value order (keys as text, so the JSON file works)."""
    return {str(k): n for k, n in sorted(Counter(values).items())} or None


BLOCK_MS_FALLBACK = 108.7  # PopDEX mainnet; used when the log has too few book blocks to measure it
ROUGH_BLOCKS = 30  # the signal's book was older than this many blocks: the landing estimate is rough


def block_interval_ms(signals: list[dict]) -> float | None:
    """Time per block, from the books in the signal rows (block number and block time): the
    median over neighbouring pairs, so a pause of the chain does not count."""
    books = set()
    for s in signals:
        pd = s.get("pd") or {}
        if pd.get("block") and pd.get("ts"):
            books.add((pd["block"], pd["ts"]))
    points = sorted(books)
    steps = [(t2 - t1) / (b2 - b1) for (b1, t1), (b2, t2) in zip(points, points[1:]) if b2 > b1]
    return round(statistics.median(steps), 1) if steps else None


def landing(order: dict, signal: dict | None, receipt: dict | None, block_ms: float) -> dict | None:
    """Where an entry landed, from the signal's book (its block, block time and when we got it)
    and the order's block:
      nth  the block after the send: 1 = the first block made after sending
      k    blocks after the newest block we had seen when sending (the backtest's k)"""
    pd = (signal or {}).get("pd") or {}
    block = (receipt or {}).get("block") or order.get("block")
    sent_us = order.get("sent_us")
    if not (block and sent_us and pd.get("block") and pd.get("ts") and pd.get("recv_us")):
        return None
    land_ms = pd["ts"] + (block - pd["block"]) * block_ms - sent_us / 1000
    newest_seen = pd["block"] + int((sent_us - pd["recv_us"]) / 1000 // block_ms)
    return {"land_ms": round(land_ms, 1), "nth": math.ceil(land_ms / block_ms), "k": block - newest_seen,
            "rough": block - pd["block"] > ROUGH_BLOCKS}


def build_report(rows: list[dict]) -> dict:
    by_type: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        by_type[row.get("type", "?")].append(row)
    signals, orders, trades = by_type["signal"], by_type["order"], by_type["trade"]
    receipts = {r.get("oid"): r for r in by_type["receipt"]}
    signal_by_trade = {s["trade"]: s for s in signals if s.get("trade")}
    orders_by_trade: dict[str, list[dict]] = defaultdict(list)
    for o in orders:
        orders_by_trade[o.get("trade")].append(o)
    markouts: dict[str, dict] = defaultdict(dict)
    for m in by_type["markout"]:
        markouts[m.get("trade")][f"{_num(m.get('horizon_s')):g}s"] = _num(m.get("bp"))

    entry_orders = [o for o in orders if o.get("purpose") in ("entry", "resend")]
    first_entries = [o for o in orders if o.get("purpose") == "entry"]
    filled_trades = [t for t in trades if t.get("state") == "closed" and _dec(t.get("entry_qty")) > 0]
    pnl_known = [t for t in filled_trades if t.get("pnl_usd") is not None]

    def money(ts: list[dict]) -> dict:
        pnl = sum((_dec(t.get("pnl_usd")) for t in ts if t.get("pnl_usd") is not None), Decimal(0))
        fees = sum((_dec(t.get("fees")) for t in ts), Decimal(0))
        volume = sum((_dec(t.get("entry_avg")) * _dec(t.get("entry_qty")) for t in ts), Decimal(0))
        return {"trades": len(ts), "pnl_usd": round(float(pnl), 4), "fees_usd": round(float(fees), 4),
                "entry_volume_usd": round(float(volume), 2),
                "pnl_bp": spread(t.get("pnl_bp") for t in ts),
                "wins": sum(1 for t in ts if _dec(t.get("pnl_usd")) > 0)}

    per_symbol = {}
    for sym in sorted({t.get("symbol") for t in trades} | {s.get("symbol") for s in signals}):
        sym_first = [o for o in first_entries if o.get("symbol") == sym]
        sym_trades = [t for t in pnl_known if t.get("symbol") == sym]
        per_symbol[sym] = {
            "signals": sum(1 for s in signals if s.get("symbol") == sym),
            "entries": len(sym_first),
            "filled": sum(1 for t in filled_trades if t.get("symbol") == sym),
            **money(sym_trades),
            "markout_5s_bp": spread(markouts[t["trade"]].get("5s") for t in sym_trades),
        }

    block_ms = block_interval_ms(signals)
    landings: dict[str, dict] = {}
    for o in entry_orders:
        land = landing(o, signal_by_trade.get(o.get("trade")), receipts.get(o.get("oid")),
                       block_ms or BLOCK_MS_FALLBACK)
        if land is not None:
            landings[o.get("oid")] = {**land, "filled": _dec(o.get("filled")) > 0}
    by_k: dict[int, dict[str, int]] = {}
    for x in landings.values():
        row = by_k.setdefault(x["k"], {"sent": 0, "filled": 0})
        row["sent"] += 1
        row["filled"] += x["filled"]

    stops = by_type["stop"]
    lags = [r["loop_lag"] for r in by_type["status"] + stops if isinstance(r.get("loop_lag"), dict)]
    loop_lag = {"n": sum(x.get("n", 0) for x in lags), "over_10ms": sum(x.get("over_10ms", 0) for x in lags),
                "over_50ms": sum(x.get("over_50ms", 0) for x in lags),
                "max_ms": max(x.get("max_ms", 0) for x in lags)} if lags else None
    bns = [s["bn"] for s in signals
           if isinstance(s.get("bn"), dict) and s["bn"].get("T") and s["bn"].get("E") and s["bn"].get("recv_us")]

    joined = []
    for t in trades:
        sig = signal_by_trade.get(t.get("trade"), {})
        os_ = orders_by_trade.get(t.get("trade"), [])
        joined.append({
            **{k: t.get(k) for k in ("trade", "symbol", "side", "state", "entry_qty", "entry_avg", "exit_qty",
                                     "exit_avg", "fees", "pnl_usd", "pnl_bp", "exit_reason", "hold_ms", "resends",
                                     "note")},
            "signal": {k: sig.get(k) for k in ("t", "bn", "pd", "r_bid", "r_ask", "e_bid", "e_ask", "limit", "qty",
                                               "edge_bp", "take_notional", "decide_us", "loop_lag_ms")} if sig else None,
            "orders": [{k: o.get(k) for k in ("oid", "purpose", "side", "qty", "limit", "status", "filled", "avg",
                                              "fee", "block", "tx", "sent_us", "rpc_ms", "first_push_ms", "final_ms",
                                              "send_after_bn_us", "error")}
                       | ({"receipt_block": receipts[o["oid"]].get("block"),
                           "tx_index": receipts[o["oid"]].get("index")} if o.get("oid") in receipts else {})
                       | ({"landing": landings[o["oid"]]} if o.get("oid") in landings else {})
                       for o in os_],
            "markout_bp": markouts.get(t.get("trade")) or None,
        })

    return {
        "signals": len(signals),
        "signal_decisions": counts(s.get("decision") for s in signals),
        "entries": len(first_entries),
        "resends": sum(1 for o in orders if o.get("purpose") == "resend"),
        "filled_trades": len(filled_trades),
        "missed_trades": sum(1 for t in trades if t.get("state") == "missed"),
        "fill_rate": round(len(filled_trades) / len(first_entries), 3) if first_entries else None,
        "total": money(pnl_known),
        "pnl_unknown_trades": len(filled_trades) - len(pnl_known),
        "per_symbol": per_symbol,
        "exit_reasons": counts(t.get("exit_reason") for t in filled_trades),
        "markout_bp": {h: spread(markouts[t["trade"]].get(h) for t in filled_trades) for h in ("1s", "5s", "30s")},
        "latency": {
            "binance_inside_ms": spread(b["E"] - b["T"] for b in bns),
            "binance_to_us_ms": spread(b["recv_us"] / 1000 - b["E"] for b in bns),
            "loop_lag_at_signal_ms": spread(s.get("loop_lag_ms") for s in signals),
            "decide_us": spread(s.get("decide_us") for s in signals),
            "send_after_binance_us": spread(o.get("send_after_bn_us") for o in entry_orders),
            "rpc_ms": spread(o.get("rpc_ms") for o in orders),
            "first_push_ms": spread(o.get("first_push_ms") for o in orders),
            "final_push_ms": spread(o.get("final_ms") for o in orders),
        },
        "loop_lag": loop_lag,
        "landing": {
            "block_ms": block_ms,  # None: too few book blocks in the log, BLOCK_MS_FALLBACK was used
            "n": len(landings),
            "filled_nth": histogram(x["nth"] for x in landings.values() if x["filled"]),
            "missed_nth": histogram(x["nth"] for x in landings.values() if not x["filled"]),
            "k": histogram(x["k"] for x in landings.values()),
            "fills_by_k": {str(k): by_k[k] for k in sorted(by_k)} or None,
            "land_ms": spread(x["land_ms"] for x in landings.values()),
            "rough": sum(1 for x in landings.values() if x["rough"]),
        },
        "order_errors": dict(list(counts(o.get("error") for o in orders if o.get("error")).items())[:10]),
        "rejects": len(by_type["reject"]),
        "alerts": counts(a.get("code") for a in by_type["alert"]),
        "alert_texts": [a.get("text") for a in by_type["alert"]][-20:],
        "stops": [{"code": s.get("code"), "flat": s.get("flat")} for s in stops],
        "trades": joined,
    }


def report_for_day(log_dir: str | Path, day: str | None = None, network: str | None = None,
                   days: int = 1) -> tuple[Path, dict]:
    """The live log of one UTC day, or of `days` days ending with it (days without a log are
    left out); with network, only the rows of that network's runs. Returns the last file read."""
    try:
        last = date.fromisoformat(day or utc_day(now_us()))
    except ValueError:
        raise FileNotFoundError(f"日期要写成 YYYY-MM-DD：{day}") from None
    wanted = [Path(log_dir) / f"live_{last - timedelta(days=i)}.jsonl" for i in reversed(range(max(1, days)))]
    paths = [p for p in wanted if p.exists()]
    if not paths:
        raise FileNotFoundError(f"没有{'这一天' if days <= 1 else '这几天'}的日志：{wanted[-1]}")
    path = paths[-1]
    all_rows = [row for p in paths for row in read_journal(p)]
    rows = all_rows
    if network:
        # rows written before the "net" tag existed (up to 2026-12-21) all came from testnet runs
        rows = [r for r in all_rows if r.get("net", "testnet") == network]
    report = build_report(rows)
    report["other_network_rows"] = len(all_rows) - len(rows)
    report["days"] = [p.stem.split("_", 1)[-1] for p in paths]
    return path, report


def spread_text(d: dict | None, unit: str = "") -> str:
    """A spread() as one line of text, or — when there was nothing."""
    if not d:
        return "—"
    return (f"平均 {d['mean']:g}{unit}，中位 {d['p50']:g}{unit}，p10 {d['p10']:g}{unit}，p90 {d['p90']:g}{unit}，"
            f"最大 {d['max']:g}{unit}（{d['n']} 个）")


def format_report(rep: dict, day: str, network: str | None = None) -> str:
    sp = spread_text
    t, lat, land, lag = rep["total"], rep["latency"], rep["landing"], rep["loop_lag"]
    other = "testnet" if network == "mainnet" else "mainnet"
    lag_text = (f"整段 ≥10 ms {lag['over_10ms']} 次、≥50 ms {lag['over_50ms']} 次，最长 {lag['max_ms']:g} ms"
                f"（每 10 ms 量一次，共 {lag['n']} 次）") if lag else "整段 —"
    interval = (f"区块间隔 {land['block_ms']:g} ms" if land["block_ms"]
                else f"区块间隔从日志估不出，按 {BLOCK_MS_FALLBACK:g} ms 算")
    rough = f"；其中 {land['rough']} 笔信号时的盘口太旧，估得粗" if land["rough"] else ""
    by_k = "，".join(f"k={k} {x['filled']}/{x['sent']}" for k, x in (land["fills_by_k"] or {}).items())
    days = rep.get("days") or [day]
    title = day if len(days) == 1 else f"{days[0]} 到 {days[-1]}"
    again = f"--date {day}" + (f" --days {len(days)}" if len(days) > 1 else "")
    lines = [
        f"== live 日报 {title}（UTC{'，' + network if network else ''}） ==",
        *([f"（另有 {rep['other_network_rows']} 行是 {other} 的记录；要看的话：python3 -m popdex_taker "
           f"--network {other} report {again}）"] if rep.get("other_network_rows") else []),
        f"信号 {rep['signals']}；开仓 {rep['entries']}（补发 {rep['resends']}）；成交 {rep['filled_trades']}，"
        f"没成交 {rep['missed_trades']}；成交率 {rep['fill_rate'] if rep['fill_rate'] is not None else '—'}",
        f"扣费后盈亏 {t['pnl_usd']:+.4f} USDT（手续费 {t['fees_usd']:.4f}，开仓金额 {t['entry_volume_usd']:.0f}，"
        f"赚钱的 {t['wins']}/{t['trades']}）" + (f"；另有 {rep['pnl_unknown_trades']} 笔盈亏不全" if rep['pnl_unknown_trades'] else ""),
        f"每笔扣费后 bp：{sp(t['pnl_bp'])}",
        "",
        "按品种：",
    ]
    for sym, s in rep["per_symbol"].items():
        lines.append(f"  {sym:<10} 信号 {s['signals']}，开仓 {s['entries']}，成交 {s['filled']}，"
                     f"盈亏 {s['pnl_usd']:+.4f}，手续费 {s['fees_usd']:.4f}，5 秒结果 {sp(s['markout_5s_bp'], ' bp')}")
    lines += [
        "",
        f"平仓原因：{rep['exit_reasons'] or '—'}",
        f"结果（扣两次手续费后，bp）：1 秒 {sp(rep['markout_bp']['1s'])}；5 秒 {sp(rep['markout_bp']['5s'])}；"
        f"30 秒 {sp(rep['markout_bp']['30s'])}",
        "",
        "延迟：",
        f"  币安内部（E−T）{sp(lat['binance_inside_ms'], ' ms')}",
        f"  币安到我们（收到−E）{sp(lat['binance_to_us_ms'], ' ms')}",
        f"  程序卡顿：信号时 {sp(lat['loop_lag_at_signal_ms'], ' ms')}；{lag_text}",
        f"  收到币安到发出 {sp(lat['send_after_binance_us'], ' µs')}",
        f"  RPC 返回 {sp(lat['rpc_ms'], ' ms')}；第一个推送 {sp(lat['first_push_ms'], ' ms')}；"
        f"最终推送 {sp(lat['final_push_ms'], ' ms')}",
        f"  开仓落块（1 = 发出后的第一个块）：成交的 {land['filled_nth'] or '—'}，没成交的 {land['missed_nth'] or '—'}；"
        f"发出到落块 {sp(land['land_ms'], ' ms')}",
        f"  晚几个区块 k（落块 − 发单时见到的最新块，就是回测里的 k）：{land['k'] or '—'}（{interval}{rough}）",
        f"  各 k 的成交（成交/下单，含补发）：{by_k or '—'}",
        "",
        f"信号的处理结果（enter = 下单；其他是没下单的原因）：{rep['signal_decisions'] or '—'}",
        f"被拒 {rep['rejects']}；下单错误 {rep['order_errors'] or '—'}",
        f"提醒：{rep['alerts'] or '无'}",
    ]
    for text in rep["alert_texts"][-5:]:
        lines.append(f"  · {text}")
    for s in rep["stops"]:
        lines.append(f"停止：{s['code']}（{'已清空' if s['flat'] else '没确认清空！'}）")
    return "\n".join(lines)
