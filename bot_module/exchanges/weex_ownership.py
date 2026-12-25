"""Account and order evidence for managed WEEX USDT perpetuals."""

import hashlib
import re
from decimal import Decimal

from bot_module.trading_ownership import TradingWriteBlocked, verify_obligations


class WeexMainnetEvidence:
    async_cancel = True
    regular = "contractPrivateGetCapiV3OpenOrders"
    conditional = "contractPrivateGetCapiV3OpenAlgoOrders"

    def __init__(self, executor):
        if (executor.exchange_id, executor.market_type, executor.sandbox) != (
            "weex",
            "futures_usdtm",
            False,
        ):
            raise TradingWriteBlocked("Expected WEEX Mainnet USDT perpetuals")
        self.executor = executor

    async def _signed(self, method, **params):
        return await self.executor._call_exchange_method([method], params)

    async def _require_one_way(self):
        account = await self._signed("contractPrivateGetCapiV3AccountAccountConfig")
        if account["canTrade"] is not True or account["dualSidePosition"] is not False:
            raise TradingWriteBlocked("Expected a trading-enabled WEEX one-way account")

    async def account_scope(self):
        info = await self._signed("privateGetApiV3Account")
        uid = str(info["uid"])
        if not re.fullmatch(r"[1-9][0-9]{0,31}", uid):
            raise TradingWriteBlocked("Could not verify the WEEX account UID")
        await self._require_one_way()
        return "weex:mainnet:" + hashlib.sha256(uid.encode()).hexdigest()

    async def validate_order(self, symbol, order_type, params):
        order_type = str(order_type).upper()
        if (
            not re.fullmatch(r"[A-Z0-9]+USDT", symbol.upper())
            or order_type not in {"MARKET", "LIMIT", "STOP_MARKET"}
            or (
                order_type == "STOP_MARKET"
                and (
                    str(params.get("reduceOnly")).lower() != "true"
                    or not params.get("stopPrice")
                )
            )
        ):
            raise TradingWriteBlocked("Unsupported managed WEEX order")
        await self._require_one_way()

    @staticmethod
    def _amount(value):
        amount = Decimal(str(value))
        if not amount.is_finite() or amount < 0:
            raise TradingWriteBlocked("Invalid WEEX amount")
        return amount

    async def _open_orders(self, method, **filters):
        items, seen = [], set()
        id_field = "algoId" if method == self.conditional else "orderId"
        for page in range(1, 21):
            batch = await self._signed(method, page=page, limit=100, **filters)
            if not isinstance(batch, list) or len(batch) > 100:
                raise TradingWriteBlocked("Incomplete WEEX order snapshot")
            for item in batch:
                ref = str(item[id_field])
                if not re.fullmatch(r"[1-9][0-9]*", ref) or ref in seen:
                    raise TradingWriteBlocked(
                        "Invalid or repeated WEEX order reference"
                    )
                seen.add(ref)
            items.extend(batch)
            if len(batch) < 100:
                return items
        raise TradingWriteBlocked("WEEX open orders exceed supported page count")

    async def obligations(self):
        await self._require_one_way()
        positions, orders = {}, {}
        rows = await self._signed("contractPrivateGetCapiV3AccountPositionAllPosition")
        if not isinstance(rows, list):
            raise TradingWriteBlocked("Incomplete WEEX positions snapshot")
        for item in rows:
            symbol, side = item["symbol"], item["side"]
            qty, value = self._amount(item["size"]), self._amount(item["openValue"])
            if (
                item["asset"] != "USDT"
                or item["separatedMode"] != "COMBINED"
                or side not in {"LONG", "SHORT"}
                or symbol in positions
                or not qty
                or not value
            ):
                raise TradingWriteBlocked("Unsupported WEEX position")
            positions[symbol] = qty if side == "LONG" else -qty, value / qty
        trailing = await self.executor._call_exchange_method(
            [],
            {"limit": 100},
            fallback_path="capi/v3/trailing/openOrders",
            fallback_api="contractPrivate",
        )
        if trailing != []:
            raise TradingWriteBlocked("Cannot transfer WEEX trailing orders")
        for algo, method in ((False, self.regular), (True, self.conditional)):
            for item in await self._open_orders(method):
                ref = item["algoId" if algo else "orderId"]
                side, reduce = item["side"], item["reduceOnly"]
                order_type = item["orderType" if algo else "type"]
                qty = self._amount(item["quantity" if algo else "origQty"])
                stop = self._amount(item["triggerPrice" if algo else "stopPrice"])
                price = self._amount(item["price"])
                if (
                    side not in {"BUY", "SELL"}
                    or type(reduce) is not bool
                    or not qty
                    or self._amount(item.get("tpTriggerPrice") or 0)
                    or self._amount(item.get("slTriggerPrice") or 0)
                ):
                    raise TradingWriteBlocked("Unsupported WEEX open order")
                if algo and (
                    order_type != "STOP_MARKET"
                    or not stop
                    or price
                    or reduce is not True
                    or item["closePosition"] is not False
                    or item["algoStatus"] != "UNTRIGGERED"
                ):
                    raise TradingWriteBlocked("Unsupported WEEX protective order")
                if not algo and (order_type != "LIMIT" or stop or not price):
                    raise TradingWriteBlocked("Unsupported WEEX resting order")
                filled = Decimal(0) if algo else self._amount(item["executedQty"])
                orders[item["symbol"], algo, str(ref)] = (
                    side,
                    reduce,
                    False,
                    order_type,
                    qty,
                    stop,
                    price,
                    filled,
                )
        return positions, orders

    async def verify_checkpoint(self, snapshot):
        await verify_obligations(self, snapshot)

    async def is_flat(self):
        positions, orders = await self.obligations()
        return not positions and not orders

    async def open_order_refs(self, symbol=None):
        _, orders = await self.obligations()
        return [
            (ref, algo)
            for market, algo, ref in orders
            if symbol is None or symbol == market
        ]

    async def _lookup(
        self, symbol, algo, *, client_ref=None, exchange_ref=None, details=False
    ):
        expected = exchange_ref or self.executor.format_client_order_id(client_ref)
        if not expected:
            return None
        if algo:
            field = "algoId" if exchange_ref else "clientAlgoId"
            open_orders = await self._open_orders(self.conditional, symbol=symbol)
            matches = [
                item for item in open_orders if str(item[field]) == str(expected)
            ]
            if not matches:
                history = await self._signed(
                    "contractPrivateGetCapiV3AllAlgoOrders", symbol=symbol, limit=500
                )
                rows = history["orders"]
                if not isinstance(rows, list):
                    raise TradingWriteBlocked(
                        "Incomplete WEEX conditional order history"
                    )
                matches = [item for item in rows if str(item[field]) == str(expected)]
            if not matches:
                return None
            if len(matches) != 1 or matches[0]["symbol"] != symbol:
                raise TradingWriteBlocked(
                    "WEEX conditional order evidence does not match the journal"
                )
            return matches[0] if details else matches[0]["algoStatus"]
        query = (
            {"orderId": expected} if exchange_ref else {"origClientOrderId": expected}
        )
        item = await self._signed("contractPrivateGetCapiV3Order", **query)
        field = "orderId" if exchange_ref else "clientOrderId"
        if str(item[field]) != str(expected) or item["symbol"] != symbol:
            raise TradingWriteBlocked("WEEX order evidence does not match the journal")
        return item["status"]

    async def has_order(self, symbol, client_id, algo):
        return await self._lookup(symbol, algo, client_ref=client_id) is not None

    async def stop_execution_ref(self, symbol, reference):
        result = await self._lookup(symbol, True, exchange_ref=reference, details=True)
        if not result or result.get("algoStatus") not in {"TRIGGERED", "FILLED"}:
            return None
        ref = str(result.get("actualOrderId") or "")
        return ref if ref.isdigit() and int(ref) > 0 else None

    async def cancel_is_terminal(self, item):
        return await self._lookup(
            item.symbol,
            item.is_algo,
            client_ref=item.client_order_ref,
            exchange_ref=item.exchange_order_ref,
        ) in {"CANCELED", "FILLED", "EXPIRED"}
