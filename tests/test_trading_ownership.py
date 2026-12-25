import asyncio
from datetime import datetime, timedelta, timezone
import json
import os
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api.models import (
    ApiKey,
    TradingAccountOwner,
    TradingFleetInstance,
    TradingOrderWrite,
    User,
)
from bot_module.trading_ownership import (
    BinanceTestnetExchange,
    CanarySettings,
    OwnedExecutor,
    ROTATION_HOLD,
    TradingOwnership,
    TradingWriteBlocked,
    candle_order_id,
    checkpoint_matches,
    now,
    cumulative_fill_delta,
    recover_partial_exit_checkpoint,
)
from infra.trading_fleet import FleetLimits, fleet_tick
from infra.trading_workers import TradingWorker, WorkerState


@pytest_asyncio.fixture
async def trading_database():
    dsn = os.getenv("HUB_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip(
            "Requires a disposable PostgreSQL with the trading migration applied"
        )
    engine = create_async_engine(dsn)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions.begin() as db:
        name = uuid4().hex
        user = User(username=name, email=f"{name}@example.test", hashed_password="test")
        db.add(user)
        await db.flush()
        key = ApiKey(
            user_id=user.id,
            name="testnet",
            exchange="binance_testnet",
            encrypted_api_key="fake",
            encrypted_api_secret="fake",
            key_prefix="fake",
        )
        db.add(key)
        await db.flush()
    try:
        yield sessions, user.id, key.id
    finally:
        await engine.dispose()


async def test_quarantine_preserves_owner_for_reduce_only_writes(trading_database):
    from bot_module.trading_ownership import OrderWrite

    sessions, user_id, key_id = trading_database
    owner = TradingOwnership(user_id, key_id, "hub", sessions=sessions)
    assert await owner.claim()
    await owner.start(exchange())
    await owner.quarantine()
    assert await owner.is_quarantined()
    with pytest.raises(TradingWriteBlocked, match="protection only"):
        await owner.reserve(
            OrderWrite("place:increase", "place", "ETHUSDT", increases_exposure=True)
        )
    with pytest.raises(TradingWriteBlocked, match="protection only"):
        await owner.reserve(
            OrderWrite("cancel:stop", "cancel", "ETHUSDT", order_ref="stop")
        )
    await owner.reserve(
        OrderWrite(
            "cancel:entry",
            "cancel",
            "ETHUSDT",
            order_ref="entry",
            confirmed_entry_cancel=True,
        )
    )
    await owner.reserve(
        OrderWrite("place:reduce", "place", "ETHUSDT", client_ref="reduce")
    )
    duplicate = TradingOwnership(user_id, key_id, "hub", sessions=sessions)
    assert not await duplicate.claim()


async def test_managed_hedge_outbox_survives_new_owner_and_deduplicates(
    trading_database,
):
    from types import SimpleNamespace
    from bot_module.managed_hedge import (
        acknowledge_close,
        pending_closes,
        record_close,
        record_entry,
    )

    sessions, user_id, key_id = trading_database
    old = TradingOwnership(user_id, key_id, "hub", sessions=sessions)
    assert await old.claim()
    await old.start(exchange())
    position = SimpleNamespace(
        entry_client_order_id="source",
        symbol="ETHUSDT",
        market_type="futures_usdtm",
        entry_time=now().timestamp(),
        initial_quantity=1.0,
    )
    await record_entry(old, position, "pair")
    request = await record_close(old, position, key_id, "pair", "HEDGE", "exact")
    assert request == await record_close(
        old, position, key_id, "pair", "HEDGE", "exact"
    )
    assert await old.drain(exchange(), require_flat=True)
    await old.finish_handoff()
    successor = TradingOwnership(user_id, key_id, "hub", sessions=sessions)
    assert await successor.claim()
    await successor.start(exchange())
    await acknowledge_close(old, request)
    (delivery,) = await pending_closes(successor)
    assert delivery.payload["target_entry"] == "exact"
    await acknowledge_close(successor, request)
    assert await pending_closes(successor) == []


async def test_same_runtime_restart_fences_prior_owner_and_resolves_order_intent(
    trading_database,
):
    from bot_module.trading_ownership import OrderWrite

    sessions, user_id, key_id = trading_database
    scope = f"binance:testnet:key:{key_id}"
    old = TradingOwnership(
        user_id, key_id, "hub", sessions, account_scope=scope, runtime_scope="a" * 64
    )
    broker = exchange(flat=False)
    broker.verify_checkpoint = AsyncMock()
    assert await old.claim()
    await old.start(broker)
    await old.reserve(
        OrderWrite("place:uncertain", "place", "ETHUSDT", client_ref="c1")
    )

    foreign = TradingOwnership(
        user_id, key_id, "hub", sessions, account_scope=scope, runtime_scope="b" * 64
    )
    assert not await foreign.claim()
    successor = TradingOwnership(
        user_id, key_id, "hub", sessions, account_scope=scope, runtime_scope="a" * 64
    )
    assert await successor.claim()
    assert successor.generation == old.generation + 1
    with pytest.raises(TradingWriteBlocked, match="no longer owns"):
        await old.reserve(
            OrderWrite("place:stale", "place", "ETHUSDT", client_ref="c2")
        )
    with pytest.raises(TradingWriteBlocked, match="unresolved"):
        await successor.start(broker)
    broker.has_order.return_value = True
    await successor.start(broker)
    broker.has_order.assert_awaited_with("ETHUSDT", "c1", False)


def test_trading_runtime_lock_requires_previous_holder_to_exit(tmp_path):
    pytest.importorskip("fcntl")
    from bot_module.trading_runtime import trading_runtime_scope

    path = tmp_path / "runner.lock"
    with trading_runtime_scope(path, "hub") as original:
        with pytest.raises(BlockingIOError):
            with trading_runtime_scope(path, "hub"):
                pytest.fail("A second process received the trading runtime identity")
    with trading_runtime_scope(path, "hub") as successor:
        assert successor == original


