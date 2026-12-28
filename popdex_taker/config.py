"""Configuration: every tunable number lives in one YAML file (see config/example.yaml).

Unknown keys and values of the wrong kind are rejected, so a typo cannot silently fall
back to a default.
"""

from __future__ import annotations

import dataclasses
import re
import types
import typing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

POPDEX_TOPICS = ("books1", "books5", "books50", "publicTrade")

# PopDEX addresses per network (PopDEX docs). account.network picks one set.
NETWORKS = {
    "mainnet": {"popdex_ws": "wss://ws.popdex.xyz/v1/ws/public", "popdex_rest": "https://api.popdex.xyz",
                "popdex_rpc": "https://api.popdex.xyz/api/v1/web3/rpc", "popdex_chain_id": 2184},
    "testnet": {"popdex_ws": "wss://testnet-ws.popdex.xyz/v1/ws/public", "popdex_rest": "https://testnet-api.popdex.xyz",
                "popdex_rpc": "https://testnet-api.popdex.xyz/api/v1/web3/rpc", "popdex_chain_id": 34952},
}
ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")


@dataclass
class Endpoints:
    binance_ws: str = "wss://fstream.binance.com/public/stream"
    binance_rest: str = "https://fapi.binance.com"
    popdex_ws: str = "wss://ws.popdex.xyz/v1/ws/public"
    popdex_rest: str = "https://api.popdex.xyz"
    popdex_rpc: str = "https://api.popdex.xyz/api/v1/web3/rpc"
    popdex_chain_id: int = 2184
    use_system_proxy: bool = False


@dataclass
class RecordConfig:
    symbols: list[str] = field(
        default_factory=lambda: ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "HYPEUSDT", "ZECUSDT"]
    )
    popdex_topics: list[str] = field(default_factory=lambda: ["books1", "books5", "publicTrade"])
    data_dir: str = "data"
    gzip_level: int = 5
    flush_interval_s: float = 1.0
    stats_interval_s: float = 60.0


# docs/RULES.md, section 5: why these
SYMBOLS = (
    "BTCUSDT ETHUSDT ENAUSDT WLDUSDT OPUSDT VVVUSDT TAOUSDT PENGUUSDT SUIUSDT ONDOUSDT MARSCOINUSDT "
    "ZECUSDT DOGEUSDT ZROUSDT PONSUSDT BNBUSDT XMRUSDT APTUSDT POLUSDT ADAUSDT LITUSDT SOLUSDT ARBUSDT "
    "LTCUSDT HYPEUSDT AAVEUSDT TRUMPUSDT XRPUSDT AVAXUSDT LINKUSDT kPEPEUSDT"
).split()


@dataclass
class StrategyConfig:
    symbols: list[str] = field(default_factory=lambda: list(SYMBOLS))
    ratio_window_s: float = 60.0
    ratio_sample_ms: int = 250
    ratio_min_samples: int = 120
    entry_margin_bp: float = 10.0
    entry_margin_bp_by_symbol: dict[str, float] = field(default_factory=dict)
    min_gain_bp: float = 1.0
    resend_step_bp: float = 2.0
    max_orders_at_once: int = 4
    max_feed_lag_ms: float = 150.0
    feed_silence_ms: float = 1000.0
    reconnect_warmup_s: float = 10.0

    def entry_margin_for(self, symbol: str) -> float:
        return float(self.entry_margin_bp_by_symbol.get(symbol, self.entry_margin_bp))


@dataclass
class ExitConfig:
    hold_max_ms: int = 10000
    stop_bp: float = 25.0
    exit_slip_bp: float = 5.0


@dataclass
class RiskConfig:
    order_notional_usd: float = 200.0
    max_pos_notional_usd: float | None = None
    max_gross_notional_usd: float | None = None
    leverage: int = 3
    daily_loss_limit_usd: float | None = None
    markout_guard_n: int = 30
    markout_horizon_s: float = 5.0
    reject_limit: int = 10
    reject_window_s: float = 60.0
    write_quota_reserve: int = 2000
    max_entries_per_min: int = 120
    reconcile_s: float = 5.0
    max_ip_weight_used: int = 900

    @property
    def pos_limit_usd(self) -> float:
        if self.max_pos_notional_usd is not None:
            return self.max_pos_notional_usd
        return 2 * self.order_notional_usd

    @property
    def gross_limit_usd(self) -> float:
        if self.max_gross_notional_usd is not None:
            return self.max_gross_notional_usd
        return 3 * self.order_notional_usd


