"""The order check, kill, agent and wallet tools against the fake PopDEX (tests/fake_popdex.py).
Everything stays on 127.0.0.1; nothing reaches PopDEX."""

import asyncio
import contextlib
import io
import json
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from decimal import Decimal
from http.server import HTTPServer
from pathlib import Path
from threading import Thread

from popdex_taker.chain import encode as E
from popdex_taker.chain.client import Blocked, PopdexHttp, RateLimited, RpcError, rpc_sync
from popdex_taker.chain.orders import KILL_AT_ONCE, OrderSender, kill
from popdex_taker.chain.signer import AgentKey
from popdex_taker.config import apply_network, load_config
from popdex_taker.tools import trading
from popdex_taker.tools.order_check import run_check, smallest_qty
from popdex_taker.tools.wallet import ActionError, WalletAction, WalletSession, make_handler
from popdex_taker.symbols import parse_symbols
from tests.fake_popdex import SYMBOLS, FakePopdex

WALLET_KEY = "ac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"  # well-known test key

try:
    import coincurve  # signs as the agent and as the "wallet"; not installed on Python 3.14
except ImportError:
    coincurve = None


def quiet(func, *args, **kwargs):
    with contextlib.redirect_stdout(io.StringIO()) as out:
        result = func(*args, **kwargs)
    return result, out.getvalue()


@unittest.skipIf(coincurve is None, "coincurve is not installed")
class FakeExchangeCase(unittest.TestCase):
    main = None

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.key = AgentKey.generate()
        self.key.save(Path(self.tmp.name) / "agent_testnet.key")
        self.account = "0x" + "ab" * 20
        self.fake = FakePopdex(self.key.address, self.account, main=self.main).start()
        self.cfg = load_config(None)
        apply_network(self.cfg, "testnet")
        self.cfg.use_uvloop = False
        self.cfg.account.address = self.account
        self.cfg.account.agent_key_file = str(Path(self.tmp.name) / "agent_{network}.key")
        self.fake.point(self.cfg)

    def tearDown(self):
        self.fake.stop()
        self.tmp.cleanup()


