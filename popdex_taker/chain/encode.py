"""Turn orders into the bytes the PopDEX chain expects, and read the events back.

- Prices and quantities are integers with 18 decimals (60000.5 -> 60000500000000000000000).
- orderParams is one 32-byte word, one option per byte; byte 0 is the leftmost byte.
- Calls go to fixed precompile addresses (Order, Account, UserConfig) as ordinary ABI calls.

Everything here is exact: Decimal and int. Floats never reach the chain.
Sources: PopDEX docs "Trading with Agent Keys", "Order" and "Account" contract pages.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, localcontext

from Crypto.Hash import keccak as _keccak

ORDER_CONTRACT = "0x0000000000000000000000000000000000001000"
TOKEN_CONTRACT = "0x0000000000000000000000000000000000001003"
ACCOUNT_CONTRACT = "0x0000000000000000000000000000000000001008"
USER_CONFIG_CONTRACT = "0x0000000000000000000000000000000000001009"
ZERO_ADDRESS = "0x" + "00" * 20

# orderParams values (PopDEX common types)
FUTURES = 2
LIMIT = 0
BUY, SELL = 0, 1
GTC, IOC, FOK, POST_ONLY = 1, 2, 3, 4
STP_NONE, STP_CANCEL_TAKER = 0, 1
POSITION_SIDE_NONE = 0  # one-way mode
ONEWAY = 0

ORDER_STATUS = {
    0: "WaitToSend",
    1: "PendingNew",
    2: "PendingCancel",
    3: "NewAccept",
    4: "PartiallyFilled",
    5: "FullyFilled",
    6: "Cancelled",
    7: "PartiallyFilledCancelled",
}

_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
_CLIENT_ID_RE = re.compile(r"^[0-9A-Za-z\-+,_#]{1,32}$")  # characters PopDEX allows


def keccak256(data: bytes) -> bytes:
    return _keccak.new(digest_bits=256, data=data).digest()


def selector(signature: str) -> bytes:
    """First 4 bytes of keccak256 of a canonical signature such as 'noop()'."""
    return keccak256(signature.encode("ascii"))[:4]


def event_topic(signature: str) -> str:
    return "0x" + keccak256(signature.encode("ascii")).hex()


# ---- numbers ----

def to_fixed18(value: Decimal | str | int) -> int:
    """Exact 18-decimal integer. Refuses values with more than 18 decimals and floats."""
    if isinstance(value, float):
        raise TypeError("use Decimal or str, never float, for prices and quantities")
    with localcontext() as ctx:
        ctx.prec = 80
        scaled = Decimal(value).scaleb(18)
        if scaled != scaled.to_integral_value():
            raise ValueError(f"{value} has more than 18 decimals")
        if scaled < 0:
            raise ValueError(f"{value} is negative")
        return int(scaled)


def from_fixed18(value: int) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = 80
        return Decimal(value).scaleb(-18).normalize()


# ---- small ABI encoders (every argument we use is a static type: one 32-byte word each) ----

def address_bytes(address: str) -> bytes:
    if not isinstance(address, str) or not _ADDRESS_RE.match(address):
        raise ValueError(f"not an address: {address!r}")
    return bytes.fromhex(address[2:])


def _uint(value: int, bits: int = 256) -> bytes:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value < (1 << bits):
        raise ValueError(f"{value!r} does not fit uint{bits}")
    return value.to_bytes(32, "big")


def _address(address: str) -> bytes:
    return b"\0" * 12 + address_bytes(address)


def _bool(value: bool) -> bytes:
    return _uint(1 if value else 0)


def _bytes32(value: bytes) -> bytes:
    if len(value) != 32:
        raise ValueError("bytes32 needs exactly 32 bytes")
    return value


def text_bytes32(text: str) -> bytes:
    """ASCII text right-padded with zeros (agent names)."""
    raw = text.encode("ascii")
    if len(raw) > 32:
        raise ValueError("at most 32 characters")
    return raw.ljust(32, b"\0")


def client_oid_bytes(client_oid: str) -> bytes:
    if not _CLIENT_ID_RE.match(client_oid):
        raise ValueError(f"bad clientOrderId {client_oid!r}: 1-32 of 0-9 a-z A-Z - + , _ #")
    return client_oid.encode("ascii").ljust(32, b"\0")


def client_oid_text(raw: bytes) -> str:
    return raw.rstrip(b"\0").decode("ascii", "replace")


def order_params(side: int, time_in_force: int, *, reduce_only: bool = False,
                 stp_mode: int = STP_CANCEL_TAKER) -> bytes:
    """orderParams for a Futures limit order, one-way position mode, cross margin.

    byte 0 category=Futures, 1 orderType=Limit, 2 side, 3 timeInForce, 4 marketUnit=coins,
    5 bbo=none, 6 isReduceOnly, 7 positionSide=none, 8 marginMode=cross, 9 stpMode.
    Bytes 10-31 stay zero."""
    if side not in (BUY, SELL):
        raise ValueError("side must be BUY or SELL")
    if time_in_force not in (GTC, IOC, FOK, POST_ONLY):
        raise ValueError("unknown time in force")
    word = bytearray(32)
    word[0] = FUTURES
    word[1] = LIMIT
    word[2] = side
    word[3] = time_in_force
    word[6] = 1 if reduce_only else 0
    word[9] = stp_mode
    return bytes(word)


# ---- calls ----

PLACE_ORDER = "placeOrder(address,bytes32,uint16,bytes32,uint256,uint256,uint256,address,uint256)"
CANCEL_ORDER = "cancelOrder(address,uint128,bytes32)"
CANCEL_ALL_ORDERS = "cancelAllOrders(address,uint16,(bool,uint8),(bool,uint8),(bool,bool))"
CLOSE_ALL_POSITIONS = "closeAllPositions(address,uint8,uint16,uint8)"
NOOP = "noop()"
UPDATE_LEVERAGE = "updateLeverage(address,(uint8,uint16,address,uint8))"
UPDATE_POSITION_MODE = "updatePositionMode(address,uint8)"
APPROVE_AGENT = "approveAgent(address,address,bytes32,uint64,uint64,bool)"
REPLACE_AGENT = "replaceAgent(address,address,uint64,uint64)"
REVOKE_AGENT = "revokeAgent(address)"
UPDATE_AGENT_EXPIRATION = "updateAgentExpiration(address,uint64)"
CREATE_SUBACCOUNT = "createSubaccount()"
INTERNAL_TRANSFER = "internalTransfer(address,address,address,uint256)"

_SEL = {name: selector(name) for name in (
    PLACE_ORDER, CANCEL_ORDER, CANCEL_ALL_ORDERS, CLOSE_ALL_POSITIONS, NOOP, UPDATE_LEVERAGE,
    UPDATE_POSITION_MODE, APPROVE_AGENT, REPLACE_AGENT, REVOKE_AGENT, UPDATE_AGENT_EXPIRATION,
    CREATE_SUBACCOUNT, INTERNAL_TRANSFER)}


def place_order_call(account: str, client_oid: str, symbol_id: int, params: bytes,
                     price: Decimal | str, qty: Decimal | str) -> bytes:
    """placeOrder with slippage 0 and no builder fee."""
    return _SEL[PLACE_ORDER] + b"".join((
        _address(account),
        client_oid_bytes(client_oid),
        _uint(symbol_id, 16),
        _bytes32(params),
        _uint(to_fixed18(price)),
        _uint(to_fixed18(qty)),
        _uint(0),  # slippage: only for market orders
        _address(ZERO_ADDRESS),  # builder: none
        _uint(0),  # builderFeeRate
    ))


def cancel_order_call(account: str, client_oid: str) -> bytes:
    """Cancel by clientOrderId (orderId = 0)."""
    return _SEL[CANCEL_ORDER] + _address(account) + _uint(0, 128) + client_oid_bytes(client_oid)


def cancel_all_orders_call(account: str, symbol_id: int) -> bytes:
    """Cancel every Futures order of one symbol (0 = all symbols), any order category."""
    return _SEL[CANCEL_ALL_ORDERS] + b"".join((
        _address(account),
        _uint(symbol_id, 16),
        _bool(True), _uint(FUTURES, 8),  # category filter: Futures only
        _bool(False), _uint(0, 8),  # orderCategory filter: off
        _bool(False), _bool(False),  # isFullPositionTpsl filter: off
    ))


def close_all_positions_call(account: str, symbol_id: int) -> bytes:
    """Market reduce-only close of the symbol's position (0 = all symbols), both sides."""
    return (_SEL[CLOSE_ALL_POSITIONS] + _address(account) + _uint(FUTURES, 8)
            + _uint(symbol_id, 16) + _uint(POSITION_SIDE_NONE, 8))