@dataclass
class FeesConfig:
    taker_bp: float = 3.2
    maker_bp: float = 1.0


@dataclass
class LiveConfig:
    enabled: bool = False
    log_dir: str = "logs"  # live_YYYY-MM-DD.jsonl: every signal, order, trade and alert (rows tagged "net")
    state_dir: str = "state"  # the HALT file and the start-of-day USDT equity (one file per network)


@dataclass
class AccountConfig:
    network: str = "mainnet"  # mainnet or testnet: sets every PopDEX address in endpoints
    address: str | None = None  # the account the agent trades for (a sub-account or a wallet)
    main_address: str | None = None  # the wallet that approved the agent; empty = same as address
    agent_key_file: str = "~/.popdex-taker/agent_{network}.key"

    def key_path(self) -> Path:
        return Path(self.agent_key_file.format(network=self.network)).expanduser()

    @property
    def main(self) -> str | None:
        return self.main_address or self.address


@dataclass
class Config:
    use_uvloop: bool = True
    endpoints: Endpoints = field(default_factory=Endpoints)
    symbol_map: dict[str, str] = field(default_factory=dict)
    record: RecordConfig = field(default_factory=RecordConfig)
    strategy: StrategyConfig = field(default_factory=StrategyConfig)
    exits: ExitConfig = field(default_factory=ExitConfig)
    risk: RiskConfig = field(default_factory=RiskConfig)
    fees: FeesConfig = field(default_factory=FeesConfig)
    live: LiveConfig = field(default_factory=LiveConfig)
    account: AccountConfig = field(default_factory=AccountConfig)

    def binance_symbol(self, popdex_symbol: str) -> str:
        """Binance name of a PopDEX symbol: symbol_map's, else the same one. A thousand of a coin is
        written kPEPEUSDT on PopDEX and 1000PEPEUSDT on Binance."""
        name = self.symbol_map.get(popdex_symbol, popdex_symbol)
        return "1000" + name[1:] if name.startswith("k") else name


class ConfigError(ValueError):
    """The YAML file has an unknown key, a value of the wrong kind, or an impossible setting."""


def _convert(path: str, value: Any, hint: Any) -> Any:
    origin, args = typing.get_origin(hint), typing.get_args(hint)
    if origin in (typing.Union, types.UnionType):
        if value is None and type(None) in args:
            return None
        inner = [a for a in args if a is not type(None)]
        return _convert(path, value, inner[0])
    if dataclasses.is_dataclass(hint):
        if not isinstance(value, dict):
            raise ConfigError(f"{path}: expected a section (key: value lines)")
        return _build(hint, value, path)
    if origin is list:
        if not isinstance(value, list):
            raise ConfigError(f"{path}: expected a list")
        return [_convert(f"{path}[{i}]", v, args[0]) for i, v in enumerate(value)]
    if origin is dict:
        if not isinstance(value, dict):
            raise ConfigError(f"{path}: expected a mapping")
        return {str(k): _convert(f"{path}.{k}", v, args[1]) for k, v in value.items()}
    if hint is bool:
        if not isinstance(value, bool):
            raise ConfigError(f"{path}: expected true or false")
        return value
    if hint is int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ConfigError(f"{path}: expected a whole number")
        return value
    if hint is float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ConfigError(f"{path}: expected a number")
        return float(value)
    if hint is str:
        if not isinstance(value, str):
            raise ConfigError(f"{path}: expected text")
        return value
    raise ConfigError(f"{path}: unsupported type {hint!r}")


