"""Read-only funding data for the hedge preview, isolated from trading."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import re
import time
from typing import Any

from .catalog import (
    Catalog,
    NativeReadUnavailable,
    NativeVenueError,
    aptos_address,
    decimal,
    integer,
    parse_decibel_catalog,
    parse_risex_catalog,
)
from .public import NativePublicMarket, decibel_api_token

logger = logging.getLogger(__name__)

_CACHE_TTL = 45.0
_FAILURE_TTL = 10.0
_MAX_AGE_MS = 180_000
_MAX_FUTURE_MS = 5_000


class FundingMarketNotFound(NativeVenueError):
    """Unknown, ambiguous, or halted USDC perpetual."""


def _fresh_timestamp(value: int | None, now: int) -> int | None:
    if value is None or not now - _MAX_AGE_MS <= value <= now + _MAX_FUTURE_MS:
        return None
    return value


def _positive_timestamp(value: Any) -> int | None:
    try:
        return integer(value, 1, 9_007_199_254_740_991)
    except NativeVenueError:
        return None


def _nano_ms(value: Any) -> int | None:
    try:
        return integer(value, 1, 2**63 - 1) // 1_000_000
    except NativeVenueError:
        return None


@dataclass
class FundingSnapshot:
    catalog: Catalog
    rows: dict[str, dict[str, Any]]

    def for_symbol(self, exchange: str, symbol: str, now: int) -> dict[str, Any]:
        try:
            market = self.catalog.resolve(symbol)
        except NativeVenueError as exc:
            raise FundingMarketNotFound("Unsupported perpetual market") from exc
        if not market.active:
            raise FundingMarketNotFound("Perpetual market is not active")
        row = self.rows.get(market.native_id, {})
        source_ms = _fresh_timestamp(row.get("observed_at_ms"), now)
        return {
            "exchange": exchange,
            "symbol": symbol,
            "market_id": market.native_id,
            "funding_rate": row.get("funding_rate") if source_ms else None,
            "interval_hours": row.get("interval_hours"),
            "next_funding_time_ms": row.get("next_funding_time_ms")
            if source_ms
            else None,
            "funding_period_s": row.get("funding_period_s"),
            "observed_at_ms": source_ms,
        }


def risex_snapshot(raw: dict[str, Any]) -> FundingSnapshot:
    catalog = parse_risex_catalog(raw)
    data = raw.get("data", raw)
    # /v1/markets uses Unix seconds for cached_at; the funding times are ns.
    observed = _positive_timestamp(data.get("cached_at"))
    if observed is not None:
        observed *= 1000
    rows = {}
    for row in data["markets"]:
        market_id = str(row["market_id"])
        if market_id not in catalog.by_native_id:
            continue
        try:
            interval_ns = integer(
                row.get("funding_interval"), 1_000_000_000, 7 * 24 * 3_600_000_000_000
            )
            hours = interval_ns / 3_600_000_000_000
        except NativeVenueError:
            continue
        try:
            # current_funding_rate is a decimal already, NOT the 8h number or WAD.
            rate = decimal(row.get("current_funding_rate"))
            if abs(rate) > 1:
                raise NativeVenueError("Unexpected funding rate")
        except NativeVenueError:
            rate = None
        rows[market_id] = {
            "interval_hours": hours,
            "funding_rate": None if rate is None else float(rate),
            "next_funding_time_ms": _nano_ms(row.get("next_funding_time")),
            "observed_at_ms": observed,
        }
    return FundingSnapshot(catalog, rows)


def decibel_snapshot(markets: list, prices: list) -> FundingSnapshot:
    catalog = parse_decibel_catalog(markets)
    if not isinstance(prices, list):
        raise NativeReadUnavailable("Decibel response is not a price array")
    rows: dict[str, dict[str, Any]] = {}
    seen = set()
    for row in prices:
        if not isinstance(row, dict):
            continue
        try:
            market_id = aptos_address(row.get("market"))
        except NativeVenueError:
            continue
        if market_id not in catalog.by_native_id:
            continue
        if market_id in seen:
            rows.pop(market_id, None)
            continue
        seen.add(market_id)
        try:
            # PriceDto exposes an HOURLY rate in basis points, regardless of
            # funding_period_s (which describes the accrual boundary). The
            # explicit sign flag also covers feeds that send a magnitude.
            bps = decimal(row.get("funding_rate_bps"))
            is_positive = row.get("is_funding_positive")
            if (
                type(is_positive) is not bool
                or (bps < 0 and is_positive)
                or abs(bps) > 10_000
            ):
                continue
            rate = abs(bps).scaleb(-4)
            if not is_positive:
                rate = -rate
        except NativeVenueError:
            continue
        try:
            period = integer(row.get("funding_period_s"), 0, 7 * 24 * 3600)
        except NativeVenueError:
            period = None
        rows[market_id] = {
            "interval_hours": 1.0,
            "funding_rate": float(rate),
            "funding_period_s": period,
            "observed_at_ms": _positive_timestamp(row.get("transaction_unix_ms")),
        }
    return FundingSnapshot(catalog, rows)


class NativeFundingCache:
    """One small request batch per venue/network TTL in each API process."""

    def __init__(self, exchange: str) -> None:
        self.exchange = exchange
        self.lock = asyncio.Lock()
        self._snapshot: FundingSnapshot | None = None
        self._refresh_at = 0.0

    async def _fetch(self) -> FundingSnapshot:
        public = NativePublicMarket(self.exchange)
        try:
            async with asyncio.timeout(15.0):
                if public.exchange_id == "risex":
                    return risex_snapshot(await public.get("/v1/markets"))
                if not decibel_api_token(public.network):
                    raise NativeReadUnavailable("Decibel market data is unavailable")
                async with asyncio.TaskGroup() as batch:
                    markets = batch.create_task(public.get("/api/v1/markets"))
                    prices = batch.create_task(
                        public.get("/api/v1/prices", {"market": "all"})
                    )
                return decibel_snapshot(markets.result(), prices.result())
        finally:
            await public.close()

    async def read(self, symbol: str) -> dict[str, Any]:
        async with self.lock:
            if time.monotonic() >= self._refresh_at:
                try:
                    self._snapshot = await self._fetch()
                except Exception as exc:
                    # Don't let an upstream outage make each open browser tab
                    # run a new upstream fetch. Never serve stale cached rates.
                    self._snapshot = None
                    self._refresh_at = time.monotonic() + _FAILURE_TTL
                    logger.warning(
                        "Native funding read unavailable for %s (%s)",
                        self.exchange,
                        type(exc).__name__,
                    )
                    raise NativeReadUnavailable(
                        "Native funding data is unavailable"
                    ) from exc
                self._refresh_at = time.monotonic() + _CACHE_TTL
            if self._snapshot is None:
                raise NativeReadUnavailable("Native funding data is unavailable")
            return self._snapshot.for_symbol(
                self.exchange, symbol, time.time_ns() // 1_000_000
            )


FUNDING_CACHES = {
    exchange: NativeFundingCache(exchange)
    for exchange in ("risex", "risex_testnet", "decibel", "decibel_testnet")
}


async def native_funding(exchange: str, symbol: str) -> dict[str, Any]:
    if exchange not in FUNDING_CACHES:
        raise NativeVenueError("Unsupported native funding network")
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9_.:/-]{0,55}", symbol):
        raise NativeVenueError("Invalid perpetual symbol")
    return await FUNDING_CACHES[exchange].read(symbol)
