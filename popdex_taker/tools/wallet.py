"""Main-wallet actions, signed by your browser wallet on your own computer (PROMPT.md 8).

    python3 -m popdex_taker wallet approve-agent --agent 0xAGENT [--account 0xSUB] [--days 30]
    python3 -m popdex_taker wallet revoke-agent  --agent 0xAGENT
    python3 -m popdex_taker wallet extend-agent  --agent 0xAGENT --days 30
    python3 -m popdex_taker wallet create-subaccount
    python3 -m popdex_taker wallet to-subaccount   --sub 0xSUB --amount 100
    python3 -m popdex_taker wallet from-subaccount --sub 0xSUB --amount 100

It serves one page on http://127.0.0.1:8765 (this computer only, with a random token in the
link) and opens it in the browser. Connect the wallet that owns the PopDEX account, read
what will happen, and sign. The wallet signs an EIP-712 "UserAction"; this program checks who
signed, wraps it as a PopDEX transaction (type 0x7f), sends it, waits for the receipt and
checks the result with the REST API. The wallet's private key never leaves the wallet.

Some wallets fail to sign that message. The page's second button then asks the wallet to send
the same call as a normal transaction on the PopDEX network. Only one of the two can go through:
once the wallet's nonce has moved, this program refuses to prepare anything else.
"""

from __future__ import annotations

import hmac
import json
import re
import secrets
import threading
import time
import webbrowser
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Callable
from urllib.parse import parse_qs, urlparse

from ..chain import encode as E
from ..chain import signer as G
from ..chain.client import Blocked, RateLimited, RestError, RpcError, rest_sync, rpc_sync
from ..config import ADDRESS_RE, Config
from ..util import iso_utc

DAY_MS = 86_400_000
RECEIPT_WAIT_S = 30.0
PLAIN_GAS_LIMIT = 300_000  # for a normal transaction; gas costs nothing on PopDEX


class ActionError(Exception):
    """Shown to the user on the page; nothing was sent."""


@dataclass
class Prepared:
    main: str
    to: str
    data: bytes
    lines: list[str]
    after: Callable[[], list[str]]
    nonce: int = 0
    signature_chain_id: int = 0
    digest: bytes = b""


def _check_address(value: str | None, what: str) -> str:
    if not value or not ADDRESS_RE.match(value):
        raise ActionError(f"{what} 不是有效地址：{value!r}")
    return G.checksum_address(bytes.fromhex(value[2:].lower()))


