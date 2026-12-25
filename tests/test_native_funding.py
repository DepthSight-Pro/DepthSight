"""Offline funding contract and cache tests (no DB, wallet, or exchange I/O)."""

import asyncio
import time
import unittest
from unittest.mock import AsyncMock, patch

from bot_module.exchanges.native.catalog import NativeReadUnavailable, NativeVenueError
from bot_module.exchanges.native.funding import (
    FundingMarketNotFound,
    NativeFundingCache,
    decibel_snapshot,
    native_funding,
    risex_snapshot,
)

NOW = 1_798_180_000_000


def rise_market(name="BTC/USDC", mid="1", active=True, **kwargs):
    return {
        "market_id": mid,
        "active": active,
        "config": {
            "name": name,
            "unlocked": active,
            "step_price": "0.1",
            "step_size": "0.001",
            "min_order_size": "0.001",
        },
        "funding_interval": "3600000000000",
        "next_funding_time": str((NOW + 3600_000) * 1_000_000),
        "current_funding_rate": "-0.0000125",
        "funding_rate_8h": "-0.0001000",
        **kwargs,
    }


def decibel_market(address, name="BTC-USD", mode="OPEN", product="perp"):
    return {
        "market_addr": address,
        "market_name": name,
        "mode": mode,
        "asset_type": product,
        "px_decimals": 1,
        "sz_decimals": 6,
        "tick_size": 1,
        "lot_size": 1000,
        "min_size": 1000,
    }


def price(address="0x1", **kwargs):
    return {
        "market": address,
        "funding_rate_bps": 1.25,
        "is_funding_positive": False,
        "transaction_unix_ms": NOW - 30_000,
        "funding_period_s": 3600,
        **kwargs,
    }


class FundingContractTests(unittest.TestCase):
    def test_risex_decimals_ns_alias_and_network(self):
        snap = risex_snapshot(
            {"data": {"markets": [rise_market()], "cached_at": str(NOW // 1000)}}
        )
        quote = snap.for_symbol("risex_testnet", "BTCUSDT", NOW)
        self.assertEqual(quote["market_id"], "1")
        self.assertEqual(quote["exchange"], "risex_testnet")
        self.assertEqual(quote["funding_rate"], -0.0000125)
        self.assertEqual(quote["interval_hours"], 1)
        self.assertEqual(quote["next_funding_time_ms"], NOW + 3600_000)
        self.assertEqual(snap.for_symbol("risex", "BTC/USDC", NOW)["market_id"], "1")

    def test_risex_does_not_guess_invalid_interval_or_copy_retired_market(self):
        snap = risex_snapshot(
            {
                "markets": [
                    rise_market(funding_interval=""),
                    rise_market("ETH/USDC", "2", active=False),
                ],
                "cached_at": NOW // 1000,
            }
        )
        quote = snap.for_symbol("risex", "BTCUSDT", NOW)
        self.assertIsNone(quote["interval_hours"])
        self.assertIsNone(quote["funding_rate"])
        with self.assertRaises(FundingMarketNotFound):
            snap.for_symbol("risex", "ETHUSDT", NOW)
        with self.assertRaises(FundingMarketNotFound):
            snap.for_symbol("risex", "SOLUSDT", NOW)

    def test_decibel_matches_perp_address_uses_sign_and_hourly_bps(self):
        snap = decibel_snapshot(
            [decibel_market("0x1"), decibel_market("0x2", "BTC-USDC", product="spot")],
            [
                price("0x2", funding_rate_bps=999),
                price("0x0001", funding_period_s=7200),
            ],
        )
        quote = snap.for_symbol("decibel_testnet", "BTCUSDT", NOW)
        self.assertEqual(quote["market_id"], "0x" + "0" * 63 + "1")
        self.assertEqual(quote["funding_rate"], -0.000125)
        self.assertEqual(quote["interval_hours"], 1)
        self.assertEqual(quote["funding_period_s"], 7200)
        self.assertIsNone(quote["next_funding_time_ms"])

    def test_missing_stale_or_wrong_sign_are_not_zero(self):
        mkts = [decibel_market("0x1")]
        for malformed in (
            price(funding_rate_bps=""),
            price(funding_rate_bps=-1, is_funding_positive=True),
            price(transaction_unix_ms=NOW - 181_000),
            price(transaction_unix_ms=NOW + 6_000),
            price("0x90"),
        ):
            with self.subTest(malformed=malformed):
                quote = decibel_snapshot(mkts, [malformed]).for_symbol(
                    "decibel", "BTCUSDT", NOW
                )
                self.assertIsNone(quote["funding_rate"])
        duplicate = decibel_snapshot(mkts, [price(), price(), price()])
        self.assertIsNone(
            duplicate.for_symbol("decibel", "BTCUSDT", NOW)["funding_rate"]
        )
        zeros = decibel_snapshot(
            mkts, [price(funding_rate_bps=0, is_funding_positive=True)]
        )
        self.assertEqual(zeros.for_symbol("decibel", "BTCUSDT", NOW)["funding_rate"], 0)


class FundingCacheTests(unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_reads_share_snapshot_not_network_identity(self):
        now = time.time_ns() // 1_000_000
        cache = NativeFundingCache("risex_testnet")
        src = risex_snapshot({"markets": [rise_market()], "cached_at": now // 1000})

        async def load():
            await asyncio.sleep(0)
            return src

        with patch.object(cache, "_fetch", AsyncMock(side_effect=load)) as fetch:
            a, b = await asyncio.gather(cache.read("BTCUSDT"), cache.read("BTCUSDC"))
            self.assertEqual(a["symbol"], "BTCUSDT")
            self.assertEqual(b["symbol"], "BTCUSDC")
            self.assertEqual(a["exchange"], "risex_testnet")
            self.assertEqual(b["exchange"], "risex_testnet")
            fetch.assert_awaited_once()

    async def test_outage_has_bounded_retry_and_no_stale_answer(self):
        cache = NativeFundingCache("decibel")
        with patch.object(
            cache, "_fetch", AsyncMock(side_effect=TimeoutError)
        ) as fetch:
            for _ in range(2):
                with self.assertRaisesRegex(NativeReadUnavailable, "unavailable"):
                    await cache.read("BTCUSDT")
            fetch.assert_awaited_once()

    async def test_wrong_network_and_input_fail_before_any_fetch(self):
        for exchange, symbol in (
            ("decibel_spot", "BTCUSDT"),
            ("risex_testnet_spot", "BTCUSDT"),
            ("risex", "BTCUSDT?market=all"),
        ):
            with self.subTest(exchange=exchange, symbol=symbol):
                with self.assertRaises(NativeVenueError):
                    await native_funding(exchange, symbol)
