"""Perp-only market data; authenticated read gateway tokens stay on the worker."""

from __future__ import annotations

import asyncio
from contextlib import aclosing, contextmanager
from decimal import Decimal
import json
import os
import ssl
import time

import aiohttp

from .catalog import (
    NativeVenueError,
    NativeReadUnavailable,
    native_retryable_read_status,
    amount_string,
    decimal,
    integer,
    network_for,
    parse_decibel_catalog,
    parse_risex_catalog,
)
from .feeds import (
    Book,
    CandleSequence,
    RestCandleCursor,
    Seen,
    decibel_candle,
    decibel_mark,
    risex_mark,
    risex_trade,
)

INTERVAL_MS = {
    "1m": 60_000,
    "5m": 300_000,
    "15m": 900_000,
    "30m": 1_800_000,
    "1h": 3_600_000,
    "2h": 7_200_000,
    "4h": 14_400_000,
    "1d": 86_400_000,
    "1w": 604_800_000,
}

# The RISEx v2 chart silently falls back to 1m for 30m and 2h requests.
# Build these two resolutions only from complete pairs of verified venue bars.
_RISEX_DERIVED_STEPS = {
    INTERVAL_MS["30m"]: INTERVAL_MS["15m"],
    INTERVAL_MS["2h"]: INTERVAL_MS["1h"],
}


def decibel_api_token(network, env=os.environ):
    """A server-only key for the requested Decibel environment, without fallback."""
    if network.venue != "decibel":
        return None
    return (
        env.get("DECIBEL_GEOMI_" + network.name.upper() + "_API_KEY", "").strip()
        or None
    )


@contextmanager
def native_read_boundary(label):
    """Classify transport/server failures only inside trusted read-only paths.

    Do not interpret auth errors, schema failures or mutation errors as a
    transient read outage. The optional Aptos read SDK uses HTTPX/ApiError.
    """
    try:
        yield
    except NativeReadUnavailable:
        raise
    except Exception as exc:
        transient = isinstance(
            exc,
            (
                TimeoutError,
                ConnectionError,
                aiohttp.ClientConnectionError,
                aiohttp.ClientPayloadError,
            ),
        )
        if isinstance(exc, aiohttp.ClientResponseError):
            transient = native_retryable_read_status(exc.status)
        if isinstance(exc, aiohttp.ClientSSLError):
            transient = False
        try:
            import httpx
        except ImportError:
            pass
        else:
            if isinstance(
                exc,
                (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError),
            ):
                transient = True
            elif isinstance(exc, httpx.HTTPStatusError):
                transient = native_retryable_read_status(exc.response.status_code)
        # Import the optional SDK only for its own typed error, not on ordinary
        # RISEx reads. Never trust an arbitrary exception's status attribute.
        if exc.__class__.__module__ == "aptos_sdk.async_client":
            from aptos_sdk.async_client import ApiError

            if isinstance(exc, ApiError):
                transient = native_retryable_read_status(exc.status_code)
        # A certificate/TLS validation error is not an ordinary outage.
        cause = exc.__cause__
        while cause is not None:
            if isinstance(cause, ssl.SSLError):
                transient = False
                break
            cause = cause.__cause__
        if transient:
            raise NativeReadUnavailable(
                f"{label}: native read unavailable ({type(exc).__name__})"
            ) from exc
        raise


