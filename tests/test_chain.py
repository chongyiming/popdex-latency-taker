"""Encoding and signing, checked against the PopDEX docs' worked example, the EIP-155 example,
and a transaction signed by the eth-account library (the reference implementation)."""

import os
import stat
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from popdex_taker.chain import encode as E
from popdex_taker.chain import signer as G

try:
    import coincurve  # agent signing; not installed on Python 3.14 (the wallet tool does not need it)
except ImportError:
    coincurve = None
needs_coincurve = unittest.skipIf(coincurve is None, "coincurve is not installed")

# PopDEX docs, "Web3 RPC Send Transaction" > Worked example (placeOrder signed as EIP-712)
DOC_SIGNER = "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266"
DOC_DATA = (
    "0x0f05a9d9000000000000000000000000f39fd6e51aad88f6f4ce6ab8827279cfffb92266646f632d6569703731322d3100"
    "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000004e"
    "2002000001000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
    "00000000000f9753e2076f758c00000000000000000000000000000000000000000000000000000000b5e620f48000000000"
    "0000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
    "00000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
)
DOC_DOMAIN_SEPARATOR = "d15969c56bf704da88c3658157020790747ffe63675ca0ed93ab2034cbea96ef"
DOC_SIGNING_HASH = "2155a3ea366ed65fed757a86dfba97b2f74e6210dc59cb9c5f8e5ceacb5e93ef"
DOC_SIGNATURE = (
    "0480d6596ce4fc150d0b0fc77b95bdc47abad9bd544c68f6719b4b683dd55f8f"
    "2f8b43c930cd0b74812b4384713d84d10aa07ee52962678dcd6b21154ceb8fa81c"
)
DOC_TX_HASH = "06d69b104c3caa9607baa0e347463e56b53127f94413ceb980a57476a6230336"

# EIP-155 specification example
EIP155_RAW = (
    "f86c098504a817c800825208943535353535353535353535353535353535353535880de0b6b3a76400008025a028ef61340b"
    "d939bc2195fe537567866003e1a15d3c71ff63e1590620aa636276a067cbe9d8997f761aecb703304b3800ccf555c9f3dc64"
    "214b297fb1966a3b6d83"
)

# eth-account 0.14.0 sign_transaction of the same fields (well-known test key, never funded)
TEST_KEY = "ac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
REF_RAW = (
    "f9018e8601a2942e6c7b808303d09094000000000000000000000000000000000000100080b901240f05a9d90000000000"
    "000000000000001234567890abcdef1234567890abcdef1234567874323030303078313739373738323430303030302d3100"
    "0000000000000000000000000000000000000000000000000000000000000000000000000000004e20020001020000010000"
    "01000000000000000000000000000000000000000000000000000000000000000000000000000000000000000012a9284b84"
    "55f40c000000000000000000000000000000000000000000000000000000082bd67afbc00000000000000000000000000000"
    "0000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
    "000000000000000000000000000000000000000000000000000000000000000000821133a028ec4f3996511420123b8f1ec3"
    "0fdcd78a23a0b41c1a166dff0e401d168a69caa03c2f906a376ab49d97f9c6ac0799a81bf4824eb783489e87c86325188849"
    "9c50"
)
REF_HASH = "1aab43bb25fc7521712fa052c27822432be745c9fb7d28dae440ca079b65431a"


def doc_data() -> bytes:
    return E.place_order_call(DOC_SIGNER, "doc-eip712-1", 20000, E.order_params(E.BUY, E.GTC, stp_mode=E.STP_NONE),
                              "73627", "0.0002")


class OrderParamsTest(unittest.TestCase):
    def test_prompt_vectors(self):
        # PROMPT.md section 2.1 (the first one is from the PopDEX docs)
        self.assertEqual(E.order_params(E.BUY, E.GTC, stp_mode=E.STP_NONE).hex(), "02000001" + "0" * 56)
        self.assertEqual(E.order_params(E.SELL, E.IOC).hex(), "02000102000000000001" + "0" * 44)
        self.assertEqual(E.order_params(E.BUY, E.IOC, reduce_only=True).hex(), "02000002000001000001" + "0" * 44)
        self.assertEqual(E.order_params(E.SELL, E.POST_ONLY, reduce_only=True).hex(),
                         "02000104000001000001" + "0" * 44)

    def test_rejects_bad_values(self):
        with self.assertRaises(ValueError):
            E.order_params(2, E.IOC)
        with self.assertRaises(ValueError):
            E.order_params(E.BUY, 9)


