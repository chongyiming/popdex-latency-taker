import json
import unittest

from popdex_taker.feeds import binance, popdex
from popdex_taker.feeds.models import BinanceQuote, PopdexBook, PopdexTrade

BINANCE_MSG = {
    "stream": "btcusdt@bookTicker",
    "data": {
        "e": "bookTicker", "u": 400900217, "E": 1766123456789, "T": 1766123456787, "s": "BTCUSDT",
        "b": "88000.10", "B": "3.512", "a": "88000.20", "A": "0.004", "ps": "BTCUSDT", "st": "TRADING",
    },
}

# shapes copied from the PopDEX docs (Order Book and Public Trades channels)
BOOK_MSG = {
    "data": {"a": [["99756.7", "23.9774"]], "b": [["99756.6", "0.0128"]], "ts": "1746698732562"},
    "arg": {"category": "Futures", "symbolId": "20000", "symbol": "BTCUSDT", "topic": "books1"},
    "action": "snapshot",
    "ts": "1746698732570",
    "blockNumber": "12345678",
}
TRADE_MSG = {
    "data": [
        {"price": "100000", "side": "Buy", "createdAt": "1736348770627", "size": "0.00118", "execId": "1260903622036942849"},
        {"price": "100001", "side": "Sell", "createdAt": "1736348770627", "size": "0.5", "execId": "1260903622036942850"},
    ],
    "arg": {"category": "Futures", "symbolId": "20000", "symbol": "BTCUSDT", "topic": "publicTrade"},
    "action": "update",
    "ts": "1740546523244",
    "blockNumber": "12345679",
}


class BinanceParserTest(unittest.TestCase):
    def test_combined_stream_message(self):
        q = binance.parse_message(json.dumps(BINANCE_MSG), recv_us=1766123456790123)
        self.assertEqual(q, BinanceQuote("BTCUSDT", "88000.10", "3.512", "88000.20", "0.004",
                                         1766123456787, 1766123456789, 400900217, 1766123456790123))

    def test_raw_stream_message_and_other_events(self):
        q = binance.parse_message(json.dumps(BINANCE_MSG["data"]), recv_us=1)
        self.assertEqual(q.symbol, "BTCUSDT")
        self.assertIsNone(binance.parse_message(json.dumps({"result": None, "id": 1}), recv_us=1))
        self.assertIsNone(binance.parse_message(json.dumps({"stream": "x", "data": {"e": "aggTrade"}}), recv_us=1))

    def test_record_round_trip(self):
        q = binance.parse_message(json.dumps(BINANCE_MSG), recv_us=5)
        self.assertEqual(BinanceQuote.from_record(json.loads(json.dumps(q.record()))), q)

    def test_stream_url_uses_the_public_path(self):
        url = binance.stream_url("wss://fstream.binance.com/public/stream", ["BTCUSDT", "ETHUSDT"])
        self.assertEqual(url, "wss://fstream.binance.com/public/stream?streams=btcusdt@bookTicker/ethusdt@bookTicker")


class PopdexParserTest(unittest.TestCase):
    def test_book(self):
        kind, book = popdex.parse_message(json.dumps(BOOK_MSG), recv_us=1746698732600000)
        self.assertEqual(kind, "book")
        self.assertEqual(book, PopdexBook("books1", "BTCUSDT", 12345678, 1746698732562, 1746698732570,
                                          [["99756.6", "0.0128"]], [["99756.7", "23.9774"]], 1746698732600000))
        self.assertEqual(PopdexBook.from_record(json.loads(json.dumps(book.record())), "books1"), book)

    def test_trades(self):
        kind, trades = popdex.parse_message(json.dumps(TRADE_MSG), recv_us=7)
        self.assertEqual(kind, "trades")
        self.assertEqual(len(trades), 2)
        self.assertEqual(trades[0], PopdexTrade("BTCUSDT", 12345679, 1740546523244, "1260903622036942849",
                                                "100000", "0.00118", "Buy", 1736348770627, 7))
        self.assertEqual(PopdexTrade.from_record(json.loads(json.dumps(trades[1].record()))), trades[1])

    def test_pong_ack_and_errors(self):
        self.assertEqual(popdex.parse_message("pong", 1), ("pong", None))
        ack = {"event": "subscribe", "arg": {"category": "Futures", "topic": "books1", "symbolId": "20000", "symbol": "BTCUSDT"}}
        kind, arg = popdex.parse_message(json.dumps(ack), 1)
        self.assertEqual((kind, arg["symbol"], arg["topic"]), ("ack", "BTCUSDT", "books1"))
        failed = {"event": "subscribe", "arg": {"topic": "books1", "symbol": "NOPE"}, "errCode": "10001", "msg": "bad symbol"}
        self.assertEqual(popdex.parse_message(json.dumps(failed), 1)[0], "error")
        self.assertEqual(popdex.parse_message(json.dumps({"event": "error", "msg": "x"}), 1)[0], "error")

    def test_missing_numbers_become_none(self):
        msg = dict(BOOK_MSG, blockNumber=None, ts="")
        kind, book = popdex.parse_message(json.dumps(msg), 1)
        self.assertEqual(kind, "book")
        self.assertIsNone(book.block)
        self.assertIsNone(book.push_ts)

    def test_subscribe_messages_stay_under_4096_bytes(self):
        symbols = [f"SYM{i:03d}USDT" for i in range(120)]
        topics = ["books1", "books5", "publicTrade"]
        messages = popdex.subscribe_messages(symbols, topics)
        self.assertGreater(len(messages), 1)
        args = []
        for text in messages:
            self.assertLessEqual(len(text.encode()), popdex.SUBSCRIBE_PAYLOAD_LIMIT)
            body = json.loads(text)
            self.assertEqual(body["op"], "subscribe")
            args.extend(body["args"])
        self.assertEqual(len(args), len(symbols) * len(topics))
        self.assertEqual(args[0], {"category": "Futures", "topic": "books1", "symbol": "SYM000USDT"})

    def test_one_small_subscribe_message(self):
        messages = popdex.subscribe_messages(["BTCUSDT"], ["books1"])
        self.assertEqual(json.loads(messages[0]),
                         {"op": "subscribe", "args": [{"category": "Futures", "topic": "books1", "symbol": "BTCUSDT"}]})


if __name__ == "__main__":
    unittest.main()
