"""Compare native PERP order/position obligations before a managed hedge write."""

from __future__ import annotations

from decimal import Decimal, localcontext

from .catalog import (
    NativeReadUnavailable,
    NativeVenueError,
    amount_string,
    decimal,
    integer,
    positive,
)
from .execution import IndeterminateOrder
from .ownership_bridge import account_scope
from .public import native_read_boundary
from .signing import risex_client_id

_TERMINAL = {"FILLED", "CANCELED", "EXPIRED", "REJECTED"}


def decibel_order(market, row, *, is_open=False):
    if (
        row.get("asset_type") not in (None, "perp")
        or type(row.get("is_buy")) is not bool
        or type(row.get("is_tpsl")) is not bool
    ):
        raise NativeVenueError("Decibel order lacks a confirmed perpetual scope")
    orig_raw, left_raw = row.get("orig_size"), row.get("remaining_size")
    if (orig_raw is None) != (left_raw is None):
        raise NativeVenueError("Incomplete Decibel remaining quantity evidence")
    size = decimal(orig_raw) if orig_raw is not None else None
    left = decimal(left_raw) if left_raw is not None else None
    if size is not None and not 0 <= left <= size:
        raise NativeVenueError("Invalid Decibel remaining quantity")
    executed = size - left if size is not None else None
    is_algo = row["is_tpsl"]
    if not is_algo and size is None:
        raise NativeVenueError("Normal Decibel order has no quantity evidence")
    oid = str(integer(row["order_id"], 1, 2**128 - 1))
    flavor, trigger = str(row.get("order_type") or "").upper(), None
    if is_algo:
        # Use an explicit TP/SL ID association. The direction of a trigger alone
        # cannot identify it (trigger may be an entry or a different strategy).
        tp, sl = (
            str(row.get("tp_order_id") or "") == oid,
            str(row.get("sl_order_id") or "") == oid,
        )
        if tp == sl:
            raise NativeVenueError(
                "Decibel protective order kind is not tied to this ID"
            )
        trigger = positive(row["tp_trigger_price" if tp else "sl_trigger_price"])
        price = decimal(row.get("tp_limit_price" if tp else "sl_limit_price") or "0")
        flavor = ("TAKE_PROFIT" if tp else "STOP") + ("" if price else "_MARKET")
    else:
        price = decimal(row["price"])
        if flavor not in {"LIMIT", "MARKET", "IOC", "GTC", "POST_ONLY", ""}:
            raise NativeVenueError("Unknown Decibel order kind")
        if flavor in {"GTC", "POST_ONLY"}:
            flavor = "LIMIT"
    status = {
        "ACKNOWLEDGED": "PARTIALLY_FILLED" if executed else "NEW",
        "OPEN": "PARTIALLY_FILLED" if executed else "NEW",
        "FILLED": "FILLED",
        "CANCELLED": "CANCELED",
        "CANCELED": "CANCELED",
        "REJECTED": "REJECTED",
    }.get(str(row.get("status", "")).upper())
    if is_open:
        status = "PARTIALLY_FILLED" if executed else "NEW"
    if not status or (status == "FILLED" and left):
        raise NativeVenueError("Unknown or inconsistent Decibel order state")
    return {
        "symbol": market.symbol,
        "marketId": market.native_id,
        "orderId": oid,
        "clientOrderId": row.get("client_order_id"),
        "price": amount_string(price),
        "avgPrice": None,
        "status": status,
        "origQty": amount_string(size) if size is not None else None,
        "executedQty": amount_string(executed) if executed is not None else None,
        "remainingQty": amount_string(left) if left is not None else None,
        "side": "BUY" if row["is_buy"] else "SELL",
        "type": flavor or None,
        "reduceOnly": row.get("is_reduce_only"),
        "isAlgo": is_algo,
        "triggerPrice": amount_string(trigger) if trigger else None,
        "transactTime": integer(row["unix_ms"], 1, 2**53 - 1),
        "chainVersion": integer(row["transaction_version"], 0, 2**64 - 1)
        if row.get("transaction_version") is not None
        else None,
        "quoteAsset": market.quote,
    }


def check_protective_position(positions, *, symbol, buy, amount):
    rows = [p for p in positions if p["symbol"] == symbol and decimal(p["positionAmt"])]
    if (
        len(rows) != 1
        or rows[0]["positionSide"] != "BOTH"
        or (decimal(rows[0]["positionAmt"]) < 0) != buy
        or amount > abs(decimal(rows[0]["positionAmt"]))
    ):
        raise NativeVenueError(
            "Protection requires an exact one-way position it can only reduce"
        )
    return rows[0]