class OrderCheckTest(FakeExchangeCase):
    def test_runs_through_and_ends_flat(self):
        code, out = quiet(asyncio.run, run_check(self.cfg, "BTCUSDT", yes=True, out_dir=self.tmp.name))
        self.assertEqual(code, 0, out)
        self.assertIn("全部通过", out)
        self.assertEqual(self.fake.position_mode, "OneWay")
        self.assertEqual(self.fake.leverage["BTCUSDT"], self.cfg.risk.leverage)
        kill = ["cancelAllOrders", "closeAllPositions"]
        self.assertEqual(self.fake.calls[:7], ["updatePositionMode", "updateLeverage", "noop"] + ["placeOrder"] * 4)
        self.assertEqual(sorted(self.fake.calls[7:9]), kill)  # the dust
        self.assertEqual(self.fake.calls[9], "placeOrder")
        self.assertEqual(sorted(self.fake.calls[10:]), kill)
        self.assertEqual(self.fake.positions.get("BTCUSDT", 0), 0)
        self.assertTrue(all(o["tif"] == E.IOC and o["stp"] == E.STP_CANCEL_TAKER for o in self.fake.placed))
        self.assertEqual([o["reduce_only"] for o in self.fake.placed], [False, False, True, True, False])
        self.assertEqual([o["qty"] for o in self.fake.placed[1:4]],  # bought, sold, the dust that was left
                         [Decimal("0.0003"), Decimal("0.0002"), Decimal("0.0001")])
        dust = next(row for row in out.splitlines() if row.startswith("OK   dust"))
        self.assertIn("低于最小金额 10）。只减仓卖出全部 → Rejected；回执：OrderCreate(succeeded=False, code=13005", dust)
        self.assertIn("没平掉。closeAll → 回执：", dust)
        self.assertIn("已平。live 能处理", dust)
        self.assertEqual(self.fake.subscribed_wallets, {self.account.lower()})
        reports = list(Path(self.tmp.name).glob("check_*.json"))
        self.assertEqual(len(reports), 1)
        report = json.loads(reports[0].read_text())
        self.assertEqual([s["name"] for s in report["steps"]],
                         ["agent", "flat", "prepare", "settings", "settings", "noop", "ioc-miss", "ioc-fill",
                          "close", "dust", "kill"])
        self.assertIn("final_push", report["steps"][7]["ms"])

    def test_dust_closed_by_the_reduce_only_order_needs_no_close_all(self):
        self.fake.takes_dust_orders = True
        code, out = quiet(asyncio.run, run_check(self.cfg, "BTCUSDT", yes=True, out_dir=self.tmp.name))
        self.assertEqual(code, 0, out)
        self.assertIn("只减仓卖出全部 → FullyFilled", out)
        self.assertEqual(self.fake.calls.count("closeAllPositions"), 1)  # the kill step

    def test_dust_that_nothing_closes_fails_the_check_and_is_sold_after_a_top_up(self):
        self.fake.closes_dust = False
        code, out = quiet(asyncio.run, run_check(self.cfg, "BTCUSDT", yes=True, out_dir=self.tmp.name))
        self.assertEqual(code, 1, out)
        dust = next(row for row in out.splitlines() if row.startswith("FAIL dust"))
        self.assertIn("先别开 live", dust)
        self.assertEqual([(o["side"], o["qty"], o["reduce_only"]) for o in self.fake.placed[-2:]],
                         [("Buy", Decimal("0.0002"), False), ("Sell", Decimal("0.0003"), True)])
        self.assertEqual(self.fake.positions["BTCUSDT"], 0)

    def test_stops_before_any_order_when_not_flat(self):
        self.fake.positions["BTCUSDT"] = Decimal("0.01")
        code, out = quiet(asyncio.run, run_check(self.cfg, "BTCUSDT", yes=True, out_dir=self.tmp.name))
        self.assertEqual(code, 1)
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.fake.positions["BTCUSDT"], Decimal("0.01"))  # untouched: kill is the user's call

    def test_stops_when_agent_is_for_another_account(self):
        self.cfg.account.address = "0x" + "cd" * 20
        code, out = quiet(asyncio.run, run_check(self.cfg, "BTCUSDT", yes=True, out_dir=self.tmp.name))
        self.assertEqual(code, 1)
        self.assertIn("代理授权给的是", out)
        self.assertEqual(self.fake.calls, [])


class KillTest(FakeExchangeCase):
    def test_closes_positions(self):
        self.fake.positions["BTCUSDT"] = Decimal("-0.02")
        code, out = quiet(asyncio.run, trading.run_kill(self.cfg, ["BTCUSDT", "ETHUSDT"], False))
        self.assertEqual(code, 0, out)
        self.assertEqual(self.fake.positions["BTCUSDT"], 0)
        self.assertEqual(sorted(self.fake.calls), ["cancelAllOrders"] * 2 + ["closeAllPositions"] * 2)

    def test_many_symbols_go_a_few_at_a_time_in_order(self):
        class Sender:
            def __init__(self):
                self.calls, self.open, self.most = [], 0, 0

            async def call(self, name, symbol_id):
                self.calls.append((name, symbol_id))
                self.open += 1
                self.most = max(self.most, self.open)
                await asyncio.sleep(0.001)
                self.open -= 1
                if symbol_id == 2:
                    raise RuntimeError("refused")  # one that fails does not hold up the others
                return symbol_id

            def cancel_all(self, symbol_id):
                return self.call("cancelAllOrders", symbol_id)

            def close_all(self, symbol_id):
                return self.call("closeAllPositions", symbol_id)

        sender = Sender()
        results = asyncio.run(kill(sender, list(range(10))))
        self.assertEqual(sender.most, 2 * KILL_AT_ONCE)
        self.assertEqual([i for name, i in sender.calls if name == "closeAllPositions"], list(range(10)))
        self.assertEqual([(name, i) for name, i, _ in results], sender.calls)
        self.assertEqual([i for _, i, r in results if isinstance(r, Exception)], [2, 2])

    def test_all_symbols_uses_symbol_zero(self):
        self.fake.positions["ETHUSDT"] = Decimal("0.5")
        code, _ = quiet(asyncio.run, trading.run_kill(self.cfg, [], True))
        self.assertEqual(code, 0)
        self.assertEqual(self.fake.positions["ETHUSDT"], 0)
        self.assertEqual(sorted(self.fake.calls), ["cancelAllOrders", "closeAllPositions"])


