"""A small fake PopDEX for tests: REST, JSON-RPC and the WebSocket account channels, on
127.0.0.1 only, in its own thread. It checks every signature, matches IOC limit orders
against one fixed book, and pushes order, fill and position updates in the shape the
PopDEX docs show. It is only as faithful as our reading of the docs: good for catching
bugs in our code, not a proof that PopDEX behaves the same.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import threading
import time
from collections import Counter
from decimal import Decimal

from aiohttp import WSMsgType, web

from popdex_taker.chain import encode as E
from popdex_taker.chain import signer as G

SYMBOLS = {
    "BTCUSDT": {"symbol": "BTCUSDT", "symbolId": "20000", "status": "Trading", "tickSize": "1", "lotSize": "0.0001",
                "minQty": "0.0001", "minNotional": "10", "maxNotional": "5000000", "defaultLeverage": "20"},
    "ETHUSDT": {"symbol": "ETHUSDT", "symbolId": "20001", "status": "Trading", "tickSize": "0.1", "lotSize": "0.001",
                "minQty": "0.001", "minNotional": "10", "maxNotional": "5000000", "defaultLeverage": "20"},
}
BY_ID = {int(v["symbolId"]): k for k, v in SYMBOLS.items()}


def rlp_decode(data: bytes):
    def item(pos: int):
        b = data[pos]
        if b < 0x80:
            return data[pos:pos + 1], pos + 1
        if b < 0xB8:
            n = b - 0x80
            return data[pos + 1:pos + 1 + n], pos + 1 + n
        if b < 0xC0:
            ln = b - 0xB7
            n = int.from_bytes(data[pos + 1:pos + 1 + ln], "big")
            start = pos + 1 + ln
            return data[start:start + n], start + n
        if b < 0xF8:
            n, start = b - 0xC0, pos + 1
        else:
            ln = b - 0xF7
            n = int.from_bytes(data[pos + 1:pos + 1 + ln], "big")
            start = pos + 1 + ln
        out, p = [], start
        while p < start + n:
            value, p = item(p)
            out.append(value)
        return out, start + n

    value, end = item(0)
    assert end == len(data), "trailing bytes"
    return value


def _int(b: bytes) -> int:
    return int.from_bytes(b, "big")


def _word(value: int) -> bytes:
    return value.to_bytes(32, "big", signed=value < 0)


def _oid_word(oid: str) -> bytes:
    """clientOid in an event; closeAllPositions orders have none."""
    return E.client_oid_bytes(oid) if oid else b"\0" * 32


def _addr_word(address: str) -> bytes:
    return b"\0" * 12 + bytes.fromhex(address[2:])


class FakePopdex:
    def __init__(self, agent: str, account: str, main: str | None = None, chain_id: int = 34952,
                 bid: str = "88000", ask: str = "88010") -> None:
        self.agent = agent
        self.account = account
        self.main = main or account
        self.chain_id = chain_id
        self.bid, self.ask = Decimal(bid), Decimal(ask)
        self.books: dict[str, dict[str, list[list[Decimal]]]] = {}  # set_book(): IOCs walk these levels
        self.book_subs: list[tuple[web.WebSocketResponse, str]] = []  # (socket, symbol) on books5
        self.equity = Decimal("100.00")  # the USDT equity (balance + unrealized PnL)
        self.usdt_rate = Decimal("1")  # the USD price of USDT: accountEquity = equity × usdt_rate
        self.positions: dict[str, Decimal] = {}
        self.position_mode = "Hedge"
        self.leverage = {"BTCUSDT": 20, "ETHUSDT": 20}
        self.agents: dict[str, dict] = {agent.lower(): {"delegator": account, "expiresAt": str(int(time.time() * 1000) + 86_400_000)}}
        self.subaccounts: list[str] = []
        self.transfers: list[tuple[str, str, int]] = []  # internalTransfer calls: (from, to, units)
        self.calls: list[str] = []  # names of the calls received, in order
        self.rpc_methods: Counter = Counter()  # JSON-RPC methods received
        self.gas_limits: dict[str, set[int]] = {}  # call name -> gas limits seen (agent transactions)
        self.gas_prices: dict[str, set[int]] = {}  # call name -> gas prices seen (agent transactions)
        self.max_gas_price: int | None = None  # tests: refuse transactions that write more
        self.rest_paths: Counter = Counter()  # REST paths received (the account ones)
        self.cold_after_s: float | None = None  # tests: a send after this long without one waits cold_delay_s
        self.cold_delay_s = 0.0
        self.last_send = 0.0
        self.placed: list[dict] = []
        self.receipts: dict[str, dict] = {}
        self.main_nonce = 0
        self.block = 1000
        self.block_ts: dict[int, int] = {}  # block -> time it was made, ms
        self.order_ids = itertools.count(1)
        self.exec_ids = itertools.count(1)
        self.sockets: list[web.WebSocketResponse] = []
        self.subscribed_wallets: set[str] = set()
        self.status_override: dict[str, int] = {}  # path prefix -> HTTP status (429, 403 tests)
        self.rpc_broken = False  # answer RPC calls with a 502 page (a lost answer)
        self.eth_call_broken = False  # eth_call answers with an error
        self.takes_dust_orders = False  # reduce-only orders under 10 USDT: mainnet rejects them on chain (13005)
        self.closes_dust = True  # does closeAllPositions close a position worth less than 10 USDT?
        self._loop: asyncio.AbstractEventLoop | None = None
        self._runner: web.AppRunner | None = None
        self._thread: threading.Thread | None = None
        self.port = 0

    # ---- lifecycle (own thread, own event loop) ----

    def start(self) -> FakePopdex:
        ready = threading.Event()

        def main() -> None:
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)
            self._loop.run_until_complete(self._start())
            ready.set()
            self._loop.run_forever()

        self._thread = threading.Thread(target=main, daemon=True)
        self._thread.start()
        ready.wait(10)
        return self

    def stop(self) -> None:
        async def shutdown() -> None:
            for ws in list(self.sockets):
                await ws.close()
            await self._runner.cleanup()

        asyncio.run_coroutine_threadsafe(shutdown(), self._loop).result(10)
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(10)
        self._loop.close()

    async def _start(self) -> None:
        app = web.Application()
        app.router.add_get("/api/v1/config/symbols", self.h_symbols)
        app.router.add_get("/api/v1/config/tokens", self.h_tokens)
        app.router.add_get("/api/v1/market/tickers", self.h_tickers)
        app.router.add_get("/api/v1/time", self.h_time)
        app.router.add_get("/api/v1/account/{w}/agents/{a}", self.h_agent)
        app.router.add_get("/api/v1/account/{w}/subaccounts", self.h_subaccounts)
        app.router.add_get("/api/v1/account/{w}/positions", self.h_positions)
        app.router.add_get("/api/v1/account/{w}/orders", self.h_orders)
        app.router.add_get("/api/v1/account/{w}/overview", self.h_overview)
        app.router.add_get("/api/v1/account/{w}/settings/position-mode", self.h_mode)
        app.router.add_get("/api/v1/account/{w}/settings/futures-leverage", self.h_leverage)
        app.router.add_post("/api/v1/web3/rpc", self.h_rpc)
        app.router.add_get("/v1/ws/public", self.h_ws)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]

    @property
    def rest_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def rpc_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/api/v1/web3/rpc"

    @property
    def ws_url(self) -> str:
        return f"ws://127.0.0.1:{self.port}/v1/ws/public"

    def point(self, cfg) -> None:
        cfg.endpoints.popdex_rest = self.rest_url
        cfg.endpoints.popdex_rpc = self.rpc_url
        cfg.endpoints.popdex_ws = self.ws_url
        cfg.endpoints.popdex_chain_id = self.chain_id

    # ---- REST ----

    def _ok(self, request: web.Request, data) -> web.Response:
        self.rest_paths[request.path] += 1
        for prefix, status in self.status_override.items():
            if request.path.startswith(prefix):
                return web.json_response({"code": str(status), "msg": "blocked"}, status=status,
                                         headers={"Retry-After": "2"})
        return web.json_response({"code": "200", "msg": "success", "data": data},
                                 headers={"X-RateLimit-Weight-Used": "17"})

    async def h_symbols(self, request):
        return web.json_response({"code": "200", "msg": "success", "data": list(SYMBOLS.values())})

    async def h_tokens(self, request):
        return self._ok(request, [{"token": "USDT", "tokenAddress": "0x" + "12" * 20, "qtyDecimals": "6"}])

    async def h_time(self, request):
        now = int(time.time() * 1000)
        return self._ok(request, {"blockNumber": self.block, "blockTs": self.block_ts.get(self.block, now),
                                  "systemTs": now})

    async def h_tickers(self, request):
        sym = request.query.get("symbol", "BTCUSDT")
        return self._ok(request, [{"symbol": sym, "bid1Price": str(self.bid), "ask1Price": str(self.ask)}])

    async def h_agent(self, request):
        info = self.agents.get(request.match_info["a"].lower())
        if info is None:
            return self._ok(request, {"exists": False, "expiresAt": "0", "delegator": E.ZERO_ADDRESS,
                                      "isExpired": False})
        return self._ok(request, {"exists": True, "expiresAt": info["expiresAt"], "delegator": info["delegator"],
                                  "name": info.get("name", "test"), "isGlobal": False, "agentType": "0",
                                  "isExpired": False})

    async def h_subaccounts(self, request):
        return self._ok(request, list(self.subaccounts))

    async def h_positions(self, request):
        rows = [{"symbol": s, "symbolId": SYMBOLS[s]["symbolId"], "holdQty": str(abs(q)),
                 "positionSide": "Long" if q > 0 else "Short", "positionMode": "OneWay"}
                for s, q in self.positions.items() if q != 0]
        return self._ok(request, rows)

    async def h_orders(self, request):
        return self._ok(request, [])

    async def h_overview(self, request):
        usd = (self.equity * self.usdt_rate).quantize(Decimal("0.01"))
        return self._ok(request, {"accountEquity": str(usd), "availableMargin": "90.00", "balances": [
            {"token": "USDT", "tokenId": "1", "equity": str(self.equity), "balance": str(self.equity),
             "usdValue": str(self.equity * self.usdt_rate), "usdExchangeRate": str(self.usdt_rate)}]})

    async def h_mode(self, request):
        return self._ok(request, {"positionMode": self.position_mode})

    async def h_leverage(self, request):
        sym = request.query.get("symbol", "BTCUSDT")
        return self._ok(request, [{"symbol": sym, "symbolId": SYMBOLS[sym]["symbolId"], "leverage": str(self.leverage[sym])}])

    # ---- WebSocket ----

    async def h_ws(self, request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.sockets.append(ws)
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            if msg.data == "ping":
                await ws.send_str("pong")
                continue
            payload = json.loads(msg.data)
            for arg in payload.get("args", []):
                if "walletId" in arg:
                    self.subscribed_wallets.add(arg["walletId"].lower())
                await ws.send_str(json.dumps({"event": "subscribe", "arg": arg}))
                if arg.get("topic") == "books5" and arg.get("symbol"):
                    self.book_subs.append((ws, arg["symbol"]))
                    if arg["symbol"] in self.books:
                        await ws.send_str(self.book_message(arg["symbol"]))
        self.sockets.remove(ws)
        self.book_subs = [(w, sym) for w, sym in self.book_subs if w is not ws]
        return ws

    # ---- books (books5 snapshots, pushed on every change) ----

    def set_book(self, symbol: str, bids: list, asks: list) -> None:
        """From the test thread: replace the book and push it to books5 subscribers."""
        book = {"bids": [[Decimal(str(p)), Decimal(str(q))] for p, q in bids],
                "asks": [[Decimal(str(p)), Decimal(str(q))] for p, q in asks]}

        async def apply() -> None:
            self.books[symbol] = book
            await self.push_book(symbol)

        asyncio.run_coroutine_threadsafe(apply(), self._loop).result(5)

    def book_message(self, symbol: str) -> str:
        book = self.books[symbol]
        now_ms = int(time.time() * 1000)
        return json.dumps({"action": "snapshot", "arg": {"category": "Futures", "topic": "books5", "symbol": symbol},
                           "data": {"b": [[str(p), str(q)] for p, q in book["bids"][:5]],
                                    "a": [[str(p), str(q)] for p, q in book["asks"][:5]], "ts": str(now_ms)},
                           "ts": str(now_ms), "blockNumber": str(self.block)})

    async def push_book(self, symbol: str) -> None:
        self.block += 1
        text = self.book_message(symbol)
        for ws, sym in list(self.book_subs):
            if sym == symbol and not ws.closed:
                await ws.send_str(text)

    def best(self, symbol: str, side: str) -> Decimal:
        """The price a market order of this side gets: the book's best level, else the fixed bid/ask."""
        book = self.books.get(symbol)
        levels = (book["asks"] if side == "Buy" else book["bids"]) if book else None
        if levels:
            return levels[0][0]
        return self.ask if side == "Buy" else self.bid

    async def push(self, topic: str, rows: list[dict]) -> None:
        msg = json.dumps({"action": "update", "arg": {"walletId": self.account, "topic": topic},
                          "data": rows, "ts": str(int(time.time() * 1000)), "blockNumber": str(self.block)})
        for ws in list(self.sockets):
            await ws.send_str(msg)

    # ---- RPC ----

    async def h_rpc(self, request):
        if self.rpc_broken:
            return web.Response(status=502, text="<html>bad gateway</html>")
        body = await request.json()
        method, params = body.get("method"), body.get("params") or []
        self.rpc_methods[method] += 1
        result, error = None, None
        if method == "eth_chainId":
            result = hex(self.chain_id)
        elif method == "eth_blockNumber":
            result = hex(self.block)
        elif method == "eth_gasPrice":
            result = "0x0"
        elif method == "eth_estimateGas":
            result = hex(90_000)
        elif method == "eth_getTransactionCount":
            result = hex(self.main_nonce)
        elif method == "eth_getTransactionReceipt":
            result = self.receipts.get(params[0])
        elif method == "eth_call":
            data = bytes.fromhex(params[0]["data"][2:])
            if data[:4] == E.selector(E.GET_ACCOUNT_INFO) and not self.eth_call_broken:
                who = ("0x" + data[16:36].hex()).lower()
                known = {a.lower() for a in (self.main, self.account, *self.subaccounts)} | set(self.agents)
                result = "0x" + (_word(1 if who in known else 0) + b"\0" * 32 * 7).hex()
            else:
                error = {"code": -32000, "message": "execution reverted"}
        elif method == "core_getTransactionFailure":
            result = {"message": "fake failure"}
        elif method == "eth_sendRawTransaction":
            now = time.monotonic()
            if self.cold_after_s is not None and now - self.last_send > self.cold_after_s:
                await asyncio.sleep(self.cold_delay_s)  # a send after a quiet spell is slow
            self.last_send = time.monotonic()
            try:
                result = await self.handle_raw(bytes.fromhex(params[0][2:]))
            except (ValueError, AssertionError, IndexError) as exc:
                error = {"code": -32000, "message": str(exc) or "invalid transaction"}
        else:
            error = {"code": -32601, "message": f"unknown method {method}"}
        out = {"jsonrpc": "2.0", "id": body.get("id")}
        out.update({"error": error} if error else {"result": result})
        return web.json_response(out, headers={"X-RateLimit-WriteQuota": "49000", "X-RateLimit-CancelQuota": "9000"})

    async def handle_raw(self, raw: bytes) -> str:
        tx_hash = "0x" + E.keccak256(raw).hex()
        if raw[:1] == b"\x7f":
            chain, sig_chain, nonce, gas_limit, to, data, y, r, s = rlp_decode(raw[1:])
            assert _int(chain) == self.chain_id
            digest = G.user_action_digest(signature_chain_id=_int(sig_chain), target_chain_id=_int(chain),
                                          to="0x" + to.hex(), nonce=_int(nonce), data=data, gas_limit=_int(gas_limit))
            sender = G.recover_signer(digest, r.rjust(32, b"\0") + s.rjust(32, b"\0") + bytes([_int(y)]))
            if sender.lower() != self.main.lower():
                raise ValueError("Core account not found for sender")
            if _int(nonce) != self.main_nonce:  # both kinds of transaction share one nonce sequence
                raise ValueError("invalid nonce")
            self.main_nonce += 1
        else:
            nonce, gas_price, gas, to, value, data, v, r, s = rlp_decode(raw)
            recid = _int(v) - 35 - 2 * self.chain_id
            unsigned = G.rlp_encode([_int(nonce), _int(gas_price), _int(gas), to, _int(value), data, self.chain_id, 0, 0])
            sender = G.recover_signer(E.keccak256(unsigned),
                                      r.rjust(32, b"\0") + s.rjust(32, b"\0") + bytes([recid]))
            if sender.lower() == self.main.lower():
                if _int(nonce) != self.main_nonce:
                    raise ValueError("invalid nonce")
                self.main_nonce += 1
            elif sender.lower() != self.agent.lower():
                raise ValueError(f"unknown sender {sender}")
            elif self.agents.get(self.agent.lower()) is None:
                raise ValueError("agent not approved")
            if self.max_gas_price is not None and _int(gas_price) > self.max_gas_price:
                raise ValueError("gas price too high")
        logs = await self.execute("0x" + to.hex(), data)
        if raw[:1] != b"\x7f":
            self.gas_limits.setdefault(self.calls[-1], set()).add(_int(gas))
            self.gas_prices.setdefault(self.calls[-1], set()).add(_int(gas_price))
        self.block += 1
        self.block_ts[self.block] = int(time.time() * 1000)
        failed = any(not event.succeeded for event in E.decode_order_events({"logs": logs}))
        self.receipts[tx_hash] = {"status": "0x0" if failed else "0x1", "blockNumber": hex(self.block),
                                  "transactionHash": tx_hash, "logs": logs}
        return tx_hash

    async def execute(self, to: str, data: bytes) -> list[dict]:
        sel, words = data[:4], [data[4 + i:36 + i] for i in range(0, len(data) - 4, 32)]
        name = next((sig for sig in (E.PLACE_ORDER, E.CANCEL_ORDER, E.CANCEL_ALL_ORDERS, E.CLOSE_ALL_POSITIONS,
                                     E.NOOP, E.UPDATE_LEVERAGE, E.UPDATE_POSITION_MODE, E.APPROVE_AGENT,
                                     E.REVOKE_AGENT, E.UPDATE_AGENT_EXPIRATION, E.CREATE_SUBACCOUNT,
                                     E.INTERNAL_TRANSFER) if E.selector(sig) == sel), None)
        if name is None:
            raise ValueError("unknown call")
        self.calls.append(name.split("(")[0])
        if name == E.PLACE_ORDER:
            return [await self.place(words)]
        if name == E.CLOSE_ALL_POSITIONS:
            symbol_id = _int(words[2])
            ids = []
            for sym in [s for s in list(self.positions) if symbol_id in (0, int(SYMBOLS[s]["symbolId"]))]:
                qty = self.positions[sym]
                side = "Sell" if qty > 0 else "Buy"
                if qty != 0 and (self.closes_dust or abs(qty) * self.best(sym, side) >= 10):
                    log = await self.fill_order(sym, side, abs(qty), self.best(sym, side), "", True)
                    ids.append(_int(bytes.fromhex(log["data"][2:66])))
            return [self.log(E.CLOSE_ALL_POSITIONS_EVENT,
                             [_word(160), _word(192 + 32 * len(ids)), _word(224 + 32 * len(ids)), _word(1), _word(0),
                              _word(len(ids)), *[_word(i) for i in ids], _word(0), _word(0)])]
        if name == E.CANCEL_ALL_ORDERS:
            return [self.log(E.ORDER_ALL_CANCEL, [_word(_int(words[1])), _word(1), _word(2), _word(0), _word(0),
                                                  _word(0), _word(0), _word(1), _word(0)])]
        if name == E.UPDATE_POSITION_MODE:
            self.position_mode = "OneWay" if _int(words[1]) == 0 else "Hedge"
        elif name == E.UPDATE_LEVERAGE:
            self.leverage[BY_ID[_int(words[2])]] = _int(words[1])
        elif name == E.APPROVE_AGENT:
            agent = "0x" + words[0][12:].hex()
            self.agents[agent.lower()] = {"delegator": G.checksum_address(words[1][12:]),
                                          "expiresAt": str(_int(words[3])), "name": words[2].rstrip(b"\0").decode()}
        elif name == E.INTERNAL_TRANSFER:
            self.transfers.append(("0x" + words[1][12:].hex(), "0x" + words[2][12:].hex(), _int(words[3])))
        elif name == E.REVOKE_AGENT:
            self.agents.pop("0x" + words[0][12:].hex(), None)
        elif name == E.CREATE_SUBACCOUNT:
            self.subaccounts.append(G.checksum_address(E.keccak256(self.main.encode() + bytes([len(self.subaccounts)]))[-20:]))
        return []

    def log(self, signature: str, words: list[bytes]) -> dict:
        return {"address": E.ORDER_CONTRACT, "topics": [E.event_topic(signature)], "data": "0x" + b"".join(words).hex()}

    async def place(self, words: list[bytes]) -> dict:
        params = words[3]
        side = "Buy" if params[2] == 0 else "Sell"
        reduce_only = params[6] == 1
        sym = BY_ID[_int(words[2])]
        price, qty = E.from_fixed18(_int(words[4])), E.from_fixed18(_int(words[5]))
        oid = E.client_oid_text(words[1])
        self.placed.append({"side": side, "price": price, "qty": qty, "reduce_only": reduce_only, "clientOid": oid,
                            "tif": params[3], "stp": params[9]})
        held = self.positions.get(sym, Decimal(0))
        if reduce_only and qty * price < 10 and not self.takes_dust_orders:
            return await self.end_order(sym, side, price, qty, oid, "Rejected", reduce_only, code=13005)
        if reduce_only and (held == 0 or (held > 0) == (side == "Buy")):
            return await self.end_order(sym, side, price, qty, oid, "Rejected", reduce_only)
        if reduce_only:
            qty = min(qty, abs(held))
        if sym in self.books:
            return await self.walk_book(sym, side, price, qty, oid, reduce_only)
        crosses = price >= self.ask if side == "Buy" else price <= self.bid
        if not crosses:
            return await self.end_order(sym, side, price, qty, oid, "Cancelled", reduce_only)
        return await self.fill_order(sym, side, qty, self.ask if side == "Buy" else self.bid, oid, reduce_only)

    async def walk_book(self, sym, side, price, qty, oid, reduce_only) -> dict:
        """An IOC against the book: take every level at or better than the limit, then cancel the rest."""
        levels = self.books[sym]["asks" if side == "Buy" else "bids"]
        left, value = qty, Decimal(0)
        while left > 0 and levels and (levels[0][0] <= price if side == "Buy" else levels[0][0] >= price):
            take = min(left, levels[0][1])
            value += take * levels[0][0]
            left -= take
            levels[0][1] -= take
            if levels[0][1] == 0:
                levels.pop(0)
        filled = qty - left
        if filled == 0:
            return await self.end_order(sym, side, price, qty, oid, "Cancelled", reduce_only)
        status = "FullyFilled" if left == 0 else "PartiallyFilledCancelled"
        log = await self.fill_order(sym, side, filled, value / filled, oid, reduce_only, status=status, order_qty=qty)
        await self.push_book(sym)
        return log

    async def end_order(self, sym, side, price, qty, oid, status, reduce_only, code=0) -> dict:
        order_id = next(self.order_ids)
        await self.push("order", [{"orderId": str(order_id), "clientOid": oid, "symbol": sym, "side": side,
                                   "status": status, "price": str(price), "qty": str(qty), "filledQty": "0",
                                   "reduceOnly": reduce_only, "timeInForce": "IOC", "feeDetail": [{"fee": None}]}])
        return self.log(E.ORDER_CREATE, [_word(order_id), _oid_word(oid), _word(E.to_fixed18(price)),
                                         _word(E.to_fixed18(qty)), _word(0), _word(0 if code else 6),
                                         _word(0 if code else 1), _word(code)])

    async def fill_order(self, sym, side, qty, fill_price, oid, reduce_only, status="FullyFilled",
                         order_qty=None) -> dict:
        order_id = next(self.order_ids)
        signed = qty if side == "Buy" else -qty
        self.positions[sym] = self.positions.get(sym, Decimal(0)) + signed
        fee = (qty * fill_price * Decimal("0.00032")).quantize(Decimal("0.000001"))
        await self.push("order", [{"orderId": str(order_id), "clientOid": oid, "symbol": sym, "side": side,
                                   "status": status, "price": str(fill_price), "qty": str(order_qty or qty),
                                   "filledQty": str(qty), "filledQuoteQty": str(qty * fill_price),
                                   "avgDealPrice": str(fill_price), "reduceOnly": reduce_only,
                                   "timeInForce": "IOC", "feeDetail": [{"fee": str(fee)}]}])
        await self.push("fill", [{"execId": str(next(self.exec_ids)), "orderId": str(order_id), "clientOid": oid,
                                  "symbol": sym, "side": side, "execPrice": str(fill_price), "execQty": str(qty),
                                  "tradeScope": "Taker", "feeDetail": [{"fee": str(fee)}]}])
        held = self.positions[sym]
        await self.push("position", [{"symbol": sym, "holdQty": str(abs(held)),
                                      "positionSide": "Long" if held >= 0 else "Short"}])
        return self.log(E.ORDER_CREATE, [_word(order_id), _oid_word(oid), _word(E.to_fixed18(fill_price)),
                                         _word(E.to_fixed18(qty)), _word(0), _word(5), _word(1), _word(0)])