class NativeOrderEvidence:
    """Adapter to the same ownership checkpoints used by CCXT venues.

    An unavailable conditional order read, missing quantity, or inconsistent
    scoped evidence blocks the gate rather than pretending the account is flat.
    """

    async_cancel = False

    def __init__(self, adapter, verifier=None):
        self.executor = adapter
        self.accounts = adapter.accounts
        self.network = self.accounts.network
        self._verifier = verifier

    async def canonical_symbol(self, value):
        return (await self.accounts.public.catalog()).resolve(value).symbol

    async def account_scope(self):
        with native_read_boundary("Native account scope"):
            return await self._read_account_scope()

    async def _read_account_scope(self):
        await self.accounts.verify_binding()
        if self._verifier:
            await self._verifier()
        return account_scope(self.network, self.accounts.account)

    async def _open(self, symbol=None):
        with native_read_boundary("Native open"):
            return await self._read_open(symbol)

    async def _read_open(self, symbol=None):
        conditions = await self.executor.get_open_algo_orders(symbol)
        rows = [
            o for o in await self.accounts.open_orders(symbol) if not o.get("isAlgo")
        ] + conditions
        result = {}
        for row in rows:
            key = (row["symbol"], row.get("isAlgo") is True, str(row["orderId"]))
            if not key[2] or key[2] == "None" or key in result:
                raise NativeVenueError(
                    "Duplicate or missing exact order reference in native venue read"
                )
            result[key] = row
        return result

    async def open_order_refs(self, symbol=None):
        return [(ref, algo) for _, algo, ref in await self._open(symbol)]

    async def has_open_orders(self, symbol=None):
        return bool(await self.open_order_refs(symbol))

    async def is_flat(self):
        with native_read_boundary("Native is flat"):
            return await self._read_is_flat()

    async def _read_is_flat(self):
        positions = await self.accounts.positions()
        return (
            not any(decimal(q["positionAmt"]) for q in positions)
            and not await self.has_open_orders()
        )

    async def obligations(self):
        with native_read_boundary("Native obligations"):
            return await self._read_obligations()

    async def _read_positions(self):
        positions = {}
        for row in await self.accounts.positions():
            symbol, size = row["symbol"], decimal(row["positionAmt"])
            if row["positionSide"] != "BOTH" or symbol in positions:
                raise NativeVenueError(
                    "Managed native positions must be one-way and unique"
                )
            if size:
                positions[symbol] = size, positive(row["entryPrice"])
        return positions

    @staticmethod
    def _risex_open_order_matches(row, exact, symbol, ref):
        return (
            exact is not None
            and exact.get("isAlgo") is False
            and exact["symbol"] == symbol
            and str(exact["orderId"]) == ref
            and exact["side"] == row["side"]
            and exact["reduceOnly"] is row["reduceOnly"]
            and decimal(exact["price"]) == decimal(row["price"])
            and (
                not row.get("marketId")
                or not exact.get("marketId")
                or str(row["marketId"]) == str(exact["marketId"])
            )
            and (
                row.get("clientOrderId") in (None, "", "0")
                or exact.get("clientOrderId") in (None, "", "0")
                or str(row["clientOrderId"]) == str(exact["clientOrderId"])
            )
        )

    async def _prove_risex_original_sized_partial(self, row, exact, positions):
        """The perp open-book API exposes only size_steps, not filled/remaining_steps.

        A stable original-size observation is not itself remaining quantity
        evidence. For a partial order, accept it only with separate exact
        scoped fill history and unchanged re-reads of identity, cumulative
        order quantities and the entire signed position snapshot. Never
        infer fills from a book size or waive arbitrary size mismatches.
        """
        symbol, ref = row["symbol"], str(row["orderId"])
        qty, filled = positive(exact["origQty"]), decimal(exact["executedQty"])
        raw = positive(row["remainingQty"])
        if exact["status"] != "PARTIALLY_FILLED" or not 0 < filled < qty or raw != qty:
            raise NativeReadUnavailable(
                f"RISEx resting quantity and exact order history do not agree "
                f"(book={raw}, orig={qty}, filled={filled})"
            )
        market = (await self.accounts.public.catalog()).resolve(symbol)
        if (
            str(row.get("marketId")) != market.native_id
            or str(exact.get("marketId")) != market.native_id
            or exact.get("type") != "LIMIT"
        ):
            raise NativeVenueError(
                "RISEx partial order has no exact contract/resting identity"
            )
        integer(row.get("restingOrderId"), 1, 2**256 - 1)
        if exact.get("avgPrice") is None or exact.get("transactTime") is None:
            raise NativeReadUnavailable(
                "RISEx partial order has no cumulative execution price or time"
            )
        if qty % market.lot or filled % market.lot:
            raise NativeReadUnavailable(
                "RISEx original-sized partial order is not lot-aligned"
            )
        trades = [
            trade
            for trade in await self.accounts.trade_history(symbol, limit=200)
            if str(trade.get("order")) == ref
        ]
        seen = set()
        with localcontext() as context:
            context.prec = 60
            total = Decimal(0)
            value = Decimal(0)
            for trade in trades:
                trade_id = trade.get("id")
                amount = positive(trade["amount"])
                if (
                    trade_id is None
                    or str(trade_id).strip().lower() in {"", "0", "none", "null"}
                    or trade_id in seen
                    or trade["symbol"] != market.pair
                    or trade["side"] != exact["side"].lower()
                    or amount % market.lot
                    or int(trade["timestamp"]) < int(exact["transactTime"])
                ):
                    raise NativeReadUnavailable(
                        "RISEx original-sized partial fill evidence is inconsistent"
                    )
                seen.add(trade_id)
                total += amount
                value += amount * positive(trade["price"])
            if total != filled or abs(
                value / total - positive(exact["avgPrice"])
            ) > Decimal("0.000000000000000001"):
                raise NativeReadUnavailable(
                    "RISEx original-sized partial lacks exact cumulative fill proof"
                )

        live = [
            candidate
            for candidate in await self.accounts.open_orders(symbol)
            if str(candidate["orderId"]) == ref
        ]
        refreshed = await self.accounts.order(symbol, ref)
        if refreshed and not self._risex_open_order_matches(
            row, refreshed, symbol, ref
        ):
            raise NativeVenueError("RISEx exact order identity or terms mismatch")
        if (
            len(live) != 1
            or not self._risex_open_order_matches(live[0], exact, symbol, ref)
            or str(live[0].get("marketId")) != market.native_id
            or live[0].get("restingOrderId") != row.get("restingOrderId")
            or decimal(live[0]["remainingQty"]) not in (qty, qty - filled)
            or not refreshed
            or str(refreshed.get("marketId")) != market.native_id
            or refreshed.get("type") != "LIMIT"
            or refreshed.get("transactTime") != exact["transactTime"]
            or str(refreshed.get("clientOrderId") or "")
            != str(exact.get("clientOrderId") or "")
            or refreshed["status"] != exact["status"]
            or decimal(refreshed["origQty"]) != qty
            or decimal(refreshed["executedQty"]) != filled
            or refreshed.get("avgPrice") is None
            or decimal(refreshed["avgPrice"]) != decimal(exact["avgPrice"])
            or await self._read_positions() != positions
        ):
            raise NativeReadUnavailable(
                "RISEx original-sized partial changed during exact fill verification"
            )
        return refreshed

    async def _read_obligations(self):
        positions, orders = await self._read_positions(), {}
        for key, row in (await self._open()).items():
            symbol, algo, ref = key
            if (
                self.network.venue == "risex"
                and not algo
                and row.get("origQty") is None
                and row.get("remainingQty") is not None
            ):
                # The on-chain open-orders endpoint only exposes size_steps.
                # Use exact immutable order IDs and independently verified
                # cumulative history, never infer execution from book steps.
                exact = await self.accounts.order(symbol, ref)
                if exact and not self._risex_open_order_matches(
                    row, exact, symbol, ref
                ):
                    raise NativeVenueError(
                        "RISEx exact order identity or terms mismatch"
                    )
                if not exact or exact.get("status") not in {"NEW", "PARTIALLY_FILLED"}:
                    raise NativeReadUnavailable(
                        "RISEx resting quantity and exact order history do not agree"
                    )
                if decimal(exact["origQty"]) - decimal(exact["executedQty"]) != decimal(
                    row["remainingQty"]
                ):
                    exact = await self._prove_risex_original_sized_partial(
                        row, exact, positions
                    )
                row = {**row, **exact}
            side, reduce = row.get("side"), row.get("reduceOnly")
            if side not in {"BUY", "SELL"} or type(reduce) is not bool:
                raise NativeVenueError(
                    "Native checkpoint lacks explicit side or reduce-only state"
                )
            kind = row.get("type")
            trigger = (
                decimal(row["triggerPrice"])
                if row.get("triggerPrice") is not None
                else decimal(0)
            )
            price = decimal(row["price"])
            if kind not in {
                "LIMIT",
                "STOP_MARKET",
                "TAKE_PROFIT_MARKET",
                "STOP",
                "TAKE_PROFIT",
            }:
                raise NativeVenueError("Unsupported exact native checkpoint order type")
            if algo and (
                trigger <= 0 or reduce is not True or row.get("conditionArmed") is False
            ):
                raise NativeVenueError(
                    "Native conditional checkpoint lacks confirmed protection"
                )
            # Do not invent original amounts or replace unknown with zero.
            if row.get("origQty") is None or row.get("executedQty") is None:
                raise NativeVenueError(
                    "Ownership cannot recover a native order without exact total and filled sizes"
                )
            qty, filled = positive(row["origQty"]), decimal(row["executedQty"])
            if not 0 <= filled < qty:
                raise NativeVenueError("Native checkpoint contains a terminal order")
            orders[key] = (side, reduce, False, kind, qty, trigger, price, filled)
        return positions, orders

    async def _find_by_client(self, symbol, ref, algo):
        if not ref:
            return None
        if self.network.venue == "risex" and not algo:
            prefix = ":".join(
                (
                    self.network.venue,
                    self.network.name,
                    str(self.network.chain_id),
                    self.accounts.account,
                )
            )
            ref = str(risex_client_id(prefix, ref))
        if algo and self.network.venue == "risex":
            # The venue doesn't accept a durable client ID for these UUIDs.
            # Similarity by trigger+size is not proof after a timeout.
            raise IndeterminateOrder(
                "RISEx TP/SL requires an acknowledged venue order ID"
            )
        return await self.accounts.order_by_client(symbol, ref)

    async def terminal_hedge_order(self, symbol, client_ref):
        with native_read_boundary("Native terminal hedge order"):
            return await self._read_terminal_hedge_order(symbol, client_ref)

    async def _read_terminal_hedge_order(self, symbol, client_ref):
        """Prove exact normal order state after an interrupted native IOC.

        A durable client ID locates an order only in this account and market.
        Decibel's REST average is not accepted as an execution price.
        No absent or still-open order is converted into a no-fill result.
        """
        row = await self._find_by_client(symbol, client_ref, False)
        if (
            not row
            or row.get("isAlgo") is not False
            or row.get("symbol") != symbol
            or row.get("status") not in _TERMINAL
            or row.get("quoteAsset") != "USDC"
            or not row.get("orderId")
        ):
            raise IndeterminateOrder(
                "Native IOC still needs exact terminal reconciliation"
            )
        result = {**row, "clientOrderId": client_ref}
        if decimal(row["executedQty"]) > 0:
            if self.network.venue == "decibel":
                market = (await self.accounts.public.catalog()).resolve(symbol)
                verified = self.accounts.get_proven_decibel_ioc(
                    market, order_id=row["orderId"]
                )
                if verified is not None and verified["clientOrderId"] == client_ref:
                    result["avgPrice"] = amount_string(positive(verified["avgPrice"]))
                else:
                    result[
                        "avgPrice"
                    ] = await self.executor.execution_average_for_order(result)
            else:
                positive(row["avgPrice"])
        return result

    async def has_order(self, symbol, client_id, algo):
        with native_read_boundary("Native has order"):
            return await self._read_has_order(symbol, client_id, algo)

    async def _read_has_order(self, symbol, client_id, algo):
        row = await self._find_by_client(symbol, client_id, algo)
        return bool(row and row.get("orderId") and row.get("isAlgo") is bool(algo))

    async def cancel_is_terminal(self, item):
        with native_read_boundary("Native cancel is terminal"):
            return await self._read_cancel_is_terminal(item)

    async def _read_cancel_is_terminal(self, item):
        if item.exchange_order_ref:
            row = await (
                self.accounts.conditional_order if item.is_algo else self.accounts.order
            )(item.symbol, item.exchange_order_ref)
        else:
            row = await self._find_by_client(
                item.symbol, item.client_order_ref, item.is_algo
            )
        return bool(
            row and row.get("isAlgo") is item.is_algo and row.get("status") in _TERMINAL
        )

    async def stop_execution_ref(self, symbol, reference):
        with native_read_boundary("Native stop execution ref"):
            return await self._read_stop_execution_ref(symbol, reference)

    async def _read_stop_execution_ref(self, symbol, reference):
        row = await self.accounts.conditional_order(symbol, reference)
        if row and row.get("isAlgo") is True and row["status"] == "FILLED":
            return row.get("executionOrderId")
        return None

    async def verify_checkpoint(self, snapshot):
        from bot_module.trading_ownership import TradingWriteBlocked, checkpoint_matches

        first = await self.obligations()
        second = await self.obligations()
        if first != second:
            raise NativeReadUnavailable(
                "Native exchange obligations changed during verification"
            )
        if not checkpoint_matches(snapshot, *second):
            raise TradingWriteBlocked(
                "Exchange obligations differ from the durable checkpoint"
            )
        return second