class NumbersTest(unittest.TestCase):
    def test_fixed18(self):
        self.assertEqual(E.to_fixed18("60000.5"), 60000500000000000000000)
        self.assertEqual(E.to_fixed18(Decimal("0.0001")), 10**14)
        self.assertEqual(E.from_fixed18(60000500000000000000000), Decimal("60000.5"))
        with self.assertRaises(ValueError):
            E.to_fixed18("0.0000000000000000001")  # 19 decimals
        with self.assertRaises(TypeError):
            E.to_fixed18(0.1)  # floats are refused
        with self.assertRaises(ValueError):
            E.to_fixed18("-1")

    def test_client_oid(self):
        self.assertEqual(E.client_oid_bytes("t-BTC_1#2"), b"t-BTC_1#2".ljust(32, b"\0"))
        self.assertEqual(E.client_oid_text(E.client_oid_bytes("abc")), "abc")
        for bad in ("", "a" * 33, "has space", "dot.dot", "中文"):
            with self.assertRaises(ValueError):
                E.client_oid_bytes(bad)

    def test_address_checks(self):
        with self.assertRaises(ValueError):
            E.address_bytes("0x123")
        self.assertEqual(G.checksum_address(bytes.fromhex(DOC_SIGNER[2:].lower())), DOC_SIGNER)


class CallsTest(unittest.TestCase):
    def test_place_order_matches_docs(self):
        self.assertEqual("0x" + doc_data().hex(), DOC_DATA)
        self.assertEqual(E.selector(E.PLACE_ORDER).hex(), "0f05a9d9")

    def test_call_shapes(self):
        account = "0x" + "ab" * 20
        cases = {
            E.CANCEL_ORDER: (E.cancel_order_call(account, "x1"), 3),
            E.CANCEL_ALL_ORDERS: (E.cancel_all_orders_call(account, 20000), 8),
            E.CLOSE_ALL_POSITIONS: (E.close_all_positions_call(account, 20000), 4),
            E.UPDATE_LEVERAGE: (E.update_leverage_call(account, 20000, 3), 5),
            E.UPDATE_POSITION_MODE: (E.update_position_mode_call(account, E.ONEWAY), 2),
            E.APPROVE_AGENT: (E.approve_agent_call(account, account, "popdex-taker", 1, 2), 6),
            E.REPLACE_AGENT: (E.replace_agent_call(account, account, 1, 2), 4),
            E.REVOKE_AGENT: (E.revoke_agent_call(account), 1),
        }
        for signature, (data, words) in cases.items():
            self.assertEqual(data[:4], E.selector(signature), signature)
            self.assertEqual(len(data), 4 + 32 * words, signature)
        self.assertEqual(E.noop_call(), E.selector("noop()"))
        # closeAllPositions(account, category=Futures, symbolId, positionSide=None)
        close = E.close_all_positions_call(account, 20000)
        self.assertEqual(int.from_bytes(close[36:68], "big"), E.FUTURES)
        self.assertEqual(int.from_bytes(close[68:100], "big"), 20000)
        self.assertEqual(int.from_bytes(close[100:132], "big"), 0)


class SignerTest(unittest.TestCase):
    def test_eip712_docs_example(self):
        data = doc_data()
        self.assertEqual(G.domain_separator(1).hex(), DOC_DOMAIN_SEPARATOR)
        digest = G.user_action_digest(signature_chain_id=1, target_chain_id=34952, to=E.ORDER_CONTRACT,
                                      nonce=0, data=data)
        self.assertEqual(digest.hex(), DOC_SIGNING_HASH)
        signature = bytes.fromhex(DOC_SIGNATURE)
        self.assertEqual(G.recover_signer(digest, signature), DOC_SIGNER)
        raw, tx_hash = G.user_action_tx(target_chain_id=34952, signature_chain_id=1, nonce=0, to=E.ORDER_CONTRACT,
                                        data=data, signature=signature)
        self.assertEqual(raw[:1], b"\x7f")
        self.assertEqual(len(raw), 395)
        self.assertEqual(tx_hash.hex(), DOC_TX_HASH)
        typed = G.user_action_typed_data(signature_chain_id=1, target_chain_id=34952, to=E.ORDER_CONTRACT,
                                         nonce=0, data=data)
        self.assertEqual(typed["domain"]["chainId"], 1)
        self.assertEqual(typed["message"]["gasLimit"], 21000)

    @needs_coincurve
    def test_eip155_example(self):
        key = G.AgentKey(bytes.fromhex("46" * 32))
        raw, _ = key.sign_legacy(chain_id=1, nonce=9, gas_price=20 * 10**9, gas=21000, to="0x" + "35" * 20,
                                 data=b"", value=10**18)
        self.assertEqual(raw.hex(), EIP155_RAW)

    @needs_coincurve
    def test_matches_eth_account(self):
        key = G.AgentKey(bytes.fromhex(TEST_KEY))
        self.assertEqual(key.address, DOC_SIGNER)
        data = E.place_order_call("0x1234567890abcdef1234567890abcdef12345678", "t20000x1797782400000-1", 20000,
                                  E.order_params(E.SELL, E.IOC, reduce_only=True), Decimal("88123"), Decimal("0.0023"))
        raw, tx_hash = key.sign_legacy(chain_id=2184, nonce=1797782400123, gas_price=0, gas=250000,
                                       to=E.ORDER_CONTRACT, data=data)
        self.assertEqual(raw.hex(), REF_RAW)
        self.assertEqual(tx_hash.hex(), REF_HASH)

    @needs_coincurve
    def test_repr_hides_secret(self):
        key = G.AgentKey(bytes.fromhex(TEST_KEY))
        self.assertNotIn(TEST_KEY, repr(key))
        self.assertNotIn(TEST_KEY, str(vars(key)))

    @needs_coincurve
    def test_key_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "keys" / "agent.key"
            key = G.AgentKey.generate()
            key.save(path)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(G.AgentKey.load(path).address, key.address)
            with self.assertRaises(FileExistsError):
                key.save(path)  # never overwrite a key
            os.chmod(path, 0o644)
            with self.assertRaises(PermissionError):
                G.AgentKey.load(path)

    def test_timestamp_nonce(self):
        nonce = G.TimestampNonce()
        self.assertEqual(nonce.next(1000), 1000)
        self.assertEqual(nonce.next(1000), 1001)  # same millisecond: bump
        self.assertEqual(nonce.next(999), 1002)  # clock went back: still increasing
        self.assertEqual(nonce.next(5000), 5000)

    def test_rlp(self):
        self.assertEqual(G.rlp_encode(0), b"\x80")
        self.assertEqual(G.rlp_encode(b"\x05"), b"\x05")
        self.assertEqual(G.rlp_encode(b"dog"), b"\x83dog")
        self.assertEqual(G.rlp_encode([]), b"\xc0")
        self.assertEqual(G.rlp_encode(b"a" * 56)[:2], b"\xb8\x38")

    def test_bad_signatures(self):
        with self.assertRaises(ValueError):
            G.split_signature(b"\x00" * 64)
        high_s = (1).to_bytes(32, "big") + (G.SECP256K1_N - 1).to_bytes(32, "big") + b"\x1b"
        with self.assertRaises(ValueError):
            G.split_signature(high_s)