class AgentToolTest(FakeExchangeCase):
    def test_status(self):
        code, out = quiet(trading.agent_status, self.cfg)
        self.assertEqual(code, 0, out)
        self.assertIn("可以交易", out)

    def test_new_refuses_to_overwrite(self):
        with self.assertRaises(trading.ToolError):
            trading.agent_new(self.cfg)

    def test_problems(self):
        now = int(time.time() * 1000)
        ok = {"exists": True, "delegator": self.account, "expiresAt": str(now + 10_000), "isExpired": False}
        self.assertIsNone(trading.agent_problem(self.cfg, ok, now))
        self.assertIn("过期", trading.agent_problem(self.cfg, dict(ok, expiresAt=str(now - 1)), now))
        self.assertIn("没有授权", trading.agent_problem(self.cfg, dict(ok, exists=False), now))
        self.assertIn("授权给的是", trading.agent_problem(self.cfg, dict(ok, delegator="0x" + "11" * 20), now))
        self.assertIsNone(trading.agent_problem(self.cfg, dict(ok, expiresAt="0"), now))  # 0 = never expires


class HttpLimitsTest(FakeExchangeCase):
    def test_429_pauses_and_403_stops(self):
        async def go():
            async with PopdexHttp(self.cfg.endpoints.popdex_rest, self.cfg.endpoints.popdex_rpc) as http:
                self.assertEqual((await http.rest("/api/v1/account/x/overview"))["accountEquity"], "100.00")
                self.assertEqual(http.limits.weight_used, 17)
                result = await http.send_raw(b"\x01\x02")  # garbage: a business error, not an exception
                self.assertFalse(result.ok)
                self.assertEqual(http.limits.write_quota, 49000)
                self.fake.status_override["/api/v1/account"] = 429
                with self.assertRaises(RateLimited):
                    await http.rest("/api/v1/account/x/overview")
                self.fake.status_override.clear()
                with self.assertRaises(RateLimited):  # still paused: nothing is sent
                    await http.rest("/api/v1/account/x/overview")
                http.pause_until = 0
                self.fake.status_override["/api/v1/account"] = 403
                with self.assertRaises(Blocked):
                    await http.rest("/api/v1/account/x/overview")
                self.fake.status_override.clear()
                with self.assertRaises(Blocked):
                    await http.rest("/api/v1/account/x/overview")

        asyncio.run(go())

    def test_lost_answer_is_uncertain_not_an_error(self):
        async def go():
            async with PopdexHttp(self.cfg.endpoints.popdex_rest, self.cfg.endpoints.popdex_rpc) as http:
                sender = OrderSender(http, self.key, self.account, self.fake.chain_id)
                self.fake.rpc_broken = True
                result = await sender.noop()
                self.assertFalse(result.ok)
                self.assertTrue(result.uncertain)
                self.assertTrue(result.tx_hash.startswith("0x"))  # computed locally, for lookups
                self.fake.rpc_broken = False
                result = await sender.noop()
                self.assertTrue(result.ok and not result.uncertain)
                self.assertGreater(result.nonce, 0)

        asyncio.run(go())


