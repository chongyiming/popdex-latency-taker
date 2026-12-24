"""new-config: bring a config file of the old rule (before 2026-12-25) to the current format.

    python3 -m popdex_taker --config config/local_mainnet.yaml new-config

The new file is config/example.yaml with your own values filled in: the account, the order
size and the limits, fees, logs, recording and the live switch. What to trade and when
(strategy, exits, entries per minute) comes from the example. The old file is kept next to it.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import yaml

from ..config import Config, ConfigError, load_config

EXAMPLE = Path(__file__).resolve().parents[2] / "config" / "example.yaml"
KEEP = ("use_uvloop", "symbol_map", "endpoints.use_system_proxy", "record.", "risk.", "fees.", "live.", "account.")
FROM_EXAMPLE = ("risk.max_entries_per_min",)  # part of the new rule
LINE = re.compile(r"^(?P<indent> *)(?P<key>\w+):(?P<value>.*?)(?P<comment>\s+#.*)?$")


def own_values(data: dict) -> dict[str, Any]:
    """The values to keep, as "section.key" -> value (or "key" for the top level)."""
    flat = {}
    for key, value in data.items():
        if isinstance(value, dict) and key != "symbol_map":
            flat.update({f"{key}.{k}": v for k, v in value.items()})
        else:
            flat[key] = value
    return {k: v for k, v in flat.items() if k.startswith(KEEP) and k not in FROM_EXAMPLE}


def _inline(value: Any) -> str:
    """One value as YAML. JSON is valid YAML: addresses stay quoted text, None becomes null."""
    if isinstance(value, list):
        return "[" + ", ".join(map(_inline, value)) + "]"
    if isinstance(value, str) and re.fullmatch(r"[\w./-]+", value) and yaml.safe_load(value) == value:
        return value
    return json.dumps(value, ensure_ascii=False)


def fill_in(text: str, values: dict[str, Any]) -> tuple[str, list[str]]:
    """The YAML text with these values, comments kept. Also returns the keys it did not have."""
    left, section, out = dict(values), "", []
    for line in text.splitlines():
        m = LINE.match(line)
        if m:
            path = f"{section}.{m['key']}" if m["indent"] else m["key"]
            if not m["indent"]:
                section = m["key"]
            if path in left:
                line = f"{m['indent']}{m['key']}: {_inline(left.pop(path))}{m['comment'] or ''}"
        out.append(line)
    return "\n".join(out) + "\n", sorted(left)


def run_new_config(path: Path | None, example: Path = EXAMPLE) -> int:
    if path is None or path.resolve() == example.resolve():
        print("❌ 没有要换的配置文件：用 --config 指定，例如 --config config/local_mainnet.yaml")
        return 2
    try:
        load_config(path)
        print(f"✅ {path} 已经是新格式，没有改动")
        return 0
    except ConfigError:
        pass
    except OSError as exc:
        print(f"❌ 读不到 {path}：{exc}")
        return 2
    old_text = path.read_text(encoding="utf-8")
    data = yaml.safe_load(old_text)
    if not isinstance(data, dict):
        print(f"❌ {path} 不是一份配置文件，没有改动")
        return 2
    new_text, unknown = fill_in(example.read_text(encoding="utf-8"), own_values(data))
    draft = _beside(path, "new")
    draft.write_text(new_text, encoding="utf-8")
    try:
        cfg = load_config(draft)
    except ConfigError as exc:
        draft.unlink()
        print(f"❌ 换不了，{path} 没有改动：{exc}")
        return 2
    backup = _beside(path, "old")
    backup.write_text(old_text, encoding="utf-8")
    draft.replace(path)
    print(f"✅ {path} 换成新格式了；原来的存成 {backup}")
    if unknown:
        print(f"  新格式里没有这些，丢掉了：{', '.join(unknown)}")
    _print_result(cfg)
    return 0


def _beside(path: Path, tag: str) -> Path:
    """A free name next to path: local.yaml -> local.old.yaml, local.old1.yaml, ... (git ignores
    config/local*.yaml)."""
    n = 0
    while True:
        beside = path.with_name(f"{path.stem}.{tag}{n or ''}{path.suffix}")
        if not beside.exists():
            return beside
        n += 1


def _print_result(cfg: Config) -> None:
    r, s, x = cfg.risk, cfg.strategy, cfg.exits
    limit = f"{r.daily_loss_limit_usd:g} USDT" if r.daily_loss_limit_usd is not None else "没填"
    print("  照搬你原来的：")
    print(f"    网络 {cfg.account.network}；交易账户 {cfg.account.address or '没填'}；实盘开关 live.enabled: "
          f"{str(cfg.live.enabled).lower()}")
    print(f"    每笔 {r.order_notional_usd:g} USDT；每个币最多 {r.pos_limit_usd:g}；合计最多 {r.gross_limit_usd:g}；"
          f"杠杆 {r.leverage}；每日亏损上限 {limit}")
    print("  换成新规则的：")
    print(f"    品种 {', '.join(s.symbols)}")
    print(f"    开仓门槛 {s.entry_margin_bp:g} bp；最多拿 {x.hold_max_ms / 1000:g} 秒；止损 {x.stop_bp:g} bp；"
          f"每分钟最多 {r.max_entries_per_min} 笔开仓单")
