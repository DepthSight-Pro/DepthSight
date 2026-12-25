"""Managed evidence for a dedicated Hyperliquid native perpetuals account."""

import asyncio
import hashlib
import re
from copy import deepcopy
from decimal import Decimal

from bot_module.trading_ownership import TradingWriteBlocked, verify_obligations


class HyperliquidMainnetEvidence:
    async_cancel = True
    terminal_orders = {"filled", "canceled", "marginCanceled", "reduceOnlyCanceled"}

    def __init__(self, executor, *, sandbox=False):
        if (executor.exchange_id, executor.market_type, executor.sandbox) != (
            "hyperliquid",
            "futures_usdtm",
            sandbox,
        ):
            raise TradingWriteBlocked(
                "Expected Hyperliquid perpetuals on the selected network"
            )
        self.executor = executor
        self.environment = "testnet" if sandbox else "mainnet"
        self.wallet = executor._exchange.walletAddress.lower()
        if not re.fullmatch(r"0x[0-9a-f]{40}", self.wallet):
            raise TradingWriteBlocked("Invalid Hyperliquid trading address")

    async def _info(self, kind, **params):
        return await self.executor._call_exchange_method(
            ["publicPostInfo"], {"type": kind, **params}
        )

    async def account_scope(self):
        from eth_account import Account

        signer = Account.from_key(self.executor._exchange.privateKey).address.lower()
        reply = await self._info("userRole", user=signer)
        if (
            reply.get("role") != "agent"
            or reply.get("data", {}).get("user", "").lower() != self.wallet
        ):
            raise TradingWriteBlocked(
                "Hyperliquid agent does not belong to the trading account"
            )
        return (
            f"hyperliquid:{self.environment}:"
            + hashlib.sha256(self.wallet.encode()).hexdigest()[:48]
        )

    def _symbol(self, coin):
        if not isinstance(coin, str) or not re.fullmatch(r"[A-Za-z0-9]{1,24}", coin):
            raise TradingWriteBlocked(
                "Only the native Hyperliquid perpetuals DEX is supported"
            )
        return self.executor._to_legacy_symbol(f"{coin}/USDC:USDC")

    async def validate_order(self, symbol, order_type, params):
        normalized = self.executor._normalize_symbol(symbol)
        await self.executor._exchange.load_markets()
        market = self.executor._exchange.market(normalized)
        coin = (market.get("info") or {}).get("name") or market["id"]
        if (
            not market.get("swap")
            or market.get("settle") != "USDC"
            or self._symbol(coin) != self.executor._to_legacy_symbol(normalized)
            or str(order_type).upper() not in {"MARKET", "LIMIT", "STOP_MARKET"}
            or (
                str(order_type).upper() == "STOP_MARKET"
                and (
                    str(params.get("reduceOnly")).lower() != "true"
                    or not params.get("stopPrice")
                )
            )
        ):
            raise TradingWriteBlocked("Unsupported managed Hyperliquid order")

    @staticmethod
    def _decimal(value):
        number = Decimal(str(value))
        if not number.is_finite():
            raise TradingWriteBlocked("Invalid Hyperliquid market amount")
        return number

    async def _testnet_snapshot(self):
        import aiohttp

        async with asyncio.timeout(10), aiohttp.ClientSession() as client:
            async with client.ws_connect(
                "wss://api.hyperliquid-testnet.xyz/ws", max_msg_size=8 * 1024 * 1024
            ) as socket:
                for channel, filters in (
                    ("allDexsClearinghouseState", {}),
                    ("openOrders", {"dex": "ALL_DEXS"}),
                ):
                    await socket.send_json(
                        {
                            "method": "subscribe",
                            "subscription": {
                                "type": channel,
                                "user": self.wallet,
                                **filters,
                            },
                        }
                    )
                views = {}
                while len(views) < 2:
                    message = await socket.receive_json()
                    channel = message["channel"]
                    if channel in {"allDexsClearinghouseState", "openOrders"}:
                        data = message["data"]
                        if data["user"].lower() != self.wallet:
                            raise TradingWriteBlocked(
                                "Unexpected Hyperliquid account snapshot"
                            )
                        views[channel] = data
                    elif channel == "error":
                        raise TradingWriteBlocked(
                            "Hyperliquid refused the account snapshot"
                        )
                return views["allDexsClearinghouseState"]["clearinghouseStates"], views[
                    "openOrders"
                ]

    async def _testnet_obligation_views(self, scopes):
        reports, order_view = await self._testnet_snapshot()
        states = dict(reports)
        if len(states) != len(reports) or set(states) != set(scopes):
            raise TradingWriteBlocked("Incomplete Hyperliquid Testnet DEX snapshot")
        for dex, state in states.items():
            positions = state["assetPositions"]
            if not isinstance(positions, list) or (dex and positions):
                raise TradingWriteBlocked(
                    "Unsupported Hyperliquid Testnet DEX positions"
                )
        orders = order_view["orders"]
        if (
            order_view.get("dex") != "ALL_DEXS"
            or not isinstance(orders, list)
            or len(orders) >= 2000
        ):
            raise TradingWriteBlocked("Incomplete Hyperliquid Testnet order snapshot")
        for row in orders:
            self._symbol(row["coin"])
        detailed = await self._info("frontendOpenOrders", user=self.wallet, dex="")
        if not isinstance(detailed, list) or sorted(
            row["oid"] for row in detailed
        ) != sorted(row["oid"] for row in orders):
            raise TradingWriteBlocked(
                "Hyperliquid Testnet open order snapshots disagree"
            )
        return states[""], detailed

    async def obligations(self):
        dexes = await self._info("perpDexs")
        if (
            not isinstance(dexes, list)
            or not dexes
            or dexes[0] is not None
            or len(dexes) > (1024 if self.environment == "testnet" else 64)
        ):
            raise TradingWriteBlocked("Incomplete Hyperliquid DEX inventory")
        scopes = ["", *(row["name"] for row in dexes[1:])]
        if len(set(scopes)) != len(scopes) or any(
            not isinstance(dex, str) for dex in scopes
        ):
            raise TradingWriteBlocked("Invalid Hyperliquid DEX inventory")
        if self.environment == "testnet":
            view, active = await self._testnet_obligation_views(scopes)
            return self._parse_obligation_view(view, active, "")
        for dex in scopes:
            view = await self._info("clearinghouseState", user=self.wallet, dex=dex)
            active = await self._info("frontendOpenOrders", user=self.wallet, dex=dex)
            positions, orders = self._parse_obligation_view(view, active, dex)
            if not dex:
                native_positions, native_orders = positions, orders
        return native_positions, native_orders

    def _parse_obligation_view(self, view, active, dex):
        positions, orders = {}, {}
        raw_positions = view["assetPositions"]
        if (
            not isinstance(raw_positions, list)
            or not isinstance(active, list)
            or len(active) >= 2000
        ):
            raise TradingWriteBlocked("Incomplete Hyperliquid obligations snapshot")
        if dex and (raw_positions or active):
            raise TradingWriteBlocked(
                "The account has obligations on another Hyperliquid DEX"
            )
        for row in raw_positions:
            item = row["position"]
            symbol = self._symbol(item["coin"])
            amount, price = (
                self._decimal(item["szi"]),
                self._decimal(item["entryPx"]),
            )
            if (
                row["type"] != "oneWay"
                or not amount
                or price <= 0
                or symbol in positions
            ):
                raise TradingWriteBlocked("Unsupported Hyperliquid open position")
            positions[symbol] = amount, price
        for item in active:
            symbol = self._symbol(item["coin"])
            trigger = item["isTrigger"]
            order_type = {"Limit": "LIMIT", "Stop Market": "STOP_MARKET"}.get(
                item["orderType"]
            )
            side = {"B": "BUY", "A": "SELL"}.get(item["side"])
            key = symbol, trigger, str(item["oid"])
            orig, left = self._decimal(item["origSz"]), self._decimal(item["sz"])
            if (
                type(trigger) is not bool
                or not order_type
                or not side
                or trigger != (order_type == "STOP_MARKET")
                or item["isPositionTpsl"] is not False
                or type(item["reduceOnly"]) is not bool
                or not re.fullmatch(r"[1-9][0-9]*", key[2])
                or key in orders
                or orig <= 0
                or not 0 < left <= orig
            ):
                raise TradingWriteBlocked("Unsupported Hyperliquid resting order")
            orders[key] = (
                side,
                item["reduceOnly"],
                False,
                order_type,
                orig,
                self._decimal(item["triggerPx"]),
                self._decimal(item["limitPx"]),
                orig - left,
            )
        return positions, orders

    async def verify_checkpoint(self, snapshot):
        # CCXT uses significant digits on Hyperliquid perpetuals. The
        # checkpoint can hold the strategy's limit target before formatting.
        # Reproduce the order wire precision and still require exact match
        # against the exchange order with the recorded ID.
        expected = deepcopy(snapshot)
        for position in (expected or {}).get("active_positions", {}).values():
            pending_tp = [
                order
                for order in position.get("partial_tp_orders", [])
                if order.get("order_id")
                and order["status"] in {"PENDING", "NEW", "PARTIALLY_FILLED"}
            ]
            if pending_tp:
                client = self.executor._exchange
                await client.load_markets()
                symbol = self.executor._normalize_symbol(position["symbol"])
                for order in pending_tp:
                    order["target_price"] = client.price_to_precision(
                        symbol, order["target_price"]
                    )
        await verify_obligations(self, expected)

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

    async def _lookup(self, symbol, algo, oid, *, by_client=False):
        state = await self._info("orderStatus", user=self.wallet, oid=oid)
        if state.get("status") == "unknownOid":
            return None
        if state.get("status") != "order":
            raise TradingWriteBlocked("Hyperliquid did not identify the order")
        result = state["order"]
        order = result["order"]
        observed = order["cloid"] if by_client else order["oid"]
        if (
            str(observed) != str(oid)
            or self._symbol(order["coin"]) != symbol
            or order["isTrigger"] is not algo
        ):
            raise TradingWriteBlocked(
                "Hyperliquid order evidence does not match the journal"
            )
        return result["status"]

    async def has_order(self, symbol, client_id, algo):
        oid = self.executor.format_client_order_id(client_id)
        return await self._lookup(symbol, algo, oid, by_client=True) is not None

    async def cancel_is_terminal(self, item):
        by_client = not item.exchange_order_ref
        oid = (
            self.executor.format_client_order_id(item.client_order_ref)
            if by_client
            else int(item.exchange_order_ref)
        )
        return (
            await self._lookup(item.symbol, item.is_algo, oid, by_client=by_client)
            in self.terminal_orders
        )