class NativePublicMarket:
    market_type = "futures_usdtm"
    supports_positions = True
    supports_shorting = True

    def __init__(self, exchange_id, *, sandbox=None, session=None, api_token=None):
        self.network = network_for(exchange_id, sandbox)
        self.exchange_id = self.network.venue
        self.sandbox = self.network.name == "testnet"
        self._session = session
        self._owns_session = session is None
        self._catalog = None
        self._catalog_expires = 0.0
        self._lock = asyncio.Lock()
        self._candle_poll_lock = asyncio.Lock()
        self._next_candle_poll = 0.0
        self._token = api_token
        if api_token is None and self.exchange_id == "decibel":
            self._token = decibel_api_token(self.network)

    def _http(self):
        if self._session is None:
            self._session = aiohttp.ClientSession()
        return self._session

    async def close(self):
        if self._owns_session and self._session is not None:
            await self._session.close()
            self._session = None

    async def get(self, path, params=None):
        headers = {"Authorization": "Bearer " + self._token} if self._token else {}
        with native_read_boundary(f"{self.exchange_id} market read"):
            async with self._http().get(
                self.network.rest_url + path,
                params=params,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=12),
                allow_redirects=False,
            ) as response:
                if not 200 <= response.status < 300:
                    error = (
                        NativeReadUnavailable
                        if native_retryable_read_status(response.status)
                        else NativeVenueError
                    )
                    raise error(
                        f"{self.exchange_id} market read: HTTP {response.status}"
                    )
                return json.loads(await response.text(), parse_float=Decimal)

    async def catalog(self, force=False):
        async with self._lock:
            if (
                self._catalog is not None
                and not force
                and time.monotonic() < self._catalog_expires
            ):
                return self._catalog
            if self.exchange_id == "risex":
                raw = await self.get("/v1/markets")
                catalog = parse_risex_catalog(raw)
            else:
                raw = await self.get("/api/v1/markets")
                catalog = parse_decibel_catalog(raw)
            if not catalog.by_symbol:
                raise NativeVenueError(
                    f"{self.exchange_id} returned an empty perpetual catalog"
                )
            self._catalog, self._catalog_expires = catalog, time.monotonic() + 60.0
            return catalog

    async def fetch_exchange_info(self, force_update=False, specific_market_type=None):
        if specific_market_type not in (None, self.market_type, "futures_usdc"):
            return {"symbols": []}
        return {
            "symbols": [
                m.exchange_info()
                for m in (await self.catalog(force_update)).by_symbol.values()
            ]
        }

    async def get_symbol_info(self, symbol):
        return (await self.catalog()).resolve(symbol).exchange_info()

    async def get_tick_size(self, symbol):
        return float((await self.catalog()).resolve(symbol).tick)

    async def get_lot_size_params(self, symbol):
        m = (await self.catalog()).resolve(symbol)
        return {"stepSize": float(m.lot), "minQty": float(m.minimum)}

    async def get_ticker_price(self, symbol):
        market = (await self.catalog()).resolve(symbol)
        if self.exchange_id == "risex":
            raw = await self.get("/v1/markets", {"market_ids": market.native_id})
            rows = raw.get("data", raw)["markets"]
            row = next(
                (item for item in rows if str(item["market_id"]) == market.native_id),
                {},
            )
            if row.get("last_price"):
                return {
                    "symbol": market.symbol,
                    "price": amount_string(row["last_price"]),
                    "priceSource": "last",
                }
            raise NativeVenueError("RISEx returned no executed price for this market")
        rows = await self.get("/api/v1/prices", {"market": market.native_id})
        from .catalog import aptos_address

        row = next(
            (
                item
                for item in rows
                if aptos_address(item["market"]) == market.native_id
            ),
            {},
        )
        if not row.get("mark_px"):
            raise NativeVenueError("Decibel returned no mark for this market")
        return {
            "symbol": market.symbol,
            "price": amount_string(row["mark_px"]),
            "priceSource": "mark",
        }

    async def get_mark_price_exact(self, symbol):
        """Get the venue's mark, never its last trade or an alternate venue."""
        from .catalog import aptos_address, positive

        market = (await self.catalog()).resolve(symbol)
        if self.exchange_id == "risex":
            raw = await self.get("/v1/markets", {"market_ids": market.native_id})
            rows = [
                r
                for r in raw.get("data", raw)["markets"]
                if str(r["market_id"]) == market.native_id
            ]
            field = "mark_price"
        else:
            raw = await self.get("/api/v1/prices", {"market": market.native_id})
            rows = [r for r in raw if aptos_address(r["market"]) == market.native_id]
            field = "mark_px"
        if len(rows) != 1 or not rows[0].get(field):
            raise NativeVenueError("Native mark price is not available for this market")
        # RISEx REST market mark is a human decimal, unlike the oracle WS WAD.
        return positive(rows[0][field])

    async def get_risex_testnet_execution_price(self, symbol, *, buy):
        """Best executable quote from a fresh matching RISEx Testnet book."""
        from .catalog import positive

        if self.exchange_id != "risex" or not self.sandbox or type(buy) is not bool:
            raise NativeVenueError("Execution book quote requires RISEx Testnet")
        market = (await self.catalog()).resolve(symbol)
        async with (
            asyncio.timeout(4),
            aclosing(self.stream_public(market.symbol, "depth")) as stream,
        ):
            async for snap in stream:
                published = integer(snap["E"], 1, 2**53 - 1)
                if not -1000 <= time.time_ns() // 1_000_000 - published <= 3000:
                    continue
                side = snap["a" if buy else "b"]
                if snap["s"] != market.symbol or not side:
                    continue
                if (
                    snap["a"]
                    and snap["b"]
                    and (positive(snap["b"][0][0]) >= positive(snap["a"][0][0]))
                ):
                    continue
                return positive(side[0][0])
        raise NativeVenueError("No fresh executable RISEx Testnet quote")

    async def get_decibel_testnet_depth_exact(self, symbol, *, max_age_ms=8_000):
        """Fresh executable snapshot using the official authenticated topic.

        The documented Decibel REST depth route can return 404 on Aptos testnet.
        Do not replace an unavailable snapshot with last trade or another venue.
        """
        if (
            self.exchange_id != "decibel"
            or self.network.name != "testnet"
            or not self._token
        ):
            raise NativeVenueError(
                "Decibel testnet depth requires its configured Geomi credential"
            )
        age = integer(max_age_ms, 1_000, 15_000)
        market = (await self.catalog()).resolve(symbol)
        try:
            async with (
                asyncio.timeout(15),
                aclosing(self.stream_public(market.symbol, "depth")) as stream,
            ):
                async for snap in stream:
                    published = integer(snap["E"], 1, 2**53 - 1)
                    if not -3_000 <= time.time_ns() // 1_000_000 - published <= age:
                        continue
                    if snap["s"] != market.symbol or not snap["a"] or not snap["b"]:
                        continue
                    from .catalog import positive

                    if positive(snap["b"][0][0]) >= positive(snap["a"][0][0]):
                        continue
                    return snap
        except TimeoutError as exc:
            raise NativeVenueError(
                "Fresh authenticated Decibel depth snapshot unavailable"
            ) from exc
        raise NativeVenueError(
            "Authenticated Decibel depth ended before a fresh snapshot"
        )

    async def fetch_ohlcv(self, symbol, timeframe, since=None, limit=None, params=None):
        step = INTERVAL_MS.get(timeframe)
        if not step:
            raise NativeVenueError("Unsupported native candle interval")
        market = (await self.catalog()).resolve(symbol)
        end = int((params or {}).get("endTime") or time.time_ns() // 1_000_000)
        max_rows = min(max(int(limit or 500), 1), 1000)
        start = int(since) if since is not None else end - max_rows * step
        end = min(end, start + max_rows * step)
        if start >= end:
            return []
        if self.exchange_id == "decibel":
            data = await self.get(
                "/api/v1/candlesticks",
                {
                    "market": market.native_id,
                    "interval": timeframe,
                    "startTime": str(start),
                    "endTime": str(end),
                },
            )
            rows = [decibel_candle(r) for r in data]
        else:
            rows = await self._risex_candle_rows(market, step, start, end)
        unique = {row[0]: row for row in rows if start <= row[0] <= end}
        return [
            [ts, *(float(x) for x in unique[ts][1:])]
            for ts in sorted(unique)[:max_rows]
        ]

    async def _risex_candle_rows(self, market, step, start, end):
        source_step = _RISEX_DERIVED_STEPS.get(step, step)
        source_start = start if source_step == step else start // step * step
        raw = await self.get(
            f"/v1/markets/id/{market.native_id}/trading-view-data",
            {
                "interval": str(source_step * 1_000_000),
                "from": str(source_start * 1_000_000),
                "to": str(end * 1_000_000),
                "price_source": "PRICE_SOURCE_LAST",
            },
        )
        rows = risex_candles(raw, market.native_id, source_step)
        if source_step != step:
            # Do not form a historical target from a source bar extending
            # past the requested end. Derived candle streams publish complete
            # target pairs; they need not manufacture a partial open candle.
            rows = [
                row
                for row in rows
                if source_start <= row[0] and row[0] + source_step <= end
            ]
            rows = _aggregate_risex_pairs(rows, source_step, step)
        return [row for row in rows if start <= row[0] <= end]

    async def _stream_risex_chart(self, market, step):
        # The documented RISEx v2 chart supplies venue-owned bars but no
        # native candle WS topic. Rate-bound REST refresh through the
        # same Redis market publisher. Tick/depth/mark remain WS.
        cursor = RestCandleCursor(step)
        while True:
            async with self._candle_poll_lock:
                delay = self._next_candle_poll - time.monotonic()
                if delay > 0:
                    await asyncio.sleep(delay)
                self._next_candle_poll = time.monotonic() + 0.8
            now = time.time_ns() // 1_000_000
            start = max(1, now - 3 * step)
            rows = await self._risex_candle_rows(market, step, start, now)
            for event in cursor.update(rows, now):
                yield event
            await asyncio.sleep(min(30, max(5, step / 4000)))

    async def _frames(self, subscription):
        # As in the official Python SDK, private Geomi gateway auth travels in
        # the protocol list on the server-side socket, never in browser JS.
        protocols = (
            ("decibel", self._token)
            if self.exchange_id == "decibel" and self._token
            else ()
        )
        async with self._http().ws_connect(
            self.network.websocket_url,
            heartbeat=20.0,
            protocols=protocols,
            max_msg_size=4 * 1024 * 1024,
        ) as ws:
            await ws.send_json(subscription)
            while True:
                frame = await ws.receive(timeout=45.0)
                if frame.type is not aiohttp.WSMsgType.TEXT:
                    if frame.type in (
                        aiohttp.WSMsgType.CLOSE,
                        aiohttp.WSMsgType.CLOSED,
                        aiohttp.WSMsgType.ERROR,
                    ):
                        raise NativeVenueError("Market socket disconnected")
                    continue
                data = json.loads(frame.data, parse_float=Decimal)
                if not isinstance(data, dict):
                    continue
                if data.get("success") is False or data.get("status") == "error":
                    raise NativeVenueError("Market socket subscription was rejected")
                yield data

    async def stream_all_marks(self):
        """One upstream subscription for all authenticated browser readers on this worker."""
        catalog = await self.catalog()
        if self.exchange_id == "risex":
            async with aclosing(
                self._frames({"method": "subscribe", "params": {"channel": "oracle"}})
            ) as frames:
                async for frame in frames:
                    if (
                        frame.get("channel") != "oracle"
                        or frame.get("type") != "update"
                    ):
                        continue
                    prices = frame["data"]["prices"]
                    batch = []
                    for native_id in prices:
                        market = catalog.by_native_id.get(native_id)
                        if market is not None:
                            mark = risex_mark(market, frame)
                            if mark:
                                batch.append(mark)
                    if batch:
                        yield batch
            return
        from .catalog import aptos_address, positive

        async with aclosing(
            self._frames({"method": "subscribe", "topic": "all_market_prices"})
        ) as frames:
            async for frame in frames:
                if "success" in frame or frame.get("topic") != "all_market_prices":
                    continue
                batch = []
                for row in frame["prices"]:
                    market = catalog.by_native_id.get(aptos_address(row["market"]))
                    if market is not None and row.get("mark_px") is not None:
                        price = decimal(row["mark_px"])
                        if price > 0:
                            batch.append(
                                {
                                    "symbol": market.symbol,
                                    "kind": "mark",
                                    "price": amount_string(positive(price)),
                                    "timestamp": int(row["transaction_unix_ms"]),
                                }
                            )
                if batch:
                    yield batch

    def supports_public_stream(self, kind):
        if self.exchange_id == "risex":
            return kind in {"depth", "aggTrade", "mark"} or (
                kind.startswith("kline_") and kind[6:] in INTERVAL_MS
            )
        return kind in {"depth", "mark"} or (
            kind.startswith("kline_") and kind[6:] in INTERVAL_MS
        )

    async def stream_public(self, symbol, data_type):
        market = (await self.catalog()).resolve(symbol)
        book = Book(market)
        seen = Seen()
        if self.exchange_id == "risex":
            if data_type.startswith("kline_") and data_type[6:] in INTERVAL_MS:
                async for event in self._stream_risex_chart(
                    market, INTERVAL_MS[data_type[6:]]
                ):
                    yield event
                return
            channel = {
                "aggTrade": "trades",
                "depth": "orderbook",
                "mark": "oracle",
            }.get(data_type)
            if not channel:
                raise NativeVenueError(
                    f"RISEx has no native {data_type} socket contract"
                )
            sub = {
                "method": "subscribe",
                "params": {"channel": channel, "market_ids": [int(market.native_id)]},
            }
            async with aclosing(self._frames(sub)) as frames:
                async for frame in frames:
                    if data_type == "depth":
                        event = book.risex(frame)
                    elif data_type == "mark":
                        event = risex_mark(market, frame)
                    else:
                        event = risex_trade(market, frame, seen)
                    if event is not None:
                        yield event
            return
        candle = None
        native_id = market.native_id
        if data_type == "depth":
            topic = f"depth:{native_id}:1"
        elif data_type == "mark":
            topic = f"market_price:{native_id}"
        elif data_type.startswith("kline_") and data_type[6:] in INTERVAL_MS:
            tf = data_type[6:]
            topic = f"market_candlestick:{native_id}:{tf}"
            candle = CandleSequence(INTERVAL_MS[tf])
        else:
            raise NativeVenueError(
                f"Decibel {data_type} stream has no verified adapter"
            )
        async with aclosing(
            self._frames({"method": "subscribe", "topic": topic})
        ) as frames:
            async for frame in frames:
                if "success" in frame or frame.get("topic") != topic:
                    continue
                if candle:
                    if frame["candle"]["i"] != tf:
                        raise NativeVenueError("Unexpected candle interval")
                    for event in candle.update(decibel_candle(frame["candle"])):
                        yield event
                else:
                    event = (
                        book.decibel(frame)
                        if data_type == "depth"
                        else decibel_mark(market, frame)
                    )
                    if event is not None:
                        yield event


def _aggregate_risex_pairs(rows, source_step: int, step: int):
    """Return only measured, contiguous, aligned pairs; never pad a missing bar.

    Callers restrict source bars to intervals closed by the requested end.
    The chart cursor still applies its usual settlement-delay policy.
    A conflicting duplicate source bucket is invalid, not a volume to add again.
    """
    if step != 2 * source_step:
        raise NativeVenueError("Unsupported RISEx derived candle ratio")
    by_time = {}
    for row in rows:
        ts = row[0]
        if ts % source_step:
            raise NativeVenueError("Misaligned RISEx source candle")
        if ts in by_time and by_time[ts] != row:
            raise NativeVenueError("Conflicting RISEx source candle duplicate")
        by_time[ts] = row
    result = []
    for ts in sorted(by_time):
        if ts % step or ts + source_step not in by_time:
            continue
        first, second = by_time[ts], by_time[ts + source_step]
        result.append(
            [
                ts,
                first[1],
                max(first[2], second[2]),
                min(first[3], second[3]),
                second[4],
                first[5] + second[5],
            ]
        )
    return result


def risex_candles(document, market_id: str, step: int):
    """RISEx TradingView V2 uses exact market IDs, duration and nanosecond time."""
    expected = next((tf for tf, ms in INTERVAL_MS.items() if ms == step), None)
    if expected is None:
        raise NativeVenueError("Unsupported RISEx candle interval")

    data = document.get("data") if isinstance(document, dict) else None
    if isinstance(data, dict):
        data = data.get("data")
    if not isinstance(data, list):
        raise NativeVenueError("Malformed RISEx V2 candle list")
    rows = []
    for row in data:
        if str(row["market_id"]) != market_id:
            raise NativeVenueError("RISEx candle belongs to a different market")
        if str(row.get("interval")) not in {expected, str(step * 1_000_000)}:
            raise NativeVenueError("RISEx returned a different candle interval")
        raw_ts = integer(row["time"], 1, 2**63 - 1)
        if raw_ts % 1_000_000:
            raise NativeVenueError("Misaligned RISEx candle timestamp")
        ts = raw_ts // 1_000_000
        # Weekly venue candles may use a calendar anchor other than Unix epoch.
        if expected != "1w" and ts % step:
            raise NativeVenueError("Misaligned RISEx candle interval")
        o, h, low, c, v = (
            decimal(row[k]) for k in ("open", "high", "low", "close", "volume")
        )
        if not ts or low <= 0 or low > min(o, c) or h < max(o, c) or v < 0:
            raise NativeVenueError("Malformed RISEx V2 candle")
        rows.append([ts, o, h, low, c, v])
    return rows