def noop_call() -> bytes:
    return _SEL[NOOP]


def update_leverage_call(account: str, symbol_id: int, leverage: int) -> bytes:
    return _SEL[UPDATE_LEVERAGE] + b"".join((
        _address(account),
        _uint(leverage, 8),
        _uint(symbol_id, 16),
        _address(ZERO_ADDRESS),  # tokenAddress: not used for Futures
        _uint(FUTURES, 8),
    ))


def update_position_mode_call(account: str, mode: int) -> bytes:
    return _SEL[UPDATE_POSITION_MODE] + _address(account) + _uint(mode, 8)


def approve_agent_call(agent: str, delegator: str, name: str, expires_at_ms: int, initial_nonce: int,
                       is_global: bool = False) -> bytes:
    return _SEL[APPROVE_AGENT] + b"".join((
        _address(agent), _address(delegator), text_bytes32(name),
        _uint(expires_at_ms, 64), _uint(initial_nonce, 64), _bool(is_global),
    ))


def replace_agent_call(old_agent: str, new_agent: str, expires_at_ms: int, initial_nonce: int) -> bytes:
    return _SEL[REPLACE_AGENT] + b"".join((
        _address(old_agent), _address(new_agent), _uint(expires_at_ms, 64), _uint(initial_nonce, 64),
    ))