async def test_reviewed_hub_launch_releases_reserve_only_with_applicable_receipt(
    trading_database,
):
    from api.cloud_compute import CLOSED, LAUNCHING
    from api.models import CloudComputeJob, SystemSetting
    from scripts.reconcile_cloud_launch import Receipt, reconcile_hub

    sessions, user_id, _ = trading_database
    at = now()
    task_id = uuid4().hex
    async with sessions.begin() as db:
        db.add(
            CloudComputeJob(
                task_id=task_id,
                user_id=user_id,
                state=LAUNCHING,
                request={},
                priority=1,
                created_at=at - timedelta(minutes=30),
                queue_until=at - timedelta(minutes=25),
                deadline=at - timedelta(minutes=20),
                launch_config={"region": "test", "cluster": "lab"},
                attempts=1,
                reserved_microusd=100,
                rate_microusd_hour=1000,
                execution_seconds=90,
            )
        )

    def receipt(scope):
        return Receipt(
            "compute", task_id, scope, "never-created", None, at.isoformat(), "a" * 64
        )

    with pytest.raises(ValueError, match="not applicable"):
        await reconcile_hub(receipt("aws:test:other"), sessions, at)
    async with sessions() as db:
        assert (await db.get(CloudComputeJob, task_id)).state == LAUNCHING
    evidence = receipt("aws:test:lab")
    await reconcile_hub(evidence, sessions, at)
    await reconcile_hub(evidence, sessions, at)
    async with sessions() as db:
        job = await db.get(CloudComputeJob, task_id)
        assert job.state == CLOSED and job.spent_microusd == 0
        assert (
            await db.get(SystemSetting, f"launch_evidence:compute:{task_id}")
        ).value["scope"] == evidence.scope


def exchange(flat=True):
    return MagicMock(
        is_flat=AsyncMock(return_value=flat), has_order=AsyncMock(return_value=False)
    )


async def test_cloud_request_retransmit_after_commit_does_not_reserve_twice(
    trading_database, monkeypatch
):
    from sqlalchemy import func
    from api import cloud_compute, dependencies, models

    sessions, user_id, _ = trading_database
    monkeypatch.setenv("HUB_COMPUTE_MONTHLY_MICROUSD", "10000000")
    check_limit = AsyncMock()
    monkeypatch.setattr(
        dependencies, "check_concurrent_task_limit", MagicMock(return_value=check_limit)
    )

    async def send(strategy):
        async with sessions() as db:
            return await cloud_compute.submit_workload(
                db,
                SimpleNamespace(id=user_id),
                None,
                "run_optimization_task",
                {"strategy": strategy},
                9,
                idempotency_key="replayed-request",
            )

    attempts = await asyncio.gather(
        send("first"), send("first"), return_exceptions=True
    )
    first = next(result for result in attempts if isinstance(result, str))
    for result in attempts:
        if isinstance(result, cloud_compute.ComputeUnavailable):
            assert result.status_code == 503 and "queue is busy" in str(result)
        else:
            assert result == first
    assert await send("first") == first
    check_limit.assert_awaited_once()
    async with sessions.begin() as db:
        assert (
            await db.scalar(
                select(func.count())
                .select_from(models.CloudComputeJob)
                .where(
                    models.CloudComputeJob.user_id == user_id,
                )
            )
            == 1
        )
        (await db.get(models.CloudComputeJob, first)).state = cloud_compute.CLOSED
    with pytest.raises(cloud_compute.ComputeUnavailable) as conflict:
        await send("second")
    assert conflict.value.status_code == 409


async def test_slow_compute_inventory_does_not_lock_shared_budget(
    trading_database, monkeypatch
):
    from api.cloud_compute import CLOSED, LAUNCHING, hold_compute_lock
    from api.models import CloudComputeJob
    from infra import compute_dispatcher

    sessions, user_id, _ = trading_database
    task_id = uuid4().hex
    at = now()
    async with sessions.begin() as db:
        db.add(
            CloudComputeJob(
                task_id=task_id,
                user_id=user_id,
                state=LAUNCHING,
                request={},
                priority=1,
                created_at=at,
                queue_until=at + timedelta(minutes=10),
                deadline=at + timedelta(minutes=10),
                launch_config={"provider": "audit-provider"},
                attempts=1,
                reserved_microusd=100,
                rate_microusd_hour=1000,
                execution_seconds=90,
            )
        )
    waiting = asyncio.Event()
    release = asyncio.Event()

    async def find(config, request):
        assert request == task_id
        waiting.set()
        await release.wait()
        return []

    provider = SimpleNamespace(
        name="audit-provider", find=find, find_stopped=AsyncMock(return_value=None)
    )
    monkeypatch.setattr(compute_dispatcher, "AsyncSessionLocal", sessions)
    tick = asyncio.create_task(compute_dispatcher.dispatch_tick(None, provider))
    try:
        await asyncio.wait_for(waiting.wait(), 3)
        async with sessions.begin() as competitor:
            await asyncio.wait_for(hold_compute_lock(competitor), 2)
    finally:
        release.set()
        await tick
    async with sessions.begin() as db:
        (await db.get(CloudComputeJob, task_id)).state = CLOSED


@pytest.mark.asyncio
async def test_verified_identity_cannot_be_claimed_through_another_api_key(
    trading_database,
):
    sessions, user_id, key_id = trading_database
    async with sessions.begin() as db:
        second_key = ApiKey(
            user_id=user_id,
            name="alternate",
            exchange="binance",
            encrypted_api_key="fake",
            encrypted_api_secret="fake",
            key_prefix="fake",
        )
        db.add(second_key)
        await db.flush()
        alternate = second_key.id
    scope = f"binance:mainnet:fixture-{uuid4().hex}"
    first = TradingOwnership(user_id, key_id, "hub", sessions, account_scope=scope)
    second = TradingOwnership(user_id, alternate, "hub", sessions, account_scope=scope)
    assert sorted(await asyncio.gather(first.claim(), second.claim())) == [False, True]