class WalletAction:
    """One main-wallet action: builds the call once the wallet address is known."""

    def __init__(self, cfg: Config, kind: str, *, agent: str | None = None, account: str | None = None,
                 sub: str | None = None, amount: str | None = None, days: float = 30.0,
                 name: str = "popdex-taker") -> None:
        self.cfg = cfg
        self.kind = kind
        self.agent = _check_address(agent, "--agent") if kind in ("approve-agent", "revoke-agent", "extend-agent") else None
        self.account = _check_address(account, "--account") if account else None
        self.sub = _check_address(sub, "--sub") if kind in ("to-subaccount", "from-subaccount") else None
        self.amount = amount
        self.days = days
        self.name = name
        if kind in ("approve-agent", "extend-agent") and not 0 < days <= 365:
            raise ActionError("--days 要在 0 到 365 之间")
        if kind == "approve-agent":
            E.text_bytes32(name)  # at most 32 ASCII characters
        if kind in ("to-subaccount", "from-subaccount"):
            self._amount_decimal()

    TITLES = {
        "approve-agent": "授权代理密钥",
        "revoke-agent": "撤销代理密钥",
        "extend-agent": "延长代理密钥到期时间",
        "create-subaccount": "新建子账户",
        "to-subaccount": "从主账户转 USDT 到子账户",
        "from-subaccount": "从子账户转 USDT 回主账户",
    }

    @property
    def title(self) -> str:
        return self.TITLES[self.kind]

    # -- REST helpers --

    def _rest(self, path: str, query: dict | None = None):
        return rest_sync(self.cfg.endpoints.popdex_rest, path, query, use_proxy=self.cfg.endpoints.use_system_proxy)

    def _agent_info(self, main: str) -> dict:
        return self._rest(f"/api/v1/account/{main}/agents/{self.agent}") or {}

    def _subaccounts(self, main: str) -> list[str]:
        return [str(a) for a in (self._rest(f"/api/v1/account/{main}/subaccounts") or [])]

    def _usdt(self) -> tuple[str, int]:
        for token in self._rest("/api/v1/config/tokens") or []:
            if token.get("token") == "USDT":
                return _check_address(token.get("tokenAddress"), "USDT tokenAddress"), int(token["qtyDecimals"])
        raise ActionError("在 /api/v1/config/tokens 里找不到 USDT")

    def _amount_decimal(self) -> Decimal:
        try:
            value = Decimal(str(self.amount))
        except InvalidOperation:
            raise ActionError(f"--amount 不是数字：{self.amount!r}") from None
        if not value.is_finite() or value <= 0:
            raise ActionError("--amount 要大于 0")
        return value

    # -- build --

    def prepare(self, main: str) -> Prepared:
        now = int(time.time() * 1000)
        if self.kind == "approve-agent":
            delegator = self.account or main
            info = self._agent_info(main)
            if info.get("exists"):
                raise ActionError(f"这个代理已经授权过了（到期 {_ms(info.get('expiresAt'))}）。要延长请用 extend-agent。")
            if not G.same_address(delegator, main) and delegator.lower() not in {a.lower() for a in self._subaccounts(main)}:
                raise ActionError(f"{delegator} 不是这个钱包的子账户")
            expires = now + int(self.days * DAY_MS)
            data = E.approve_agent_call(self.agent, delegator, self.name, expires, now, False)
            scope = "主账户本身" if G.same_address(delegator, main) else "这个子账户"
            lines = [f"授权代理 {self.agent}",
                     f"只能替 {delegator}（{scope}）下单、撤单、改杠杆；不能转账、不能提现",
                     f"名字 {self.name}，到期 {iso_utc(expires * 1000)}（{self.days:g} 天）"]
            return Prepared(main, E.ACCOUNT_CONTRACT, data, lines, lambda: self._after_agent(main, delegator))
        if self.kind == "revoke-agent":
            info = self._agent_info(main)
            if not info.get("exists"):
                raise ActionError("这个代理现在没有授权（不存在或已撤销），不用撤销。")
            data = E.revoke_agent_call(self.agent)
            lines = [f"撤销代理 {self.agent}（现在替 {info.get('delegator')} 下单）",
                     "撤销后这个地址不要再授权；要换新代理就在服务器上新建一个。"]
            return Prepared(main, E.ACCOUNT_CONTRACT, data, lines, lambda: self._after_revoke(main))
        if self.kind == "extend-agent":
            info = self._agent_info(main)
            if not info.get("exists"):
                raise ActionError("这个代理没有授权，不能延长。")
            expires = now + int(self.days * DAY_MS)
            data = E.update_agent_expiration_call(self.agent, expires)
            lines = [f"代理 {self.agent} 的到期时间：{_ms(info.get('expiresAt'))} → {iso_utc(expires * 1000)}"]
            return Prepared(main, E.ACCOUNT_CONTRACT, data, lines, lambda: self._after_agent(main, None))
        if self.kind == "create-subaccount":
            before = self._subaccounts(main)
            lines = [f"在主账户 {main} 下新建一个子账户（现在有 {len(before)} 个）",
                     "子账户没有私钥，只能由主钱包管理；资金和仓位跟主账户分开。"]
            return Prepared(main, E.ACCOUNT_CONTRACT, E.create_subaccount_call(), lines,
                            lambda: self._after_subaccount(main, before))
        if self.kind in ("to-subaccount", "from-subaccount"):
            if self.sub.lower() not in {a.lower() for a in self._subaccounts(main)}:
                raise ActionError(f"{self.sub} 不是这个钱包的子账户")
            token, decimals = self._usdt()
            amount = self._amount_decimal()
            units = amount.scaleb(decimals)
            if units != units.to_integral_value():
                raise ActionError(f"USDT 最多 {decimals} 位小数")
            if self.kind == "to-subaccount":
                data = E.internal_transfer_call(token, E.ZERO_ADDRESS, self.sub, int(units))
                lines = [f"从主账户 {main} 转 {amount} USDT 到子账户 {self.sub}"]
            else:
                data = E.internal_transfer_call(token, self.sub, main, int(units))
                lines = [f"从子账户 {self.sub} 转 {amount} USDT 回主账户 {main}"]
            return Prepared(main, E.TOKEN_CONTRACT, data, lines, lambda: self._after_transfer())
        raise ActionError(f"未知操作 {self.kind}")

    # -- checks after the receipt --

    def _after_agent(self, main: str, delegator: str | None) -> list[str]:
        info = self._agent_info(main)
        ok = bool(info.get("exists")) and not info.get("isExpired") and (
            delegator is None or G.same_address(str(info.get("delegator")), delegator))
        return [f"{'✅' if ok else '❌'} 查询结果：exists={info.get('exists')} delegator={info.get('delegator')} "
                f"到期={_ms(info.get('expiresAt'))} isExpired={info.get('isExpired')}"]

    def _after_revoke(self, main: str) -> list[str]:
        info = self._agent_info(main)
        return [f"{'✅ 已撤销' if not info.get('exists') else '❌ 还在'}：exists={info.get('exists')}"]

    def _after_subaccount(self, main: str, before: list[str]) -> list[str]:
        new = [a for a in self._subaccounts(main) if a.lower() not in {b.lower() for b in before}]
        if not new:
            return ["❌ 子账户列表里没看到新账户"]
        return [f"✅ 新子账户：{a}" for a in new]

    def _after_transfer(self) -> list[str]:
        overview = self._rest(f"/api/v1/account/{self.sub}/overview") or {}
        return [f"子账户 {self.sub} 现在权益 {overview.get('accountEquity')} USD，"
                f"可用保证金 {overview.get('availableMargin')}"]


