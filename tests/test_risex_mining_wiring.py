# ruff: noqa: E402 -- optional dependency checks precede provider imports.
"""Mainnet proof dispatch, transaction attachment and bounded queue regression."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from api import models
from api.native_mining import NativeWorkerReportScope
from bot_module.exchanges.native.catalog import NativeVenueError
from tests.optional_dependencies import require_optional_package

require_optional_package("hub_private", allow_module_level=True)

from hub_private import decibel_mining as mining
from hub_private.native_fee_evidence import FeeBasis
from hub_private.native_fee_ledger import FxAttestation, receipt_values

pytestmark = pytest.mark.asyncio

ASSET = mining.RISEX_USDC
WALLET = "0x" + "1" * 40
BUILDER = "0x" + "2" * 40
ENTRY_ID = "x-entry-fixture"
ENTRY_OID = "0x" + "a1" * 24
EXIT_ID = "x-close-fixture"
EXIT_OID = "0x" + "b2" * 24
CFG = SimpleNamespace(
    is_mining_enabled=True,
    eligible_exchanges=["risex", "decibel"],
    min_trade_duration_sec=60,
    min_price_movement_percent=0,
    quality_gate_operator="AND",
)


def env():
    return {
        "IS_CENTRAL_HUB": "true",
        "DEPTH_NATIVE_BUILDER_FEE_CREDIT_ENABLED": "1",
        "DEPTH_RISEX_MAINNET_MINING_PROOF_ENABLED": "1",
        "DEPTH_RISEX_MAINNET_MINING_RPC_URL": "https://rpc.risechain.com",
        "DEPTH_RISEX_MAINNET_BUILDER_ID": "7",
        "DEPTH_RISEX_MAINNET_BUILDER_RECIPIENT": BUILDER,
        "DEPTH_RISEX_MAINNET_BUILDER_SLUG": "fixture",
        "DEPTH_RISEX_MAINNET_BUILDER_MAX_UNITS": "220",
    }


async def test_risex_reader_requires_explicit_hub_mainnet_opt_in_and_policy():
    expected = (7, BUILDER, "https://rpc.risechain.com", 220)
    assert mining.native_reader_configs(CFG, env())["risex"] == expected
    for key, invalid in (
        ("IS_CENTRAL_HUB", "false"),
        ("DEPTH_NATIVE_BUILDER_FEE_CREDIT_ENABLED", "0"),
        ("DEPTH_RISEX_MAINNET_MINING_PROOF_ENABLED", "0"),
        ("DEPTH_RISEX_MAINNET_MINING_RPC_URL", ""),
        ("DEPTH_RISEX_MAINNET_BUILDER_MAX_UNITS", "0"),
        ("DEPTH_RISEX_MAINNET_BUILDER_ID", "0"),
        ("DEPTH_RISEX_MAINNET_BUILDER_SLUG", ""),
    ):
        assert (
            mining.native_reader_configs(CFG, {**env(), key: invalid})["risex"] is None
        )
    for cfg in (
        SimpleNamespace(is_mining_enabled=False, eligible_exchanges=["risex"]),
        SimpleNamespace(is_mining_enabled=True, eligible_exchanges=["risex_testnet"]),
        SimpleNamespace(is_mining_enabled=True, eligible_exchanges=["risex_spot"]),
    ):
        assert mining.native_reader_configs(cfg, env())["risex"] is None


def fee(trade_hex, payment_hex, amount="0.01"):
    return FeeBasis(
        trade_hex * 64,
        payment_hex * 64,
        "USDC",
        Decimal(amount),
        "risex",
        "mainnet",
        4153,
        ASSET,
    )


def report(reference, **updates):
    return models.HubTelemetryReport(
        **{
            "symbol": "BTCUSDT",
            "direction": "LONG",
            "trade_mode": "LIVE",
            "market_type": "futures",
            "exchange_id": "risex",
            "broker_trade_id": "native-perp:" + reference * 64,
            "entry_broker_trade_ids": [ENTRY_ID, ENTRY_OID],
            "node_uuid": "fixture-node",
            "entry_price": 1.0,
            "exit_price": 1000.0,
            "estimated_rebate_usdt": 99999.0,
            "verification_status": "PENDING",
            "is_verified": False,
            "is_mining_eligible": False,
            **updates,
        }
    )


async def test_risex_actual_receipts_attached_atomically_and_different_fx(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    r1 = report("1")
    fx1 = FxAttestation(Decimal("1.01"), "first historical minute")
    fx2 = FxAttestation(Decimal("0.99"), "second historical minute")
    f1, f2 = fee("a", "b"), fee("c", "d", "0.02")
    entry = mining.VerifiedFill(
        f1,
        Decimal("50000"),
        Decimal("0.15"),
        64_000,
        fx1,
        additional_fees=(f2,),
        additional_fee_fx=(fx2,),
        verified_volume_usdt=Decimal("7501.5"),
        quality_time_ms=65_000,
    )
    exit = mining.VerifiedFill(None, Decimal("50100"), Decimal("0.15"), 126_000, fx2)
    now = datetime.fromtimestamp(130, timezone.utc)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(
                lambda c: models.Base.metadata.create_all(
                    c,
                    tables=[
                        models.Trade.__table__,
                        models.HubTelemetryReport.__table__,
                        models.NativePerpFeeReceipt.__table__,
                    ],
                )
            )
        async with AsyncSession(engine, expire_on_commit=False) as db:
            db.add(
                models.Trade(
                    user_id=2,
                    api_key_id=3,
                    trade_uuid=EXIT_ID,
                    position_entry_id=ENTRY_ID,
                    symbol="BTCUSDT",
                    direction="LONG",
                    trade_mode="LIVE",
                    quantity=0.15,
                    is_final_exit=True,
                    timestamp_entry=datetime.fromtimestamp(64, timezone.utc),
                    timestamp_close=datetime.fromtimestamp(126, timezone.utc),
                    signal_details_json={
                        "execution_events": [
                            {
                                "type": "EXIT",
                                "client_order_id": EXIT_ID,
                                "order_id": EXIT_OID,
                            }
                        ]
                    },
                )
            )
            db.add(r1)
            await db.commit()
            scope = NativeWorkerReportScope(
                r1.broker_trade_id, WALLET, WALLET, BUILDER, 1
            )
            mocked_scope = AsyncMock(return_value=scope)
            monkeypatch.setattr(mining, "native_worker_report_scope", mocked_scope)
            reader = SimpleNamespace(
                round_trip=AsyncMock(return_value=mining.VerifiedRoundTrip(entry, exit))
            )
            assert await mining._prove_report(
                db, r1, CFG, reader, now, venue="risex", asset=ASSET
            )
            await db.commit()
            assert r1.is_verified and r1.is_mining_eligible
            assert r1.estimated_rebate_usdt == pytest.approx(0.0299)
            assert r1.verified_volume_usdt == pytest.approx(
                float(Decimal("7501.5") + exit.price * exit.quantity * fx2.rate)
            )
            for proof, fx in ((f1, fx1), (f2, fx2)):
                row = await db.get(models.NativePerpFeeReceipt, proof.scoped_payment_id)
                assert row.report_id == r1.id and row.fx_provenance == fx.provenance
                expected = receipt_values(
                    report_id=r1.id, exchange="risex", asset=ASSET, fee=proof, fx=fx
                )
                assert float(row.amount_usdt_equiv) == pytest.approx(
                    float(expected["amount_usdt_equiv"])
                )
            assert reader.round_trip.await_args.kwargs == {
                "closed_at_ms": 126_000,
                "opened_at_ms": 64_000,
                "entry_order_hint": ENTRY_OID,
                "exit_order_hint": EXIT_OID,
            }

            # Replay under a different report, with a new first payment and
            # a duplicate second payment: the new insert must roll back too.
            r2 = report("2")
            db.add(r2)
            await db.commit()
            mocked_scope.return_value = replace(scope, reference=r2.broker_trade_id)
            novel = fee("e", "f")
            reader.round_trip.return_value = mining.VerifiedRoundTrip(
                replace(entry, fee=novel), exit
            )
            with pytest.raises(mining.DuplicateNativeProof):
                await mining._prove_report(
                    db, r2, CFG, reader, now, venue="risex", asset=ASSET
                )
            await db.commit()
            assert (
                await db.get(models.NativePerpFeeReceipt, novel.scoped_payment_id)
                is None
            )
            await db.refresh(r2)
            assert r2.verification_status == "PENDING" and not r2.is_mining_eligible

            # Receipt for another network: no credit and no partially
            # persisted valid first payment in this transaction either.
            reader.round_trip.return_value = mining.VerifiedRoundTrip(
                replace(
                    entry, fee=novel, additional_fees=(replace(f2, network="testnet"),)
                ),
                exit,
            )
            with pytest.raises(NativeVenueError):
                await mining._prove_report(
                    db, r2, CFG, reader, now, venue="risex", asset=ASSET
                )
            await db.commit()
            assert (
                await db.get(models.NativePerpFeeReceipt, novel.scoped_payment_id)
                is None
            )

            # Every event has its own FX proof and 18-decimal chain amount.
            with pytest.raises(mining.PendingNativeProof):
                replace(entry, additional_fee_fx=()).fee_receipts
            with pytest.raises(NativeVenueError):
                receipt_values(
                    report_id=r1.id,
                    exchange="risex",
                    asset=ASSET,
                    fee=replace(f1, amount=Decimal("0.0100000000000000001")),
                    fx=fx1,
                )
    finally:
        await engine.dispose()


async def test_native_retry_queue_is_bounded_rotating_and_never_selects_testnets(
    monkeypatch,
):
    from hub_private import tasks as private_tasks

    now = datetime.now(timezone.utc)
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(
                lambda c: models.Base.metadata.create_all(
                    c,
                    tables=[
                        models.MiningConfig.__table__,
                        models.HubTelemetryReport.__table__,
                    ],
                )
            )
        async with AsyncSession(engine, expire_on_commit=False) as db:
            db.add(
                models.MiningConfig(
                    is_mining_enabled=True, eligible_exchanges=["risex", "decibel"]
                )
            )
            for venue, letter in (("risex", "a"), ("decibel", "b")):
                for i in range(8):
                    db.add(
                        report(
                            letter,
                            broker_trade_id=f"{letter}-{i}",
                            exchange_id=venue,
                            created_at=now - timedelta(minutes=20 - i),
                            market_context={
                                "native_last_proof_attempt": int(now.timestamp()) - 120
                            }
                            if i < 6
                            else {"native_last_proof_attempt": "invalid"},
                        )
                    )
            for i, change in enumerate(
                (
                    {"exchange_id": "risex_testnet"},
                    {"trade_mode": "PAPER"},
                    {"market_type": "spot"},
                    {"created_at": now - timedelta(days=31)},
                    {"verification_status": "VERIFIED"},
                    {"epoch_date": now.date()},
                )
            ):
                db.add(report("c", broker_trade_id=f"excluded-{i}", **change))
            await db.commit()
            monkeypatch.setattr(
                mining,
                "native_reader_configs",
                lambda cfg: {
                    "risex": (7, BUILDER, "fixture-rpc", 220),
                    "decibel": ("owner", "recipient", "fixture-token"),
                },
            )
            verify = AsyncMock()
            monkeypatch.setattr(mining, "verify_native_reports", verify)
            stats = await private_tasks.verify_native_pending_queue(db, now)
            assert stats["processed"] == 8
            selected = verify.await_args.args[1]
            assert verify.await_args.kwargs == {"lock_acquired": True}
            assert len([r for r in selected if r.exchange_id == "risex"]) == 2
            assert len([r for r in selected if r.exchange_id == "decibel"]) == 6
            assert {
                r.broker_trade_id for r in selected if r.exchange_id == "risex"
            } == {"a-6", "a-7"}
            assert not any(r.broker_trade_id.startswith("excluded-") for r in selected)
            monkeypatch.setattr(
                mining, "acquire_native_verifier_lock", AsyncMock(return_value=False)
            )
            assert (await private_tasks.verify_native_pending_queue(db, now))[
                "processed"
            ] == 0
            verify.assert_awaited_once()
    finally:
        await engine.dispose()


async def test_shared_dispatch_reserves_risex_budget_and_uses_exact_policy(monkeypatch):
    from unittest.mock import Mock
    from hub_private import risex_mining

    now = datetime.now(timezone.utc)
    make_risex = Mock()
    make_decibel = Mock()
    prove = AsyncMock(return_value=True)
    monkeypatch.setattr(risex_mining, "RisexMiningReader", make_risex)
    monkeypatch.setattr(mining, "DecibelMiningReader", make_decibel)
    monkeypatch.setattr(mining, "_prove_report", prove)
    monkeypatch.setattr(
        mining,
        "native_reader_configs",
        lambda cfg: {
            "risex": (7, BUILDER, "https://rpc.risechain.com", 220),
            "decibel": ("owner", "recipient", "token"),
        },
    )
    pending = [
        report(
            "3",
            id=f"{venue}-{i}",
            exchange_id=venue,
            created_at=now,
            market_context={},
        )
        for venue in ("decibel", "risex")
        for i in range(8)
    ]
    pending.append(
        report(
            "4",
            id="testnet",
            exchange_id="risex_testnet",
            created_at=now,
        )
    )
    stats = {"verified": 0, "rejected": 0, "pending_retained": 0}
    await mining.verify_native_reports(
        None, pending, CFG, now, stats, lock_acquired=True
    )
    assert stats == {"verified": 6, "rejected": 0, "pending_retained": 11}
    assert sum(call.kwargs["venue"] == "risex" for call in prove.await_args_list) == 2
    assert sum(call.kwargs["venue"] == "decibel" for call in prove.await_args_list) == 4
    assert make_risex.call_args.args[1:] == (7, BUILDER, "https://rpc.risechain.com")
    assert make_risex.call_args.kwargs == {"max_fee_units": 220}
    assert all(
        call.kwargs["asset"] == ASSET
        for call in prove.await_args_list
        if call.kwargs["venue"] == "risex"
    )
    assert "awaits" in pending[-1].verification_error


async def test_verified_risex_fee_reaches_existing_epoch_only_once(monkeypatch):
    from contextlib import asynccontextmanager
    from sqlalchemy import select
    from api import database
    import tasks
    from hub_private import tasks as private_tasks

    monkeypatch.setenv("DEPTH_NATIVE_BUILDER_FEE_CREDIT_ENABLED", "1")
    monkeypatch.setenv("DEPTH_RISEX_MAINNET_MINING_PROOF_ENABLED", "1")
    monkeypatch.setenv("MINING_SETTLEMENT_ENABLED", "true")
    monkeypatch.setattr(
        private_tasks, "verify_epoch_trades", AsyncMock(return_value={})
    )
    day = datetime.now(timezone.utc).date() - timedelta(days=1)
    when = datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc) + timedelta(
        hours=12
    )
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(models.Base.metadata.create_all)
        async with AsyncSession(engine, expire_on_commit=False) as db:

            @asynccontextmanager
            async def isolated():
                yield db

            monkeypatch.setattr(database, "get_isolated_worker_session", isolated)
            db.add(
                models.MiningConfig(
                    id=1,
                    is_mining_enabled=True,
                    eligible_exchanges=["weex", "risex"],
                    daily_emission_base=100,
                    referral_mining_boost=0,
                    rebate_rates={},
                )
            )
            for node in ("risex-proved", "risex-pending", "testnet", "weex"):
                db.add(models.HubNode(node_uuid=node, name=node, secret_hash="fixture"))
            verified = report(
                "1",
                created_at=when,
                node_uuid="risex-proved",
                trade_volume_usdt=100.0,
                verification_status="VERIFIED",
                is_verified=True,
                is_mining_eligible=True,
            )
            unproved = report(
                "2",
                created_at=when,
                node_uuid="risex-pending",
                trade_volume_usdt=100.0,
            )
            testnet = report(
                "3",
                created_at=when,
                node_uuid="testnet",
                exchange_id="risex_testnet",
                trade_volume_usdt=100.0,
                verification_status="VERIFIED",
                is_verified=True,
                is_mining_eligible=True,
            )
            legacy = report(
                "4",
                created_at=when,
                node_uuid="weex",
                exchange_id="weex",
                trade_volume_usdt=100.0,
                estimated_rebate_usdt=0.3,
                verification_status="VERIFIED",
                is_verified=True,
                is_mining_eligible=True,
            )
            db.add_all([verified, unproved, testnet, legacy])
            await db.flush()
            db.add(
                models.NativePerpFeeReceipt(
                    **receipt_values(
                        report_id=verified.id,
                        exchange="risex",
                        asset=ASSET,
                        fee=fee("a", "b", "0.2"),
                        fx=FxAttestation(Decimal(1), "fixture historical price"),
                    )
                )
            )
            await db.commit()
            await tasks._async_process_mining_epoch(force_yesterday_date=day)
            await tasks._async_process_mining_epoch(force_yesterday_date=day)
            rows = (await db.scalars(select(models.MiningLedger))).all()
            paid = {row.node_uuid: row for row in rows if row.total_reward > 0}
            assert set(paid) == {"risex-proved", "weex"}
            assert paid["risex-proved"].base_reward == pytest.approx(40)
            assert paid["risex-proved"].total_rebate_usdt == pytest.approx(0.2)
            assert paid["weex"].total_reward == pytest.approx(60)
            assert not unproved.reward_tokens and not testnet.reward_tokens
            assert verified.reward_tokens == pytest.approx(40)
            epoch = await db.get(models.MiningEpoch, day)
            assert epoch.status == "finalized"
            assert epoch.total_distributed == pytest.approx(100)
    finally:
        await engine.dispose()
