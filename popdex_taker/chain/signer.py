"""Keys and signatures.

- AgentKey: the trading key that lives on the server. It signs ordinary EIP-155 transactions
  with a millisecond timestamp nonce. It is read only from a file that only its owner can read,
  and it is never printed or logged.
- The main wallet never comes near this program. For the few actions only the main wallet may
  do (approveAgent, revokeAgent), the wallet signs an EIP-712 "UserAction" in the browser; the
  helpers below compute what it signs, check who signed, and wrap it as a 0x7f transaction.
  Source: PopDEX docs "Web3 RPC Send Transaction" (EIP-712 transactions).
"""

from __future__ import annotations

import os
import secrets
import time
from pathlib import Path

from .encode import ZERO_ADDRESS, address_bytes, keccak256

# secp256k1
SECP256K1_P = 2**256 - 2**32 - 977
SECP256K1_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
SECP256K1_G = (0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798,
               0x483ADA7726A3C4655DA4FBFC0E1108A8FD17B448A68554199C47D08FFB10D4B8)


# ---- RLP ----

def _rlp_length(n: int, offset: int) -> bytes:
    if n < 56:
        return bytes([offset + n])
    nb = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([offset + 55 + len(nb)]) + nb


def rlp_encode(item: int | bytes | list) -> bytes:
    """Integers are big-endian with no leading zeros (0 is the empty string)."""
    if isinstance(item, bool):
        raise TypeError("no booleans in RLP")
    if isinstance(item, int):
        if item < 0:
            raise ValueError("RLP integers are not negative")
        item = b"" if item == 0 else item.to_bytes((item.bit_length() + 7) // 8, "big")
    if isinstance(item, (bytes, bytearray)):
        raw = bytes(item)
        if len(raw) == 1 and raw[0] < 0x80:
            return raw
        return _rlp_length(len(raw), 0x80) + raw
    if isinstance(item, list):
        payload = b"".join(rlp_encode(x) for x in item)
        return _rlp_length(len(payload), 0xC0) + payload
    raise TypeError(f"cannot RLP-encode {type(item).__name__}")


# ---- addresses ----

def checksum_address(raw20: bytes) -> str:
    """EIP-55 mixed-case address."""
    hex_ = raw20.hex()
    digest = keccak256(hex_.encode("ascii")).hex()
    return "0x" + "".join(c.upper() if c.isalpha() and int(digest[i], 16) >= 8 else c for i, c in enumerate(hex_))


def address_of_point(xy: bytes) -> str:
    """Address of an uncompressed public key given as 64 bytes x || y."""
    return checksum_address(keccak256(xy)[-20:])


def same_address(a: str, b: str) -> bool:
    return isinstance(a, str) and isinstance(b, str) and a.lower() == b.lower()


# ---- the agent key ----

def check_private_file(path: Path) -> None:
    """The key file must belong to us and must not be readable by anyone else."""
    st = path.stat()
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        raise PermissionError(f"{path} belongs to another user")
    if st.st_mode & 0o077:
        raise PermissionError(f"{path} can be read by others; run: chmod 600 {path}")


class AgentKey:
    """An agent private key. Its repr shows only the address. Signing uses coincurve
    (libsecp256k1: constant time, RFC 6979 nonces, low s), needed on the server only."""

    def __init__(self, secret: bytes) -> None:
        if len(secret) != 32 or not 0 < int.from_bytes(secret, "big") < SECP256K1_N:
            raise ValueError("not a valid private key")
        import coincurve  # imported here so the wallet tool runs without it

        self._key = coincurve.PrivateKey(secret)
        self.address = address_of_point(self._key.public_key.format(compressed=False)[1:])

    def __repr__(self) -> str:
        return f"AgentKey({self.address})"

    @classmethod
    def generate(cls) -> AgentKey:
        while True:
            secret = secrets.token_bytes(32)
            if 0 < int.from_bytes(secret, "big") < SECP256K1_N:
                return cls(secret)

    @classmethod
    def load(cls, path: str | Path) -> AgentKey:
        path = Path(path).expanduser()
        check_private_file(path)
        text = path.read_text(encoding="ascii").strip()
        if text.startswith(("0x", "0X")):
            text = text[2:]
        try:
            secret = bytes.fromhex(text)
        except ValueError:
            raise ValueError(f"{path} does not hold a hex private key") from None
        return cls(secret)

    def save(self, path: str | Path) -> Path:
        """Write the key to a new file readable by us only (never overwrites)."""
        path = Path(path).expanduser()
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as fh:
            fh.write(self._key.secret.hex() + "\n")
        return path

    def sign_legacy(self, *, chain_id: int, nonce: int, gas_price: int, gas: int, to: str,
                    data: bytes, value: int = 0) -> tuple[bytes, bytes]:
        """Sign an EIP-155 (legacy) transaction. Returns (raw transaction, transaction hash)."""
        to_raw = address_bytes(to)
        unsigned = rlp_encode([nonce, gas_price, gas, to_raw, value, data, chain_id, 0, 0])
        sig = self._key.sign_recoverable(keccak256(unsigned), hasher=None)  # r | s | recovery id, low s
        r, s, recid = int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:64], "big"), sig[64]
        raw = rlp_encode([nonce, gas_price, gas, to_raw, value, data, chain_id * 2 + 35 + recid, r, s])
        return raw, keccak256(raw)


