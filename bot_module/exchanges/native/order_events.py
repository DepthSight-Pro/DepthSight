"""Native private order feed codec, preserving cumulative fills and cursor order."""

from __future__ import annotations
from collections import OrderedDict

from .catalog import NativeVenueError, amount_string, aptos_address, decimal, integer
from .signing import evm_address


class OrderFeed:
    """Dedup scoped order updates. Persisted REST reconciliation remains required."""

    def __init__(self, account, network, catalog):
        self.network = network
        self.catalog = catalog
        self.account = (evm_address if network.venue == "risex" else aptos_address)(
            account
        )
        self._last = OrderedDict()

    def _note(self, key, cursor, filled, status):
        previous = self._last.get(key)
        if previous is not None:
            if cursor < previous[0] or filled < previous[1]:
                return False
            if (
                cursor == previous[0]
                and filled == previous[1]
                and status == previous[2]
            ):
                return False
            if previous[2] in {"FILLED", "CANCELED", "REJECTED"} and status not in {
                "FILLED",
                "CANCELED",
                "REJECTED",
            }:
                return False
        self._last[key] = (cursor, filled, status)
        self._last.move_to_end(key)
        if len(self._last) > 4096:
            self._last.popitem(last=False)
        return True

    def _event(
        self,
        *,
        market,
        order,
        client,
        side,
        kind,
        status,
        amount,
        filled,
        price,
        average,
        ts,
        cursor,
        reduce_only,
    ):
        if (
            not order
            or not 0 <= filled <= amount
            or (status == "FILLED" and filled != amount)
        ):
            raise NativeVenueError("Inconsistent native order event")
        if side not in {"BUY", "SELL"} or type(reduce_only) is not bool:
            raise NativeVenueError("Unknown native order flags")
        if not self._note((market.native_id, str(order)), cursor, filled, status):
            return None
        return {
            "e": "ORDER_TRADE_UPDATE",
            "E": ts,
            "o": {
                "s": market.symbol,
                "i": str(order),
                "c": str(client or ""),
                "S": side,
                "o": kind,
                "ot": kind,  # Futures controller consumes the original order type.
                "X": status,
                "x": "TRADE" if status in {"PARTIALLY_FILLED", "FILLED"} else status,
                "q": amount_string(amount),
                "z": amount_string(filled),
                "p": amount_string(price),
                "ap": amount_string(average) if average is not None else None,
                "R": reduce_only,
            },
        }

    def risex(self, frame):
        if frame.get("channel") != "orders" or frame.get("type") not in {
            "snapshot",
            "update",
        }:
            return []
        out = []
        for row in frame["data"]:
            if evm_address(row["sender"]) != self.account:
                continue
            market = self.catalog.by_native_id.get(str(row["market_id"]))
            if not market:
                raise NativeVenueError("RISEx order feed references an unknown market")
            size, filled = decimal(row["size"]), decimal(row["filled_size"])
            status = {
                "ORDER_STATUS_OPEN": "PARTIALLY_FILLED" if filled else "NEW",
                "ORDER_STATUS_FILLED": "FILLED",
                "ORDER_STATUS_CANCELLED": "CANCELED",
            }.get(row["status"])
            if status is None:
                raise NativeVenueError("Unknown RISEx order event status")
            if filled and not decimal(row.get("avg_price") or 0) > 0:
                raise NativeVenueError(
                    "RISEx fill WS event has no trustworthy execution price"
                )
            event = self._event(
                market=market,
                order=row["id"],
                client=row.get("client_order_id"),
                side=row["side"],
                kind=row["type"],
                status=status,
                amount=size,
                filled=filled,
                price=row["price"],
                average=row.get("avg_price") or "0",
                ts=integer(row["created_at"], 1, 2**64 - 1) // 1_000_000,
                cursor=(int(row["block_number"]), int(row["log_index"])),
                reduce_only=row["reduce_only"],
            )
            if event:
                out.append(event)
        return out

    def decibel(self, frame):
        if "success" in frame or frame.get("topic") != f"order_updates:{self.account}":
            return []
        outer = frame["order"]
        row = outer["order"]
        if aptos_address(row["parent"]) != self.account or row.get(
            "asset_type"
        ) not in (None, "perp"):
            return []
        market = self.catalog.by_native_id.get(aptos_address(row["market"]))
        if not market:
            raise NativeVenueError("Decibel order feed references an unknown market")
        if row.get("is_tpsl") and (
            row.get("orig_size") is None or row.get("remaining_size") is None
        ):
            return []
        size, remaining = decimal(row["orig_size"]), decimal(row["remaining_size"])
        filled = size - remaining
        status = {
            "ACKNOWLEDGED": "PARTIALLY_FILLED" if filled else "NEW",
            "FILLED": "FILLED",
            "CANCELLED": "CANCELED",
            "CANCELED": "CANCELED",
            "REJECTED": "REJECTED",
        }.get(outer["status"].upper())
        if status is None:
            raise NativeVenueError("Unknown Decibel order event status")
        ts = integer(row["unix_ms"], 1, 2**53 - 1)
        event = self._event(
            market=market,
            order=row["order_id"],
            client=row.get("client_order_id"),
            side="BUY" if row["is_buy"] else "SELL",
            kind=row["order_type"].upper(),
            status=status,
            amount=size,
            filled=filled,
            price=row["price"],
            average=None if filled else "0",
            ts=ts,
            cursor=(integer(row["transaction_version"], 0, 2**64 - 1), ts),
            reduce_only=row["is_reduce_only"],
        )
        return [event] if event else []


async def order_stream(accounts, feed: OrderFeed, execution_price=None):
    await accounts.verify_binding()
    if accounts.network.venue == "risex":
        subscribe = {
            "method": "subscribe",
            "params": {"channel": "orders", "makers": [accounts.account]},
        }
        parse = feed.risex
    else:
        subscribe = {
            "method": "subscribe",
            "topic": f"order_updates:{accounts.account}",
        }
        parse = feed.decibel
    async for frame in accounts.public._frames(subscribe):
        for event in parse(frame):
            row = event["o"]
            if row["ap"] is None:
                if execution_price is None:
                    # A zero price could make the controller recognize a
                    # phantom close. Do not publish an unproved execution.
                    continue
                row["ap"] = await execution_price(
                    row["s"], row["i"], row["z"], row["S"]
                )
            yield event
