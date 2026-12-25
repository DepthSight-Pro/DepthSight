"""Read-side ownership and recovery evidence for Bybit unified USDT futures."""

import hashlib
import re
from decimal import Decimal

from bot_module.trading_ownership import TradingWriteBlocked, verify_obligations

TERMINAL = {"Filled", "Cancelled", "Rejected", "Deactivated", "PartiallyFilledCanceled"}


class BybitMainnetExchange:
    async_cancel = True

    def __init__(self, executor, *, sandbox=False):
        if (executor.exchange_id, executor.market_type, executor.sandbox) != (
            "bybit",
            "futures_usdtm",
            sandbox,
        ):
            raise TradingWriteBlocked(
                "Trading ownership requires Bybit Mainnet USDT futures"
            )
        self.executor = executor
        self.environment = "testnet" if sandbox else "mainnet"

    async def _result(self, method, params):
        reply = await self.executor._call_exchange_method([method], params)
        if reply["retCode"] != 0 or not isinstance(reply["result"], dict):
            raise TradingWriteBlocked("Bybit did not confirm the requested view")
        return reply["result"]

    async def account_scope(self):
        data = await self._result("privateGetV5UserQueryApi", {})
        uid = str(data["userID"])
        if data["uta"] != 1 or not re.fullmatch(r"[1-9][0-9]{0,19}", uid):
            raise TradingWriteBlocked(
                "Bybit unified account identity could not be verified"
            )
        return f"bybit:{self.environment}:" + hashlib.sha256(uid.encode()).hexdigest()

    async def _page_rows(self, method, **params):
        rows = []
        params["category"] = "linear"
        seen = set()
        for _ in range(20):
            page = await self._result(method, params)
            if page["category"] != "linear" or not isinstance(page["list"], list):
                raise TradingWriteBlocked(
                    "Bybit returned an incomplete account snapshot"
                )
            rows.extend(page["list"])
            cursor = page["nextPageCursor"]
            if cursor == "":
                return rows
            if not isinstance(cursor, str) or cursor in seen:
                break
            seen.add(cursor)
            params["cursor"] = cursor
        raise TradingWriteBlocked("Bybit account snapshot exceeded pagination bounds")

    async def _open_orders(self, symbol=None):
        params = {"symbol": symbol.upper()} if symbol else {"settleCoin": "USDT"}
        return await self._page_rows(
            "privateGetV5OrderRealtime", openOnly=0, limit=50, **params
        )

    async def open_order_refs(self, symbol=None):
        rows = await self._open_orders(symbol)
        return [
            (item["orderId"], bool(Decimal(item["triggerPrice"] or "0")))
            for item in rows
        ]

    async def obligations(self):
        positions = {}
        for item in await self._page_rows(
            "privateGetV5PositionList", settleCoin="USDT", limit=200
        ):
            size = Decimal(item["size"])
            entry = Decimal(item["avgPrice"])
            symbol = item["symbol"]
            if (
                item["positionIdx"] != 0
                or symbol in positions
                or item["side"] not in {"Buy", "Sell"}
                or not (
                    size.is_finite() and size > 0 and entry.is_finite() and entry > 0
                )
                or any(
                    Decimal(item[key] or "0") != 0
                    for key in ("takeProfit", "stopLoss", "trailingStop")
                )
            ):
                raise TradingWriteBlocked(
                    "Unsupported Bybit position or attached protection"
                )
            positions[symbol] = (size if item["side"] == "Buy" else -size, entry)
        orders = {}
        for item in await self._open_orders():
            trigger = Decimal(item["triggerPrice"] or "0")
            algo = bool(trigger)
            key = item["symbol"], algo, item["orderId"]
            if (
                item["positionIdx"] != 0
                or key in orders
                or not item["orderId"]
                or item["side"] not in {"Buy", "Sell"}
                or item["orderType"] not in {"Market", "Limit"}
                or type(item["reduceOnly"]) is not bool
                or any(
                    Decimal(item[key] or "0") != 0 for key in ("takeProfit", "stopLoss")
                )
            ):
                raise TradingWriteBlocked("Unsupported Bybit order mode")
            order_type = (
                "STOP_MARKET"
                if algo and item["orderType"] == "Market"
                else item["orderType"].upper()
            )
            orders[key] = (
                item["side"].upper(),
                item["reduceOnly"],
                False,
                order_type,
                Decimal(item["qty"]),
                trigger,
                Decimal(item["price"] or "0"),
                Decimal(item["cumExecQty"] or "0"),
            )
        return positions, orders

    async def verify_checkpoint(self, snapshot):
        await verify_obligations(self, snapshot)

    async def is_flat(self):
        positions, orders = await self.obligations()
        return not positions and not orders

    async def _lookup(self, symbol, **identity):
        params = {"symbol": symbol.upper(), "limit": 50, **identity}
        methods_and_params = [("privateGetV5OrderRealtime", params)]
        # Since December 2026 Bybit excludes several terminal statuses when the
        # caller omits the status filter on history requests.
        methods_and_params.extend(
            ("privateGetV5OrderHistory", dict(params, **status))
            for status in (
                {},
                {"orderStatus": "Cancelled"},
                {"orderStatus": "Rejected"},
                {"orderStatus": "Deactivated"},
            )
        )
        for method, query in methods_and_params:
            rows = await self._page_rows(method, **query)
            matches = [
                item
                for item in rows
                if item["symbol"] == params["symbol"]
                and all(item[name] == value for name, value in identity.items())
            ]
            if len(matches) > 1:
                raise TradingWriteBlocked(
                    "Bybit returned multiple orders for one reference"
                )
            if matches:
                return matches[0]
        return None

    async def has_order(self, symbol, client_id, algo):
        result = (
            await self._lookup(symbol, orderLinkId=client_id) if client_id else None
        )
        return bool(result and result["orderId"])

    async def cancel_is_terminal(self, item):
        if item.exchange_order_ref:
            identity = {"orderId": item.exchange_order_ref}
        elif item.client_order_ref:
            identity = {"orderLinkId": item.client_order_ref}
        else:
            return False
        result = await self._lookup(item.symbol, **identity)
        return bool(result and result["orderStatus"] in TERMINAL)
