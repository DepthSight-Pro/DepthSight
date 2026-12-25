from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from bot_module.exchanges.native.catalog import (
    NativeVenueError,
    network_for,
    parse_decibel_catalog,
    parse_risex_catalog,
)
from bot_module.exchanges.native.execution import Intent
from bot_module.exchanges.native.hedge_contract import (
    VerifiedMark,
    compare_terminal_fills,
    preflight_pair,
)
from bot_module.exchanges.native.runtime import prepare_native_worker


class NativeHedgeRuntimeTests(IsolatedAsyncioTestCase):
    async def test_primary_worker_routes_only_native_testnet_admin_keys(self):
        from bot_runner import _key_execution_route

        user = SimpleNamespace(id=91, role="admin")
        key = SimpleNamespace(id=111, exchange="risex_testnet")
        db = SimpleNamespace(get=AsyncMock(return_value=None))
        flags = {
            "HUB_NATIVE_TESTNET_TRADING": "true",
            "HUB_TRADING_WORKER": "hub",
            "HUB_TRADING_AUTOSCALE": "false",
        }
        with patch.dict("os.environ", flags):
            self.assertEqual(
                await _key_execution_route(None, user, key, db, None), "native-testnet"
            )
            key.exchange = "decibel_testnet"
            self.assertEqual(
                await _key_execution_route(None, user, key, db, None), "native-testnet"
            )
            db.get.return_value = SimpleNamespace(worker="isolated")
            self.assertIsNone(await _key_execution_route(None, user, key, db, None))
            db.get.return_value = None
            user.role = "user"
            self.assertIsNone(await _key_execution_route(None, user, key, db, None))
            user.role = "admin"
            key.exchange = "risex"
            self.assertIsNone(await _key_execution_route(None, user, key, db, None))
            key.exchange = "hyperliquid"
            self.assertEqual(
                await _key_execution_route(None, user, key, db, None), "ordinary"
            )

    def setUp(self):
        self.a = network_for("risex_testnet")
        self.b = network_for("decibel_testnet")
        self.x = parse_risex_catalog(
            {
                "markets": [
                    {
                        "market_id": "34",
                        "active": True,
                        "config": {
                            "name": "BTC/USDC",
                            "step_price": "0.1",
                            "step_size": "0.002",
                            "min_order_size": "0.002",
                            "unlocked": True,
                        },
                    }
                ]
            }
        ).resolve("BTCUSDT")
        self.y = parse_decibel_catalog(
            [
                {
                    "asset_type": "perp",
                    "market_addr": "0x55",
                    "market_name": "BTC/USD",
                    "mode": "Open",
                    "px_decimals": 6,
                    "sz_decimals": 5,
                    "tick_size": 10000,
                    "lot_size": 500,
                    "min_size": 500,
                }
            ]
        ).resolve("BTCUSDT")
        self.s1, self.s2 = "risex:testnet:s1", "decibel:testnet:s2"

    def test_two_leg_native_preflight_and_terminal_matching(self):
        args = dict(
            now_ms=10000,
            buy_a=True,
            target_size=Decimal("0.099"),
            slippage_bps=21,
            scopes=(self.s1, self.s2),
            durable_ids=("first", "second"),
        )
        a = VerifiedMark(self.a, self.x, Decimal("1000"), 9500)
        b = VerifiedMark(self.b, self.y, Decimal("1001"), 9800)
        legs = preflight_pair(a, b, **args)
        self.assertEqual(legs[0].quantity, Decimal("0.09"))
        self.assertEqual(legs[1].quantity, Decimal("0.09"))
        self.assertTrue(legs[0].order().buy)
        self.assertFalse(legs[1].order().buy)
        self.assertLessEqual(legs[0].bound, Decimal("1002.1"))
        self.assertGreaterEqual(legs[1].bound, Decimal("998.8979"))
        with self.assertRaisesRegex(NativeVenueError, "current marks"):
            preflight_pair(a, b, **{**args, "now_ms": 12801})
        with self.assertRaisesRegex(NativeVenueError, "Mixed testnet"):
            preflight_pair(
                a,
                VerifiedMark(network_for("decibel"), self.y, Decimal("1001"), 9800),
                **args,
            )
        with self.assertRaisesRegex(NativeVenueError, "does not match"):
            preflight_pair(a, b, **{**args, "scopes": (self.s2, self.s1)})
        first = {
            "symbol": "BTCUSDT",
            "side": "BUY",
            "reduceOnly": False,
            "status": "FILLED",
            "clientOrderId": "first",
            "orderId": "order-a",
            "executedQty": "0.09",
            "origQty": "0.09",
            "avgPrice": "1001",
            "quoteAsset": "USDC",
        }
        second = {
            "symbol": "BTCUSDT",
            "side": "SELL",
            "reduceOnly": False,
            "status": "CANCELED",
            "clientOrderId": "second",
            "orderId": "order-b",
            "executedQty": "0.01",
            "origQty": "0.09",
            "avgPrice": "1000",
            "quoteAsset": "USDC",
        }
        self.assertEqual(
            compare_terminal_fills(legs, (first, second)).net_base, Decimal("0.08")
        )
        self.assertEqual(
            compare_terminal_fills(
                legs, (first, {**second, "executedQty": "0.09"})
            ).state,
            "MATCHED",
        )
        with self.assertRaisesRegex(NativeVenueError, "cannot be determined"):
            compare_terminal_fills(legs, (first, {**second, "status": "NEW"}))

    async def test_native_worker_factory_default_off_wrong_scope_and_revocation(self):
        owner, delegate = ("0x" + "5e" * 20, "0x" + "2e" * 20)
        binding = {
            "venue": "risex",
            "network": "testnet",
            "chain_id": self.a.chain_id,
            "user_id": 91,
            "runtime_key_id": 111,
            "expires_at": 0,
            "owner": owner,
            "account": owner,
            "delegate": delegate,
            "fee_units": 0,
            "builder": None,
            "sealed_key": "test fixture secret",
        }
        env = {
            "DEPTH_NATIVE_TESTNET_RUNTIME": "verified-binding-only",
            "ACTIVE_TRADING_ENVIRONMENT": "testnet",
        }
        public = Mock(
            network=self.a, exchange_id="risex", sandbox=True, close=AsyncMock()
        )
        protocol = Mock(verify_delegation=AsyncMock())
        transport = Mock(place=AsyncMock(), cancel=AsyncMock(), close=AsyncMock())
        is_current = AsyncMock(return_value=True)
        build = {
            "exchange": "risex_testnet",
            "user_id": 91,
            "key_id": 111,
            "session": None,
            "decrypt": lambda _: "test-only",
            "verify_current": is_current,
            "clock": lambda: 1000,
            "env": env,
            "public_factory": lambda *_args, **_kw: public,
            "protocol_factory": lambda *_args, **_kw: protocol,
            "rise_gateway": lambda *_args, **_kw: transport,
        }
        for invalid in (
            {"env": {}},
            {"key_id": 112},
            {"user_id": 90},
            {"exchange": "risex"},
        ):
            with self.assertRaises(NativeVenueError):
                await prepare_native_worker(binding, **{**build, **invalid})
        adapter, evidence = await prepare_native_worker(binding, **build)
        self.assertTrue((await evidence.account_scope()).startswith("risex:testnet:"))
        transport.place.assert_not_awaited()
        protocol.verify_delegation.assert_awaited_once()
        protocol.verify_delegation.side_effect = NativeVenueError(
            "RISEx delegation is not confirmed"
        )
        from bot_module.exchanges.native.ownership_bridge import NativeWriteNotSent

        with self.assertRaises(NativeWriteNotSent) as rejected:
            await adapter._place(
                Intent(self.x, "test-a", True, Decimal("1"), Decimal("40"), "IOC")
            )
        self.assertIn("delegation is not confirmed", str(rejected.exception.__cause__))
        transport.place.assert_not_awaited()
        is_current.return_value = False
        with self.assertRaises(NativeWriteNotSent) as rejected:
            await adapter._place(
                Intent(self.x, "test-a", True, Decimal("1"), Decimal("40"), "IOC")
            )
        self.assertIn("revoked", str(rejected.exception.__cause__))
        transport.place.assert_not_awaited()
        await adapter.close()
        transport.close.assert_awaited_once()
        public.close.assert_awaited_once()

    async def test_native_ioc_matches_the_submitted_lot_rounded_quantity(self):
        from bot_module.exchanges.native.order_evidence import NativeOrderEvidence

        market = replace(self.y, lot=Decimal("0.00001"))
        binding = dict(
            venue="decibel",
            network="testnet",
            chain_id=self.b.chain_id,
            user_id=91,
            runtime_key_id=112,
            expires_at=2000,
            owner="0x11",
            account="0x12",
            delegate="0x13",
            fee_units=0,
            builder=None,
            sealed_key="offline fixture",
        )
        gateway = Mock(
            place=AsyncMock(
                return_value={
                    "orderId": "17",
                    "status": "FILLED",
                    "origQty": "0.0298",
                    "executedQty": "0.0298",
                }
            )
        )
        adapter, _ = await prepare_native_worker(
            binding,
            exchange="decibel_testnet",
            user_id=91,
            key_id=112,
            session=None,
            decrypt=lambda _: "offline",
            verify_current=AsyncMock(return_value=True),
            clock=lambda: 1000,
            env={"HUB_NATIVE_TESTNET_TRADING": "true"},
            public_factory=lambda *_args, **_kwargs: Mock(
                network=self.b, sandbox=True, exchange_id="decibel"
            ),
            protocol_factory=lambda *_args, **_kwargs: Mock(
                verify_delegation=AsyncMock()
            ),
            decibel_gateway=lambda **_kwargs: gateway,
        )
        intent = Intent(
            market,
            "entry",
            True,
            Decimal("0.029806106974664678"),
            Decimal("45000"),
            "IOC",
        )
        terminal = {"orderId": "17", "executedQty": "0.0298", "avgPrice": "44698"}
        with patch.object(
            NativeOrderEvidence,
            "terminal_hedge_order",
            AsyncMock(return_value=terminal),
        ):
            report = await adapter._place(intent)
            self.assertEqual(report["executionAverage"], "44698")
            terminal["executedQty"] = "0.02979"
            with self.assertRaisesRegex(NativeVenueError, "does not match"):
                await adapter._place(intent)

    async def test_native_lot_lookup_only_and_live_launch_denied_before_either_leg(
        self,
    ):
        from bot_module.exchanges.native.catalog import Catalog
        from bot_module.exchanges.native.hedge_contract import (
            native_hedge_lot_specs,
            native_hedge_pair,
        )

        self.assertFalse(
            native_hedge_pair("bybit", "okx", size_mode="SYNC_STEP", live=True)
        )
        self.assertTrue(
            native_hedge_pair(
                "risex_testnet", "decibel_testnet", size_mode="SYNC_STEP", live=False
            )
        )
        with self.assertRaisesRegex(NativeVenueError, "disabled"):
            native_hedge_pair(
                "risex_testnet", "decibel_testnet", size_mode="SYNC_STEP", live=True
            )
        self.assertTrue(
            native_hedge_pair(
                "risex_testnet",
                "decibel_testnet",
                size_mode="SYNC_STEP",
                live=True,
                allow_live_testnet=True,
            )
        )
        with self.assertRaises(NativeVenueError):
            native_hedge_pair(
                "risex",
                "decibel_testnet",
                size_mode="SYNC_STEP",
                live=True,
                allow_live_testnet=True,
            )
        for left, right, mode in (
            ("risex", "decibel_testnet", "SYNC_STEP"),
            ("risex_testnet", "okx_testnet", "SYNC_STEP"),
            ("risex_testnet", "decibel_testnet", "FIXED_NOTIONAL"),
        ):
            with self.assertRaises(NativeVenueError):
                native_hedge_pair(left, right, size_mode=mode, live=False)

        gateway = Mock(
            catalog=AsyncMock(return_value=Catalog([self.x])),
            get_mark_price_exact=AsyncMock(return_value=Decimal("1050.123")),
        )
        out = await native_hedge_lot_specs(gateway, ["BTC/USDC:USDC"])
        self.assertEqual(
            out["BTC/USDC:USDC"],
            {"step": "0.002", "min_qty": "0.002", "price": "1050.123"},
        )
        gateway.get_mark_price_exact.assert_awaited_once_with("BTCUSDT")
        with self.assertRaises(NativeVenueError):
            await native_hedge_lot_specs(gateway, ["ETHUSDT"])

    async def test_primary_worker_free_admin_only_gets_native_testnet_exception(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from bot_module.exchanges.native.runtime import native_testnet_hub_key_allowed
        import bot_runner

        admin = SimpleNamespace(id=1, role="admin", plan="free")
        keys = [
            SimpleNamespace(id=index, exchange=exchange)
            for index, exchange in enumerate(
                ("risex_testnet", "decibel_testnet", "risex", "binance", "hyperliquid"),
                1,
            )
        ]
        with (
            patch.dict(
                "os.environ",
                {
                    "HUB_NATIVE_TESTNET_TRADING": "true",
                    "HUB_TRADING_WORKER": "hub",
                    "HUB_TRADING_AUTOSCALE": "false",
                },
            ),
            patch.object(bot_runner, "_user_is_live_eligible", return_value=False),
            patch.object(
                bot_runner.crud,
                "get_active_api_keys_for_user",
                AsyncMock(return_value=keys),
            ),
        ):
            selected = await bot_runner._get_sharded_active_api_keys_for_user(
                admin, None, 0, 1
            )
            assert selected == keys[:2]
            assert not native_testnet_hub_key_allowed(
                SimpleNamespace(role="user"), keys[0]
            )
            with patch.dict("os.environ", {"HUB_TRADING_AUTOSCALE": "true"}):
                assert (
                    await bot_runner._get_sharded_active_api_keys_for_user(
                        admin, None, 0, 1
                    )
                    == []
                )

    async def test_ccxt_flag_translation_reduce_only_and_canary_slippage(self):
        from bot_module.exchanges.native.adapter import NativePerpAdapter
        from bot_module.exchanges.native.catalog import Catalog

        public = Mock(
            sandbox=True,
            network=self.b,
            exchange_id="decibel",
            catalog=AsyncMock(return_value=Catalog([self.y])),
            get_mark_price_exact=AsyncMock(return_value=Decimal("100.20")),
        )
        accounts = Mock(
            public=public,
            network=self.b,
            positions=AsyncMock(
                return_value=[
                    {
                        "symbol": "BTCUSDT",
                        "positionAmt": "-0.080",
                        "positionSide": "BOTH",
                    }
                ]
            ),
        )
        place = AsyncMock(side_effect=lambda item: item)
        legacy = NativePerpAdapter(accounts, place_protected=place)
        with self.assertRaises(NativeVenueError):
            await legacy.place_order(
                "BTCUSDT",
                "BUY",
                "MARKET",
                quantity="0.01",
                newClientOrderId="legacy-unbounded",
            )
        assert not place.called
        staged = NativePerpAdapter(
            accounts, place_protected=place, market_price_cap_bps=25
        )
        order = await staged.place_order(
            "BTCUSDT", "BUY", "MARKET", closePosition="true", newClientOrderId="close"
        )
        self.assertEqual(
            (order.quantity, order.price_bound, order.reduce_only, order.tif),
            (Decimal("0.080"), Decimal("100.45"), True, "IOC"),
        )
        with self.assertRaisesRegex(NativeVenueError, "verify"):
            await staged.place_order(
                "BTCUSDT",
                "SELL",
                "MARKET",
                closePosition=True,
                newClientOrderId="wrong-side",
            )
        limit = await staged.place_order(
            "BTCUSDT",
            "BUY",
            "LIMIT",
            quantity="0.01",
            price="99",
            timeInForce="GTX",
            newClientOrderId="post",
        )
        self.assertEqual(limit.tif, "POST_ONLY")
