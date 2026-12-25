"""Native payout and catch-up policy exercised through the actual epoch functions."""

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from importlib import import_module
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from api import database, models
import tasks

pytestmark = pytest.mark.asyncio


@asynccontextmanager
async def _db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(models.Base.metadata.create_all)
        async with AsyncSession(engine, expire_on_commit=False) as db:
            yield db
    finally:
        await engine.dispose()


def _report(node, venue, when, status="VERIFIED"):
    return models.HubTelemetryReport(
        symbol="BTCUSDT",
        direction="LONG",
        entry_price=50000.0,
        exit_price=50100.0,
        trade_mode="LIVE",
        market_type="futures",
        trade_volume_usdt=100.0,
        node_uuid=node,
        exchange_id=venue,
        created_at=when,
        verification_status=status,
        is_verified=status == "VERIFIED",
        is_mining_eligible=status == "VERIFIED",
        estimated_rebate_usdt=0.3,
    )


def _private_verifier_tasks():
    try:
        return import_module("hub_private.tasks")
    except ModuleNotFoundError as exc:
        if exc.name == "hub_private":
            pytest.skip("Requires optional private Hub verifier")
        raise


async def test_epoch_credits_only_verified_native_cashflow_once(monkeypatch):
    private_tasks = _private_verifier_tasks()

    monkeypatch.setenv("DEPTH_NATIVE_BUILDER_FEE_CREDIT_ENABLED", "1")
    monkeypatch.setenv("MINING_SETTLEMENT_ENABLED", "true")
    monkeypatch.setattr(
        private_tasks, "verify_epoch_trades", AsyncMock(return_value={})
    )
    day = datetime.now(timezone.utc).date() - timedelta(days=1)
    when = datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc) + timedelta(
        hours=12
    )
    async with _db() as db:

        @asynccontextmanager
        async def isolated():
            yield db

        monkeypatch.setattr(database, "get_isolated_worker_session", isolated)
        db.add(
            models.MiningConfig(
                id=1,
                is_mining_enabled=True,
                eligible_exchanges=["weex", "decibel", "risex"],
                daily_emission_base=100,
                referral_mining_boost=0,
                rebate_rates={},
            )
        )
        valid, legacy, unproved, fake_testnet = (
            _report("native", "decibel", when),
            _report("legacy", "weex", when),
            _report("risk", "risex", when, "PENDING"),
            _report("test", "decibel_testnet", when),
        )
        valid.estimated_rebate_usdt = 99_999.0  # Not a valid source of weight.
        for node in ("native", "legacy", "risk", "test"):
            db.add(models.HubNode(node_uuid=node, name=node, secret_hash="fixture"))
        db.add_all([valid, legacy, unproved, fake_testnet])
        await db.flush()
        db.add(
            models.NativePerpFeeReceipt(
                report_id=valid.id,
                venue="decibel",
                network="mainnet",
                asset="official-USDC-fixture",
                trade_id="a" * 64,
                payment_id="b" * 64,
                amount_usdc=Decimal("0.2"),
                amount_usdt_equiv=Decimal("0.2"),
                fx_provenance="fixture",
            )
        )
        await db.commit()

        await tasks._async_process_mining_epoch(force_yesterday_date=day)
        await tasks._async_process_mining_epoch(force_yesterday_date=day)
        ledger = (await db.scalars(select(models.MiningLedger))).all()
        earning = {row.node_uuid: row for row in ledger if row.total_reward > 0}
        assert set(earning) == {"legacy", "native"}
        assert earning["native"].base_reward == pytest.approx(40)
        assert earning["native"].total_rebate_usdt == pytest.approx(0.2)
        assert earning["legacy"].base_reward == pytest.approx(60)
        assert valid.reward_tokens == pytest.approx(40)
        assert not unproved.reward_tokens and not fake_testnet.reward_tokens
        epoch = await db.get(models.MiningEpoch, day)
        assert epoch.status == "finalized"
        assert epoch.total_rebate_pool == pytest.approx(0.5)
        assert epoch.total_distributed == pytest.approx(100)


async def test_native_pending_dates_cannot_starve_broker_epoch_catchup(monkeypatch):
    monkeypatch.setenv("DEPTH_NATIVE_BUILDER_FEE_CREDIT_ENABLED", "1")
    today = datetime.now(timezone.utc)
    launch = AsyncMock(return_value=True)
    monkeypatch.setattr(tasks, "_async_process_mining_epoch", launch)
    async with _db() as db:

        @asynccontextmanager
        async def isolated():
            yield db

        monkeypatch.setattr(database, "get_isolated_worker_session", isolated)
        db.add(
            models.HubNode(node_uuid="control", name="control", secret_hash="fixture")
        )
        db.add(
            models.MiningConfig(
                is_mining_enabled=True,
                eligible_exchanges=["decibel", "risex", "weex"],
            )
        )
        for i in range(2, 15):
            for venue in ("decibel", "risex", "decibel_testnet"):
                db.add(_report("control", venue, today - timedelta(days=i), "PENDING"))
        db.add(_report("control", "weex", today - timedelta(days=1), "PENDING"))
        await db.commit()
        yesterday = today.date() - timedelta(days=1)
        assert await tasks._async_process_open_epochs(max_dates=1, calendar_days=1) == [
            yesterday
        ]
        launch.assert_awaited_once_with(force_yesterday_date=yesterday)


