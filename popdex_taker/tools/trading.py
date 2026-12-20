"""Tools that use the agent key. They run on the server, where the agent key lives.

    python3 -m popdex_taker [--network testnet] agent new           make a key (file mode 600)
    python3 -m popdex_taker [--network testnet] agent show          print its address
    python3 -m popdex_taker [--network testnet] agent status        is it approved, for whom, until when
    python3 -m popdex_taker [--network testnet] agent revoke-self   the agent revokes itself
    python3 -m popdex_taker [--network testnet] kill [--all] [--yes]  cancel all orders, close all positions
"""

from __future__ import annotations

import asyncio
import time
from decimal import Decimal

from ..chain import encode as E
from ..chain.client import PopdexHttp, RestError, rest_sync
from ..chain.orders import OrderSender, account_is_flat, kill
from ..chain.signer import AgentKey
from ..config import Config
from ..symbols import fetch_symbols
from ..util import iso_utc


class ToolError(Exception):
    """A problem the user must fix first; printed without a traceback."""


def load_agent(cfg: Config) -> AgentKey:
    path = cfg.account.key_path()
    if not path.exists():
        raise ToolError(f"找不到代理密钥文件 {path}。先运行：python3 -m popdex_taker --network "
                        f"{cfg.account.network} agent new")
    return AgentKey.load(path)


def trading_account(cfg: Config) -> str:
    if not cfg.account.address:
        raise ToolError("config 里 account.address 没填（代理替它下单的账户地址）")
    return cfg.account.address


def confirm(prompt: str, answer: str = "yes") -> bool:
    try:
        return input(prompt).strip() == answer
    except EOFError:
        return False


def ms_text(value) -> str:
    try:
        ms = int(value)
    except (TypeError, ValueError):
        return str(value)
    return "永不" if ms == 0 else iso_utc(ms * 1000)


def symbol_ids(cfg: Config, symbols: list[str]) -> dict[str, int]:
    specs = fetch_symbols(cfg.endpoints.popdex_rest, use_proxy=cfg.endpoints.use_system_proxy)
    missing = [s for s in symbols if s not in specs]
    if missing:
        raise ToolError(f"PopDEX 上没有这些品种：{missing}")
    return {s: specs[s].symbol_id for s in symbols}


def agent_info_sync(cfg: Config, agent: str) -> dict:
    main = cfg.account.main
    if not main:
        raise ToolError("config 里 account.address（或 account.main_address）没填，查不了代理状态")
    return rest_sync(cfg.endpoints.popdex_rest, f"/api/v1/account/{main}/agents/{agent}",
                     use_proxy=cfg.endpoints.use_system_proxy) or {}


def agent_problem(cfg: Config, info: dict, now_ms: int | None = None) -> str | None:
    """Why the agent cannot trade for account.address, or None when it can."""
    now = int(time.time() * 1000) if now_ms is None else now_ms
    if not info.get("exists"):
        return "代理没有授权（或已撤销）"
    if info.get("isExpired"):
        return "代理已过期"
    expires = int(info.get("expiresAt") or 0)
    if expires and expires <= now:
        return "代理已过期"
    delegator = str(info.get("delegator") or "")
    if cfg.account.address and delegator.lower() != cfg.account.address.lower():
        return f"代理授权给的是 {delegator}，不是 account.address {cfg.account.address}"
    return None


# ---- agent ----

def agent_new(cfg: Config) -> int:
    path = cfg.account.key_path()
    if path.exists():
        raise ToolError(f"{path} 已经存在，不会覆盖。要看地址：agent show")
    key = AgentKey.generate()
    key.save(path)
    print(f"新代理密钥已保存到 {path}（权限 600，只有你能读）。私钥不会显示。")
    print(f"代理地址：{key.address}")
    print("下一步：在你自己的电脑上用主钱包授权这个地址（见 docs/LIVE.md 第 3 步）。")
    return 0


def agent_show(cfg: Config) -> int:
    key = load_agent(cfg)
    print(f"代理地址：{key.address}（{cfg.account.network}，密钥文件 {cfg.account.key_path()}）")
    return 0


def agent_status(cfg: Config) -> int:
    key = load_agent(cfg)
    info = agent_info_sync(cfg, key.address)
    print(f"代理 {key.address}（{cfg.account.network}，主钱包 {cfg.account.main}）")
    print(f"  已授权 exists     : {info.get('exists')}")
    print(f"  替谁下单 delegator: {info.get('delegator')}")
    print(f"  名字 name         : {info.get('name')}")
    print(f"  到期 expiresAt    : {ms_text(info.get('expiresAt'))}  isExpired={info.get('isExpired')}")
    print(f"  全局 isGlobal     : {info.get('isGlobal')}")
    problem = agent_problem(cfg, info)
    print("  结论：可以交易" if problem is None else f"  结论：不能交易：{problem}")
    return 0 if problem is None else 1