@pytest.mark.asyncio
async def test_managed_handoff_requires_checkpoint_after_fence(trading_database):
    sessions, user_id, key_id = trading_database
    scope = f"binance:mainnet:fixture-{uuid4().hex}"
    owner = TradingOwnership(user_id, key_id, "hub", sessions, account_scope=scope)
    proof = MagicMock(verify_checkpoint=AsyncMock())
    assert await owner.claim()
    await owner.start(proof)
    snapshot = {"serialization_format": "json", "active_positions": {}}
    await owner.save_checkpoint(snapshot, now())
    async with sessions.begin() as db:
        (await db.get(TradingAccountOwner, key_id)).requested_worker = "successor"
    assert await owner.drain(proof, AsyncMock(return_value=snapshot))
    with pytest.raises(TradingWriteBlocked, match="Final checkpoint"):
        await owner.finish_handoff()
    await owner.save_checkpoint(snapshot, now())
    await owner.finish_handoff()
    successor = TradingOwnership(
        user_id, key_id, "successor", sessions, account_scope=scope
    )
    assert await successor.claim()
    assert await successor.load_checkpoint() == snapshot
    await successor.start(proof)
    with pytest.raises(TradingWriteBlocked):
        await owner.save_checkpoint({}, now())


def test_checkpoint_requires_exact_position_and_protection():
    from decimal import Decimal as D

    record = {
        "symbol": "BTCUSDT",
        "direction": "LONG",
        "remaining_quantity": 0.1,
        "entry_price": 50,
        "status": "OPEN",
        "market_type": "futures_usdtm",
        "mode": "live",
        "current_sl_order_id": 555,
        "is_sl_algo_order": True,
        "current_sl_price": 48,
    }
    snapshot = {"active_positions": {"futures_usdtm:BTCUSDT": record}}
    positions = {"BTCUSDT": (D("0.1"), D(50))}
    orders = {
        ("BTCUSDT", True, "555"): (
            "SELL",
            True,
            False,
            "STOP_MARKET",
            D("0.1"),
            D(48),
            D(0),
            D(0),
        )
    }
    assert checkpoint_matches(snapshot, positions, orders)
    assert not checkpoint_matches(snapshot, {"BTCUSDT": (D("0.05"), D(50))}, orders)
    assert not checkpoint_matches(snapshot, positions, {})
    assert not checkpoint_matches(
        snapshot, positions, {**orders, ("ETHUSDT", False, "7"): ()}
    )
    record["grid_order_ids"] = [42]
    grid_order = {
        "order_id": "42",
        "target_price": 49,
        "quantity": "0.02",
        "status": "NEW",
    }
    record["grid_pending_orders"] = [grid_order]
    grid = {
        **orders,
        ("BTCUSDT", False, "42"): (
            "BUY",
            False,
            False,
            "LIMIT",
            D("0.02"),
            D(0),
            D(49),
            D(0),
        ),
    }
    assert checkpoint_matches(snapshot, positions, grid)
    assert not checkpoint_matches(snapshot, positions, orders)
    grid_order["status"] = "PARTIALLY_FILLED"
    assert not checkpoint_matches(snapshot, positions, grid)
    record["managed_scale_in_fills"] = {
        "42": {"quantity": "0.01", "value": "0.49", "final": False}
    }
    partly_filled = dict(grid)
    partly_filled[("BTCUSDT", False, "42")] = (
        *grid[("BTCUSDT", False, "42")][:-1],
        D("0.01"),
    )
    assert checkpoint_matches(snapshot, positions, partly_filled)
    assert not checkpoint_matches(snapshot, positions, grid)
    grid_order["status"] = "CANCELED"
    assert checkpoint_matches(snapshot, positions, orders)
    record["current_sl_price"] = 47
    assert not checkpoint_matches(snapshot, positions, orders)