def no_account_message(address: str, network: str, after_signing: bool = False) -> str:
    where = "测试网" if network == "testnet" else "主网"
    if network == "testnet":
        how = ("请用这个钱包打开 https://testnet-app.popdex.xyz/ ，按网页提示完成开户，再用网页里的水龙头"
               "领测试 USDT（每次 1,000），到账后再试。")
    else:
        how = "请先在 PopDEX 网页用这个钱包充值，到账后再试。"
    done = "PopDEX 拒绝了这笔交易，什么都没有执行。" if after_signing else "还没有签名，也没有发送任何东西。"
    return f"钱包 {address} 在 PopDEX {where}上还没有账户（第一笔入金到账后才会建立）。{how}\n{done}"


def _ms(value) -> str:
    try:
        ms = int(value)
    except (TypeError, ValueError):
        return str(value)
    return "永不" if ms == 0 else iso_utc(ms * 1000)


class WalletSession:
    """State of one page: prepare -> (wallet signs) -> submit, or prepare -> (wallet sends) -> sent."""

    def __init__(self, cfg: Config, action: WalletAction) -> None:
        self.cfg = cfg
        self.action = action
        self.token = secrets.token_urlsafe(18)
        self.pending: Prepared | None = None
        self.first_nonce: dict[str, int] = {}  # wallet -> its nonce when the page first saw it
        self.finished = threading.Event()
        self.lock = threading.Lock()
        self.result_lines: list[str] = []

    def _rpc(self, method: str, params: list):
        return rpc_sync(self.cfg.endpoints.popdex_rpc, method, params, use_proxy=self.cfg.endpoints.use_system_proxy)

    def account_exists(self, address: str) -> bool | None:
        """Account.getAccountInfo(address).exists by eth_call; None when it cannot be read
        (then the send itself will tell)."""
        call = {"to": E.ACCOUNT_CONTRACT, "data": "0x" + E.get_account_info_call(address).hex()}
        try:
            info = E.decode_account_info(self._rpc("eth_call", [call, "latest"]))
        except RpcError:
            return None
        return None if info is None else info["exists"]

    def _next_nonce(self, main: str) -> int:
        """The wallet's next nonce. It must not have moved since the page first saw it: then
        something was already sent, and sending again could move the money twice."""
        nonce = int(self._rpc("eth_getTransactionCount", [main, "pending"]), 16)
        if nonce != self.first_nonce.setdefault(main, nonce):
            raise ActionError("打开这个页面以后，这个钱包已经发出过一笔交易，所以不再发第二次。"
                              "先查结果；确定没有成功，再重新运行命令。")
        return nonce

    def prepare(self, address: str, signature_chain_id: int) -> dict:
        main = _check_address(address, "钱包地址")
        if not isinstance(signature_chain_id, int) or signature_chain_id <= 0:
            raise ActionError("钱包的 chainId 不对")
        if self.account_exists(main) is False:
            raise ActionError(no_account_message(main, self.cfg.account.network))
        prepared = self.action.prepare(main)
        prepared.nonce = self._next_nonce(main)
        prepared.signature_chain_id = signature_chain_id
        target = self.cfg.endpoints.popdex_chain_id
        prepared.digest = G.user_action_digest(signature_chain_id=signature_chain_id, target_chain_id=target,
                                               to=prepared.to, nonce=prepared.nonce, data=prepared.data)
        typed = G.user_action_typed_data(signature_chain_id=signature_chain_id, target_chain_id=target,
                                         to=prepared.to, nonce=prepared.nonce, data=prepared.data)
        with self.lock:
            self.pending = prepared
        return {"account": main, "lines": prepared.lines, "typedData": typed, "plain": self._plain(prepared)}

    def _plain(self, prepared: Prepared) -> dict:
        """The same call as a normal transaction that the wallet sends itself, and the network to add."""
        ends, testnet = self.cfg.endpoints, self.cfg.account.network == "testnet"
        chain = {"chainId": hex(ends.popdex_chain_id), "chainName": "PopDEX Testnet" if testnet else "PopDEX",
                 "nativeCurrency": {"name": "Gas (free)", "symbol": "GAS", "decimals": 18},
                 "rpcUrls": [ends.popdex_rpc],
                 "blockExplorerUrls": [f"https://{'testnet-' if testnet else ''}app.popdex.xyz/explorer"]}
        tx = {"from": prepared.main, "to": prepared.to, "data": "0x" + prepared.data.hex(), "value": "0x0",
              "gas": hex(PLAIN_GAS_LIMIT), "nonce": hex(prepared.nonce), "chainId": chain["chainId"]}
        return {"chain": chain, "tx": tx}

    def submit(self, signature_hex: str) -> dict:
        with self.lock:
            prepared = self.pending
        if prepared is None:
            raise ActionError("先连接钱包")
        try:
            signature = bytes.fromhex(signature_hex[2:] if signature_hex.startswith("0x") else signature_hex)
        except (AttributeError, ValueError):
            raise ActionError("签名格式不对") from None
        signer = G.recover_signer(prepared.digest, signature)
        if not G.same_address(signer, prepared.main):
            raise ActionError(f"签名来自 {signer}，不是 {prepared.main}。没有发送。")
        self._next_nonce(prepared.main)
        raw, tx_hash = G.user_action_tx(target_chain_id=self.cfg.endpoints.popdex_chain_id,
                                        signature_chain_id=prepared.signature_chain_id, nonce=prepared.nonce,
                                        to=prepared.to, data=prepared.data, signature=signature)
        tx = "0x" + tx_hash.hex()
        try:
            self._rpc("eth_sendRawTransaction", ["0x" + raw.hex()])
        except RpcError as exc:
            if "core account not found" in exc.message.lower():
                raise ActionError(no_account_message(prepared.main, self.cfg.account.network, True)) from None
            raise ActionError(f"PopDEX 拒绝了这笔交易：{exc.message}") from None
        return self._finish(prepared, tx)

    def sent(self, tx_hash: str) -> dict:
        """The wallet sent the normal transaction itself: wait for it and check the result."""
        with self.lock:
            prepared = self.pending
        if prepared is None:
            raise ActionError("先连接钱包")
        if not re.fullmatch(r"0x[0-9a-fA-F]{64}", tx_hash):
            raise ActionError(f"钱包没有给出交易哈希：{tx_hash!r}")
        return self._finish(prepared, tx_hash)

    def _finish(self, prepared: Prepared, tx: str) -> dict:
        with self.lock:
            self.pending = None
        lines = [f"已发送，交易哈希 {tx}"]
        receipt = None
        deadline = time.monotonic() + RECEIPT_WAIT_S
        while receipt is None and time.monotonic() < deadline:
            time.sleep(1.0)
            receipt = self._rpc("eth_getTransactionReceipt", [tx])
        if receipt is None:
            lines.append("30 秒内没有回执。稍后用 agent status 或 PopDEX 网页确认结果。")
            ok = False
        else:
            ok = str(receipt.get("status")) == "0x1"
            lines.append(f"回执：区块 {int(receipt.get('blockNumber', '0x0'), 16)}，status={receipt.get('status')}")
            if not ok:
                try:
                    failure = self._rpc("core_getTransactionFailure", [tx]) or {}
                    lines.append(f"失败原因：{failure.get('message') if isinstance(failure, dict) else failure}")
                except RpcError as exc:
                    lines.append(f"读不到失败原因：{exc.message}")
        try:
            after = prepared.after()
            lines.extend(after)
            ok = ok and not any(line.startswith("❌") for line in after)
        except (RestError, RateLimited, Blocked, OSError) as exc:
            lines.append(f"结果查询失败：{exc}")
        self.result_lines = lines
        self.finished.set()
        return {"ok": ok, "txHash": tx, "lines": lines}