class TimestampNonce:
    """Agent nonces: the current time in ms, bumped by one when two land in the same ms.
    PopDEX accepts any unused nonce inside (now - 1 h, now + 1 day) that is above the smallest
    of the agent's last 100 nonces, so many orders can be in flight in one block."""

    def __init__(self) -> None:
        self.last = 0

    def next(self, now_ms: int | None = None) -> int:
        now = int(time.time() * 1000) if now_ms is None else now_ms
        self.last = max(now, self.last + 1)
        return self.last


# ---- EIP-712 UserAction: what the main wallet signs ----

DOMAIN_NAME = "PopDEX User Transaction"
DOMAIN_VERSION = "1"
DOMAIN_TYPE = "EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)"
USER_ACTION_TYPE = "UserAction(uint64 targetChainId,address to,uint64 nonce,uint64 gasLimit,bytes data)"
WALLET_GAS_LIMIT = 21000  # the value PopDEX recommends for these transactions


def _word(value: int) -> bytes:
    return value.to_bytes(32, "big")


def domain_separator(signature_chain_id: int) -> bytes:
    return keccak256(
        keccak256(DOMAIN_TYPE.encode()) + keccak256(DOMAIN_NAME.encode()) + keccak256(DOMAIN_VERSION.encode())
        + _word(signature_chain_id) + b"\0" * 12 + address_bytes(ZERO_ADDRESS)
    )


def user_action_digest(*, signature_chain_id: int, target_chain_id: int, to: str, nonce: int, data: bytes,
                       gas_limit: int = WALLET_GAS_LIMIT) -> bytes:
    struct = keccak256(
        keccak256(USER_ACTION_TYPE.encode()) + _word(target_chain_id) + b"\0" * 12 + address_bytes(to)
        + _word(nonce) + _word(gas_limit) + keccak256(data)
    )
    return keccak256(b"\x19\x01" + domain_separator(signature_chain_id) + struct)


