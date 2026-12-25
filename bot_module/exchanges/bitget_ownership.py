"""Managed evidence for Bitget Classic USDT-M futures."""

import hashlib
import re
from decimal import Decimal

from bot_module.trading_ownership import TradingWriteBlocked, verify_obligations


class BitgetClassicEvidence:
    async_cancel = True
    product = "USDT-FUTURES"
    plans = ("normal_plan", "track_plan", "profit_loss")
    pending = "privateMixGetV2MixOrderOrdersPending"
    plan_pending = "privateMixGetV2MixOrderOrdersPlanPending"
    plan_history = "privateMixGetV2MixOrderOrdersPlanHistory"

    def __init__(self, executor, *, sandbox=False):
        if (executor.exchange_id, executor.market_type, executor.sandbox) != (
            "bitget",
            "futures_usdtm",
            sandbox,
        ):
            raise TradingWriteBlocked("Expected Bitget Classic Mainnet USDT futures")
        self.executor = executor
        self.environment = "testnet" if sandbox else "mainnet"

    async def _signed(self, method, **params):
        response = await self.executor._call_exchange_method([method], params)
        if response.get("code") != "00000":
            raise TradingWriteBlocked("Bitget did not confirm the requested view")
        return response["data"]

    async def account_scope(self):
        info = await self._signed("privateSpotGetV2SpotAccountInfo")
        uid = str(info["userId"])
        if not re.fullmatch(r"[1-9][0-9]{0,31}", uid):
            raise TradingWriteBlocked("Could not verify the Bitget account UID")
        await self._require_one_way("BTCUSDT")
        return f"bitget:{self.environment}:" + hashlib.sha256(uid.encode()).hexdigest()

    async def _require_one_way(self, symbol):
        account = await self._signed(
            "privateMixGetV2MixAccountAccount",
            symbol=symbol,
            productType=self.product,
            marginCoin="USDT",
        )
        if (
            account["posMode"] != "one_way_mode"
            or account["marginCoin"].upper() != "USDT"
        ):
            raise TradingWriteBlocked("Expected a Bitget Classic one-way USDT account")

    async def _pages(self, method, **filters):
        result, cursors, query = (
            [],
            set(),
            {"productType": self.product, "limit": "100", **filters},
        )
        for _ in range(20):
            page = await self._signed(method, **query)
            rows = page["entrustedList"]
            if (
                self.environment == "testnet"
                and rows is None
                and "endId" in page
                and page["endId"] is None
            ):
                return result
            if not isinstance(rows, list) or len(rows) > 100:
                raise TradingWriteBlocked("Incomplete Bitget order page")
            result.extend(rows)
            if len(rows) < 100:
                return result
            cursor = page.get("endId")
            if not cursor or cursor in cursors:
                raise TradingWriteBlocked("Incomplete Bitget order pagination")
            cursors.add(cursor)
            query["idLessThan"] = cursor
        raise TradingWriteBlocked("Bitget obligations exceed the supported page count")

    @staticmethod
    def _amount(value):
        amount = Decimal(str(value))
        if not amount.is_finite() or amount < 0:
            raise TradingWriteBlocked("Invalid Bitget amount")
        return amount

    async def validate_order(self, symbol, order_type, params):
        if not re.fullmatch(r"[A-Z0-9]+USDT", symbol.upper()):
            raise TradingWriteBlocked("Expected a Bitget USDT futures symbol")
        order_type = str(order_type).upper()
        if order_type not in {"MARKET", "LIMIT", "STOP_MARKET"} or (
            order_type == "STOP_MARKET"
            and (
                str(params.get("reduceOnly")).lower() != "true"
                or not params.get("stopPrice")
            )
        ):
            raise TradingWriteBlocked("Unsupported managed Bitget order type")
        await self._require_one_way(symbol.upper())
        # The Classic wire format is separate from UTA. Use the one-way flags
        # without the legacy executor's retry that switches position mode.
        self.executor._bitget_is_unilateral = True

    async def obligations(self):
        await self._require_one_way("BTCUSDT")
        positions, orders = {}, {}
        raw = await self._signed(
            "privateMixGetV2MixPositionAllPosition", productType=self.product
        )
        if not isinstance(raw, list):
            raise TradingWriteBlocked("Incomplete Bitget positions snapshot")
        for item in raw:
            symbol = item["symbol"].upper()
            qty, price = self._amount(item["total"]), self._amount(item["openPriceAvg"])
            side = item["holdSide"]
            if (
                item["posMode"] != "one_way_mode"
                or item["marginCoin"].upper() != "USDT"
                or (
                    side not in {"long", "short"}
                    or symbol in positions
                    or not qty
                    or not price
                )
            ):
                raise TradingWriteBlocked("Unsupported Bitget position")
            positions[symbol] = qty if side == "long" else -qty, price
        for item in await self._pages(self.pending):
            key = item["symbol"].upper(), False, str(item["orderId"])
            side = item["side"].upper()
            reduce = item["reduceOnly"].lower()
            if (
                key in orders
                or side not in {"BUY", "SELL"}
                or reduce not in {"yes", "no"}
                or (
                    item["posMode"] != "one_way_mode"
                    or item["orderType"] != "limit"
                    or any(
                        self._amount(item.get(field) or "0")
                        for field in ("presetStopLossPrice", "presetStopSurplusPrice")
                    )
                )
            ):
                raise TradingWriteBlocked("Unsupported Bitget pending order")
            orders[key] = (
                side,
                reduce == "yes",
                False,
                "LIMIT",
                self._amount(item["size"]),
                Decimal(0),
                self._amount(item["price"]),
                self._amount(item["baseVolume"]),
            )
        for kind in self.plans:
            for item in await self._pages(self.plan_pending, planType=kind):
                key = item["symbol"].upper(), True, str(item["orderId"])
                quantity = self._amount(item["size"])
                side = item["side"].upper()
                trigger = self._amount(item["triggerPrice"])
                position = positions.get(key[0])
                closes_position = (
                    self.environment == "testnet"
                    and item["planType"] == "pos_loss"
                    and quantity == 0
                    and position is not None
                    and side == ("SELL" if position[0] > 0 else "BUY")
                )
                if (
                    key in orders
                    or kind != "profit_loss"
                    or not (
                        closes_position
                        or (item["planType"] == "loss_plan" and quantity)
                    )
                    or (
                        item["posMode"] != "one_way_mode"
                        or side not in {"BUY", "SELL"}
                        or item["orderType"] != "market"
                        or not trigger
                        or self._amount(item.get("executePrice") or "0")
                    )
                ):
                    raise TradingWriteBlocked("Unsupported Bitget trigger obligation")
                orders[key] = (
                    side,
                    True,
                    closes_position,
                    "STOP_MARKET",
                    quantity,
                    trigger,
                    Decimal(0),
                    Decimal(0),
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
        identity = (
            {"orderId": exchange_ref}
            if exchange_ref
            else {"clientOid": self.executor.format_client_order_id(client_ref)}
        )
        field, expected = next(iter(identity.items()))
        if not expected:
            return None
        if algo:
            for method in (self.plan_pending, self.plan_history):
                rows = await self._pages(
                    method, planType="profit_loss", symbol=symbol, **identity
                )
                matches = [
                    item
                    for item in rows
                    if str(item[field]) == str(expected)
                    and item["symbol"].upper() == symbol
                ]
                if len(matches) > 1 or len(matches) != len(rows):
                    raise TradingWriteBlocked(
                        "Bitget returned unrelated trigger orders"
                    )
                if matches:
                    return matches[0] if details else matches[0]["planStatus"]
            return None
        row = await self._signed(
            "privateMixGetV2MixOrderDetail",
            productType=self.product,
            symbol=symbol,
            **identity,
        )
        if row is None:
            return None
        if str(row[field]) != str(expected) or row["symbol"].upper() != symbol:
            raise TradingWriteBlocked(
                "Bitget order evidence does not match the journal"
            )
        return row["state"]

    async def has_order(self, symbol, client_id, algo):
        return await self._lookup(symbol, algo, client_ref=client_id) is not None

    async def stop_execution_ref(self, symbol, reference):
        result = await self._lookup(symbol, True, exchange_ref=reference, details=True)
        if not result or result.get("planStatus") != "executed":
            return None
        ref = str(result.get("executeOrderId") or "")
        return ref if ref.isdigit() and int(ref) > 0 else None

    async def cancel_is_terminal(self, item):
        status = await self._lookup(
            item.symbol,
            item.is_algo,
            client_ref=item.client_order_ref,
            exchange_ref=item.exchange_order_ref,
        )
        terminal = (
            {"canceled", "cancelled", "executed", "fail_execute"}
            if item.is_algo
            else {"canceled", "cancelled", "filled"}
        )
        return status in terminal
