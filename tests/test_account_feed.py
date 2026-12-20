"""Account pushes (order, fill, position) and the account subscription, in the shape of the
PopDEX docs' WebSocket examples."""

import json
import unittest
from decimal import Decimal

from popdex_taker.config import Config
from popdex_taker.feeds import popdex

WALLET = "0x1234567890abcdef1234567890abcdef12345678"

ORDER_PUSH = {
    "action": "snapshot",
    "arg": {"walletId": WALLET, "topic": "order"},
    "data": [{
        "walletId": WALLET, "orderId": "1234567890123456789", "clientOid": "t20000x1797782400123-7",
        "symbol": "BTCUSDT", "symbolId": "20000", "status": "PartiallyFilledCancelled", "cancelReason": "IOC",
        "side": "Buy", "price": "50000.5", "avgDealPrice": "50001.2", "qty": "1.5", "filledQty": "1.0",
        "reduceOnly": False, "stpMode": "CancelTaker", "timeInForce": "IOC",
        "feeDetail": [{"feeTokenId": "1", "feeToken": "USDT", "fee": "0.016"}],
        "createdBlock": "12345678",
    }],
    "ts": "1740546523244",
    "blockNumber": "12345679",
}
FILL_PUSH = {
    "data": [{"execId": "99", "orderId": "1", "clientOid": "x", "symbol": "ETHUSDT", "side": "Sell",
              "execPrice": "3000.1", "execQty": "0.2", "execValue": "600.02", "tradeScope": "Maker",
              "feeDetail": [{"fee": "-0.006"}], "execPnl": "1.5", "updatedAt": "1740546523000"}],
    "arg": {"walletId": WALLET, "topic": "fill"}, "action": "snapshot", "ts": "1740546523244", "blockNumber": "5",
}
POSITION_PUSH = {
    "data": [{"symbol": "BTCUSDT", "holdQty": "0.5", "positionSide": "Short", "avgOpenPrice": "100001",
              "unPnl": "-3"}],
    "arg": {"walletId": WALLET, "topic": "position"}, "action": "snapshot", "ts": "1740546523244",
    "blockNumber": "6",
}


class AccountPushTest(unittest.TestCase):
    def test_order(self):
        kind, rows = popdex.parse_message(json.dumps(ORDER_PUSH), recv_us=7)
        self.assertEqual(kind, "order")
        order = rows[0]
        self.assertEqual(order.client_oid, "t20000x1797782400123-7")
        self.assertEqual((order.filled_qty, order.avg_price, order.fee), ("1.0", "50001.2", "0.016"))
        self.assertEqual((order.block, order.push_ts, order.created_block), (12345679, 1740546523244, 12345678))
        self.assertTrue(order.is_final)
        self.assertEqual(order.cancel_reason, "IOC")

    def test_fill_and_position(self):
        kind, rows = popdex.parse_message(json.dumps(FILL_PUSH), recv_us=1)
        self.assertEqual(kind, "fill")
        self.assertEqual((rows[0].price, rows[0].qty, rows[0].fee, rows[0].scope), ("3000.1", "0.2", "-0.006", "Maker"))
        kind, rows = popdex.parse_message(json.dumps(POSITION_PUSH), recv_us=1)
        self.assertEqual(kind, "position")
        self.assertEqual(rows[0].signed_qty, Decimal("-0.5"))
        self.assertEqual(rows[0].action, "snapshot")

    def test_fee_details_add_up(self):
        msg = dict(FILL_PUSH, data=[dict(FILL_PUSH["data"][0], feeDetail=[{"fee": "0.01"}, {"fee": "0.02"}])])
        self.assertEqual(Decimal(popdex.parse_message(json.dumps(msg), 1)[1][0].fee), Decimal("0.03"))
        msg = dict(FILL_PUSH, data=[dict(FILL_PUSH["data"][0], feeDetail=[{"fee": None}])])
        self.assertIsNone(popdex.parse_message(json.dumps(msg), 1)[1][0].fee)

    def test_subscribe_and_acks(self):
        sub = json.loads(popdex.account_subscribe_message(WALLET, ["order", "fill"]))
        self.assertEqual(sub, {"op": "subscribe", "args": [{"walletId": WALLET, "topic": "order"},
                                                         {"walletId": WALLET, "topic": "fill"}]})
        self.assertEqual(popdex.ack_key({"walletId": WALLET.upper().replace("0X", "0x"), "topic": "order"}),
                         ("order", WALLET.lower()))
        self.assertEqual(popdex.ack_key({"symbol": "BTCUSDT", "topic": "books1", "category": "Futures"}),
                         ("books1", "BTCUSDT"))

    def test_feed_marks_itself_subscribed_after_all_acks(self):
        got = []
        feed = popdex.PopdexPublicFeed(Config(), ["BTCUSDT"], ["books1"], wallet=WALLET,
                                       account_topics=["order", "position"], on_account=lambda k, r: got.append(k),
                                       app_ping_interval_s=0.5)
        self.assertEqual(feed.ws.app_ping_interval_s, 0.5)

        class FakeSocket:
            def __init__(self):
                self.sent = []

            async def send(self, text):
                self.sent.append(text)

        import asyncio
        socket = FakeSocket()
        asyncio.run(feed._on_open(socket))
        self.assertEqual(len(socket.sent), 2)
        for arg in ({"category": "Futures", "topic": "books1", "symbol": "BTCUSDT"},
                    {"walletId": WALLET, "topic": "order"}):
            feed._on_message(json.dumps({"event": "subscribe", "arg": arg}), 1)
        self.assertFalse(feed.subscribed)
        feed._on_message(json.dumps({"event": "subscribe", "arg": {"walletId": WALLET, "topic": "position"}}), 1)
        self.assertTrue(feed.subscribed)
        feed._on_message(json.dumps(POSITION_PUSH), 2)
        self.assertEqual(got, ["position"])


if __name__ == "__main__":
    unittest.main()