@pytest.mark.parametrize("has_operator", [False, True])
async def test_mixed_venue_epoch_matches_report_rewards_with_additive_nft(
    monkeypatch, has_operator
):
    from api import nft_verifier

    private_tasks = _private_verifier_tasks()

    monkeypatch.setenv("DEPTH_NATIVE_BUILDER_FEE_CREDIT_ENABLED", "1")
    monkeypatch.setenv("MINING_SETTLEMENT_ENABLED", "true")
    monkeypatch.setattr(
        private_tasks, "verify_epoch_trades", AsyncMock(return_value={})
    )
    wallet = "0x" + "2" * 40
    nft = AsyncMock(
        return_value={wallet: {"bonus_multiplier": 0.5, "pass_type": "core"}}
    )
    monkeypatch.setattr(nft_verifier, "batch_verify_wallet_nfts", nft)
    day = datetime.now(timezone.utc).date() - timedelta(days=1)
    prior = day - timedelta(days=1)
    when = datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc) + timedelta(
        hours=12
    )
    async with _db() as db:

        @asynccontextmanager
        async def isolated():
            yield db

        monkeypatch.setattr(database, "get_isolated_worker_session", isolated)
        db.add(
            models.MiningConfig(
                id=1,
                is_mining_enabled=True,
                eligible_exchanges=["weex", "decibel", "risex"],
                exchange_multipliers={"decibel": 2, "risex": 3, "weex": 1},
                daily_emission_base=115,
                referral_mining_boost=0,
                rebate_rates={},
            )
        )
        db.add(
            models.MiningEpoch(
                epoch_date=prior,
                status="finalized",
                daily_emission=0,
                total_rebate_pool=0,
                total_distributed=0,
                participating_nodes=0,
            )
        )
        db.add_all(
            [
                models.HubNode(
                    node_uuid="native",
                    name="native",
                    secret_hash="fixture",
                    wallet_address=wallet,
                ),
                models.HubNode(
                    node_uuid="legacy", name="legacy", secret_hash="fixture"
                ),
            ]
        )
        if has_operator:
            db.add(
                models.HubNode(
                    node_uuid="operator",
                    name="operator",
                    secret_hash="fixture",
                    is_operator=True,
                )
            )
        # Simulate a report proved after its own epoch had finalized.
        decibel = _report("native", "decibel", when - timedelta(days=1))
        risex = _report("native", "risex", when)
        legacy = _report("legacy", "weex", when)
        db.add_all([decibel, risex, legacy])
        await db.flush()
        for i, (trade, amount) in enumerate(
            ((decibel, Decimal("0.2")), (risex, Decimal("0.1")))
        ):
            db.add(
                models.NativePerpFeeReceipt(
                    report_id=trade.id,
                    venue=trade.exchange_id,
                    network="mainnet",
                    asset="fixture",
                    trade_id=str(i) * 64,
                    payment_id=str(i + 2) * 64,
                    amount_usdc=amount,
                    amount_usdt_equiv=amount,
                    fx_provenance="fixture",
                )
            )
        await db.commit()

        await tasks._async_process_mining_epoch(force_yesterday_date=day)
        await tasks._async_process_mining_epoch(force_yesterday_date=day)
        rows = (await db.scalars(select(models.MiningLedger))).all()
        by_node = {row.node_uuid: row for row in rows}
        assert decibel.epoch_date == risex.epoch_date == day
        # Add the NFT bonus to each venue's multiplier, not to the fee
        # receipt itself. Check the attributed per-report multiplier as well.
        assert decibel.mining_multiplier == pytest.approx(2.5)
        assert risex.mining_multiplier == pytest.approx(3.5)
        assert legacy.mining_multiplier == pytest.approx(1.0)
        assert (
            decibel.estimated_rebate_usdt,
            risex.estimated_rebate_usdt,
        ) == pytest.approx((0.2, 0.1))
        share = 0.75 if has_operator else 1.0
        assert decibel.reward_tokens == pytest.approx(50 * share)
        assert risex.reward_tokens == pytest.approx(35 * share)
        assert legacy.reward_tokens == pytest.approx(30 * share)
        assert by_node["native"].base_reward == pytest.approx(85 * share)
        assert by_node["legacy"].base_reward == pytest.approx(30 * share)
        if has_operator:
            assert by_node["operator"].base_reward == pytest.approx(115 * (1 - share))
        assert (
            await db.get(models.MiningEpoch, day)
        ).total_distributed == pytest.approx(115)
        nft.assert_awaited_once_with([wallet])