PAGE = """<!doctype html>
<html lang="zh"><head><meta charset="utf-8"><title>PopDEX 钱包操作</title>
<style>
body{font:15px/1.6 -apple-system,system-ui,sans-serif;max-width:760px;margin:40px auto;padding:0 16px;color:#222}
button{font-size:15px;padding:8px 16px;margin:0 8px 8px 0;cursor:pointer}
pre{background:#f5f5f5;padding:12px;white-space:pre-wrap;word-break:break-all}
.err{color:#b00020}.ok{color:#0a7a2f}.note{color:#555}
</style></head><body>
<h2>__TITLE__</h2>
<p class="note">网络：<b>__NETWORK__</b>（PopDEX chain id __CHAIN__）。步骤：① 连接钱包 → ② 看清楚下面的内容 →
③ 在钱包里签名。签名后，这个程序把交易发给 PopDEX 并检查结果。钱包里看到的是
“PopDEX User Transaction”签名请求，不需要切换网络。</p>
<p class="note">③ 在钱包里报错、签不了时，再用「备用」：钱包会先问要不要添加并切换到 PopDEX 网络（免手续费），
同意后弹出一笔普通交易，确认就行。两个按钮只会成功一次，不会重复。</p>
<button id="connect">① 连接钱包</button><button id="sign" disabled>③ 签名并发送</button><button id="send" disabled>备用：普通交易</button>
<pre id="out">还没连接钱包。</pre>
<script>
const T = new URLSearchParams(location.search).get("t");
const CHAIN = __CHAIN__;
const out = document.getElementById("out");
const signBtn = document.getElementById("sign");
const sendBtn = document.getElementById("send");
let account = null, typed = null;
function show(text, cls) { out.textContent = text; out.className = cls || ""; }
async function api(path, body) {
  const r = await fetch(path + "?t=" + encodeURIComponent(T), {method: "POST",
    headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)});
  const j = await r.json();
  if (!r.ok) throw new Error(j.error || ("HTTP " + r.status));
  return j;
}
function wallet(method, params) { return window.ethereum.request({method: method, params: params || []}); }
async function chainNow() { return parseInt(await wallet("eth_chainId"), 16); }
function lock(on) { signBtn.disabled = sendBtn.disabled = on; }
document.getElementById("connect").onclick = async () => {
  lock(true);
  try {
    if (!window.ethereum) throw new Error("这个浏览器没有钱包插件。请在装了钱包插件的浏览器里打开这个网址。");
    account = (await wallet("eth_requestAccounts"))[0];
    show("准备中……");
    const p = await api("/api/prepare", {address: account, chainId: await chainNow()});
    typed = p.typedData;
    show("钱包地址：" + p.account + "\\n\\n" + p.lines.join("\\n") +
         "\\n\\n确认无误后按 ③。如果不对，直接关掉这个页面，什么都不会发生。" +
         "\\n\\n（用「备用」的话，钱包里会显示：收款地址 " + p.plain.tx.to + "，金额 0。这是 PopDEX 的系统合约，是对的。）");
    lock(false);
  } catch (e) { show("出错：" + (e.message || e), "err"); }
};
function done(r) { show(r.lines.join("\\n") + "\\n\\n可以关掉这个页面了。", r.ok ? "ok" : "err"); }
signBtn.onclick = async () => {
  lock(true);
  try {
    const sig = await wallet("eth_signTypedData_v4", [account, JSON.stringify(typed)]);
    show("已签名，正在发送并等待上链（最多 30 秒）……");
    done(await api("/api/submit", {signature: sig}));
  } catch (e) { show("出错：" + (e.message || e) + "\\n\\n钱包签不了的话，改按「备用：普通交易」。", "err"); lock(false); }
};
sendBtn.onclick = async () => {
  lock(true);
  try {
    const plain = (await api("/api/prepare", {address: account, chainId: CHAIN})).plain;
    const id = [{chainId: plain.chain.chainId}];
    if (await chainNow() !== CHAIN) {
      show("钱包会问要不要添加、切换到 PopDEX 网络，都同意……");
      try { await wallet("wallet_switchEthereumChain", id); }
      catch (e) { await wallet("wallet_addEthereumChain", [plain.chain]); }
      if (await chainNow() !== CHAIN) await wallet("wallet_switchEthereumChain", id);
    }
    if (await chainNow() !== CHAIN) throw new Error("钱包没有切换到 PopDEX 网络，什么都没有发送。");
    show("在钱包里确认这笔交易……");
    const hash = await wallet("eth_sendTransaction", [plain.tx]);
    show("已发送，正在等待上链（最多 30 秒）……");
    done(await api("/api/sent", {txHash: hash}));
  } catch (e) { show("出错：" + (e.message || e), "err"); lock(false); }
};
</script></body></html>
"""