@pytest.mark.asyncio
@pytest.mark.parametrize("unexpected", [False, True])
async def test_partial_stop_recovery_matches_all_exchange_obligations(unexpected):
    from decimal import Decimal as D

    position = {
        "symbol": "BTCUSDT",
        "direction": "LONG",
        "remaining_quantity": 0.1,
        "entry_price": 50,
        "status": "OPEN",
        "market_type": "futures_usdtm",
        "mode": "live",
        "current_sl_order_id": 555,
        "is_sl_algo_order": True,
        "current_sl_price": 48,
    }
    snapshot = {"active_positions": {"futures_usdtm:BTCUSDT": position}}
    positions = {"BTCUSDT": (D("0.06"), D(50))}
    if unexpected:
        positions["ETHUSDT"] = D("0.1"), D(50)
    orders = {
        ("BTCUSDT", True, "555"): (
            "SELL",
            True,
            False,
            "STOP_MARKET",
            D("0.1"),
            D(48),
            D(0),
            D("0.04"),
        )
    }
    exchange = SimpleNamespace(obligations=AsyncMock(return_value=(positions, orders)))
    executor = SimpleNamespace(
        managed_exit_trades=AsyncMock(
            return_value=[
                {
                    "id": "7",
                    "timestamp": 20,
                    "side": "sell",
                    "amount": "0.04",
                    "price": "47",
                    "fee": {"cost": "0.01", "currency": "USDT"},
                },
            ]
        )
    )
    if unexpected:
        with pytest.raises(TradingWriteBlocked, match="all exchange obligations"):
            await recover_partial_exit_checkpoint(exchange, executor, snapshot)
    else:
        repaired = await recover_partial_exit_checkpoint(exchange, executor, snapshot)
        assert checkpoint_matches(repaired, positions, orders)
        recovered = repaired["active_positions"]["futures_usdtm:BTCUSDT"]
        assert recovered["managed_stop_fills"]["555"]["commission"] == "0.01"
        assert recovered["remaining_quantity"] == 0.06
        assert exchange.obligations.await_count == 2
    assert "managed_stop_fills" not in position
    assert position["remaining_quantity"] == 0.1


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [False, True])
async def test_managed_take_profit_replacement_checks_other_obligations(changed):
    from decimal import Decimal as D

    positions = {"BTCUSDT": (D("0.1"), D(50))}
    stop = ("SELL", True, False, "STOP_MARKET", D("0.1"), D(48), D(0), D(0))
    tp = ("SELL", True, False, "LIMIT", D("0.1"), D(0), D(52), D(0))
    before = {("BTCUSDT", True, "7"): stop, ("BTCUSDT", False, "55"): tp}
    after = {} if changed else {("BTCUSDT", True, "7"): stop}
    owner = SimpleNamespace(account_scope="synthetic", reconcile_pending=AsyncMock())
    evidence = SimpleNamespace(
        obligations=AsyncMock(
            side_effect=[(positions, before), (positions, after), (positions, after)]
        ),
        cancel_is_terminal=AsyncMock(return_value=True),
    )
    executor = OwnedExecutor(SimpleNamespace(), owner, evidence)
    executor.cancel_order = AsyncMock()
    if changed:
        with pytest.raises(TradingWriteBlocked, match="obligations changed"):
            await executor.cancel_take_profits_for_replacement(
                "BTCUSDT", [(55, "client")], positions["BTCUSDT"]
            )
    else:
        await executor.cancel_take_profits_for_replacement(
            "BTCUSDT", [(55, "client")], positions["BTCUSDT"]
        )
        assert evidence.obligations.await_count == 3
    executor.cancel_order.assert_awaited_once_with(
        "BTCUSDT", orderId="55", origClientOrderId="client", is_algo_order=False
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("wire_terms", ["legacy", "native", "native_mismatch"])
async def test_recovery_accepts_cancelled_take_profit_with_verified_partial_history(
    wire_terms,
):
    from decimal import Decimal as D

    position = {
        "symbol": "BTCUSDT",
        "direction": "LONG",
        "remaining_quantity": 0.1,
        "entry_price": 50,
        "status": "OPEN",
        "market_type": "futures_usdtm",
        "mode": "live",
        "current_sl_order_id": "7",
        "is_sl_algo_order": True,
        "current_sl_price": 48,
        "partial_tp_orders": [
            {
                "order_id": "55",
                "quantity": "0.05",
                "target_price": "52",
                "status": "PENDING",
            }
        ],
    }
    if wire_terms != "legacy":
        # Native checkpoints persist verified wire quantity and price in
        # addition to the intended strategy values.
        position["partial_tp_orders"][0].update(
            native_orig_quantity="0.05", native_limit_price="52"
        )
    snapshot = {"active_positions": {"futures_usdtm:BTCUSDT": position}}
    positions = {"BTCUSDT": (D("0.06"), D(50))}
    orders = {
        ("BTCUSDT", True, "7"): (
            "SELL",
            True,
            True,
            "STOP_MARKET",
            D(0),
            D(48),
            D(0),
            D(0),
        )
    }
    exchange = SimpleNamespace(obligations=AsyncMock(return_value=(positions, orders)))
    executor = SimpleNamespace(
        fetch_order_event=AsyncMock(
            return_value={
                "e": "ORDER_TRADE_UPDATE",
                "o": {
                    "s": "BTCUSDT",
                    "i": "55",
                    "S": "SELL",
                    "ot": "LIMIT",
                    "X": "CANCELED",
                    "z": "0.04",
                    "R": True,
                    "q": "0.05",
                    "p": "51" if wire_terms == "native_mismatch" else "52",
                },
            }
        ),
        managed_exit_trades=AsyncMock(
            return_value=[
                {
                    "id": "9",
                    "timestamp": 20,
                    "side": "sell",
                    "amount": "0.04",
                    "price": "52",
                    "fee": {"cost": "0.01", "currency": "USDT"},
                },
            ]
        ),
    )
    if wire_terms == "native_mismatch":
        with pytest.raises(
            TradingWriteBlocked, match="Cannot verify terminal take-profit quantity"
        ):
            await recover_partial_exit_checkpoint(exchange, executor, snapshot)
        executor.managed_exit_trades.assert_not_awaited()
        assert position["remaining_quantity"] == 0.1
        assert position["partial_tp_orders"][0]["status"] == "PENDING"
        return
    repaired = await recover_partial_exit_checkpoint(exchange, executor, snapshot)
    recovered = repaired["active_positions"]["futures_usdtm:BTCUSDT"]
    assert recovered["remaining_quantity"] == 0.06
    assert recovered["partial_tp_orders"][0]["status"] == "CANCELLED"
    assert recovered["managed_tp_fills"]["55"]["final"]
    assert position["partial_tp_orders"][0]["status"] == "PENDING"


def test_managed_scale_in_uses_fill_deltas_and_terminal_replay_is_inert():
    first = cumulative_fill_delta(None, "1", "50", False)
    assert first[:2] == (1, 50)
    assert cumulative_fill_delta(first[2], "1", "50", False) is None
    second = cumulative_fill_delta(first[2], "2", "51", False)
    assert second[:2] == (1, 52)
    assert cumulative_fill_delta(second[2], "1", "50", False) is None
    final = cumulative_fill_delta(second[2], "2", "51", True)
    assert final[:2] == (0, 0)
    assert cumulative_fill_delta(final[2], "2", "51", True) is None
    with pytest.raises(TradingWriteBlocked, match="disagree"):
        cumulative_fill_delta(second[2], "3", "10", True)


@pytest.mark.asyncio
async def test_fenced_account_resolution_and_open_key_rotation(
    db_session, test_user, monkeypatch
):
    from api import security
    from scripts import trading_canary

    sessions = async_sessionmaker(db_session.bind, expire_on_commit=False)
    scope = "binance:mainnet:synthetic"
    snapshot = {
        "serialization_format": "json",
        "active_positions": {"BTCUSDT": {"fixture": True}},
    }
    async with sessions.begin() as db:
        key = await db.scalar(select(ApiKey).where(ApiKey.user_id == test_user.id))
        key.encrypted_api_key = security.encrypt_data("previous-fixture-key")
        key.encrypted_api_secret = security.encrypt_data("previous-fixture-secret")
        owner = TradingOwnership(
            test_user.id, key.id, "hub", sessions, account_scope=scope
        )
        owner.generation = 7
        db.add(
            TradingAccountOwner(
                api_key_id=key.id,
                user_id=test_user.id,
                worker="hub",
                generation=7,
                token=owner.token,
                state="starting",
                account_scope=scope,
                checkpoint=snapshot,
                checkpoint_at=now(),
                updated_at=now(),
            )
        )
    await owner.quarantine()
    settings = CanarySettings("hub", frozenset({key.id}), "binance-mainnet")
    args = SimpleNamespace(
        command="resolve",
        key=key.id,
        user=test_user.id,
        generation=7,
        confirm="verified-checkpoint",
    )
    proof = AsyncMock(side_effect=[ValueError("exchange differs"), scope, scope])
    monkeypatch.setattr(trading_canary, "prove_replacement", proof)
    with pytest.raises(ValueError, match="stays fenced"):
        await trading_canary.change_owner(args, settings, sessions=sessions)
    async with sessions() as db:
        row = await db.get(TradingAccountOwner, key.id)
        assert (
            row.state == "recovery_needed"
            and row.token is None
            and row.checkpoint == snapshot
        )
    assert (await trading_canary.change_owner(args, settings, sessions=sessions))[
        "state"
    ] == "assigned"
    assert proof.await_args.kwargs["snapshot"] == snapshot
    async with sessions.begin() as db:
        row = await db.get(TradingAccountOwner, key.id)
        row.worker = ROTATION_HOLD
    args.confirm = "fenced-protected-account"
    result = await trading_canary.rotate_key(
        args,
        settings,
        "replacement-fixture-key",
        "replacement-fixture-secret",
        sessions=sessions,
    )
    assert result["generation"] == 8
    async with sessions() as db:
        row = await db.get(TradingAccountOwner, key.id)
        current_key = await db.get(ApiKey, key.id)
        assert row.worker == "hub" and row.checkpoint == snapshot and row.token is None
        assert current_key.is_active
        assert (
            security.decrypt_data(current_key.encrypted_api_key)
            == "replacement-fixture-key"
        )


@pytest.mark.asyncio
async def test_managed_key_deactivation_retains_protection_until_flat(trading_database):
    sessions, user_id, key_id = trading_database
    owner = TradingOwnership(user_id, key_id, "hub", sessions)
    assert await owner.claim()
    await owner.start(exchange())
    async with sessions.begin() as db:
        (await db.get(ApiKey, key_id)).is_active = False
    broker = AsyncMock(return_value={"orderId": "protection"})
    executor = OwnedExecutor(
        MagicMock(market_type="futures_usdtm", place_order=broker), owner
    )
    with pytest.raises(TradingWriteBlocked, match="existing exposure"):
        await executor.place_order("BTCUSDT", "BUY", "LIMIT")
    await executor.place_order("BTCUSDT", "SELL", "MARKET", reduceOnly=True)
    broker.assert_awaited_once()
    assert not await owner.drain(exchange(flat=False), require_flat=True)
    assert await owner.drain(exchange(flat=True), require_flat=True)
    await owner.finish_handoff(disabled=True)
    assert not await TradingOwnership(user_id, key_id, "hub", sessions).claim()
    async with sessions.begin() as db:
        (await db.get(ApiKey, key_id)).is_active = True
    assert await TradingOwnership(user_id, key_id, "hub", sessions).claim()


@pytest.mark.asyncio
async def test_concurrent_owner_race_double_delivery_and_database_loss(
    trading_database,
):
    sessions, user_id, key_id = trading_database
    first = TradingOwnership(user_id, key_id, "hub", sessions)
    second = TradingOwnership(user_id, key_id, "hub", sessions)
    won = await asyncio.gather(first.claim(), second.claim())
    assert sum(won) == 1
    owner = first if won[0] else second
    await owner.start(exchange())

    broker = AsyncMock(return_value={"orderId": "exchange42"})
    executor = OwnedExecutor(
        MagicMock(market_type="futures_usdtm", place_order=broker), owner
    )
    results = await asyncio.gather(
        executor.place_order("BTCUSDT", "BUY", "LIMIT", newClientOrderId="same-candle"),
        executor.place_order("BTCUSDT", "BUY", "LIMIT", newClientOrderId="same-candle"),
        return_exceptions=True,
    )
    assert sum(isinstance(result, TradingWriteBlocked) for result in results) == 1
    broker.assert_awaited_once()
    owner.sessions = MagicMock()
    owner.sessions.begin.side_effect = OSError("database unavailable")
    with pytest.raises(OSError):
        await executor.place_order(
            "BTCUSDT", "BUY", "LIMIT", newClientOrderId="next-candle"
        )
    broker.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("family", ["dca", "grid"])
async def test_ladder_replay_keeps_same_journal_identity(trading_database, family):
    sessions, user_id, key_id = trading_database
    owner = TradingOwnership(user_id, key_id, "hub", sessions)
    assert await owner.claim()
    await owner.start(exchange())
    broker = AsyncMock(return_value={"orderId": "order-ladder"})
    exchange_executor = MagicMock(market_type="futures_usdtm", place_order=broker)
    first = OwnedExecutor(exchange_executor, owner)
    original_id = first.ladder_order_id("position-entry", family, 0)
    await first.place_order("BTCUSDT", "BUY", "LIMIT", newClientOrderId=original_id)

    resumed = OwnedExecutor(exchange_executor, owner)
    assert resumed.ladder_order_id("position-entry", family, 0) == original_id
    assert resumed.ladder_order_id("position-entry", family, 1) != original_id
    assert resumed.ladder_order_id("new-entry", family, 0) != original_id
    with pytest.raises(TradingWriteBlocked, match="already recorded"):
        await resumed.place_order(
            "BTCUSDT", "BUY", "LIMIT", newClientOrderId=original_id
        )
    with pytest.raises(TradingWriteBlocked, match="requires a durable entry"):
        resumed.ladder_order_id(None, family, 0)
    broker.assert_awaited_once()


@pytest.mark.asyncio
async def test_lost_response_retains_ownership_and_allows_protection(trading_database):
    sessions, user_id, key_id = trading_database
    owner = TradingOwnership(user_id, key_id, "hub", sessions)
    assert await owner.claim()
    await owner.start(exchange())
    order = AsyncMock(side_effect=[{"error": True}, {"orderId": "protective-order"}])
    executor = OwnedExecutor(
        MagicMock(market_type="futures_usdtm", place_order=order), owner
    )
    with pytest.raises(TimeoutError):
        await executor.place_order(
            "BTCUSDT", "BUY", "LIMIT", newClientOrderId="unknown"
        )
    with pytest.raises(TradingWriteBlocked, match="unresolved"):
        await executor.place_order(
            "BTCUSDT", "BUY", "LIMIT", newClientOrderId="other-entry"
        )
    await executor.place_order("BTCUSDT", "SELL", "STOP_MARKET", reduceOnly=True)
    assert not await owner.drain(exchange())
    proof = exchange(flat=False)
    proof.has_order.return_value = True
    await owner.reconcile_pending(proof)
    assert not await owner.drain(proof)
    proof.is_flat.side_effect = OSError("exchange unavailable")
    with pytest.raises(OSError):
        await owner.drain(proof)
    async with sessions.begin() as db:
        row = await db.get(TradingAccountOwner, key_id)
        row.requested_worker = "next"
    assert await owner.drain(exchange())
    retry = exchange()
    assert await owner.drain(retry)
    retry.is_flat.assert_not_awaited()
    await owner.finish_handoff()
    successor = TradingOwnership(user_id, key_id, "next", sessions)
    assert await successor.claim()
    await successor.start(exchange())
    with pytest.raises(TradingWriteBlocked, match="no longer owns"):
        await executor.place_order(
            "BTCUSDT", "BUY", "LIMIT", newClientOrderId="old-worker"
        )
    assert order.await_count == 2


@pytest.mark.asyncio
async def test_unconfirmed_stop_cannot_be_duplicated_with_a_new_client_id(db_session):
    sessions = async_sessionmaker(db_session.bind, expire_on_commit=False)
    owner = TradingOwnership(1, 1, "hub", sessions)
    owner.generation = 1
    async with sessions.begin() as db:
        db.add(
            TradingAccountOwner(
                api_key_id=owner.key_id,
                user_id=owner.user_id,
                worker=owner.worker,
                generation=owner.generation,
                token=owner.token,
                state="active",
                updated_at=now(),
            )
        )
    order = AsyncMock(side_effect=[OSError("response lost"), {"orderId": "reduce"}])
    executor = OwnedExecutor(
        MagicMock(market_type="futures_usdtm", place_order=order), owner
    )
    with pytest.raises(TimeoutError):
        await executor.place_order(
            "BTCUSDT",
            "SELL",
            "STOP_MARKET",
            reduceOnly=True,
            newClientOrderId="stop-first",
        )
    with pytest.raises(TradingWriteBlocked, match="unresolved conditional order"):
        await executor.place_order(
            "BTCUSDT",
            "SELL",
            "STOP_MARKET",
            reduceOnly=True,
            newClientOrderId="stop-retry",
        )
    await executor.place_order("BTCUSDT", "SELL", "MARKET", reduceOnly=True)
    assert order.await_count == 2


@pytest.mark.asyncio
async def test_rotation_requires_matching_account_and_preserves_order_journal(
    trading_database, monkeypatch
):
    from types import SimpleNamespace

    from api import security
    from scripts import trading_canary

    sessions, user_id, key_id = trading_database
    scope = "okx:mainnet:verified"
    owner = TradingOwnership(user_id, key_id, "hub", sessions, account_scope=scope)
    assert await owner.claim()
    async with sessions.begin() as db:
        key = await db.get(ApiKey, key_id)
        key.exchange, key.is_active = "okx", False
        account = await db.get(TradingAccountOwner, key_id)
        account.state, account.token = "inactive", None
        db.add(
            TradingOrderWrite(
                api_key_id=key_id,
                user_id=user_id,
                generation=owner.generation,
                operation_id="place:previous-client-id",
                operation="place",
                symbol="BTCUSDT",
                is_algo=False,
                created_at=now(),
                resolved_at=now(),
            )
        )
    args = SimpleNamespace(
        key=key_id,
        user=user_id,
        generation=owner.generation,
        confirm="inactive-flat-account",
    )
    settings = CanarySettings("hub", frozenset({key_id}), "okx-mainnet")
    proof = AsyncMock(side_effect=["okx:mainnet:different", scope])
    monkeypatch.setattr(trading_canary, "prove_replacement", proof)
    with pytest.raises(ValueError, match="another exchange account"):
        await trading_canary.rotate_key(
            args, settings, "fixture-replacement", "fixture-secret", sessions=sessions
        )
    result = await trading_canary.rotate_key(
        args, settings, "fixture-replacement", "fixture-secret", sessions=sessions
    )
    assert result == {
        "key": key_id,
        "generation": owner.generation + 1,
        "state": "inactive",
    }
    async with sessions() as db:
        key = await db.get(ApiKey, key_id)
        assert (
            not key.is_active
            and security.decrypt_data(key.encrypted_api_key) == "fixture-replacement"
        )
        assert await db.get(TradingOrderWrite, (key_id, "place:previous-client-id"))
    assert proof.await_count == 2


@pytest.mark.asyncio
async def test_abrupt_worker_exit_preserves_mutation_and_prevents_takeover(
    trading_database,
):
    sessions, user_id, key_id = trading_database
    scenario = """
import asyncio, os, sys
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from unittest.mock import AsyncMock, MagicMock
from bot_module.trading_ownership import TradingOwnership, OrderWrite
async def main():
    engine = create_async_engine(os.environ['HUB_TEST_POSTGRES_DSN'])
    owner = TradingOwnership(int(sys.argv[1]), int(sys.argv[2]), 'hub', async_sessionmaker(engine, expire_on_commit=False))
    assert await owner.claim()
    await owner.start(MagicMock(is_flat=AsyncMock(return_value=True)))
    await owner.reserve(OrderWrite('place:pending', 'place', 'BTCUSDT', 'pending', increases_exposure=True))
    os._exit(91)
asyncio.run(main())
"""
    proc = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-c", scenario, str(user_id), str(key_id)],
        timeout=15,
    )
    assert proc.returncode == 91
    async with sessions() as db:
        recorded = await db.get(TradingOrderWrite, (key_id, "place:pending"))
        assert recorded.resolved_at is None
    assert not await TradingOwnership(user_id, key_id, "hub", sessions).claim()


