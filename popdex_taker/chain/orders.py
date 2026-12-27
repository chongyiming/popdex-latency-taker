"""Send calls to the Order and UserConfig contracts, signed by the agent key.

On the hot path nothing waits for the network except the one send: the gas price and gas
limit are settled at start (prepare), and the nonce is the clock (TimestampNonce).
Results are read later: from the account pushes (order, fill, position), and from the
receipt (OrderCreate.succeeded and code) in the background.
"""

from __future__ import annotations

import asyncio
import itertools
import time
from decimal import Decimal

from . import encode as E
from .client import PopdexHttp, RpcError, SendResult
from .signer import AgentKey, TimestampNonce

# The gas fields written in every order, entry or exit. Gas costs nothing here (receipts say gasUsed 0
# and effectiveGasPrice 0), and neither number moves an order forward in its block: the orders stand
# about as they arrived. The price is left from trying whether a high one helps (docs/RULES.md, section 6).
ORDER_GAS_LIMIT = 21_000
ORDER_GAS_PRICE = 1_000_000  # wei
# The other calls (closeAllPositions, cancelAllOrders, settings) keep twice the node's estimate.
FALLBACK_GAS_LIMIT = 300_000  # used only when the node cannot estimate
MIN_GAS_LIMIT = 50_000
KILL_AT_ONCE = 4  # kill(): symbols at a time, two calls each


class OrderSender:
    def __init__(self, http: PopdexHttp, key: AgentKey, account: str, chain_id: int) -> None:
        E.address_bytes(account)  # validates
        self.http = http
        self.key = key
        self.account = account
        self.chain_id = chain_id
        self.gas_price = 0
        self.gas_limit = FALLBACK_GAS_LIMIT
        self.order_gas_price = ORDER_GAS_PRICE
        self.nonce = TimestampNonce()
        self._seq = itertools.count(1)

    async def prepare(self, sample_calls: dict[str, tuple[str, bytes]] | None = None) -> dict:
        """Check the chain id, read the gas price, and size the gas limit from estimates.
        sample_calls: name -> (contract, call data) to estimate besides noop()."""
        chain_id = int(await self.http.rpc("eth_chainId", []), 16)
        if chain_id != self.chain_id:
            raise RuntimeError(f"RPC chain id is {chain_id}, config says {self.chain_id}")
        self.gas_price = int(await self.http.rpc("eth_gasPrice", []), 16)
        calls = {"noop": (E.ORDER_CONTRACT, E.noop_call())}
        calls.update(sample_calls or {})
        estimates: dict[str, int | str] = {}
        for name, (to, data) in calls.items():
            try:
                tx = {"from": self.key.address, "to": to, "data": "0x" + data.hex()}
                estimates[name] = int(await self.http.rpc("eth_estimateGas", [tx]), 16)
            except RpcError as exc:
                estimates[name] = f"error: {exc.message[:120]}"
        numbers = [v for v in estimates.values() if isinstance(v, int)]
        self.gas_limit = max(MIN_GAS_LIMIT, 2 * max(numbers)) if numbers else FALLBACK_GAS_LIMIT
        return {"chain_id": chain_id, "gas_price": self.gas_price, "gas_estimates": estimates,
                "gas_limit": self.gas_limit, "order_gas_limit": ORDER_GAS_LIMIT}

    async def try_order_gas(self) -> str | None:
        """Send one noop with the gas fields of our orders. If the chain does not take it, or would
        charge for it, orders go back to gas price 0. Returns what was wrong, or None."""
        result = await self._send_as_order(E.noop_call())
        sent = result.ok or result.uncertain
        receipt = await self.receipt(result.tx_hash) if sent else None
        if not sent:
            problem = f"{result.error_code} {result.error_message}"
        elif receipt is None:
            problem = "no receipt"
        elif receipt.get("status") != "0x1":
            problem = f"receipt status {receipt.get('status')}"
        elif int(receipt.get("gasUsed") or "0x0", 16) * int(receipt.get("effectiveGasPrice") or "0x0", 16):
            problem = "it costs gas"
        else:
            return None
        self.order_gas_price = 0
        return problem

    def client_oid(self, tag: str, symbol_id: int) -> str:
        """Unique and readable: tag + symbol id + ms time + sequence, e.g. e20000x1797782400123-7."""
        return f"{tag}{symbol_id}x{int(time.time() * 1000)}-{next(self._seq)}"

    async def send(self, to: str, data: bytes, gas_limit: int | None = None,
                   gas_price: int | None = None) -> SendResult:
        nonce = self.nonce.next()
        raw, tx_hash = self.key.sign_legacy(chain_id=self.chain_id, nonce=nonce, to=to, data=data,
                                            gas_price=self.gas_price if gas_price is None else gas_price,
                                            gas=self.gas_limit if gas_limit is None else gas_limit)
        result = await self.http.send_raw(raw)
        result.nonce = nonce
        if result.tx_hash is None:
            result.tx_hash = "0x" + tx_hash.hex()  # for lookups, also when the answer was lost
        return result

    async def _send_as_order(self, data: bytes) -> SendResult:
        return await self.send(E.ORDER_CONTRACT, data, ORDER_GAS_LIMIT, self.order_gas_price)

    async def place(self, symbol_id: int, client_oid: str, side: int, time_in_force: int, price: Decimal,
                    qty: Decimal, *, reduce_only: bool = False) -> SendResult:
        params = E.order_params(side, time_in_force, reduce_only=reduce_only)
        return await self._send_as_order(
            E.place_order_call(self.account, client_oid, symbol_id, params, price, qty))

    async def cancel(self, client_oid: str) -> SendResult:
        return await self.send(E.ORDER_CONTRACT, E.cancel_order_call(self.account, client_oid))

    async def cancel_all(self, symbol_id: int) -> SendResult:
        return await self.send(E.ORDER_CONTRACT, E.cancel_all_orders_call(self.account, symbol_id))

    async def close_all(self, symbol_id: int) -> SendResult:
        return await self.send(E.ORDER_CONTRACT, E.close_all_positions_call(self.account, symbol_id))

    async def noop(self) -> SendResult:
        return await self.send(E.ORDER_CONTRACT, E.noop_call())

    async def set_leverage(self, symbol_id: int, leverage: int) -> SendResult:
        return await self.send(E.USER_CONFIG_CONTRACT, E.update_leverage_call(self.account, symbol_id, leverage))

    async def set_position_mode(self, mode: int) -> SendResult:
        return await self.send(E.USER_CONFIG_CONTRACT, E.update_position_mode_call(self.account, mode))

    async def receipt(self, tx_hash: str, timeout_s: float = 5.0, poll_s: float = 0.25) -> dict | None:
        """Poll for the receipt (each poll costs RPC weight, so keep timeouts short)."""
        deadline = time.monotonic() + timeout_s
        while True:
            receipt = await self.http.rpc("eth_getTransactionReceipt", [tx_hash])
            if receipt:
                return receipt
            if time.monotonic() >= deadline:
                return None
            await asyncio.sleep(poll_s)

    async def failure_reason(self, tx_hash: str) -> str | None:
        try:
            result = await self.http.rpc("core_getTransactionFailure", [tx_hash])
        except RpcError as exc:
            return f"(could not read the reason: {exc.message[:120]})"
        return (result or {}).get("message") if isinstance(result, dict) else None