def revoke_agent_call(agent: str) -> bytes:
    return _SEL[REVOKE_AGENT] + _address(agent)


def update_agent_expiration_call(agent: str, expires_at_ms: int) -> bytes:
    return _SEL[UPDATE_AGENT_EXPIRATION] + _address(agent) + _uint(expires_at_ms, 64)


def create_subaccount_call() -> bytes:
    return _SEL[CREATE_SUBACCOUNT]


def internal_transfer_call(token_address: str, source: str, destination: str, amount_units: int) -> bytes:
    """Token contract: move funds inside one account group (main account and its
    sub-accounts). source = ZERO_ADDRESS means the main account. amount in the token's
    smallest unit (qtyDecimals from /api/v1/config/tokens)."""
    return _SEL[INTERNAL_TRANSFER] + _address(token_address) + _address(source) + _address(destination) + _uint(amount_units)


# ---- events in receipts ----

ORDER_CREATE = "OrderCreate(address,uint16,uint128,bytes32,int256,int256,int256,uint8,bool,uint32)"
ORDER_CANCEL = "OrderCancel(address,uint128,bytes32,bool,uint32)"
ORDER_ALL_CANCEL = "OrderAllCancel(address,uint16,(bool,uint8),(bool,uint8),(bool,bool),bool,uint32)"
CLOSE_ALL_POSITIONS_EVENT = "CloseAllPositions(address,uint128[],uint16[],uint8[],bool,uint32)"
TOPICS = {event_topic(sig): name for name, sig in (
    ("OrderCreate", ORDER_CREATE),
    ("OrderCancel", ORDER_CANCEL),
    ("OrderAllCancel", ORDER_ALL_CANCEL),
    ("CloseAllPositions", CLOSE_ALL_POSITIONS_EVENT),
)}