def make_handler(session: WalletSession, port: int) -> type[BaseHTTPRequestHandler]:
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args) -> None:  # keep the terminal quiet
            pass

        def _send(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, payload: dict) -> None:
            self._send(status, json.dumps(payload, ensure_ascii=False).encode(), "application/json; charset=utf-8")

        def _allowed(self) -> bool:
            # Host check stops DNS rebinding; the random token stops other pages on this computer.
            token = parse_qs(urlparse(self.path).query).get("t", [""])[0]
            return self.headers.get("Host", "") in allowed_hosts and hmac.compare_digest(token, session.token)

        def do_GET(self) -> None:
            if urlparse(self.path).path != "/" or not self._allowed():
                self._send(404, b"not found", "text/plain")
                return
            page = (PAGE.replace("__TITLE__", session.action.title)
                    .replace("__NETWORK__", session.cfg.account.network)
                    .replace("__CHAIN__", str(session.cfg.endpoints.popdex_chain_id)))
            self._send(200, page.encode(), "text/html; charset=utf-8")

        def do_POST(self) -> None:
            path = urlparse(self.path).path
            if path not in ("/api/prepare", "/api/submit", "/api/sent") or not self._allowed():
                self._json(404, {"error": "not found"})
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if not 0 < length <= 65536:
                    raise ActionError("请求太大或为空")
                body = json.loads(self.rfile.read(length))
                if path == "/api/prepare":
                    result = session.prepare(str(body.get("address")), body.get("chainId"))
                elif path == "/api/sent":
                    result = session.sent(str(body.get("txHash")))
                else:
                    result = session.submit(str(body.get("signature")))
            except ActionError as exc:
                self._json(400, {"error": str(exc)})
            except (RestError, RpcError, RateLimited, Blocked, OSError, ValueError) as exc:
                self._json(400, {"error": f"{type(exc).__name__}: {exc}"})
            else:
                self._json(200, result)

    return Handler


def run_wallet_action(cfg: Config, action: WalletAction, port: int = 8765, open_browser: bool = True) -> int:
    session = WalletSession(cfg, action)
    server = HTTPServer(("127.0.0.1", port), make_handler(session, port))
    url = f"http://127.0.0.1:{port}/?t={session.token}"
    print(f"{action.title}（{cfg.account.network}）")
    print(f"在装了钱包插件的浏览器里打开：\n  {url}\n（只在这台电脑上能打开；做完或按 Ctrl-C 结束）")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    if open_browser:
        webbrowser.open(url)
    try:
        while not session.finished.wait(0.5):
            pass
        time.sleep(1.0)  # let the page receive the last answer
        print("\n".join(session.result_lines))
    except KeyboardInterrupt:
        print("\n已取消。")
    finally:
        server.shutdown()
        server.server_close()
    return 0 if session.finished.is_set() else 1
