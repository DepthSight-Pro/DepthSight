"""Signed recovery evidence for dedicated OKX net-mode USDT swap accounts."""

import hashlib
import re
from decimal import Decimal

from bot_module.trading_ownership import TradingWriteBlocked, verify_obligations


class OkxMainnetEvidence:
    async_cancel = True
    _algo_types = (
        "conditional,oco",
        "trigger",
        "move_order_stop",
        "chase",
        "iceberg",
        "twap",
        "smart_iceberg",
    )

    def __init__(self, executor, *, sandbox=False):
        if (executor.exchange_id, executor.market_type, executor.sandbox) != (
            "okx",
            "futures_usdtm",
            sandbox,
        ):
            raise TradingWriteBlocked("Expected OKX Mainnet USDT swaps")
        self.executor = executor
        self.environment = "testnet" if sandbox else "mainnet"

    @staticmethod
    def validate_order(order_type, params):
        order_type = str(order_type).upper()
        if (
            order_type not in {"MARKET", "LIMIT", "STOP_MARKET"}
            or (
                order_type == "STOP_MARKET"
                and (
                    str(params.get("reduceOnly")).lower() != "true"
                    or not params.get("stopPrice")
                )
            )
            or (order_type != "STOP_MARKET" and params.get("stopPrice") is not None)
        ):
            raise TradingWriteBlocked("Unsupported managed OKX order or risk flags")

    async def _rows(self, method, **params):
        reply = await self.executor._call_exchange_method([method], params)
        if reply["code"] != "0" or not isinstance(reply["data"], list):
            raise TradingWriteBlocked("OKX did not confirm the requested view")
        return reply["data"]

    async def account_scope(self):
        rows = await self._rows("privateGetAccountConfig")
        if len(rows) != 1 or (
            rows[0]["posMode"] != "net_mode" or rows[0]["acctLv"] != "2"
        ):
            raise TradingWriteBlocked("OKX account must use futures and net mode")
        uid = rows[0]["uid"]
        if not isinstance(uid, str) or not re.fullmatch(r"[1-9][0-9]{0,31}", uid):
            raise TradingWriteBlocked("OKX account identity could not be verified")
        return f"okx:{self.environment}:" + hashlib.sha256(uid.encode()).hexdigest()

    async def _pages(self, method, field, **params):
        limit = 100
        rows, seen = [], set()
        for _ in range(20):
            page = await self._rows(method, limit=str(limit), **params)
            identifiers = [item[field] for item in page]
            if len(page) > limit or any(
                not isinstance(ref, str) or not ref.isascii() or not ref.isdecimal()
                for ref in identifiers
            ):
                break
            if seen.intersection(identifiers) or len(set(identifiers)) != len(page):
                break
            rows.extend(page)
            seen.update(identifiers)
            if len(page) < limit:
                return rows
            params["after"] = identifiers[-1]
        raise TradingWriteBlocked("Incomplete OKX order pagination")

    async def _orders(self, **filters):
        for item in await self._pages(
            "privateGetTradeOrdersPending", "ordId", **filters
        ):
            yield item, False
        for order_type in self._algo_types:
            for item in await self._pages(
                "privateGetTradeOrdersAlgoPending",
                "algoId",
                ordType=order_type,
                **filters,
            ):
                yield item, True

    @staticmethod
    def _instrument(symbol):
        if not re.fullmatch(r"[A-Z0-9]+USDT", symbol):
            raise TradingWriteBlocked("Unsupported OKX order symbol")
        return f"{symbol[:-4]}-USDT-SWAP"

    @staticmethod
    def _symbol(instrument):
        if not re.fullmatch(r"[A-Z0-9]+-USDT-SWAP", instrument):
            raise TradingWriteBlocked(
                "Unsupported instrument on the managed OKX account"
            )
        return instrument.removesuffix("-USDT-SWAP") + "USDT"

    @staticmethod
    def _number(value):
        result = Decimal(value)
        if not result.is_finite():
            raise TradingWriteBlocked("OKX reported an invalid amount or price")
        return result

    @classmethod
    def _quantity(cls, markets, instrument, contracts):
        base = cls._symbol(instrument)[:-4]
        market = markets.get(f"{base}/USDT:USDT", {})
        if (market.get("id"), market.get("linear"), market.get("settle")) != (
            instrument,
            True,
            "USDT",
        ) or not market.get("contractSize"):
            raise TradingWriteBlocked("OKX contract size could not be verified")
        units = cls._number(str(market["contractSize"]))
        if units <= 0:
            raise TradingWriteBlocked("OKX contract size must be positive")
        return cls._number(contracts) * units

    async def obligations(self):
        await self.account_scope()
        if await self._rows(
            "privateGetTradingBotGridOrdersAlgoPending",
            algoOrdType="contract_grid",
            limit="1",
        ):
            raise TradingWriteBlocked("An exchange-managed OKX grid is still active")
        markets = await self.executor._exchange.load_markets()
        positions = {}
        for item in await self._rows("privateGetAccountPositions"):
            if not self._number(item["pos"]):
                continue
            instrument = item["instId"]
            symbol = self._symbol(instrument)
            entry = self._number(item["avgPx"])
            if (
                item["posSide"] != "net"
                or item["mgnMode"] != "cross"
                or symbol in positions
                or entry <= 0
                or item.get("closeOrderAlgo")
            ):
                raise TradingWriteBlocked(
                    "Unsupported OKX position or attached protection"
                )
            positions[symbol] = self._quantity(markets, instrument, item["pos"]), entry

        orders = {}
        async for item, algo in self._orders():
            instrument = item["instId"]
            symbol = self._symbol(instrument)
            ref = item["algoId" if algo else "ordId"]
            key = symbol, algo, ref
            if (
                item["posSide"] not in {"", "net"}
                or item["tdMode"] != "cross"
                or item["side"] not in {"buy", "sell"}
                or item["reduceOnly"] not in {"true", "false"}
                or key in orders
                or item.get("attachAlgoOrds")
            ):
                raise TradingWriteBlocked("Unsupported OKX open order")
            quantity = self._quantity(markets, instrument, item["sz"])
            if quantity <= 0:
                raise TradingWriteBlocked("OKX open order size must be positive")
            if algo:
                if (
                    item["ordType"] != "conditional"
                    or item["state"] != "live"
                    or item["reduceOnly"] != "true"
                    or item["slOrdPx"] != "-1"
                    or item["slTriggerPxType"] != "last"
                    or item.get("tpTriggerPx")
                    or item.get("closeFraction")
                ):
                    raise TradingWriteBlocked("Unsupported OKX algorithmic order")
                order_type, trigger, price, filled = (
                    "STOP_MARKET",
                    self._number(item["slTriggerPx"]),
                    Decimal(0),
                    Decimal(0),
                )
                if trigger <= 0:
                    raise TradingWriteBlocked("Invalid OKX stop trigger")
            else:
                order_type, trigger, price, filled = (
                    item["ordType"].upper(),
                    Decimal(0),
                    self._number(item["px"] or "0"),
                    self._quantity(markets, instrument, item["accFillSz"]),
                )
            orders[key] = (
                item["side"].upper(),
                item["reduceOnly"] == "true",
                False,
                order_type,
                quantity,
                trigger,
                price,
                filled,
            )
        return positions, orders

    async def verify_checkpoint(self, snapshot):
        await verify_obligations(self, snapshot)

    async def is_flat(self):
        positions, orders = await self.obligations()
        return not positions and not orders

    async def open_order_refs(self, symbol):
        instrument = self._instrument(symbol)
        refs = []
        async for item, algo in self._orders(instId=instrument):
            if item["instId"] != instrument:
                raise TradingWriteBlocked(
                    "OKX returned an order for another instrument"
                )
            refs.append((item["algoId" if algo else "ordId"], algo))
        return refs

    async def _lookup(self, symbol, algo, *, exchange_ref=None, client_ref=None):
        instrument = self._instrument(symbol)
        id_field = "algoId" if algo else "ordId"
        client_field = "algoClOrdId" if algo else "clOrdId"
        if exchange_ref:
            field, value = id_field, exchange_ref
        elif client_ref:
            field, value = (
                client_field,
                self.executor.format_client_order_id(client_ref),
            )
        else:
            return None
        method = "privateGetTradeOrderAlgo" if algo else "privateGetTradeOrder"
        params = {field: value} if algo else {field: value, "instId": instrument}
        rows = await self._rows(method, **params)
        if rows and (
            len(rows) != 1 or rows[0]["instId"] != instrument or rows[0][field] != value
        ):
            raise TradingWriteBlocked("OKX returned mismatched order evidence")
        return rows[0] if rows and rows[0][id_field] else None

    async def has_order(self, symbol, client_id, algo):
        return bool(await self._lookup(symbol, algo, client_ref=client_id))

    async def stop_execution_ref(self, symbol, reference):
        result = await self._lookup(symbol, True, exchange_ref=reference)
        if (
            not result
            or result.get("state") != "effective"
            or result.get("subAlgoIdList")
        ):
            return None
        children = result.get("ordIdList")
        if children is None and result.get("ordId"):
            # Older responses expose only the singular order ID.
            children = [result["ordId"]]
        if not isinstance(children, list) or len(children) != 1:
            return None
        return (
            str(children[0])
            if str(children[0]).isdigit() and int(children[0]) > 0
            else None
        )

    async def cancel_is_terminal(self, item):
        result = await self._lookup(
            item.symbol,
            item.is_algo,
            exchange_ref=item.exchange_order_ref,
            client_ref=item.client_order_ref,
        )
        terminal = (
            {"canceled", "effective", "order_failed"}
            if item.is_algo
            else {"canceled", "mmp_canceled", "filled"}
        )
        return bool(result and result["state"] in terminal)
