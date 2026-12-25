from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from bot_module.exchanges.native.accounts import NativeAccounts
from bot_module.exchanges.native.adapter import NativePerpAdapter
from bot_module.exchanges.native.catalog import NativeVenueError, parse_risex_catalog
from bot_module.exchanges.native.public import NativePublicMarket


class NativePerpAdapterTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.public = NativePublicMarket("risex_testnet")
        owner = "0x" + "a2" * 20
        self.accounts = NativeAccounts(self.public, account=owner, owner_wallet=owner)
        self.public.catalog = AsyncMock(
            return_value=parse_risex_catalog(
                {
                    "markets": [
                        {
                            "market_id": "31",
                            "active": True,
                            "config": {
                                "name": "ETH/USDC",
                                "step_price": "0.1",
                                "step_size": "0.001",
                                "min_order_size": "0.002",
                                "unlocked": True,
                            },
                        }
                    ]
                }
            )
        )

    async def test_market_entry_without_price_bound_does_not_use_stale_mark(self):
        send = AsyncMock(return_value={"orderId": "test-4"})
        adapter = NativePerpAdapter(self.accounts, place_protected=send)
        args = dict(quantity="0.01", newClientOrderId="fixture", reduceOnly=False)
        with self.assertRaises(NativeVenueError):
            await adapter.place_order("ETHUSDT", "BUY", "MARKET", **args)
        send.assert_not_awaited()
        await adapter.place_order(
            "ETHUSDT", "BUY", "MARKET", maxExecutionPrice="1999.1", **args
        )
        self.assertEqual(
            (send.await_args.args[0].market.base, send.await_args.args[0].tif),
            ("ETH", "IOC"),
        )

    async def test_write_is_off_without_the_ownership_injection(self):
        adapter = NativePerpAdapter(self.accounts)
        with self.assertRaises(NativeVenueError):
            await adapter.place_order("ETHUSDT", "BUY", "MARKET")
        with self.assertRaises(NativeVenueError):
            await adapter.cancel_order("ETHUSDT", orderId="fixture-id")

    async def test_factory_never_accepts_raw_native_credentials(self):
        from bot_module.exchanges.common import exchange_settings_key
        from bot_module.exchanges.factory import create_exchange_executor

        p = create_exchange_executor("risex_futures_testnet", "", "", None)
        self.assertEqual(p.network.name, "testnet")
        self.assertNotEqual(
            exchange_settings_key("risex_futures_testnet"),
            exchange_settings_key("risex"),
        )
        with self.assertRaises(NativeVenueError):
            create_exchange_executor("risex_testnet", "", "", None, market_type="spot")
        with self.assertRaises(NativeVenueError):
            create_exchange_executor("risex_testnet", "", "", None, sandbox=False)
        with self.assertRaises(NativeVenueError):
            create_exchange_executor(
                "risex", "wallet-should-not-be-logged", "opaque-secret", None
            )