@pytest.mark.asyncio
async def test_strict_binance_snapshot_and_positive_identity():
    executor = MagicMock(
        exchange_id="binance", market_type="futures_usdtm", sandbox=True
    )
    executor._call_exchange_method = AsyncMock(
        side_effect=[
            [{"positionAmt": "0"}],
            [],
            [{"algoId": 1}],
            [{"positionAmt": "0"}],
            [],
            {"error": True},
            {"clientOrderId": "our-id", "orderId": 5},
            {"clientOrderId": "other-id", "orderId": 5},
        ]
    )
    broker = BinanceTestnetExchange(executor)
    assert not await broker.is_flat()
    with pytest.raises(TradingWriteBlocked, match="incomplete"):
        await broker.is_flat()
    assert await broker.has_order("BTCUSDT", "our-id", False)
    assert not await broker.has_order("BTCUSDT", "our-id", False)
    with pytest.raises(TradingWriteBlocked):
        BinanceTestnetExchange(
            MagicMock(exchange_id="binance", market_type="futures_usdtm", sandbox=False)
        )


def test_explicit_testnet_only_and_stable_signal_identity(monkeypatch):
    monkeypatch.setenv("HUB_TRADING_OWNERSHIP", "binance-testnet")
    monkeypatch.setenv("ACTIVE_TRADING_ENVIRONMENT", "mainnet")
    with pytest.raises(ValueError, match="isolated"):
        CanarySettings.from_env()
    moment = datetime.now(timezone.utc)
    args = ("config", "futures_usdtm", "BTCUSDT", "LONG", "1m")
    assert candle_order_id(*args, moment) == candle_order_id(
        *args, moment.astimezone(timezone(timedelta(hours=2)))
    )
    assert candle_order_id(*args, moment) != candle_order_id(
        *args, moment + timedelta(minutes=1)
    )