@dataclass
class OrderEvent:
    """One Order-contract event from a receipt. succeeded/code are the business result."""

    name: str
    succeeded: bool
    code: int
    order_id: int | None = None
    client_oid: str | None = None
    price: Decimal | None = None
    qty: Decimal | None = None
    status: str | None = None
    order_ids: list[int] | None = None


def _words(data_hex: str) -> list[bytes]:
    data = bytes.fromhex(data_hex[2:] if data_hex.startswith("0x") else data_hex)
    return [data[i:i + 32] for i in range(0, len(data), 32)]


def _u(word: bytes) -> int:
    return int.from_bytes(word, "big")


def _s(word: bytes) -> int:
    return int.from_bytes(word, "big", signed=True)


def decode_order_events(receipt: dict) -> list[OrderEvent]:
    """Order-contract events (OrderCreate, OrderCancel, OrderAllCancel, CloseAllPositions)."""
    events: list[OrderEvent] = []
    for log in receipt.get("logs") or []:
        if str(log.get("address", "")).lower() != ORDER_CONTRACT:
            continue
        topics = log.get("topics") or []
        name = TOPICS.get(str(topics[0]).lower()) if topics else None
        if name is None:
            continue
        w = _words(log.get("data") or "0x")
        try:
            if name == "OrderCreate":
                events.append(OrderEvent(
                    name, succeeded=bool(_u(w[6])), code=_u(w[7]), order_id=_u(w[0]),
                    client_oid=client_oid_text(w[1]), price=from_fixed18(_s(w[2])),
                    qty=from_fixed18(_s(w[3])), status=ORDER_STATUS.get(_u(w[5]), str(_u(w[5])))))
            elif name == "OrderCancel":
                events.append(OrderEvent(name, succeeded=bool(_u(w[2])), code=_u(w[3]), order_id=_u(w[0]),
                                         client_oid=client_oid_text(w[1])))
            elif name == "OrderAllCancel":
                events.append(OrderEvent(name, succeeded=bool(_u(w[7])), code=_u(w[8])))
            else:  # CloseAllPositions: three dynamic arrays first (offsets), then succeeded, code
                start = _u(w[0]) // 32
                n = _u(w[start])
                ids = [_u(w[start + 1 + i]) for i in range(n)]
                events.append(OrderEvent(name, succeeded=bool(_u(w[3])), code=_u(w[4]), order_ids=ids))
        except (IndexError, ValueError):
            events.append(OrderEvent(name, succeeded=False, code=-1))  # malformed: treat as failed
    return events


# ---- account check (read-only, through eth_call) ----

GET_ACCOUNT_INFO = "getAccountInfo(address)"


def get_account_info_call(account: str) -> bytes:
    """Account contract view: does this address have a PopDEX account yet? An account exists
    only after its first deposit is credited (PopDEX docs, deposits and transfers)."""
    return selector(GET_ACCOUNT_INFO) + _address(account)


def decode_account_info(result_hex) -> dict | None:
    """(exists, accountType, nonce, subaccountCount, delegator, expiresAt, isExpired, main);
    None when the answer is too short to be one."""
    if not isinstance(result_hex, str):
        return None
    try:
        w = _words(result_hex)
    except ValueError:
        return None
    if len(w) < 8:
        return None
    return {"exists": bool(_u(w[0])), "account_type": _u(w[1]), "nonce": _u(w[2]), "subaccount_count": _u(w[3]),
            "delegator": "0x" + w[4][12:].hex(), "expires_at": _u(w[5]), "is_expired": bool(_u(w[6])),
            "main": "0x" + w[7][12:].hex()}
