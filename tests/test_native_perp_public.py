from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from bot_module.exchanges.native.catalog import NativeVenueError
from bot_module.exchanges.native.public import NativePublicMarket


class NativePublicTests(IsolatedAsyncioTestCase):
    async def test_exact_testnet_scope_and_only_perps(self):
        rise = NativePublicMarket("risex_testnet")
        rise.get = AsyncMock(
            return_value={
                "markets": [
                    {
                        "market_id": "14",
                        "active": True,
                        "config": {
                            "name": "XAU/USDC",
                            "step_price": "0.1",
                            "step_size": "0.001",
                            "min_order_size": "0.002",
                            "unlocked": True,
                        },
                    }
                ]
            }
        )
        self.assertEqual(
            (await rise.fetch_exchange_info())["symbols"][0]["status"], "TRADING"
        )
        self.assertEqual(
            await rise.fetch_exchange_info(specific_market_type="spot"), {"symbols": []}
        )
        await rise.fetch_exchange_info()
        rise.get.assert_awaited_once_with("/v1/markets")
        self.assertTrue(rise.sandbox)
        self.assertTrue(rise.network.rest_url.startswith("https://api.testnet."))

    async def test_geomi_read_keys_never_cross_networks(self):
        with patch.dict(
            "os.environ",
            {
                "DECIBEL_GEOMI_MAINNET_API_KEY": "local-main",
                "DECIBEL_GEOMI_TESTNET_API_KEY": "local-test",
            },
        ):
            main = NativePublicMarket("decibel")
            test = NativePublicMarket("decibel_testnet")
        self.assertEqual(main._token, "local-main")
        self.assertEqual(test._token, "local-test")
        self.assertNotIn("local-main", repr(main))
        self.assertNotIn("local-test", repr(test))

    async def test_decibel_chart_uses_canonical_perp_address(self):
        decibel = NativePublicMarket("decibel", api_token="test-fixture-only")
        market = "0x" + "0" * 62 + "55"
        fixture = {
            "asset_type": "perp",
            "market_addr": "0x55",
            "market_name": "ETH/USD",
            "px_decimals": 6,
            "sz_decimals": 5,
            "tick_size": 10,
            "lot_size": 100,
            "min_size": 100,
            "mode": "Open",
            "category": "crypto",
        }
        points = [{"t": 180000, "o": 1, "h": 4, "l": 1, "c": 3, "v": 12}]
        decibel.get = AsyncMock(side_effect=[[fixture], points])
        rows = await decibel.fetch_ohlcv(
            "ETHUSDT", "1m", since=180000, limit=3, params={"endTime": 300000}
        )
        self.assertEqual(rows, [[180000, 1.0, 4.0, 1.0, 3.0, 12.0]])
        decibel.get.assert_awaited_with(
            "/api/v1/candlesticks",
            {
                "market": market,
                "interval": "1m",
                "startTime": "180000",
                "endTime": "300000",
            },
        )
        with self.assertRaises(NativeVenueError):
            await decibel.fetch_ohlcv("BTCUSDT", "1m", since=180000, limit=3)

    async def test_risex_v2_candles_use_authoritative_market_id_and_nanos(self):
        rise = NativePublicMarket("risex_testnet")
        rows = [
            {
                "market_id": "45",
                "time": "180000000000",
                "interval": "60000000000",
                "open": "4",
                "high": "5",
                "low": "3",
                "close": "3.5",
                "volume": "3.1",
            }
        ]
        rise.get = AsyncMock(
            side_effect=[
                {
                    "markets": [
                        {
                            "market_id": "45",
                            "active": True,
                            "config": {
                                "name": "XRP/USDC",
                                "step_price": "0.1",
                                "step_size": "0.001",
                                "min_order_size": "0.002",
                                "unlocked": True,
                            },
                        }
                    ]
                },
                {"data": rows},
            ]
        )
        returned = await rise.fetch_ohlcv(
            "XRPUSDT", "1m", since=180000, limit=3, params={"endTime": 300000}
        )
        self.assertEqual(returned, [[180000, 4.0, 5.0, 3.0, 3.5, 3.1]])
        rise.get.assert_awaited_with(
            "/v1/markets/id/45/trading-view-data",
            {
                "interval": "60000000000",
                "from": "180000000000",
                "to": "300000000000",
                "price_source": "PRICE_SOURCE_LAST",
            },
        )

    async def test_risex_rejects_silent_wrong_interval_fallback(self):
        rise = NativePublicMarket("risex")
        market = {
            "market_id": "1",
            "active": True,
            "config": {
                "name": "BTC/USDC",
                "step_price": "0.1",
                "step_size": "0.001",
                "min_order_size": "0.001",
                "unlocked": True,
            },
        }
        # Live Mainnet documented request can return successful 1m data
        # instead of the requested larger interval. Never publish mislabeled bars.
        row = {
            "market_id": "1",
            "time": str(3_600_000 * 1_000_000),
            "interval": "1m",
            "open": "10",
            "high": "12",
            "low": "9",
            "close": "11",
            "volume": "3",
        }
        rise.get = AsyncMock(side_effect=[{"markets": [market]}, {"data": [row]}])
        with self.assertRaisesRegex(NativeVenueError, "different candle interval"):
            await rise.fetch_ohlcv("BTCUSDT", "5m", since=3_600_000, limit=2)

    async def test_risex_exact_30m_and_2h_aggregation_omits_missing_pairs(self):
        for tf, source, source_ms in (
            ("30m", "15m", 900_000),
            ("2h", "1h", 3_600_000),
        ):
            with self.subTest(timeframe=tf):
                rise = NativePublicMarket("risex")
                market = {
                    "market_id": "1",
                    "active": True,
                    "config": {
                        "name": "BTC/USDC",
                        "step_price": "0.1",
                        "step_size": "0.001",
                        "min_order_size": "0.001",
                        "unlocked": True,
                    },
                }
                step = 2 * source_ms
                start = step * 10
                end = start + step * 4

                def bar(i, o, h, low, c, v):
                    return {
                        "market_id": "1",
                        "interval": source,
                        "time": str((start + i * source_ms) * 1_000_000),
                        "open": str(o),
                        "high": str(h),
                        "low": str(low),
                        "close": str(c),
                        "volume": str(v),
                    }

                first = bar(0, 10, 13, 9, 12, 3)
                second = bar(1, 12, 15, 11, 14, 4)
                # Duplicate identical wire row does not double volume, and
                # a missing second half of the next bucket is never padded.
                last_first = bar(4, 15, 20, 14, 16, 2)
                last_second = bar(5, 16, 19, 13, 18, 1)
                rise.get = AsyncMock(
                    side_effect=[
                        {"markets": [market]},
                        {
                            "data": {
                                "data": [
                                    last_second,
                                    first,
                                    second,
                                    first,
                                    bar(2, 14, 16, 12, 15, 9),
                                    last_first,
                                ]
                            }
                        },
                    ]
                )
                rows = await rise.fetch_ohlcv(
                    "BTCUSDT",
                    tf,
                    since=start,
                    limit=4,
                    params={"endTime": end},
                )
                self.assertEqual(
                    rows,
                    [
                        [start, 10.0, 15.0, 9.0, 14.0, 7.0],
                        [start + step * 2, 15.0, 20.0, 13.0, 18.0, 3.0],
                    ],
                )
                rise.get.assert_awaited_with(
                    "/v1/markets/id/1/trading-view-data",
                    {
                        "interval": str(source_ms * 1_000_000),
                        "from": str(start * 1_000_000),
                        "to": str(end * 1_000_000),
                        "price_source": "PRICE_SOURCE_LAST",
                    },
                )
                # A different duration is never accepted into aggregation.
                rise.get = AsyncMock(
                    return_value={"data": [{**first, "interval": "1m"}, second]}
                )
                with self.assertRaisesRegex(
                    NativeVenueError, "different candle interval"
                ):
                    await rise.fetch_ohlcv("BTCUSDT", tf, since=start, limit=2)

    async def test_risex_aggregation_rejects_conflicting_duplicate_and_honors_range(
        self,
    ):
        rise = NativePublicMarket("risex")
        source_ms, step = 900_000, 1_800_000
        market = {
            "market_id": "1",
            "active": True,
            "config": {
                "name": "BTC/USDC",
                "step_price": "0.1",
                "step_size": "0.001",
                "min_order_size": "0.001",
                "unlocked": True,
            },
        }
        start = step * 10

        def bar(t, v):
            return {
                "market_id": "1",
                "interval": "15m",
                "time": str(t * 1_000_000),
                "open": "10",
                "high": "13",
                "low": "9",
                "close": "12",
                "volume": str(v),
            }

        rows = [bar(start + i * source_ms, 1) for i in range(6)]
        rise.get = AsyncMock(side_effect=[{"markets": [market]}, {"data": rows}])
        # The earlier partially requested pair is excluded; limit/end bounds
        # are applied after aggregation instead of rounding requested start.
        result = await rise.fetch_ohlcv(
            "BTCUSDT",
            "30m",
            since=start + 1,
            limit=2,
            params={"endTime": start + step * 2},
        )
        self.assertEqual(result, [[start + step, 10.0, 13.0, 9.0, 12.0, 2.0]])
        rise.get = AsyncMock(return_value={"data": rows})
        self.assertEqual(
            await rise.fetch_ohlcv(
                "BTCUSDT",
                "30m",
                since=start + 1,
                limit=1,
            ),
            [],
        )  # second half of any eligible pair extends beyond requested range
        rise.get = AsyncMock(return_value={"data": [*rows, bar(start, 7)]})
        with self.assertRaisesRegex(NativeVenueError, "Conflicting"):
            await rise.fetch_ohlcv("BTCUSDT", "30m", since=start, limit=4)