def test_mainnet_fleet_requires_distinct_acceptance_and_scopes_worker_telemetry(
    monkeypatch,
):
    for name, value in {
        "ACTIVE_TRADING_ENVIRONMENT": "mainnet",
        "HUB_TRADING_OWNERSHIP": "mainnet",
        "HUB_TRADING_MANAGED_KEYS": "11,42",
        "HUB_TRADING_WORKER": "hub",
        "HUB_TRADING_MAINNET_GATE": "exchange-and-handoff-accepted",
        "HUB_TRADING_AUTOSCALE": "false",
        "HUB_TRADING_MAINNET_FLEET_ACCEPTED": "bybit,hyperliquid",
        "HUB_TRADING_NEW_VENUES_ACCEPTED": "",
    }.items():
        monkeypatch.setenv(name, value)
    assert CanarySettings.from_env().fleet_scope() is None
    monkeypatch.setenv("HUB_TRADING_AUTOSCALE", "true")
    monkeypatch.setenv("HUB_TRADING_EC2_CANARY", "enabled-testnet")
    with pytest.raises(ValueError, match="acceptance"):
        CanarySettings.from_env()
    monkeypatch.setenv("HUB_TRADING_EC2_CANARY", "enabled-mainnet")
    with pytest.raises(ValueError, match="fleet recovery"):
        CanarySettings.from_env()
    monkeypatch.setenv("HUB_TRADING_NEW_VENUES_ACCEPTED", "hyperliquid")
    hub = CanarySettings.from_env()
    assert {"bybit", "hyperliquid"} <= hub.autoscale_venues
    assert "binance" not in hub.autoscale_venues
    assert hub.allows(SimpleNamespace(id=11, exchange="binance"))
    monkeypatch.setenv("HUB_TRADING_WORKER", "i-worker")
    monkeypatch.setenv("HUB_TRADING_MANAGED_KEYS", "42,11")
    assert CanarySettings.from_env().fleet_scope() == hub.fleet_scope()
    monkeypatch.setenv("HUB_TRADING_MAINNET_FLEET_ACCEPTED", "hyperliquid")
    assert CanarySettings.from_env().fleet_scope() != hub.fleet_scope()