async def _revoke_self(cfg: Config, key: AgentKey) -> int:
    async with PopdexHttp(cfg.endpoints.popdex_rest, cfg.endpoints.popdex_rpc,
                          use_proxy=cfg.endpoints.use_system_proxy) as http:
        sender = OrderSender(http, key, cfg.account.address or key.address, cfg.endpoints.popdex_chain_id)
        await sender.prepare({"revokeAgent": (E.ACCOUNT_CONTRACT, E.revoke_agent_call(key.address))})
        result = await sender.send(E.ACCOUNT_CONTRACT, E.revoke_agent_call(key.address))
        if not result.ok:
            print(f"❌ 发送失败：{result.error_code} {result.error_message}")
            return 1
        print(f"已发送 {result.tx_hash}，等回执……")
        receipt = await sender.receipt(result.tx_hash, timeout_s=15.0, poll_s=1.0)
        print(f"回执 status={receipt.get('status') if receipt else '（15 秒内没有）'}")
    return 0


def agent_revoke_self(cfg: Config, yes: bool) -> int:
    key = load_agent(cfg)
    print(f"代理 {key.address} 会撤销自己（{cfg.account.network}）。撤销后这个地址永远不要再授权。")
    if not yes and not confirm("输入 REVOKE 确认：", "REVOKE"):
        print("已取消。")
        return 1
    code = asyncio.run(_revoke_self(cfg, key))
    if cfg.account.main:
        try:
            info = agent_info_sync(cfg, key.address)
            print("✅ 已撤销" if not info.get("exists") else f"❌ 还在：{info}")
        except (RestError, OSError) as exc:
            print(f"查询状态失败：{exc}")
    return code


# ---- kill ----

async def wait_flat(http: PopdexHttp, account: str, ids: dict[str, int] | None, timeout_s: float,
                    poll_s: float = 0.5) -> tuple[bool, list, list]:
    deadline = time.monotonic() + timeout_s
    while True:
        flat, positions, orders = await account_is_flat(http, account, ids)
        if flat or time.monotonic() >= deadline:
            return flat, positions, orders
        await asyncio.sleep(poll_s)


async def run_kill(cfg: Config, symbols: list[str], all_symbols: bool, rounds: int = 3) -> int:
    key = load_agent(cfg)
    account = trading_account(cfg)
    ids = None if all_symbols else symbol_ids(cfg, symbols)
    targets = [0] if all_symbols else list(ids.values())
    t0 = time.perf_counter()
    async with PopdexHttp(cfg.endpoints.popdex_rest, cfg.endpoints.popdex_rpc,
                          use_proxy=cfg.endpoints.use_system_proxy) as http:
        sender = OrderSender(http, key, account, cfg.endpoints.popdex_chain_id)
        await sender.prepare()
        for attempt in range(1, rounds + 1):
            for name, symbol_id, result in await kill(sender, targets):
                where = "全部品种" if symbol_id == 0 else f"symbolId {symbol_id}"
                if isinstance(result, Exception):
                    print(f"  {name} {where}: ❌ {type(result).__name__}: {result}")
                else:
                    state = "已发送" if result.ok else f"❌ {result.error_code} {result.error_message}"
                    print(f"  {name} {where}: {state}（{result.elapsed_us / 1000:.0f} ms）")
            flat, positions, orders = await wait_flat(http, account, ids, timeout_s=5.0)
            if flat:
                print(f"✅ 没有仓位也没有挂单了（第 {attempt} 轮，用时 {time.perf_counter() - t0:.1f} 秒）")
                return 0
            print(f"第 {attempt} 轮后还有 {len(positions)} 个仓位、{len(orders)} 个挂单，再来一轮")
        for p in positions:
            print(f"  仓位 {p.get('symbol')} {p.get('positionSide')} {p.get('holdQty')}")
        for o in orders:
            print(f"  挂单 {o.get('symbol')} {o.get('side')} {o.get('qty')} @ {o.get('price')} {o.get('clientOid')}")
        print("❌ 没清空。请到 PopDEX 网页手动平仓，或者再运行一次 kill。")
        return 1


def plain(value: Decimal) -> str:
    return format(value.normalize(), "f")
