"""Daily report from the live log (PROMPT.md section 7):

    python3 -m popdex_taker report [--date YYYY-MM-DD] [--log-dir logs] [--out file.json]

Counts, fill rate, PnL after fees, fees, per symbol, latencies, "blocks late", exit reasons,
1/5/30 s results, skipped signals by reason (the opportunities we passed on), alerts.
The JSON (--out) also has one joined row per trade: signal, orders, receipt, exit, PnL and
markouts together.
"""

from __future__ import annotations

import statistics
from collections import Counter, defaultdict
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

    blocks_late = []
    for o in entry_orders:
        sig = signal_by_trade.get(o.get("trade"))
        rec = receipts.get(o.get("oid"))
        if sig and rec and rec.get("block") is not None and (sig.get("pd") or {}).get("block") is not None:
            blocks_late.append(rec["block"] - sig["pd"]["block"])

    joined = []
    for t in trades:
        sig = signal_by_trade.get(t.get("trade"), {})
        os_ = orders_by_trade.get(t.get("trade"), [])
        joined.append({
            **{k: t.get(k) for k in ("trade", "symbol", "side", "state", "entry_qty", "entry_avg", "exit_qty",
                                     "exit_avg", "fees", "pnl_usd", "pnl_bp", "exit_reason", "hold_ms", "resends",
                                     "note")},
            "signal": {k: sig.get(k) for k in ("t", "bn", "pd", "r_bid", "r_ask", "e_bid", "e_ask", "limit", "qty",
                                               "edge_bp", "take_notional", "decide_us")} if sig else None,
            "orders": [{k: o.get(k) for k in ("oid", "purpose", "side", "qty", "limit", "status", "filled", "avg",
                                              "fee", "block", "tx", "sent_us", "rpc_ms", "first_push_ms", "final_ms",
                                              "send_after_bn_us", "error")}
                       | ({"receipt_block": receipts[o["oid"]].get("block"),
                           "tx_index": receipts[o["oid"]].get("index")} if o.get("oid") in receipts else {})
                       for o in os_],
            "markout_bp": markouts.get(t.get("trade")) or None,
        })

    stops = by_type["stop"]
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
            "binance_lag_ms": spread(((s.get("bn") or {}).get("recv_us", 0) - (s.get("bn") or {}).get("T", 0) * 1000)
                                     / 1000 for s in signals if s.get("bn")),
            "decide_us": spread(s.get("decide_us") for s in signals),
            "send_after_binance_us": spread(o.get("send_after_bn_us") for o in entry_orders),
            "rpc_ms": spread(o.get("rpc_ms") for o in orders),
            "first_push_ms": spread(o.get("first_push_ms") for o in orders),
            "final_push_ms": spread(o.get("final_ms") for o in orders),
        },
        "blocks_late": {str(k): n for k, n in sorted(Counter(blocks_late).items())} or None,
        "order_errors": dict(list(counts(o.get("error") for o in orders if o.get("error")).items())[:10]),
        "rejects": len(by_type["reject"]),
        "alerts": counts(a.get("code") for a in by_type["alert"]),
        "alert_texts": [a.get("text") for a in by_type["alert"]][-20:],
        "stops": [{"code": s.get("code"), "flat": s.get("flat")} for s in stops],
        "trades": joined,
    }


def report_for_day(log_dir: str | Path, day: str | None = None,
                   network: str | None = None) -> tuple[Path, dict]:
    """One UTC day of the live log; with network, only the rows of that network's runs."""
    day = day or utc_day(now_us())
    path = Path(log_dir) / f"live_{day}.jsonl"
    if not path.exists():
        raise FileNotFoundError(f"没有这一天的日志：{path}")
    all_rows = list(read_journal(path))
    rows = all_rows
    if network:
        # rows written before the "net" tag existed (up to 2026-12-21) all came from testnet runs
        rows = [r for r in all_rows if r.get("net", "testnet") == network]
    report = build_report(rows)
    report["other_network_rows"] = len(all_rows) - len(rows)
    return path, report


def format_report(rep: dict, day: str, network: str | None = None) -> str:
    def sp(d: dict | None, unit: str = "") -> str:
        if not d:
            return "—"
        return (f"平均 {d['mean']:g}{unit}，中位 {d['p50']:g}{unit}，p10 {d['p10']:g}{unit}，p90 {d['p90']:g}{unit}，"
                f"最大 {d['max']:g}{unit}（{d['n']} 个）")

    t = rep["total"]
    other = "testnet" if network == "mainnet" else "mainnet"
    lines = [
        f"== live 日报 {day}（UTC{'，' + network if network else ''}） ==",
        *([f"（这一天另有 {rep['other_network_rows']} 行是 {other} 的记录；要看的话：python3 -m popdex_taker "
           f"--network {other} report --date {day}）"] if rep.get("other_network_rows") else []),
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
        f"  币安推送延迟 {sp(rep['latency']['binance_lag_ms'], ' ms')}",
        f"  收到币安到发出 {sp(rep['latency']['send_after_binance_us'], ' µs')}",
        f"  RPC 返回 {sp(rep['latency']['rpc_ms'], ' ms')}；第一个推送 {sp(rep['latency']['first_push_ms'], ' ms')}；"
        f"最终推送 {sp(rep['latency']['final_push_ms'], ' ms')}",
        f"  晚几个区块（成交区块 − 信号时的盘口区块）：{rep['blocks_late'] or '—'}",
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