class AccountInfoTest(unittest.TestCase):
    def test_call_and_answer(self):
        call = E.get_account_info_call("0x" + "ab" * 20)
        self.assertEqual(call[:4], E.selector("getAccountInfo(address)"))
        self.assertEqual(call[16:36], bytes.fromhex("ab" * 20))
        words = [1, 1, 5, 2, int("cd" * 20, 16), 0, 0, int("ef" * 20, 16)]
        info = E.decode_account_info("0x" + b"".join(w.to_bytes(32, "big") for w in words).hex())
        self.assertTrue(info["exists"])
        self.assertEqual((info["subaccount_count"], info["delegator"], info["main"]), (2, "0x" + "cd" * 20, "0x" + "ef" * 20))
        self.assertFalse(E.decode_account_info("0x" + "00" * 256)["exists"])
        self.assertIsNone(E.decode_account_info("0x"))
        self.assertIsNone(E.decode_account_info(None))


def _log(signature: str, data_words: list[bytes], address: str = E.ORDER_CONTRACT) -> dict:
    return {"address": address, "topics": [E.event_topic(signature)], "data": "0x" + b"".join(data_words).hex()}


def _w(value: int) -> bytes:
    return value.to_bytes(32, "big", signed=True)


class EventsTest(unittest.TestCase):
    def test_decode(self):
        receipt = {"logs": [
            _log(E.ORDER_CREATE, [_w(77), E.client_oid_bytes("abc"), _w(E.to_fixed18("88123")),
                                  _w(E.to_fixed18("0.0023")), _w(0), _w(6), _w(1), _w(0)]),
            _log(E.ORDER_CANCEL, [_w(77), E.client_oid_bytes("abc"), _w(0), _w(13004)]),
            _log(E.ORDER_ALL_CANCEL, [_w(20000), _w(1), _w(2), _w(0), _w(0), _w(0), _w(0), _w(1), _w(0)]),
            _log(E.CLOSE_ALL_POSITIONS_EVENT, [_w(160), _w(224), _w(288), _w(1), _w(0),
                                               _w(1), _w(91), _w(1), _w(20000), _w(1), _w(1)]),
            _log(E.ORDER_CREATE, [_w(1)] * 8, address="0x" + "99" * 20),  # other contract: ignored
        ]}
        events = E.decode_order_events(receipt)
        self.assertEqual([e.name for e in events], ["OrderCreate", "OrderCancel", "OrderAllCancel", "CloseAllPositions"])
        create = events[0]
        self.assertTrue(create.succeeded)
        self.assertEqual((create.order_id, create.client_oid, create.status), (77, "abc", "Cancelled"))
        self.assertEqual((create.price, create.qty), (Decimal("88123"), Decimal("0.0023")))
        self.assertFalse(events[1].succeeded)
        self.assertEqual(events[1].code, 13004)
        self.assertTrue(events[2].succeeded)
        self.assertEqual(events[3].order_ids, [91])


if __name__ == "__main__":
    unittest.main()
