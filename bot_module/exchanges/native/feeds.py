"""Read-only native feed codecs. State never survives a socket reconnect."""

from __future__ import annotations

from collections import OrderedDict
from decimal import Decimal
from typing import Any

from .catalog import (
    Market,
    NativeVenueError,
    amount_string,
    aptos_address,
    decimal,
    integer,
    positive,
)


class Book:
    def __init__(self, market: Market):
        self.market = market
        self.bids: dict[Decimal, Decimal] = {}
        self.asks: dict[Decimal, Decimal] = {}
        self.ready = False
        self.cursor: tuple[int, int] | None = None

    @staticmethod
    def _apply(dst, rows, size_key):
        for row in rows:
            price, size = positive(row["price"]), decimal(row[size_key])
            if size < 0:
                raise NativeVenueError("Negative book quantity")
            if size:
                dst[price] = size
            else:
                dst.pop(price, None)

    def payload(self, timestamp: int) -> dict:
        return {
            "e": "depthUpdate",
            "s": self.market.symbol,
            "E": timestamp,
            "u": None,
            "b": [
                [amount_string(p), amount_string(q)]
                for p, q in sorted(self.bids.items(), reverse=True)
            ],
            "a": [
                [amount_string(p), amount_string(q)]
                for p, q in sorted(self.asks.items())
            ],
        }

    def risex(self, frame: dict) -> dict | None:
        if (
            frame.get("channel") != "orderbook"
            or str(frame.get("market_id")) != self.market.native_id
        ):
            return None
        kind = frame.get("type")
        if kind not in {"snapshot", "update"} or (kind == "update" and not self.ready):
            return None
        cursor = None
        if frame.get("block_number") is not None and frame.get("log_index") is not None:
            cursor = int(frame["block_number"]), int(frame["log_index"])
        if (
            kind == "update"
            and cursor is not None
            and self.cursor is not None
            and cursor < self.cursor
        ):
            raise NativeVenueError("RISEx book moved backwards; resubscribe")
        data = frame["data"]
        bids = {} if kind == "snapshot" else dict(self.bids)
        asks = {} if kind == "snapshot" else dict(self.asks)
        self._apply(bids, data["bids"], "quantity")
        self._apply(asks, data["asks"], "quantity")
        ts = integer(frame["worker_timestamp"], 1, 2**64 - 1) // 1_000_000
        self.bids, self.asks, self.ready = bids, asks, True
        self.cursor = (
            cursor if cursor is not None or kind == "snapshot" else self.cursor
        )
        return self.payload(ts)

    def decibel(self, frame: dict) -> dict | None:
        if frame.get("topic") not in {
            f"depth:{self.market.native_id}",
            f"depth:{self.market.native_id}:1",
        }:
            return None
        if "success" in frame:
            return None
        if aptos_address(frame["market"]) != self.market.native_id:
            return None
        bids, asks = {}, {}
        self._apply(bids, frame["bids"], "size")
        self._apply(asks, frame["asks"], "size")
        ts = integer(frame["unix_ms"], 1, 2**53 - 1)
        if self.cursor is not None and ts < self.cursor[0]:
            return None
        self.bids, self.asks, self.ready, self.cursor = bids, asks, True, (ts, 0)
        return self.payload(ts)


class Seen:
    def __init__(self, limit=2048):
        self.keys = OrderedDict()
        self.limit = limit

    def new(self, key):
        if key in self.keys:
            return False
        self.keys[key] = None
        if len(self.keys) > self.limit:
            self.keys.popitem(last=False)
        return True


def risex_trade(market: Market, frame: dict, seen: Seen) -> dict | None:
    if (frame.get("channel"), frame.get("type"), str(frame.get("market_id"))) != (
        "trades",
        "update",
        market.native_id,
    ):
        return None
    row = frame["data"]
    if not seen.new((str(frame["tx_hash"]), int(frame["log_index"]), str(row["id"]))):
        return None
    maker = integer(row["maker_side"], 0, 1)
    ts = integer(frame["worker_timestamp"], 1, 2**64 - 1) // 1_000_000
    return {
        "e": "aggTrade",
        "s": market.symbol,
        "a": str(row["id"]),
        "T": ts,
        "p": amount_string(positive(row["price"])),
        "q": amount_string(positive(row["size"])),
        "m": maker == 0,
        "timeSource": "venue_worker",
    }


