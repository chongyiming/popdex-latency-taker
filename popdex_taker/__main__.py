"""Command line:

    python3 -m popdex_taker record   [--duration S] [--data-dir DIR] [--symbols A,B]
    python3 -m popdex_taker probe    [--duration S] [--rpc-hz N] [--symbols A,B] [--no-http]
    python3 -m popdex_taker summary  [--data-dir DIR] [--date YYYY-MM-DD]
    python3 -m popdex_taker symbols  [--all]

All of these are read-only: no keys, no transactions.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import time
from pathlib import Path

from .config import Config, ConfigError, load_config

log = logging.getLogger("popdex_taker")


def default_config_path() -> Path | None:
    """config/local.yaml if it exists, else config/example.yaml (current folder first)."""
    for base in (Path.cwd(), Path(__file__).resolve().parents[1]):
        for name in ("config/local.yaml", "config/example.yaml"):
            candidate = base / name
            if candidate.exists():
                return candidate
    return None


def run_async(cfg: Config, coro):
    if cfg.use_uvloop:
        try:
            import uvloop
        except ImportError:
            log.info("uvloop is not installed; using the standard event loop")
        else:
            return uvloop.run(coro)
    return asyncio.run(coro)


def _symbols(text: str | None) -> list[str] | None:
    if not text:
        return None
    return [s.strip().upper() for s in text.split(",") if s.strip()]


def _setup_logging(verbose: bool) -> None:
    logging.Formatter.converter = time.gmtime
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)sZ %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )
    logging.getLogger("websockets").setLevel(logging.WARNING)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python3 -m popdex_taker", description="PopDEX latency taker, M1 tools")
    parser.add_argument("--config", help="YAML config (default: config/local.yaml, else config/example.yaml)")
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("record", help="record Binance bookTicker and PopDEX books/trades")
    p.add_argument("--duration", type=float, help="seconds; default: until Ctrl-C or SIGTERM")
    p.add_argument("--data-dir", help="default: record.data_dir in the config")
    p.add_argument("--symbols", help="comma-separated PopDEX symbols; default: record.symbols")

    p = sub.add_parser("probe", help="measure latencies from this machine")
    p.add_argument("--duration", type=float, default=600.0, help="seconds (default 600)")
    p.add_argument("--rpc-hz", type=float, default=2.0, help="eth_blockNumber per second, at most 5 (default 2)")
    p.add_argument("--symbols", help="comma-separated PopDEX symbols; default: record.symbols")
    p.add_argument("--no-http", action="store_true", help="skip the REST/RPC checks (WebSockets and handshakes only)")
    p.add_argument("--out", help="report file (default: reports/probe_<time>_<zone>.json)")

    p = sub.add_parser("summary", help="check recorded data: gaps, outages, rates, lags")
    p.add_argument("--data-dir", help="default: record.data_dir in the config")
    p.add_argument("--date", help="one UTC day, YYYY-MM-DD (default: all)")
    p.add_argument("--out", help="also save the JSON report here")

    p = sub.add_parser("symbols", help="print PopDEX symbol rules (tick size, lot size, minimums)")
    p.add_argument("--all", action="store_true", help="every futures symbol, not only record.symbols")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    _setup_logging(args.verbose)
    path = Path(args.config) if args.config else default_config_path()
    try:
        cfg = load_config(path)
    except (ConfigError, OSError) as exc:
        print(f"config error ({path}): {exc}", file=sys.stderr)
        return 2
    log.info("config: %s", path or "built-in defaults")

    if args.command == "record":
        from .modes.record import run_record

        if args.symbols:
            cfg.record.symbols = _symbols(args.symbols)
        run_async(cfg, run_record(cfg, data_dir=args.data_dir, duration_s=args.duration))
        return 0

    if args.command == "probe":
        from .tools.latency_probe import default_report_path, format_report, run_probe, save_report

        report = run_async(cfg, run_probe(cfg, duration_s=args.duration, symbols=_symbols(args.symbols),
                                          rpc_hz=args.rpc_hz, http_checks=not args.no_http))
        out = save_report(report, Path(args.out) if args.out else default_report_path(report))
        print(format_report(report))
        print(f"\n报告文件：{out}")
        return 0

    if args.command == "summary":
        from .tools.record_summary import format_summary, summarize_recording
        from .util import dumps

        report = summarize_recording(args.data_dir or cfg.record.data_dir, args.date)
        print(format_summary(report))
        if args.out:
            Path(args.out).parent.mkdir(parents=True, exist_ok=True)
            Path(args.out).write_text(dumps(report), encoding="utf-8")
            print(f"\n报告文件：{args.out}")
        return 0

    if args.command == "symbols":
        from .symbols import fetch_symbols

        specs = fetch_symbols(cfg.endpoints.popdex_rest, use_proxy=cfg.endpoints.use_system_proxy)
        wanted = sorted(specs) if args.all else cfg.record.symbols

        def plain(d) -> str:  # Decimal("1E+1") -> "10"
            return format(d.normalize(), "f")

        print(f"{'symbol':<12}{'id':>7}  {'status':<10}{'tick':>10}{'lot':>10}{'minQty':>10}{'minNotional':>12}")
        for name in wanted:
            s = specs.get(name)
            if s is None:
                print(f"{name:<12}  (not listed)")
                continue
            print(f"{s.symbol:<12}{s.symbol_id:>7}  {s.status:<10}{plain(s.tick_size):>10}"
                  f"{plain(s.lot_size):>10}{plain(s.min_qty):>10}{plain(s.min_notional):>12}")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