async def kill(sender: OrderSender, symbol_ids: list[int]) -> list[tuple[str, int, SendResult | Exception]]:
    """PROMPT 4.9: for every symbol, cancelAllOrders and closeAllPositions, both at once.
    Within a block cancels run before regular orders, and closeAllPositions sends market
    reduce-only orders, so one block is usually enough. Callers confirm with REST.

    A few symbols at a time, in the order given: PopDEX also limits bursts, and an HTTP 429 here
    would hold up the rest for its Retry-After."""
    out = []
    for i in range(0, len(symbol_ids), KILL_AT_ONCE):
        jobs = []
        for symbol_id in symbol_ids[i:i + KILL_AT_ONCE]:
            jobs.append(("cancelAllOrders", symbol_id, sender.cancel_all(symbol_id)))
            jobs.append(("closeAllPositions", symbol_id, sender.close_all(symbol_id)))
        results = await asyncio.gather(*(job for _, _, job in jobs), return_exceptions=True)
        out += [(name, symbol_id, result) for (name, symbol_id, _), result in zip(jobs, results)]
    return out


def _matches(row: dict, symbol_ids: dict[str, int] | None) -> bool:
    if symbol_ids is None:  # every symbol
        return True
    return row.get("symbol") in symbol_ids or str(row.get("symbolId")) in {str(v) for v in symbol_ids.values()}


def signed_position(row: dict) -> Decimal:
    """holdQty with a sign: + long, - short (one-way mode reports the side in positionSide)."""
    qty = Decimal(str(row.get("holdQty") or 0))
    return -qty if str(row.get("positionSide", "")).lower() == "short" else qty


async def account_is_flat(http: PopdexHttp, account: str, symbol_ids: dict[str, int] | None) -> tuple[bool, list, list]:
    """REST (weight 5 + 5): no position and no open order on these symbols (None = any symbol).
    Returns (flat, positions, open orders)."""
    positions = await http.rest(f"/api/v1/account/{account}/positions") or []
    orders = await http.rest(f"/api/v1/account/{account}/orders", {"category": "Futures"}) or []
    live_positions = [p for p in positions if _matches(p, symbol_ids) and signed_position(p) != 0]
    live_orders = [o for o in orders if _matches(o, symbol_ids)]
    return not live_positions and not live_orders, live_positions, live_orders