class WalletTest(FakeExchangeCase):
    main = "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266"  # address of WALLET_KEY

    def sign(self, digest: bytes, key_hex: str = WALLET_KEY) -> str:
        sig = AgentKey(bytes.fromhex(key_hex))._key.sign_recoverable(digest, hasher=None)
        return "0x" + (sig[:64] + bytes([sig[64] + 27])).hex()

    def test_approve_agent_flow(self):
        new_agent = AgentKey.generate().address
        session = WalletSession(self.cfg, WalletAction(self.cfg, "approve-agent", agent=new_agent, days=7))
        prepared = session.prepare(self.main, 1)
        self.assertEqual(prepared["typedData"]["domain"]["chainId"], 1)
        self.assertEqual(prepared["typedData"]["message"]["targetChainId"], 34952)
        result = session.submit(self.sign(session.pending.digest))
        self.assertTrue(result["ok"], result)
        info = self.fake.agents[new_agent.lower()]
        self.assertEqual(info["delegator"], self.main)
        expires = int(info["expiresAt"]) - int(time.time() * 1000)
        self.assertAlmostEqual(expires / 86_400_000, 7, places=2)
        self.assertTrue(session.finished.is_set())

    def test_rejects_a_signature_from_another_wallet(self):
        session = WalletSession(self.cfg, WalletAction(self.cfg, "approve-agent", agent=AgentKey.generate().address))
        session.prepare(self.main, 1)
        with self.assertRaises(ActionError):
            session.submit(self.sign(session.pending.digest, "11" * 32))
        self.assertEqual(self.fake.calls, [])

    def test_stops_before_signing_when_the_wallet_has_no_account(self):
        session = WalletSession(self.cfg, WalletAction(self.cfg, "create-subaccount"))
        with self.assertRaises(ActionError) as ctx:
            session.prepare("0x" + "33" * 20, 1)
        self.assertIn("还没有账户", str(ctx.exception))
        self.assertIn("testnet-app.popdex.xyz", str(ctx.exception))
        self.assertIsNone(session.pending)
        self.assertEqual(self.fake.calls, [])

    def test_account_check_that_cannot_run_does_not_block(self):
        self.fake.eth_call_broken = True
        session = WalletSession(self.cfg, WalletAction(self.cfg, "create-subaccount"))
        session.prepare(self.main, 1)
        self.assertIsNotNone(session.pending)

    def test_core_account_error_after_signing_is_explained(self):
        session = WalletSession(self.cfg, WalletAction(self.cfg, "create-subaccount"))
        session.prepare(self.main, 1)
        self.fake.main = "0x" + "44" * 20  # the node no longer knows the signer
        with self.assertRaises(ActionError) as ctx:
            session.submit(self.sign(session.pending.digest))
        self.assertIn("还没有账户", str(ctx.exception))
        self.assertIn("什么都没有执行", str(ctx.exception))

    def test_refuses_to_approve_twice_and_checks_subaccounts(self):
        action = WalletAction(self.cfg, "approve-agent", agent=self.key.address)
        with self.assertRaises(ActionError):
            action.prepare(self.main)  # the fake already has this agent
        action = WalletAction(self.cfg, "approve-agent", agent=AgentKey.generate().address, account="0x" + "77" * 20)
        with self.assertRaises(ActionError):
            action.prepare(self.main)  # not a sub-account of this wallet

    def test_transfer_amount_rules(self):
        self.fake.subaccounts.append("0x" + "77" * 20)
        with self.assertRaises(ActionError):
            WalletAction(self.cfg, "to-subaccount", sub="0x" + "77" * 20, amount="-1")
        action = WalletAction(self.cfg, "to-subaccount", sub="0x" + "77" * 20, amount="12.5")
        prepared = action.prepare(self.main)
        self.assertEqual(prepared.to, E.TOKEN_CONTRACT)
        self.assertEqual(int.from_bytes(prepared.data[-32:], "big"), 12_500_000)
        with self.assertRaises(ActionError):
            WalletAction(self.cfg, "to-subaccount", sub="0x" + "77" * 20, amount="0.0000001").prepare(self.main)

    def send_like_a_wallet(self, tx: dict) -> str:
        """What the wallet does with eth_sendTransaction: sign a normal transaction and send it."""
        raw, _ = AgentKey(bytes.fromhex(WALLET_KEY)).sign_legacy(
            chain_id=int(tx["chainId"], 16), nonce=int(tx["nonce"], 16), gas_price=0, gas=int(tx["gas"], 16),
            to=tx["to"], data=bytes.fromhex(tx["data"][2:]), value=int(tx["value"], 16))
        return rpc_sync(self.cfg.endpoints.popdex_rpc, "eth_sendRawTransaction", ["0x" + raw.hex()])

    def test_transfer_as_a_normal_transaction(self):
        sub = "0x" + "77" * 20
        self.fake.subaccounts.append(sub)
        session = WalletSession(self.cfg, WalletAction(self.cfg, "to-subaccount", sub=sub, amount="170"))
        plain = session.prepare(self.main, 1)["plain"]
        self.assertEqual(plain["chain"]["chainId"], hex(34952))
        self.assertEqual(plain["chain"]["rpcUrls"], [self.cfg.endpoints.popdex_rpc])
        self.assertEqual((plain["tx"]["from"], plain["tx"]["to"], plain["tx"]["value"]), (self.main, E.TOKEN_CONTRACT, "0x0"))
        with self.assertRaises(ActionError):
            session.sent("0x12")  # not a transaction hash
        result = session.sent(self.send_like_a_wallet(plain["tx"]))
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.fake.transfers, [(E.ZERO_ADDRESS, sub, 170_000_000)])
        self.assertTrue(session.finished.is_set())

    def test_money_is_never_sent_twice(self):
        sub = "0x" + "77" * 20
        self.fake.subaccounts.append(sub)
        session = WalletSession(self.cfg, WalletAction(self.cfg, "to-subaccount", sub=sub, amount="170"))
        plain = session.prepare(self.main, 1)["plain"]
        session.prepare(self.main, 34952)  # asking again before anything was sent is fine
        digest = session.pending.digest
        self.send_like_a_wallet(plain["tx"])  # it went out, but the wallet reported an error to the page
        with self.assertRaises(ActionError) as ctx:
            session.prepare(self.main, 34952)
        self.assertIn("不再发第二次", str(ctx.exception))
        with self.assertRaises(RpcError):
            self.send_like_a_wallet(plain["tx"])  # the same nonce again
        with self.assertRaises(ActionError):
            session.submit(self.sign(digest))  # the signature button after that
        self.assertEqual(len(self.fake.transfers), 1)

    def test_page_needs_the_token_and_local_host(self):
        session = WalletSession(self.cfg, WalletAction(self.cfg, "revoke-agent", agent=self.key.address))
        server = HTTPServer(("127.0.0.1", 0), make_handler(session, 0))
        port = server.server_address[1]
        server.RequestHandlerClass = make_handler(session, port)
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            base = f"http://127.0.0.1:{port}/"
            with self.assertRaises(urllib.error.HTTPError):
                urllib.request.urlopen(base + "?t=wrong", timeout=5)
            page = urllib.request.urlopen(f"{base}?t={session.token}", timeout=5).read().decode()
            self.assertIn("撤销代理密钥", page)
            request = urllib.request.Request(f"{base}?t={session.token}", headers={"Host": f"evil.example:{port}"})
            with self.assertRaises(urllib.error.HTTPError):
                urllib.request.urlopen(request, timeout=5)
            request = urllib.request.Request(f"{base}api/prepare?t={session.token}", method="POST",
                                             data=json.dumps({"address": self.main, "chainId": 1}).encode(),
                                             headers={"Content-Type": "application/json"})
            answer = json.loads(urllib.request.urlopen(request, timeout=5).read())
            self.assertIn("撤销代理", answer["lines"][0])
        finally:
            server.shutdown()
            server.server_close()


class SizesTest(unittest.TestCase):
    def test_smallest_qty(self):
        specs = parse_symbols({"code": "200", "data": list(SYMBOLS.values())})
        self.assertEqual(smallest_qty(specs["BTCUSDT"], Decimal("88010")), Decimal("0.0002"))
        self.assertEqual(smallest_qty(specs["ETHUSDT"], Decimal("3000")), Decimal("0.004"))



class EnvelopeCodeTest(unittest.TestCase):
    def test_rate_limit_codes_in_the_body(self):
        from popdex_taker.chain.client import RestError, _rest_data

        self.assertEqual(_rest_data({"code": "200", "data": [1]}), [1])
        with self.assertRaises(RateLimited):
            _rest_data({"code": "50009", "msg": "too many"})
        with self.assertRaises(Blocked):
            _rest_data({"code": "50010", "msg": "blocked"})
        with self.assertRaises(RestError):
            _rest_data({"code": "10001", "msg": "bad"})


if __name__ == "__main__":
    unittest.main()
