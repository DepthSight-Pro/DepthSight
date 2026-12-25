"""Read-only readiness exercises current fences and onchain allowance, no orders."""

from decimal import Decimal
import os
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from bot_module.exchanges.native.catalog import (
    NativeVenueError,
    network_for,
    parse_decibel_catalog,
    parse_risex_catalog,
)
from bot_module.exchanges.native.hedge_contract import VerifiedMark
from bot_module.exchanges.native.ownership_bridge import account_scope

NOW = 1780000000
ENV = {
    "ACTIVE_TRADING_ENVIRONMENT": "testnet",
    "DEPTH_NATIVE_WALLET_ONBOARDING": "testnet",
    "DEPTH_RISEX_OPERATORHUB_RELAY": "explicit-testnet",
    "DEPTH_NATIVE_MANUAL_CANARY": "read-only-preflight",
    "HUB_TRADING_OWNERSHIP": "native-testnet",
    "DEPTH_NATIVE_TESTNET_RUNTIME": "verified-binding-only",
    "HUB_TRADING_NATIVE_TESTNET_KEYS": "41,42",
}
MARKETS = (
    parse_risex_catalog(
        {
            "markets": [
                {
                    "market_id": "23",
                    "active": True,
                    "config": {
                        "name": "BTC/USDC",
                        "step_price": "0.1",
                        "step_size": "0.005",
                        "min_order_size": "0.005",
                        "unlocked": True,
                    },
                }
            ]
        }
    ).resolve("BTCUSDT"),
    parse_decibel_catalog(
        [
            {
                "asset_type": "perp",
                "market_addr": "0x42",
                "market_name": "BTC/USD",
                "mode": "Open",
                "px_decimals": 6,
                "sz_decimals": 5,
                "tick_size": 1000,
                "lot_size": 500,
                "min_size": 500,
            }
        ]
    ).resolve("BTCUSDT"),
)


class CanaryReadinessTests(IsolatedAsyncioTestCase):
    def setUp(self):
        with patch.dict(
            os.environ,
            {
                "POSTGRES_USER": "offline",
                "POSTGRES_PASSWORD": "offline",
                "POSTGRES_HOST": "localhost",
                "POSTGRES_DB": "offline",
                "DB_DIRECT_DATABASE_URL": "",
            },
        ):
            from api.native_manual_canary import (
                ManualCanaryReadiness,
                canary_readiness_enabled,
            )
        self.canary_readiness_enabled = canary_readiness_enabled
        self.op = Mock(
            current_for_canary=AsyncMock(return_value=Mock(expires_at=NOW + 900))
        )
        self.db = Mock()
        self.service = ManualCanaryReadiness(
            self.db, Mock(), uid=100, env=ENV, clock=lambda: NOW, operator=self.op
        )
        self.rows = {}
        self.readers = {}
        self.marks = {}
        for ix, venue, address in (
            (0, "risex", "0x" + "ab" * 20),
            (1, "decibel", "0x42"),
        ):
            net = network_for(venue + "_testnet")
            scope = account_scope(net, address)
            self.rows[venue] = {
                "account_scope": scope,
                "worker": "manual",
                "generation": 2 + ix,
                "runtime_key_id": 41 + ix,
                "account": address,
            }
            self.readers[venue] = Mock(
                network=net,
                account_scope=AsyncMock(return_value=scope),
                obligations=AsyncMock(return_value=({}, {})),
            )
            self.marks[venue] = VerifiedMark(net, MARKETS[ix], Decimal(100), NOW * 1000)
        self.service._inventory = AsyncMock(
            side_effect=lambda _, venue: self.rows[venue]
        )
        self.service._venue = AsyncMock(
            side_effect=lambda _, venue, _symbol, row: (
                row,
                self.readers[venue],
                self.marks[venue],
            )
        )

    async def ready(self):
        return await self.service.inspect(
            "a1" * 16,
            "a2" * 16,
            symbol="BTC/USDC:USDC",
            buy_risex=True,
            size="0.010",
            slippage=25,
            cap=50,
        )

    async def test_readiness_checks_both_fences_and_current_allowance_without_mining(
        self,
    ):
        self.assertTrue(self.canary_readiness_enabled(ENV))
        for bad in (
            {"ACTIVE_TRADING_ENVIRONMENT": "mainnet"},
            {"DEPTH_NATIVE_BUILDER_FEE_CREDIT_ENABLED": "true"},
            {"HUB_TRADING_AUTOSCALE": "true"},
            {"DEPTH_NATIVE_MANUAL_CANARY": "live"},
        ):
            self.assertFalse(self.canary_readiness_enabled({**ENV, **bad}))
        ready = await self.ready()
        self.assertFalse(
            ready["live_trading"]
            or ready["orders_submitted"]
            or ready["rewards_enabled"]
        )
        self.assertEqual([x["side"] for x in ready["legs"]], ["BUY", "SELL"])
        self.assertEqual(
            [call.args[1] for call in self.service._inventory.call_args_list],
            ["risex", "decibel", "risex", "decibel"],
        )
        self.op.current_for_canary.assert_awaited_once_with("a1" * 16, Decimal("2.004"))
        self.op.current_for_canary.side_effect = NativeVenueError("operator revoked")
        with self.assertRaisesRegex(NativeVenueError, "revoked"):
            await self.ready()

    async def test_inventory_change_and_open_positions_block_handoff(self):
        self.service._inventory.side_effect = [
            self.rows["risex"],
            self.rows["decibel"],
            {**self.rows["risex"], "generation": 99},
            self.rows["decibel"],
        ]
        with self.assertRaisesRegex(NativeVenueError, "state changed"):
            await self.ready()
        self.service._inventory.side_effect = lambda _, venue: self.rows[venue]
        self.readers["decibel"].obligations.return_value = ({"BTCUSDT": object()}, {})
        with self.assertRaisesRegex(NativeVenueError, "flat accounts"):
            await self.ready()