def _build(cls: type, data: dict, path: str) -> Any:
    hints = typing.get_type_hints(cls)
    names = {f.name for f in dataclasses.fields(cls)}
    unknown = sorted(set(data) - names)
    if unknown:
        raise ConfigError(f"{path or 'config'}: unknown key(s) {unknown}")
    kwargs = {k: _convert(f"{path}.{k}" if path else k, v, hints[k]) for k, v in data.items()}
    return cls(**kwargs)


def validate(cfg: Config) -> None:
    s, e, r = cfg.strategy, cfg.exits, cfg.risk
    problems: list[str] = []
    if s.entry_margin_bp <= 0 or any(v <= 0 for v in s.entry_margin_bp_by_symbol.values()):
        problems.append("strategy entry margins must be above 0")
    if s.min_gain_bp < 0:
        problems.append("strategy.min_gain_bp must be 0 or more")
    if s.resend_step_bp <= 0:
        problems.append("strategy.resend_step_bp must be above 0")
    if s.max_orders_at_once < 1:
        problems.append("strategy.max_orders_at_once must be 1 or more")
    if e.hold_max_ms <= 0 or e.stop_bp <= 0 or e.exit_slip_bp < 0:
        problems.append("exits.hold_max_ms and stop_bp must be above 0, exit_slip_bp 0 or more")
    if s.ratio_sample_ms <= 0 or s.ratio_window_s <= 0:
        problems.append("strategy.ratio_sample_ms and ratio_window_s must be above 0")
    elif s.ratio_min_samples > s.ratio_window_s * 1000 / s.ratio_sample_ms:
        problems.append("strategy.ratio_min_samples is more than the window can hold")
    if r.order_notional_usd <= 0:
        problems.append("risk.order_notional_usd must be above 0")
    if r.pos_limit_usd < r.order_notional_usd:
        problems.append("risk.max_pos_notional_usd must be at least order_notional_usd")
    if r.gross_limit_usd < r.pos_limit_usd:
        problems.append("risk.max_gross_notional_usd must be at least the per-symbol limit")
    if r.leverage < 1:
        problems.append("risk.leverage must be 1 or more")
    if not 1 <= cfg.record.gzip_level <= 9:
        problems.append("record.gzip_level must be 1..9")
    bad_topics = sorted(set(cfg.record.popdex_topics) - set(POPDEX_TOPICS))
    if bad_topics:
        problems.append(f"record.popdex_topics has unknown topics {bad_topics}")
    if cfg.live.enabled and r.daily_loss_limit_usd is None:
        problems.append("live.enabled needs risk.daily_loss_limit_usd")
    if r.daily_loss_limit_usd is not None and r.daily_loss_limit_usd <= 0:
        problems.append("risk.daily_loss_limit_usd must be > 0")
    if cfg.account.network not in NETWORKS:
        problems.append(f"account.network must be one of {sorted(NETWORKS)}")
    for key in ("address", "main_address"):
        value = getattr(cfg.account, key)
        if value is not None and not ADDRESS_RE.match(value):
            problems.append(f"account.{key} must be 0x and 40 hex characters")
    if problems:
        raise ConfigError("; ".join(problems))


def load_config(path: str | Path | None) -> Config:
    """Read and check a YAML config file. With no path, return the defaults."""
    data: Any = {}
    if path is not None:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
        if not isinstance(data, dict):
            raise ConfigError("the config file must be a mapping of sections")
        if "threshold_bp" in (data.get("strategy") or {}):
            raise ConfigError("这份配置还是旧规则的格式。先运行一次（会保留你的账户、金额和亏损上限）："
                              f"python3 -m popdex_taker --config {path} new-config")
    cfg = _build(Config, data, "")
    validate(cfg)
    apply_network(cfg)
    return cfg


def apply_network(cfg: Config, network: str | None = None) -> None:
    """Point every PopDEX address at the chosen network (default: account.network)."""
    if network is not None:
        cfg.account.network = network
    if cfg.account.network not in NETWORKS:
        raise ConfigError(f"unknown network {cfg.account.network!r}")
    for key, value in NETWORKS[cfg.account.network].items():
        setattr(cfg.endpoints, key, value)