def risex_mark(market: Market, frame: dict) -> dict | None:
    if frame.get("channel") != "oracle" or frame.get("type") != "update":
        return None
    data = frame["data"]
    row = data["prices"].get(market.native_id, {})
    if not row.get("mark_price"):
        return None
    return {
        "symbol": market.symbol,
        "kind": "mark",
        "price": amount_string(positive(row["mark_price"]).scaleb(-18)),
        "timestamp": integer(data["timestamp"], 1, 2**43) * 1000,
    }


def decibel_mark(market: Market, frame: dict) -> dict | None:
    if "success" in frame or frame.get("topic") != f"market_price:{market.native_id}":
        return None
    row = frame["price"]
    if aptos_address(row["market"]) != market.native_id:
        return None
    return {
        "symbol": market.symbol,
        "kind": "mark",
        "price": amount_string(positive(row["mark_px"])),
        "timestamp": integer(row["transaction_unix_ms"], 1, 2**53 - 1),
    }


def decibel_candle(row: dict) -> list:
    result = [integer(row["t"], 1, 2**53 - 1)] + [
        decimal(row[k]) for k in ("o", "h", "l", "c", "v")
    ]
    _, o, h, low, c, v = result
    if low <= 0 or low > min(o, c) or h < max(o, c) or v < 0:
        raise NativeVenueError("Malformed Decibel candle")
    return result


class CandleSequence:
    """Emit a prior bucket as closed only when the next bucket is observed."""

    def __init__(self, interval_ms: int):
        self.interval_ms = interval_ms
        self.last: list | None = None

    @staticmethod
    def payload(row: list, closed: bool) -> dict:
        ts, o, h, low, c, v = row
        return {
            "e": "kline",
            "k": {
                "t": ts,
                "o": amount_string(o),
                "h": amount_string(h),
                "l": amount_string(low),
                "c": amount_string(c),
                "v": amount_string(v),
                "x": closed,
            },
        }

    def update(self, row: list) -> list[dict[str, Any]]:
        old = self.last
        if old and row[0] < old[0]:
            return []
        if old and row[0] - old[0] > self.interval_ms:
            raise NativeVenueError("Candle gap; backfill required")
        self.last = row
        result = [self.payload(old, True)] if old and row[0] > old[0] else []
        result.append(self.payload(row, False))
        return result


class RestCandleCursor:
    """Advance only over authoritative chart rows. Never synthesize empty bars."""

    def __init__(self, interval_ms, *, settle_ms=3000):
        self.interval_ms = interval_ms
        self.settle_ms = settle_ms
        self.closed_at = None
        self.provisional = None

    def update(self, rows, now_ms):
        out = []
        final_bound = now_ms - self.interval_ms - self.settle_ms
        for row in sorted(rows, key=lambda r: r[0]):
            t = row[0]
            if t > now_ms:
                raise NativeVenueError("Venue chart has a future candle timestamp")
            if self.closed_at is not None and t <= self.closed_at:
                continue
            if t <= final_bound:
                if (
                    self.closed_at is not None
                    and t - self.closed_at != self.interval_ms
                ):
                    raise NativeVenueError(
                        "Venue chart is missing a closed candle; explicit backfill is required"
                    )
                self.closed_at = t
                out.append(CandleSequence.payload(row, True))
                if self.provisional is not None and self.provisional[0] <= t:
                    self.provisional = None
            elif self.provisional != row:
                self.provisional = row
                out.append(CandleSequence.payload(row, False))
        for value in out:
            value["source"] = "venue-chart-poll"
        return out
