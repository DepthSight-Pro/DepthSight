"""Local CLI guard and compare-and-set SQL fixture; no real terminal/venue run."""

from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api.native_canary_journal import FencedCanaryJournal, canary_attempts
from bot_module.exchanges.native.catalog import (
    network_for,
    parse_decibel_catalog,
    parse_risex_catalog,
)
from bot_module.exchanges.native.hedge_contract import VerifiedMark, preflight_pair
from bot_module.exchanges.native.manual_canary import ManualCanaryPlan
from bot_module.exchanges.native.manual_cli import _close_id, _consent, _enable


ENV = {
    "DEPTH_NATIVE_MANUAL_CANARY_EXECUTION": "supervised-testnet-only",
    "DEPTH_NATIVE_MANUAL_CANARY": "read-only-preflight",
    "ACTIVE_TRADING_ENVIRONMENT": "testnet",
    "DEPTH_NATIVE_WALLET_ONBOARDING": "testnet",
    "DEPTH_RISEX_OPERATORHUB_RELAY": "explicit-testnet",
    "DEPTH_NATIVE_TESTNET_RUNTIME": "verified-binding-only",
    "HUB_TRADING_OWNERSHIP": "native-testnet",
    "DEPTH_NATIVE_BUILDER_FEE_CREDIT_ENABLED": "false",
    "HUB_TRADING_AUTOSCALE": "false",
    "POSTGRES_DB": "depthsight_testnet_manual",
    "DEPTH_NATIVE_MANUAL_CANARY_DB": "depthsight_testnet_manual",
    "HUB_TRADING_WORKER": "native-manual-operator",
}
NOW = 1_780_000_000_000
RID = "91" * 16
SCOPES = ("risex:testnet:" + "11" * 24, "decibel:testnet:" + "22" * 24)


class TestManualNativeCLI(TestCase):
    def test_never_enable_default_without_terminal_or_with_bad_environment(self):
        _enable(ENV, terminal=True)
        with self.assertRaises(ValueError):
            _enable(ENV, terminal=False)
        for overrides in (
            {"ACTIVE_TRADING_ENVIRONMENT": "mainnet"},
            {"POSTGRES_DB": "prod"},
            {"DECIBEL_GEOMI_MAINNET_API_KEY": "fixture"},
            {"HUB_TRADING_AUTOSCALE": "true"},
            {"DEPTH_NATIVE_BUILDER_FEE_CREDIT_ENABLED": "true"},
            {"HUB_TRADING_WORKER": "hub"},
        ):
            with self.assertRaises(ValueError):
                _enable({**ENV, **overrides}, terminal=True)
        self.assertFalse(_consent("YES", f"EXECUTE {RID}"))
        self.assertFalse(_consent(f"CLOSE {RID}", f"EXECUTE {RID}"))
        self.assertTrue(_consent(f"EXECUTE {RID}", f"EXECUTE {RID}"))
        self.assertNotEqual(_close_id(RID, 0), _close_id(RID, 1))


class _TestSessionProxy:
    # Only a SQL lifecycle fixture using SQLite with fake fence rows.
    # This does not exercise PostgreSQL row locks or real worker fencing.
    def __init__(self, db):
        self.db = db

    def __getattr__(self, name):
        return getattr(self.db, name)

    def get_bind(self):
        return SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))


class TestCanarySQL(IsolatedAsyncioTestCase):
    async def test_durable_exact_plan_consumed_once_and_both_live_fences_required(self):
        eng = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.addAsyncCleanup(eng.dispose)
        async with eng.begin() as db:
            await db.run_sync(canary_attempts.create)
        async_factory = async_sessionmaker(eng)

        class Sessions:
            def __call__(self):
                return async_factory()

            @asynccontextmanager
            async def begin(self):
                async with async_factory.begin() as db:
                    yield _TestSessionProxy(db)

        rows = [
            SimpleNamespace(state="active", requested_worker=None, account_scope=scope)
            for scope in SCOPES
        ]
        owners = tuple(
            SimpleNamespace(
                key_id=i + 18,
                user_id=33,
                worker="native-manual-test",
                generation=2 + i,
                account_scope=scope,
                owner=AsyncMock(return_value=rows[i]),
                matches=lambda row: row is not None,
                key_is_active=AsyncMock(return_value=True),
            )
            for i, scope in enumerate(SCOPES)
        )
        m = parse_risex_catalog(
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
        ).resolve("BTCUSDT")
        n = parse_decibel_catalog(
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
        ).resolve("BTCUSDT")
        legs = preflight_pair(
            VerifiedMark(network_for("risex_testnet"), m, Decimal(100), NOW),
            VerifiedMark(network_for("decibel_testnet"), n, Decimal(100), NOW),
            now_ms=NOW,
            buy_a=True,
            target_size="0.010",
            slippage_bps=25,
            scopes=SCOPES,
            durable_ids=("71" * 16, "72" * 16),
        )
        plan = ManualCanaryPlan(legs, (Decimal("1.002"), Decimal("1.000")), NOW)
        journal = FencedCanaryJournal(Sessions(), owners, clock_ms=lambda: NOW)
        deadline = NOW + 60_000
        self.assertTrue(await journal.prepare(RID, plan, deadline))
        self.assertFalse(
            await journal.claim(RID, ManualCanaryPlan(legs, (1, 1), NOW), deadline)
        )
        self.assertTrue(await journal.claim(RID, plan, deadline))
        self.assertFalse(await journal.claim(RID, plan, deadline))
        self.assertTrue(await journal.transition(RID, "CLAIMED", "FIRST_SENDING"))
        rows[1].requested_worker = "a-different-worker"
        self.assertFalse(await journal.transition(RID, "FIRST_SENDING", "FIRST_PROVEN"))
        self.assertEqual((await journal.get(RID))["state"], "FIRST_SENDING")
        rows[1].requested_worker = None
        self.assertTrue(await journal.transition(RID, "FIRST_SENDING", "FIRST_PROVEN"))
        self.assertTrue(await journal.transition(RID, "FIRST_PROVEN", "SECOND_SENDING"))
        self.assertFalse(
            await journal.transition(RID, "FIRST_PROVEN", "SECOND_SENDING")
        )
        self.assertEqual(
            [item["state"] for item in (await journal.get(RID))["events"]],
            ["PREPARED", "CLAIMED", "FIRST_SENDING", "FIRST_PROVEN", "SECOND_SENDING"],
        )