def user_action_typed_data(*, signature_chain_id: int, target_chain_id: int, to: str, nonce: int,
                           data: bytes, gas_limit: int = WALLET_GAS_LIMIT) -> dict:
    """The JSON a browser wallet signs with eth_signTypedData_v4."""
    return {
        "types": {
            "EIP712Domain": [
                {"name": "name", "type": "string"},
                {"name": "version", "type": "string"},
                {"name": "chainId", "type": "uint256"},
                {"name": "verifyingContract", "type": "address"},
            ],
            "UserAction": [
                {"name": "targetChainId", "type": "uint64"},
                {"name": "to", "type": "address"},
                {"name": "nonce", "type": "uint64"},
                {"name": "gasLimit", "type": "uint64"},
                {"name": "data", "type": "bytes"},
            ],
        },
        "primaryType": "UserAction",
        "domain": {"name": DOMAIN_NAME, "version": DOMAIN_VERSION, "chainId": signature_chain_id,
                   "verifyingContract": ZERO_ADDRESS},
        "message": {"targetChainId": target_chain_id, "to": to, "nonce": nonce, "gasLimit": gas_limit,
                    "data": "0x" + data.hex()},
    }


def split_signature(signature: bytes) -> tuple[int, int, int]:
    """(r, s, yParity) from a 65-byte wallet signature; wallets give v as 27/28 or 0/1."""
    if len(signature) != 65:
        raise ValueError("a signature has 65 bytes")
    v = signature[64]
    y = v - 27 if v >= 27 else v
    if y not in (0, 1):
        raise ValueError("bad signature v")
    r, s = int.from_bytes(signature[:32], "big"), int.from_bytes(signature[32:64], "big")
    if not 0 < r < SECP256K1_N or not 0 < s <= SECP256K1_N // 2:
        raise ValueError("bad signature r/s (s must be low)")
    return r, s, y


def _point_add(p, q):
    """Affine point addition on secp256k1 (None is the point at infinity)."""
    if p is None:
        return q
    if q is None:
        return p
    prime = SECP256K1_P
    if p[0] == q[0]:
        if (p[1] + q[1]) % prime == 0:
            return None
        slope = 3 * p[0] * p[0] * pow(2 * p[1], -1, prime) % prime
    else:
        slope = (q[1] - p[1]) * pow(q[0] - p[0], -1, prime) % prime
    x = (slope * slope - p[0] - q[0]) % prime
    return x, (slope * (p[0] - x) - p[1]) % prime


def _point_mul(k: int, point):
    result = None
    while k:
        if k & 1:
            result = _point_add(result, point)
        point = _point_add(point, point)
        k >>= 1
    return result


def recover_signer(digest: bytes, signature: bytes) -> str:
    """Address that made this signature over the 32-byte digest (ecrecover).
    Plain Python: slow (tens of ms) but needs no compiled library; used only to check
    wallet signatures in the one-off wallet tool and in tests."""
    r, s, y = split_signature(signature)
    prime = SECP256K1_P
    alpha = (pow(r, 3, prime) + 7) % prime
    beta = pow(alpha, (prime + 1) // 4, prime)
    if beta * beta % prime != alpha:
        raise ValueError("signature r is not on the curve")
    point_r = (r, beta if beta % 2 == y else prime - beta)
    e = int.from_bytes(digest, "big") % SECP256K1_N
    r_inv = pow(r, -1, SECP256K1_N)
    q = _point_mul(r_inv, _point_add(_point_mul(s, point_r), _point_mul((-e) % SECP256K1_N, SECP256K1_G)))
    if q is None:
        raise ValueError("bad signature")
    return address_of_point(q[0].to_bytes(32, "big") + q[1].to_bytes(32, "big"))


def user_action_tx(*, target_chain_id: int, signature_chain_id: int, nonce: int, to: str, data: bytes,
                   signature: bytes, gas_limit: int = WALLET_GAS_LIMIT) -> tuple[bytes, bytes]:
    """0x7f || rlp([chainId, signatureChainId, nonce, gasLimit, to, input, yParity, r, s]).
    Returns (raw transaction, transaction hash)."""
    r, s, y = split_signature(signature)
    raw = b"\x7f" + rlp_encode([target_chain_id, signature_chain_id, nonce, gas_limit, address_bytes(to),
                                data, y, r, s])
    return raw, keccak256(raw)
