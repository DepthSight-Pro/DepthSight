"""DepthSight-facing native account/execution adapter with injected write protection.

A native trading node must provide an authenticated account binding, one-shot
transport, persistent ownership journal, and independent authorization reader.
No unset hook permits a wire mutation.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass
import time
import logging

from .accounts import NativeAccounts
from .catalog import NativeVenueError, Network, decimal, integer, positive
from .execution import Intent
from .protection import ProtectiveIntent
from .signing import risex_client_id
from .order_events import OrderFeed, order_stream

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class VerifiedNativeBinding:
    """Internal server-side result of wallet/ownership verification, not a request schema."""

    network: Network
    account: str
    owner_wallet: str
    owner_verified: bool
    place_protected: object | None = None
    cancel_protected: object | None = None


class NativePerpAdapter:
    market_type = "futures_usdtm"
    supports_positions = True
    supports_shorting = True

    def __init__(
        self,
        accounts: NativeAccounts,
        *,
        place_protected=None,
        cancel_protected=None,
        close_protected=None,
        market_price_cap_bps=None,
        testnet_entry_tp_guard_fraction=None,
        execution_price=None,
    ):
        self.accounts = accounts
        self.public = accounts.public
        self.exchange_id = self.public.exchange_id
        self.sandbox = self.public.sandbox
        self._place = place_protected
        self._cancel = cancel_protected
        self._close_protected = close_protected
        self._execution_price = execution_price
        # Managed Mainnet and Testnet both require a bounded fallback IOC.
        # Validate the network here (before any risk or journal operation) and
        # keep the same tighter production band as native_ioc_bound().
        self._market_cap = None
        if market_price_cap_bps is not None:
            network = accounts.network
            if (
                network != self.public.network
                or network.name not in {"mainnet", "testnet"}
                or self.sandbox is not (network.name == "testnet")
            ):
                raise NativeVenueError("Native IOC cap requires a consistent network")
            self._market_cap = integer(
                market_price_cap_bps, 1, 500 if self.sandbox else 100
            )
        self.testnet_entry_tp_guard_fraction = None
        if testnet_entry_tp_guard_fraction is not None:
            if accounts.network.name != "testnet" or not self.sandbox:
                raise NativeVenueError("Testnet entry policy cannot apply to Mainnet")
            fraction = decimal(testnet_entry_tp_guard_fraction)
            if not 0 <= fraction <= 1:
                raise NativeVenueError(
                    "Testnet entry TP guard fraction must be between 0 and 1"
                )
            self.testnet_entry_tp_guard_fraction = fraction
        self._task = None
        self._last_order_message = 0.0

    def supports_public_stream(self, kind):
        return self.public.supports_public_stream(kind)

    def stream_public(self, symbol, data_type):
        return self.public.stream_public(symbol, data_type)

    async def fetch_exchange_info(self, force_update=False, specific_market_type=None):
        return await self.public.fetch_exchange_info(force_update, specific_market_type)

    async def get_symbol_info(self, symbol):
        return await self.public.get_symbol_info(symbol)

    async def get_tick_size(self, symbol):
        return await self.public.get_tick_size(symbol)

    async def get_lot_size_params(self, symbol):
        return await self.public.get_lot_size_params(symbol)

    async def get_ticker_price(self, symbol):
        return await self.public.get_ticker_price(symbol)

    async def fetch_ohlcv(self, symbol, timeframe, since=None, limit=None, params=None):
        return await self.public.fetch_ohlcv(symbol, timeframe, since, limit, params)

    async def get_account_balance(self):
        return await self.accounts.balance()

    async def get_open_positions(self):
        return await self.accounts.positions()

    async def get_open_orders(self, symbol=None):
        return [
            order
            for order in await self.accounts.open_orders(symbol)
            if not order.get("isAlgo")
        ]

    async def get_open_algo_orders(self, symbol=None):
        return await self.accounts.conditional_orders(symbol)

    async def get_order_info(self, symbol, order_id):
        return await self.accounts.order(symbol, order_id) or {}

    async def fetch_order_event(self, symbol, order_id):
        """Translate only an exact scoped order read, not an open-list absence."""
        if not order_id:
            return None
        row = await self.accounts.order(symbol, order_id)
        if not row or row.get("isAlgo") is not False:
            return None  # Conditional execution needs its separately linked book ID.
        if str(row.get("orderId")) != str(order_id) or row.get("symbol") != symbol:
            raise NativeVenueError("Native order event identity mismatch")
        qty, filled = positive(row["origQty"]), decimal(row["executedQty"])
        status, side = row["status"], row["side"]
        if (
            side not in {"BUY", "SELL"}
            or type(row.get("reduceOnly")) is not bool
            or status
            not in {
                "NEW",
                "PARTIALLY_FILLED",
                "FILLED",
                "CANCELED",
                "EXPIRED",
                "REJECTED",
            }
            or not 0 <= filled <= qty
            or (status == "FILLED" and filled != qty)
            or (status == "NEW" and filled)
            or (status == "PARTIALLY_FILLED" and not 0 < filled < qty)
        ):
            raise NativeVenueError("Inconsistent native normal-order evidence")
        average = "0"
        if filled:
            # Decibel order index entries expose remaining size but not average.
            # Only the existing independent exact-order execution reader can fill it.
            average = (
                await self.execution_average_for_order(row)
                if self.exchange_id == "decibel"
                else row["avgPrice"]
            )
            average = str(positive(average))
        return {
            "e": "ORDER_TRADE_UPDATE",
            "E": row["transactTime"],
            "o": {
                "s": symbol,
                "i": str(order_id),
                "c": str(row.get("clientOrderId") or ""),
                "S": side,
                "o": row.get("type"),
                "ot": row.get("type"),
                "X": status,
                "x": "TRADE" if filled else status,
                "q": str(qty),
                "z": str(filled),
                "p": row["price"],
                "ap": average,
                "R": row["reduceOnly"],
            },
        }

    async def execution_average_for_order(self, row):
        if self._execution_price is None:
            raise NativeVenueError(
                "Independent native execution average is unavailable"
            )
        return await self._execution_price(
            row["symbol"], row["orderId"], row["executedQty"], row["side"]
        )

    async def get_my_trades(self, symbol, limit=5):
        return await self.accounts.trade_history(symbol, limit=limit)

    async def managed_exit_trades(self, symbol, order_id):
        trades = await self.get_my_trades(symbol, limit=200)
        return [
            trade
            for trade in trades
            if trade["order"] == str(order_id) and trade["id"] is not None
        ]

    async def place_order(self, symbol, side, order_type, **kwargs):
        if self._place is None:
            raise NativeVenueError(
                "Native perpetual writes need the ownership-protected transport"
            )
        if side not in {"BUY", "SELL"} or kwargs.get("positionSide") not in (
            None,
            "BOTH",
        ):
            raise NativeVenueError(
                "Native perpetual orders require a one-way position and valid direction"
            )
        market = (await self.public.catalog()).resolve(symbol)
        cid = kwargs.get("newClientOrderId")

        def ccxt_flag(key):
            flag = kwargs.get(key, False)
            if type(flag) is bool:
                return flag
            if isinstance(flag, str) and flag.lower() in {"true", "false"}:
                return flag.lower() == "true"
            raise NativeVenueError("Malformed order flag")

        reduce, close = ccxt_flag("reduceOnly"), ccxt_flag("closePosition")
        if not isinstance(cid, str) or not cid:
            raise NativeVenueError("Validated durable client order ID required")

        if close:
            # Exchange-neutral controllers may pass closePosition rather than
            # quantity for stops. Snap the precise residual from this scope;
            # convert it only to a venue-native reduce-only order, never an
            # unscoped close-all request or an opposite-side entry.
            if order_type not in {"MARKET", "STOP_MARKET", "TAKE_PROFIT_MARKET"}:
                raise NativeVenueError(
                    "Native closePosition is only supported for market/protective exits"
                )
            rows = [
                p
                for p in await self.accounts.positions()
                if p["symbol"] == market.symbol and decimal(p["positionAmt"])
            ]
            if (
                len(rows) != 1
                or rows[0]["positionSide"] != "BOTH"
                or (decimal(rows[0]["positionAmt"]) < 0) != (side == "BUY")
            ):
                raise NativeVenueError(
                    "Cannot verify an exact same-venue residual to close"
                )
            qty = abs(decimal(rows[0]["positionAmt"]))
            if (
                kwargs.get("quantity") is not None
                and decimal(kwargs["quantity"]) != qty
            ):
                raise NativeVenueError(
                    "Explicit close quantity conflicts with the verified residual"
                )
            if market.size_lots(qty) * market.lot != qty:
                raise NativeVenueError(
                    "Exact residual is smaller than, or not aligned to, native order lot"
                )
            reduce = True
        else:
            qty = decimal(kwargs.get("quantity"))
        if order_type in {"STOP_MARKET", "TAKE_PROFIT_MARKET"}:
            replace_ref = kwargs.get("nativeReplaceStopOrderId")
            if replace_ref is not None and (
                order_type != "STOP_MARKET"
                or self.exchange_id != "decibel"
                or self.accounts.network.name != "testnet"
            ):
                raise NativeVenueError(
                    "In-place stop replacement requires Decibel Testnet"
                )
            if (
                reduce is not True
                or (kwargs.get("workingType") or "MARK_PRICE") != "MARK_PRICE"
            ):
                raise NativeVenueError(
                    "Native protection must be reduce-only and mark-triggered"
                )
            return await self._place(
                ProtectiveIntent(
                    market,
                    cid,
                    side == "BUY",
                    qty,
                    decimal(kwargs.get("stopPrice")),
                    order_type == "STOP_MARKET",
                    replace_order_id=replace_ref,
                )
            )
        if order_type == "LIMIT":
            bound = decimal(kwargs["price"])
            tif = str(kwargs.get("timeInForce") or "GTC").upper()
            if tif == "GTX" or ccxt_flag("postOnly"):
                if tif not in {"GTX", "GTC", "POST_ONLY"}:
                    raise NativeVenueError(
                        "Conflicting native post-only order parameters"
                    )
                tif = "POST_ONLY"
        elif order_type == "MARKET":
            requested = (
                kwargs.get("maxExecutionPrice")
                if side == "BUY"
                else kwargs.get("minExecutionPrice")
            )
            if requested is None and self._market_cap:
                from .hedge_contract import native_ioc_bound

                # A matching-book quote, not the oracle, anchors an exact
                # RISEx Testnet close. The resulting IOC is still bounded.
                use_book = (
                    close
                    and self.exchange_id == "risex"
                    and self.accounts.network.name == "testnet"
                )
                try:
                    if use_book:
                        anchor = await self.public.get_risex_testnet_execution_price(
                            market.symbol,
                            buy=side == "BUY",
                        )
                    else:
                        anchor = await self.public.get_mark_price_exact(market.symbol)
                    bound = native_ioc_bound(
                        market,
                        anchor,
                        buy=side == "BUY",
                        slippage_bps=self._market_cap,
                        testnet=self.accounts.network.name == "testnet",
                    )
                except Exception as exc:
                    from .ownership_bridge import NativeWriteNotSent

                    raise NativeWriteNotSent(
                        f"Bounded native quote unavailable before submission ({type(exc).__name__})"
                    ) from exc
                logger.info(
                    "Native IOC bound venue=%s network=%s symbol=%s side=%s anchor=%s "
                    "source=%s cap_bps=%s limit=%s quantity=%s",
                    self.exchange_id,
                    self.accounts.network.name,
                    market.symbol,
                    side,
                    anchor,
                    "execution_book" if use_book else "mark",
                    self._market_cap,
                    bound,
                    qty,
                )
            else:
                bound = decimal(requested)
            tif = "IOC"
        else:
            raise NativeVenueError("No verified native translation for this order type")
        future = (
            kwargs.get("native_gas_future_operations")
            if self.exchange_id == "decibel"
            else None
        )
        if future is not None and (
            type(future) is not int or not 1 <= future <= 512 or reduce
        ):
            from .ownership_bridge import NativeWriteNotSent

            raise NativeWriteNotSent("Invalid Decibel gas reserve operation plan")
        intent = Intent(market, cid, side == "BUY", qty, bound, tif, reduce, future)
        return await self._place(intent)

    async def cancel_order(
        self, symbol, orderId=None, origClientOrderId=None, is_algo_order=False
    ):
        if self._cancel is None:
            raise NativeVenueError(
                "Native cancellation needs the protected matching order route"
            )
        if orderId is None and not origClientOrderId:
            raise NativeVenueError("Cancellation requires a stable venue or client ID")
        if origClientOrderId and self.exchange_id == "risex" and not is_algo_order:
            net = self.accounts.network
            scope = ":".join(
                (net.venue, net.name, str(net.chain_id), self.accounts.account)
            )
            origClientOrderId = str(risex_client_id(scope, origClientOrderId))
        if origClientOrderId and is_algo_order and not orderId:
            raise NativeVenueError(
                "Conditional cancellation requires the venue order reference"
            )
        if is_algo_order:
            # Standalone native protections have no venue client-ref field.
            # Only the durable journal's exact venue order reference is valid.
            origClientOrderId = None
        rows = await (
            self.get_open_algo_orders if is_algo_order else self.get_open_orders
        )(symbol)
        matching = [
            row
            for row in rows
            if (orderId is None or str(row["orderId"]) == str(orderId))
            and (not origClientOrderId or row["clientOrderId"] == origClientOrderId)
            and row.get("isAlgo") is bool(is_algo_order)
        ]
        if len(matching) != 1:
            raise NativeVenueError("Cannot uniquely match the order to cancel")
        return await self._cancel(matching[0])

    async def cancel_all_open_orders(self, symbol):
        if self._cancel is None:
            raise NativeVenueError(
                "Native cancellation needs the protected matching order route"
            )
        # Enumerate both views; refuse a batch that could remove live protection.
        if await self.get_open_algo_orders(symbol):
            raise NativeVenueError("Use explicit ownership-scoped TP/SL cancellation")
        rows = await self.get_open_orders(symbol)
        if any(not r.get("orderId") or r.get("isAlgo") for r in rows):
            raise NativeVenueError(
                "Native batch cancellation cannot prove all order targets"
            )
        return {"symbol": symbol, "orders": [await self._cancel(row) for row in rows]}

    async def start_user_data_stream(self, callback):
        if self._task and not self._task.done():
            return self._task
        await self.accounts.verify_binding()
        feed = OrderFeed(
            self.accounts.account, self.accounts.network, await self.public.catalog()
        )

        async def listen():
            delay = 1
            while True:
                try:
                    async for event in order_stream(
                        self.accounts, feed, self._execution_price
                    ):
                        self._last_order_message = time.monotonic()
                        await callback(event)
                        delay = 1
                except asyncio.CancelledError:
                    raise
                except Exception:
                    # The controller can use exact order REST reconciliation
                    # while this subscription is disconnected.
                    self._last_order_message = 0.0
                await asyncio.sleep(delay)
                delay = min(15, delay * 2)

        self._task = asyncio.create_task(listen())
        return self._task

    def is_user_data_healthy(self):
        return bool(
            self._last_order_message
            and time.monotonic() - self._last_order_message < 30
        )

    async def stop_user_data_stream(self):
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        self._last_order_message = 0.0

    async def close(self):
        try:
            await self.stop_user_data_stream()
            if self._close_protected:
                await self._close_protected()
        finally:
            await self.public.close()