def test_managed_strategy_checkpoint_restores_retest_and_live_webhook_state(
    monkeypatch,
):
    from bot_module import strategy

    at = datetime(2026, 12, 5, tzinfo=timezone.utc)
    monkeypatch.setattr(strategy.time, "time", at.timestamp)
    previous = strategy.VisualBuilderStrategy()
    previous._rtl_state["BTCUSDT:level"] = {
        "departed": True,
        "departed_above": False,
        "departed_at": at - timedelta(seconds=7),
        "confirmed_at": at - timedelta(seconds=3),
    }
    previous.register_tv_signal("stale", -10)
    previous.register_tv_signal("recent", 60)
    fresh = strategy.VisualBuilderStrategy()
    fresh.restore_runtime_checkpoint(
        json.loads(json.dumps(previous.runtime_checkpoint()))
    )
    assert fresh._rtl_state == previous._rtl_state
    assert fresh.active_tv_signals == {"recent": at.timestamp() + 60}
    assert fresh._rtl_check_confirmation(
        fresh._rtl_state["BTCUSDT:level"], at, 3, 30, {}
    )
    assert not fresh._rtl_check_confirmation(
        fresh._rtl_state["BTCUSDT:level"], at, 3, 30, {}
    )


@pytest.mark.asyncio
async def test_mainnet_fleet_checks_provider_when_redis_is_unavailable(monkeypatch):
    from fastapi import HTTPException

    from scripts import trading_canary

    provider = MagicMock()
    tick = AsyncMock(return_value={"status": "telemetry unavailable"})
    monkeypatch.setattr(
        trading_canary, "fleet_provider", lambda args: (provider, "fixture")
    )
    monkeypatch.setattr(trading_canary, "fleet_tick", tick)
    monkeypatch.setattr(
        trading_canary, "get_redis_client", AsyncMock(side_effect=HTTPException(503))
    )
    settings = CanarySettings(
        "hub", frozenset({42}), "mainnet", autoscale_venues=frozenset({"binance"})
    )
    args = SimpleNamespace(
        max_workers=1,
        strategies_per_host=2,
        monthly_microusd=0,
        rate_microusd_hour=50_000,
        recover_terminated=False,
        launch_cooldown_seconds=30,
        accounts_per_host=0,
        streams_per_host=0,
        watch=False,
    )
    await trading_canary.control_fleet(args, settings)
    actual_provider, _, samples, keys, limits = tick.await_args.args
    assert actual_provider is provider and samples == [] and keys == {42}
    assert limits.recover_terminated and limits.mainnet_scope == settings.fleet_scope()


