"""Command line (add --network testnet before the command to use the testnet):

Read-only (no keys, no transactions):
    python3 -m popdex_taker record   [--duration S] [--data-dir DIR] [--symbols A,B]
    python3 -m popdex_taker probe    [--duration S] [--rpc-hz N] [--symbols A,B] [--no-http]
    python3 -m popdex_taker summary  [--data-dir DIR] [--date YYYY-MM-DD]
    python3 -m popdex_taker backtest [--data-dir DIR] [--date YYYY-MM-DD] [--blocks 1,2,3] [--margins 6,10,15]
    python3 -m popdex_taker symbols  [--all]
    python3 -m popdex_taker --config FILE new-config                an old config file -> the current format

On the server, with the agent key (see docs/LIVE.md):
    python3 -m popdex_taker agent new | show | status | revoke-self
    python3 -m popdex_taker check    [--symbol BTCUSDT] [--yes]     real orders of the smallest size
    python3 -m popdex_taker send-speed [--repeat 3] [--yes]        noops after pauses: is the first send slow?
    python3 -m popdex_taker landing  [--duration S] [--symbols A,B] [--yes]  a noop at every signal: where it lands
    python3 -m popdex_taker landing --report [--date YYYY-MM-DD]   the summary of that log (sends nothing)
    python3 -m popdex_taker kill     [--all] [--symbols A,B] [--yes] cancel all orders, close all positions
    python3 -m popdex_taker live --live [--confirm-account 0x…] [--duration S]   real trading (only you start it)
    python3 -m popdex_taker report   [--date YYYY-MM-DD] [--days N] [--out FILE]  report from the live log

On your own computer, signed by your browser wallet:
    python3 -m popdex_taker wallet approve-agent | revoke-agent | extend-agent | create-subaccount
                                   | to-subaccount | from-subaccount
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import time
from pathlib import Path

from .config import NETWORKS, Config, ConfigError, apply_network, load_config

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


def _symbol(name: str) -> str:
    """btcusdt -> BTCUSDT; kPEPEUSDT is really written like that."""
    return name if name[:1] == "k" and name[1:].isupper() else name.upper()


def _symbols(text: str | None) -> list[str] | None:
    if not text:
        return None
    return [_symbol(s.strip()) for s in text.split(",") if s.strip()]


def _numbers(kind):
    """argparse type for a comma-separated list like 1,2,3."""
    def parse(text: str) -> list:
        try:
            values = [kind(x) for x in text.split(",") if x.strip()]
        except ValueError:
            raise argparse.ArgumentTypeError(f"expected numbers separated by commas, got {text!r}") from None
        if not values:
            raise argparse.ArgumentTypeError("empty list")
        return values
    return parse


def _setup_logging(verbose: bool) -> None:
    logging.Formatter.converter = time.gmtime
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)sZ %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )
    logging.getLogger("websockets").setLevel(logging.WARNING)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python3 -m popdex_taker", description="PopDEX latency taker")
    parser.add_argument("--config", help="YAML config (default: config/local.yaml, else config/example.yaml)")
    parser.add_argument("--network", choices=sorted(NETWORKS), help="override account.network in the config")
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

    p = sub.add_parser("backtest", help="replay the recorded mainnet data at our real order speed")
    p.add_argument("--data-dir", help="default: record.data_dir in the config")
    p.add_argument("--date", help="one UTC day, YYYY-MM-DD (default: all)")
    p.add_argument("--symbols", help="comma-separated PopDEX symbols (default: strategy.symbols)")
    p.add_argument("--blocks", type=_numbers(int), default=[1, 2, 3],
                   help="the order lands this many blocks after the newest one seen (default 1,2,3)")
    p.add_argument("--margins", type=_numbers(float), default=[6.0, 10.0, 15.0],
                   help="entry margins in bp (default 6,10,15)")
    p.add_argument("--notional", type=float, help="USDT per order (default: risk.order_notional_usd)")
    p.add_argument("--out", help="also save the JSON report here")

    p = sub.add_parser("symbols", help="print PopDEX symbol rules (tick size, lot size, minimums)")
    p.add_argument("--all", action="store_true", help="every futures symbol, not only record.symbols")

    sub.add_parser("new-config", help="bring a config file of the old rule to the current format, with your own values")

    p = sub.add_parser("agent", help="the agent key on this server: new, show, status, revoke-self")
    p.add_argument("action", choices=["new", "show", "status", "revoke-self"])
    p.add_argument("--yes", action="store_true", help="revoke-self without asking")

    p = sub.add_parser("check", help="real orders of the smallest size to check everything works")
    p.add_argument("--symbol", default="BTCUSDT")
    p.add_argument("--yes", action="store_true", help="do not ask before the first order")

    p = sub.add_parser("send-speed", help="noop transactions after pauses of different lengths, timed")
    p.add_argument("--repeat", type=int, default=3, help="rounds of every group (default 3, about 6 minutes)")
    p.add_argument("--yes", action="store_true", help="do not ask before the first noop")

    p = sub.add_parser("landing", help="no trading: a noop at every signal, to see which block it lands in")
    p.add_argument("--duration", type=float, help="seconds, then stop (default: until Ctrl-C or SIGTERM)")
    p.add_argument("--symbols", help="comma-separated PopDEX symbols (default: strategy.symbols)")
    p.add_argument("--max-sends", type=int, default=500, help="stop after this many noops (default 500)")
    p.add_argument("--yes", action="store_true", help="do not ask before the first noop")
    p.add_argument("--report", action="store_true", help="only print the summary of the log (sends nothing)")
    p.add_argument("--date", help="with --report: UTC day YYYY-MM-DD (default: today)")

    p = sub.add_parser("kill", help="cancel all orders and close all positions of account.address")
    p.add_argument("--all", action="store_true", help="every symbol (default: strategy.symbols)")
    p.add_argument("--symbols", help="comma-separated PopDEX symbols")
    p.add_argument("--yes", action="store_true", help="do not ask")

    p = sub.add_parser("live", help="real trading: needs live.enabled in the config and --live (see docs/LIVE.md)")
    p.add_argument("--live", action="store_true", help="required: really send orders")
    p.add_argument("--confirm-account", help="the trading account address, instead of typing it (nohup/tmux)")
    p.add_argument("--duration", type=float, help="seconds, then stop (cancel all, close all, exit)")

    p = sub.add_parser("report", help="daily report from the live log")
    p.add_argument("--date", help="UTC day YYYY-MM-DD (default: today)")
    p.add_argument("--days", type=int, default=1, help="this many UTC days ending with --date, together (default 1)")
    p.add_argument("--log-dir", help="default: live.log_dir in the config")
    p.add_argument("--out", help="also save the JSON report (with one joined row per trade) here")

    p = sub.add_parser("wallet", help="main-wallet actions signed in your browser (run on your own computer)")
    p.add_argument("action", choices=["approve-agent", "revoke-agent", "extend-agent", "create-subaccount",
                                      "to-subaccount", "from-subaccount"])
    p.add_argument("--agent", help="agent address (from: agent show)")
    p.add_argument("--account", help="approve-agent: the sub-account the agent may trade (default: the wallet itself)")
    p.add_argument("--sub", help="to-/from-subaccount: the sub-account")
    p.add_argument("--amount", help="to-/from-subaccount: USDT amount")
    p.add_argument("--days", type=float, default=30.0, help="approve-/extend-agent: days until it expires (default 30)")
    p.add_argument("--name", default="popdex-taker", help="approve-agent: agent name, unique per account")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--no-browser", action="store_true", help="only print the link")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    _setup_logging(args.verbose)
    path = Path(args.config) if args.config else default_config_path()
    if args.command == "new-config":
        from .tools.new_config import run_new_config

        return run_new_config(path)
    try:
        cfg = load_config(path)
    except (ConfigError, OSError) as exc:
        print(f"config error ({path}): {exc}", file=sys.stderr)
        return 2
    if args.network:
        apply_network(cfg, args.network)
    log.info("config: %s (network %s)", path or "built-in defaults", cfg.account.network)

    if args.command == "landing" and args.report:
        from .tools.landing import format_summary, landing_log, summarize

        try:
            path, rows = landing_log(cfg.live.log_dir, cfg.account.network, args.date)
        except FileNotFoundError as exc:
            print(f"❌ {exc}", file=sys.stderr)
            return 2
        print(format_summary(summarize(rows), cfg.account.network, path.stem.rsplit("_", 1)[-1]))
        return 0

    if args.command in ("agent", "check", "kill", "landing", "live", "send-speed", "wallet"):
        return _trading_command(cfg, args)

    if args.command == "report":
        from .tools.report import format_report, report_for_day
        from .util import dumps

        try:
            path, report = report_for_day(args.log_dir or cfg.live.log_dir, args.date, cfg.account.network, args.days)
        except FileNotFoundError as exc:
            print(f"❌ {exc}", file=sys.stderr)
            return 2
        print(format_report(report, path.stem.split("_", 1)[-1], cfg.account.network))
        if args.out:
            Path(args.out).parent.mkdir(parents=True, exist_ok=True)
            Path(args.out).write_text(dumps(report), encoding="utf-8")
            print(f"\n报告文件：{args.out}")
        return 0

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

    if args.command == "backtest":
        from .modes.backtest import format_backtest, run_backtest
        from .util import dumps

        started = time.monotonic()
        try:
            report = run_backtest(cfg, args.data_dir or cfg.record.data_dir, date=args.date,
                                  symbols=_symbols(args.symbols), blocks=args.blocks,
                                  margins=args.margins, notional=args.notional)
        except (FileNotFoundError, ValueError) as exc:
            print(f"❌ {exc}", file=sys.stderr)
            return 2
        print(format_backtest(report))
        print(f"\n用时 {time.monotonic() - started:.0f} 秒")
        if args.out:
            Path(args.out).parent.mkdir(parents=True, exist_ok=True)
            Path(args.out).write_text(dumps(report), encoding="utf-8")
            print(f"报告文件：{args.out}")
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


def _trading_command(cfg: Config, args: argparse.Namespace) -> int:
    from .chain.client import Blocked, RateLimited, RestError, RpcError
    from .tools.trading import ToolError

    try:
        if args.command == "agent":
            from .tools import trading

            if args.action == "new":
                return trading.agent_new(cfg)
            if args.action == "show":
                return trading.agent_show(cfg)
            if args.action == "status":
                return trading.agent_status(cfg)
            return trading.agent_revoke_self(cfg, args.yes)

        if args.command == "check":
            from .tools.order_check import run_check

            return run_async(cfg, run_check(cfg, _symbol(args.symbol), args.yes))

        if args.command == "send-speed":
            from .tools.send_speed import run_send_speed

            if args.repeat < 1:
                raise ToolError("--repeat 至少是 1")
            return run_async(cfg, run_send_speed(cfg, args.yes, args.repeat))

        if args.command == "landing":
            from .tools.landing import landing_preflight, run_landing

            if args.max_sends < 1:
                raise ToolError("--max-sends 至少是 1")
            symbols = _symbols(args.symbols) or cfg.strategy.symbols
            key, specs = landing_preflight(cfg, symbols, args.yes, args.max_sends)
            return run_async(cfg, run_landing(cfg, key, specs, args.duration, args.max_sends))

        if args.command == "live":
            from .modes.live import preflight, run_live

            key, specs = preflight(cfg, args.live, args.confirm_account)
            return run_async(cfg, run_live(cfg, key, specs, args.duration))

        if args.command == "kill":
            from .tools.trading import confirm, run_kill

            symbols = _symbols(args.symbols) or cfg.strategy.symbols
            what = "所有品种" if args.all else ", ".join(symbols)
            print(f"kill：撤掉 {cfg.account.address} 在 {what} 的所有挂单，并按市价平掉仓位（{cfg.account.network}）")
            if not args.yes and not confirm("输入 yes 确认："):
                print("已取消。")
                return 1
            return run_async(cfg, run_kill(cfg, symbols, args.all))

        from .tools.wallet import ActionError, WalletAction, run_wallet_action

        try:
            action = WalletAction(cfg, args.action, agent=args.agent, account=args.account, sub=args.sub,
                                  amount=args.amount, days=args.days, name=args.name)
        except ActionError as exc:
            raise ToolError(str(exc)) from None
        return run_wallet_action(cfg, action, port=args.port, open_browser=not args.no_browser)
    except ToolError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 2
    except (RateLimited, Blocked) as exc:
        print(f"❌ 被 PopDEX 限流或拦截，已停止：{exc}", file=sys.stderr)
        return 3
    except (RestError, RpcError, PermissionError, OSError) as exc:
        print(f"❌ {type(exc).__name__}: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