@pytest.mark.asyncio
async def test_fleet_uses_same_request_after_timeout_and_retains_accounts(
    trading_database, monkeypatch
):
    from infra import trading_fleet

    sessions, user_id, key_id = trading_database
    await TradingOwnership(user_id, key_id, "hub", sessions).claim()
    async with sessions.begin() as db:
        row = await db.get(TradingAccountOwner, key_id)
        row.state = "active"
    at = datetime.now(timezone.utc)
    monkeypatch.setattr(trading_fleet, "now", lambda: at)
    limits = FleetLimits(1, 2, 1_000_000, 60_000, idle_grace_seconds=1)

    def sample(host, count, cpu=15):
        return {
            "worker": host,
            "shard": 0,
            "timestamp": at.timestamp(),
            "strategy_instances": count,
            "host_cpu_percent": cpu,
            "host_memory_total_bytes": 100,
            "host_memory_available_bytes": 80,
        }

    provider = MagicMock()
    provider.list_workers.return_value = []
    monkeypatch.setenv("HUB_CLOUD_MONTHLY_MICROUSD", "100000")
    monkeypatch.setenv("HUB_CLOUD_TRADING_OBLIGATION_MICROUSD", "50000")
    blocked = await fleet_tick(
        provider, "fixture", [sample("hub", 4)], {key_id}, limits, sessions=sessions
    )
    assert blocked["budget"]["available_microusd"] == 50000
    provider.create.assert_not_called()
    monkeypatch.setenv("HUB_CLOUD_MONTHLY_MICROUSD", "1000000")
    provider.create.side_effect = TimeoutError
    with pytest.raises(TimeoutError):
        await fleet_tick(
            provider, "fixture", [sample("hub", 4)], {key_id}, limits, sessions=sessions
        )
    request_id = provider.create.call_args.args[0]
    at += timedelta(seconds=45)
    worker = TradingWorker("i-0123456789abcdef0", request_id, WorkerState.RUNNING)
    provider.list_workers.return_value = [worker]
    await fleet_tick(
        provider,
        "fixture",
        [sample("hub", 4), sample(worker.reference, 0)],
        {key_id},
        limits,
        sessions=sessions,
    )
    async with sessions.begin() as db:
        row = await db.get(TradingAccountOwner, key_id)
        assert row.requested_worker == worker.reference
        instance = await db.get(TradingFleetInstance, request_id)
        assert instance.reference == worker.reference and instance.attempts == 1
    await fleet_tick(
        provider,
        "fixture",
        [sample("hub", 0), sample(worker.reference, 0)],
        {key_id},
        limits,
        sessions=sessions,
    )
    provider.terminate.assert_not_called()
    provider.create.assert_called_once()
    async with sessions.begin() as db:
        row = await db.get(TradingAccountOwner, key_id)
        row.requested_worker = None
    await fleet_tick(
        provider,
        "fixture",
        [],
        {key_id},
        limits,
        sessions=sessions,
    )
    provider.terminate.assert_called_once_with(worker.reference, request_id=request_id)
    async with sessions() as db:
        row = await db.get(TradingFleetInstance, request_id)
        assert row.state == "terminating" and row.closed_at is None

    provider.list_workers.return_value = [
        TradingWorker(worker.reference, request_id, WorkerState.TERMINATED)
    ]
    summary = await fleet_tick(
        provider, "fixture", [sample("hub", 0)], {key_id}, limits, sessions=sessions
    )
    assert summary["budget"]["held_microusd"] == 0
    assert summary["budget"]["spent_microusd"] > 0
    provider.terminate.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["testnet", "mainnet"])
async def test_fleet_recovers_only_after_positive_vm_termination(
    trading_database, profile
):
    sessions, user_id, key_id = trading_database
    scope = f"binance:mainnet:{uuid4().hex}" if profile == "mainnet" else None
    broker = exchange()
    broker.verify_checkpoint = AsyncMock()
    owner = TradingOwnership(user_id, key_id, "hub", sessions, account_scope=scope)
    assert await owner.claim()
    await owner.start(broker)
    reference = f"i-{uuid4().hex[:17]}"
    request_id = uuid4().hex
    at = now()
    async with sessions.begin() as db:
        if scope:
            (await db.get(ApiKey, key_id)).exchange = "binance"
        row = await db.get(TradingAccountOwner, key_id)
        row.worker = reference
        db.add(
            TradingFleetInstance(
                request_id=request_id,
                reference=reference,
                provider_config="fixture",
                state="attached",
                attempts=1,
                rate_microusd_hour=60_000,
                created_at=at,
                last_action_at=at,
            )
        )
    samples = [
        {
            "worker": "hub",
            "shard": 0,
            "timestamp": at.timestamp(),
            "strategy_instances": 0,
            "host_cpu_percent": 10,
            "host_memory_total_bytes": 100,
            "host_memory_available_bytes": 70,
        }
    ]
    provider = MagicMock()
    limits = FleetLimits(
        1,
        2,
        1_000_000,
        60_000,
        recover_terminated=True,
        venues=frozenset({"binance" if scope else "binance_testnet"}),
        mainnet_scope="accepted-profile" if scope else None,
    )
    for inventory in ([], [TradingWorker(reference, request_id, WorkerState.STOPPED)]):
        provider.list_workers.return_value = inventory
        await fleet_tick(provider, "fixture", [], {key_id}, limits, sessions=sessions)
        async with sessions() as db:
            row = await db.get(TradingAccountOwner, key_id)
            assert row.worker == reference and row.token == owner.token
    provider.list_workers.return_value = [
        TradingWorker(reference, request_id, WorkerState.TERMINATED)
    ]
    await fleet_tick(provider, "fixture", samples, {key_id}, limits, sessions=sessions)
    recovered = TradingOwnership(user_id, key_id, "hub", sessions, account_scope=scope)
    assert await recovered.claim()
    await recovered.start(broker)
    assert recovered.generation == owner.generation + 1
    if scope:
        assert broker.verify_checkpoint.await_count == 2
