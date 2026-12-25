"""Offline data/controller handoff regressions for native Testnet recovery."""

import importlib.util
import time
from datetime import timedelta
from email.utils import formatdate
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, event, insert, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api import models
from api import native_quarantine_recovery as recovery
from api import risex_quarantine_proof as rise_proof
from api.database import Base
from api.native_canary_journal import canary_attempts
from api.native_wallet_store import bindings
from api.security import encrypt_data
from bot_module.exchanges.native.accounts import NativeAccounts
from bot_module.exchanges.native.catalog import NativeVenueError, network_for
from bot_module.exchanges.native.ownership_bridge import account_scope
from bot_module.exchanges.native.wallet_protocol import OwnerProtocol
from bot_module.trading_ownership import OwnedExecutor, now

USER, KEY = 186, 71  # Synthetic isolated database fixture.
WALLETS = {
    "decibel_testnet": ("0x" + "11" * 32, "0x" + "22" * 32, "0x" + "33" * 32),
    "risex_testnet": ("0x" + "aa" * 20, "0x" + "aa" * 20, "0x" + "bb" * 20),
}
OLD_ENTRY_REF = "x-entry-" + "1" * 24
OLD = {
    "active_positions": {
        "BTCUSDT": {
            "mode": "live",
            "status": "OPEN",
            "remaining_quantity": 0.02968,
            "symbol": "BTCUSDT",
            "direction": "LONG",
            "market_type": "futures_usdtm",
            "entry_client_order_id": OLD_ENTRY_REF,
            "entry_order_id": "old-entry",
            "current_sl_order_id": "old-stop",
        }
    },
    "running_strategies": [{"config_data": {"mode": "live"}, "id": "old-strategy"}],
}


@pytest_asyncio.fixture
async def db_factory(monkeypatch):
    monkeypatch.setenv("HUB_NATIVE_TESTNET_TRADING", "true")
    monkeypatch.setenv("HUB_TRADING_WORKER", "hub")
    monkeypatch.setenv("HUB_TRADING_AUTOSCALE", "false")
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")

    @event.listens_for(engine.sync_engine, "connect")
    def sqlite_foreign_keys(dbapi, _):
        dbapi.execute("PRAGMA foreign_keys=ON")

    async with engine.begin() as conn:
        await conn.run_sync(
            lambda db: Base.metadata.create_all(
                db,
                tables=[
                    model.__table__
                    for model in (
                        models.User,
                        models.ApiKey,
                        models.TradingAccountOwner,
                        models.TradingOrderWrite,
                        models.TradingHedgeLeg,
                        models.TradingHedgeClose,
                    )
                ],
            )
        )
        for table in (bindings, canary_attempts, recovery.recovery_records):
            await conn.run_sync(lambda db, table=table: table.create(db))

    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory.begin() as db:
        db.add(
            models.User(
                id=USER,
                username="tester",
                email="tester@example.invalid",
                hashed_password="fixture",
                plan="pro",
                role="admin",
            )
        )
    try:
        yield factory
    finally:
        await engine.dispose()


async def seed(
    sessions,
    *,
    venue="decibel_testnet",
    state="recovery_needed",
    token=None,
    fixture_checkpoint=OLD,
    scope=None,
):
    account, owner_addr, delegate = WALLETS.get(venue, WALLETS["decibel_testnet"])
    network = network_for(venue)
    async with sessions.begin() as db:
        db.add(
            models.ApiKey(
                id=KEY,
                user_id=USER,
                name="test-key",
                exchange=venue,
                encrypted_api_key=encrypt_data("native-wallet-pointer:testbinding"),
                encrypted_api_secret=encrypt_data("native-binding-only"),
                key_prefix="fixture",
                is_active=True,
                status="valid",
            )
        )
        await db.flush()
        await db.execute(
            insert(bindings).values(
                id="testbinding",
                user_id=USER,
                venue=network.venue,
                network=network.name,
                chain_id=network.chain_id,
                owner=owner_addr,
                account=account,
                delegate=delegate,
                sealed_key="unused-in-read-only-recovery",
                runtime_key_id=KEY,
                fee_units=0,
                expires_at=int(time.time()) + 1200,
            )
        )
        db.add(
            models.TradingAccountOwner(
                api_key_id=KEY,
                user_id=USER,
                state=state,
                worker="hub",
                token=token,
                generation=4,
                runtime_scope="stable-hub",
                updated_at=now() - timedelta(minutes=5),
                account_scope=scope or account_scope(network, account),
                checkpoint=fixture_checkpoint,
            )
        )
        db.add(
            models.TradingOrderWrite(
                api_key_id=KEY,
                operation_id="old-entry",
                user_id=USER,
                generation=4,
                operation="place",
                symbol="BTCUSDT",
                is_algo=False,
                created_at=now() - timedelta(minutes=6),
                resolved_at=now() - timedelta(minutes=6),
            )
        )
        if fixture_checkpoint is OLD:
            # Valid historical entry identity for ordinary OPEN recovery; the
            # earlier deliberately malformed journal is used by denial tests.
            db.add(
                models.TradingOrderWrite(
                    api_key_id=KEY,
                    operation_id="place:" + OLD_ENTRY_REF,
                    user_id=USER,
                    generation=4,
                    operation="place",
                    symbol="BTCUSDT",
                    is_algo=False,
                    client_order_ref=OLD_ENTRY_REF,
                    exchange_order_ref="old-entry",
                    created_at=now() - timedelta(minutes=7),
                    resolved_at=now() - timedelta(minutes=7),
                )
            )


@pytest.mark.parametrize("venue", list(WALLETS))
@pytest.mark.asyncio
async def test_flat_fenced_testnet_resumes_with_full_unverified_archive(
    db_factory, monkeypatch, venue
):
    await seed(db_factory, venue=venue)
    flat = AsyncMock(return_value={"source": "fixture", "complete_reads": 2})
    monkeypatch.setattr(recovery, "_confirm_venue_flat", flat)
    user = SimpleNamespace(id=USER, role="admin")
    assert await recovery.recover_fenced_native_testnet(user, KEY, sessions=db_factory)
    assert not await recovery.recover_fenced_native_testnet(
        user, KEY, sessions=db_factory
    )
    flat.assert_awaited_once()
    assert flat.await_args.args[0] == network_for(venue)
    account, owner_addr, delegate = WALLETS[venue]
    binding = flat.await_args.args[1]
    assert (binding["account"], binding["owner"], binding["delegate"]) == (
        account,
        owner_addr,
        delegate,
    )
    age = (
        recovery.RISEX_FENCED_WRITE_AGE
        if venue == "risex_testnet"
        else recovery.FENCED_WRITE_AGE_SECONDS
    )
    assert flat.await_args.kwargs["strict_risex"] is (venue == "risex_testnet")
    assert flat.await_args.kwargs["not_before"] <= time.time()
    async with db_factory() as db:
        row = await db.get(models.TradingAccountOwner, KEY)
        assert (row.state, row.generation, row.token, row.checkpoint) == (
            "assigned",
            4,
            None,
            None,
        )
        old = (await db.execute(select(recovery.recovery_records))).mappings().one()
        assert (old["checkpoint"], old["exit_status"]) == (OLD, "unverified")
        assert (
            old["proof"]["source"] == "fixture" and old["proof"]["complete_reads"] == 2
        )
        assert old["proof"]["history_status"] == "unverified_no_live_obligations"
        assert (
            old["proof"]["signing_window_ended_at_utc"]
            == flat.await_args.kwargs["not_before"]
        )
        assert (
            old["proof"]["signing_window_ended_at_utc"] - old["proof"]["fenced_at_utc"]
            == age
        )
        assert old["proof"]["retired_writes"] == []
        entry = await db.get(models.TradingOrderWrite, (KEY, "old-entry"))
        assert entry.resolved_at is not None


@pytest.mark.parametrize(
    "blocker",
    [
        "quarantined",
        "token",
        "mainnet",
        "scope",
        "unresolved",
        "hedge",
        "canary",
        "checkpoint",
        "nonflat",
        "unknown_read",
        "other_user",
        "unprivileged",
    ],
)
@pytest.mark.asyncio
async def test_bad_evidence_cannot_release_ownership_or_archive(
    db_factory, monkeypatch, blocker
):
    args = {
        "venue": "decibel" if blocker == "mainnet" else "decibel_testnet",
        "state": "quarantined" if blocker == "quarantined" else "recovery_needed",
        "token": "current-token" if blocker == "token" else None,
        "scope": "decibel:testnet:wrong" if blocker == "scope" else None,
        "fixture_checkpoint": {
            **OLD,
            "active_positions": {
                "BTCUSDT": {
                    "mode": "live",
                    "status": "PENDING_ENTRY",
                }
            },
        }
        if blocker == "checkpoint"
        else OLD,
    }
    await seed(db_factory, **args)
    async with db_factory.begin() as db:
        if blocker == "unresolved":
            (
                await db.get(models.TradingOrderWrite, (KEY, "old-entry"))
            ).resolved_at = None
        if blocker == "hedge":
            db.add(
                models.TradingHedgeLeg(
                    user_id=USER,
                    key_id=KEY,
                    entry_id="old-entry",
                    group_ref="paired",
                    symbol="BTCUSDT",
                    generation=4,
                    entered_at=now(),
                    quantity=1,
                )
            )
        if blocker == "canary":
            await db.execute(
                insert(canary_attempts).values(
                    id="pair",
                    user_id=USER,
                    worker="hub",
                    state="UNBALANCED",
                    deadline_ms=1,
                    touched_at_ms=1,
                    plan={"legs": [{"key_id": KEY}]},
                    events=[],
                )
            )
    flat = AsyncMock(return_value={"source": "fixture"})
    monkeypatch.setattr(recovery, "_confirm_venue_flat", flat)
    if blocker == "nonflat":
        flat.side_effect = recovery.NativeRecoveryBlocked("fixture reports an order")
    if blocker == "unknown_read":
        flat.side_effect = NativeVenueError("unsanitized provider response")
    user = SimpleNamespace(
        id=USER + 1 if blocker == "other_user" else USER,
        role="user" if blocker == "unprivileged" else "admin",
    )
    if blocker in {"quarantined", "other_user"}:
        assert not await recovery.recover_fenced_native_testnet(
            user, KEY, sessions=db_factory
        )
    else:
        with pytest.raises(recovery.NativeRecoveryBlocked) as exc:
            await recovery.recover_fenced_native_testnet(user, KEY, sessions=db_factory)
        assert exc.value.status_code == (503 if blocker == "unknown_read" else 409)
        assert "unsanitized" not in str(exc.value)
    async with db_factory() as db:
        row = await db.get(models.TradingAccountOwner, KEY)
        assert (row.state, row.token, row.checkpoint) == (
            args["state"],
            args["token"],
            args["fixture_checkpoint"],
        )
        assert not (await db.execute(select(recovery.recovery_records))).all()
    if blocker not in {"nonflat", "unknown_read"}:
        flat.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_archive_insert_cannot_clear_checkpoint(db_factory, monkeypatch):
    await seed(db_factory)
    monkeypatch.setattr(
        recovery, "_confirm_venue_flat", AsyncMock(return_value={"source": "fixture"})
    )
    async with db_factory.begin() as db:
        conn = await db.connection()
        await conn.run_sync(lambda sync: recovery.recovery_records.drop(sync))
    from sqlalchemy.exc import OperationalError

    with pytest.raises(OperationalError):
        await recovery.recover_fenced_native_testnet(
            SimpleNamespace(id=USER, role="admin"),
            KEY,
            sessions=db_factory,
        )
    async with db_factory() as db:
        assert (await db.get(models.TradingAccountOwner, KEY)).checkpoint == OLD
        assert (
            await db.get(models.TradingAccountOwner, KEY)
        ).state == "recovery_needed"


@pytest.mark.parametrize(
    "orders,positions,age,chain",
    [
        ([False], [[]], 3, 2),
        ([True], [[]], 3, 2),
        ([False], [[{"size": "1"}]], 3, 2),
        ([0], [[]], 3, 2),
        ([], [[]], 3, 2),
        ([False], [[]], 65, 2),
        ([False], [[]], 3, 1),
    ],
)
@pytest.mark.asyncio
async def test_decibel_flat_reads_pinned_to_correct_and_fresh_ledger(
    orders, positions, age, chain
):
    network = network_for("decibel_testnet")
    wallet = WALLETS["decibel_testnet"][0]

    async def rpc(method, path, payload):
        if method == "GET":
            return {
                "chain_id": chain,
                "ledger_version": "321",
                "ledger_timestamp": str(int((time.time() - age) * 1_000_000)),
            }
        assert path == "/view?ledger_version=321"
        assert payload["arguments"] == [wallet]
        assert payload["function"].startswith(
            recovery.decibel_package(network) + "::perp_engine::"
        )
        if payload["function"].endswith("account_has_any_positions_or_orders"):
            return orders
        assert payload["function"].endswith("list_positions")
        return positions

    if (
        orders == [False]
        and orders[0] is False
        and positions == [[]]
        and age < 60
        and chain == 2
    ):
        assert (
            await recovery._aptos_has_no_perp_obligations(rpc, network, wallet) == 321
        )
    else:
        with pytest.raises((NativeVenueError, recovery.NativeRecoveryBlocked)):
            await recovery._aptos_has_no_perp_obligations(rpc, network, wallet)


@pytest.mark.parametrize("orders", [[], [{"orderId": "unknown"}]])
@pytest.mark.asyncio
async def test_risex_checks_all_read_only_obligations(monkeypatch, orders):
    monkeypatch.setattr(OwnerProtocol, "verify_delegation", AsyncMock())
    positions = AsyncMock(return_value=[])
    normal = AsyncMock(return_value=[])
    conditional = AsyncMock(return_value=orders)
    for name, fake in {
        "positions": positions,
        "open_orders": normal,
        "conditional_orders": conditional,
    }.items():
        monkeypatch.setattr(NativeAccounts, name, fake)
    account, owner, delegate = WALLETS["risex_testnet"]
    args = (
        network_for("risex_testnet"),
        {"owner": owner, "account": account, "delegate": delegate},
    )
    if orders:
        with pytest.raises(recovery.NativeRecoveryBlocked):
            await recovery._confirm_venue_flat(*args)
    else:
        assert (await recovery._confirm_venue_flat(*args))["complete_reads"] == 2
        assert (
            positions.await_count == normal.await_count == conditional.await_count == 2
        )


@pytest.mark.parametrize(
    "reason,retry,ready",
    [
        ("controller_init_failed", True, True),
        ("controller_init_failed", False, False),
        ("ack timeout: bot did not confirm in time", False, False),
    ],
)
@pytest.mark.asyncio
async def test_retry_only_after_worker_fence_and_committed_recovery(
    monkeypatch, reason, retry, ready
):
    recover = AsyncMock(side_effect=[False, retry])
    monkeypatch.setattr(recovery, "recover_fenced_native_testnet", recover)
    monkeypatch.setattr(
        recovery, "_current_owner_state", AsyncMock(return_value="active")
    )
    activate = AsyncMock(side_effect=[(False, reason), (True, None)])
    assert (
        await recovery.prepare_native_testnet_strategy_worker(
            SimpleNamespace(id=USER), KEY, activate
        )
        is ready
    )
    assert activate.await_count == (2 if retry else 1)
    assert recover.await_count == (2 if reason == "controller_init_failed" else 1)


@pytest.mark.asyncio
async def test_old_controller_ack_is_not_a_new_worker(monkeypatch):
    monkeypatch.setattr(
        recovery, "recover_fenced_native_testnet", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(
        recovery, "_current_owner_state", AsyncMock(return_value="assigned")
    )
    activate = AsyncMock(return_value=(True, "already_active"))
    with pytest.raises(recovery.NativeRecoveryBlocked, match="not verified"):
        await recovery.prepare_native_testnet_strategy_worker(
            SimpleNamespace(id=USER), KEY, activate
        )


def test_migration_does_not_erase_recovery_history():
    path = (
        Path(__file__).resolve().parents[1]
        / "alembic/versions/d18a6c39e2b7_native_testnet_recovery_records.py"
    )
    spec = importlib.util.spec_from_file_location("native_recovery_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = create_engine("sqlite://")
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        migration.upgrade()
        conn.execute(
            insert(recovery.recovery_records).values(
                api_key_id=KEY,
                generation=1,
                user_id=USER,
                account_scope="fixture",
                recorded_at=now(),
                checkpoint=OLD,
                proof={"source": "test"},
                exit_status="unverified",
            )
        )
        with pytest.raises(RuntimeError, match="Preserve"):
            migration.downgrade()
        conn.execute(recovery.recovery_records.delete())
        migration.downgrade()


ENTRY_REF = "x-entry-" + "d" * 24
CLOSE_REF = OwnedExecutor.ladder_order_id(ENTRY_REF, "close", "native-manual")
STOP_REF = "x-sl-" + "c" * 16
ENTRY_ORDER = "0x" + "a" * 48
CLOSE_ORDER = "0x" + "b" * 48


async def seed_interrupted_risex(db_factory, *, checkpoint=None):
    from copy import deepcopy

    checkpoint = deepcopy(checkpoint or OLD)
    position = checkpoint["active_positions"]["BTCUSDT"]
    position.update(
        symbol="BTCUSDT",
        direction="LONG",
        entry_client_order_id=ENTRY_REF,
        entry_order_id=ENTRY_ORDER,
        dca_grid_init_in_progress=True,
        dca_orders=[],
        current_sl_order_id=None,
        remaining_quantity=0.028518,
    )
    await seed(db_factory, venue="risex_testnet", fixture_checkpoint=checkpoint)
    started = now() - timedelta(minutes=5)
    stop_time = started + timedelta(seconds=2)
    close_time = started + timedelta(seconds=38)
    async with db_factory.begin() as db:
        owner = await db.get(models.TradingAccountOwner, KEY)
        owner.updated_at = close_time + timedelta(seconds=1)
        for ref, created_at, algo, pending in [
            (ENTRY_REF, started, False, False),
            (STOP_REF, stop_time, True, True),
            (CLOSE_REF, close_time, False, True),
        ]:
            db.add(
                models.TradingOrderWrite(
                    api_key_id=KEY,
                    operation_id="place:" + ref,
                    user_id=USER,
                    generation=4,
                    operation="place",
                    client_order_ref=ref,
                    symbol="BTCUSDT",
                    is_algo=algo,
                    created_at=created_at,
                    resolved_at=None if pending else created_at,
                )
            )
    return checkpoint, started, close_time


def synthetic_rise_close(started, closed):
    account = WALLETS["risex_testnet"][0]
    network = network_for("risex_testnet")
    prefix = ":".join((network.venue, network.name, str(network.chain_id), account))

    def wire_ref(ref):
        return str(rise_proof.risex_client_id(prefix, ref))

    entry = {
        "orderId": ENTRY_ORDER,
        "clientOrderId": wire_ref(ENTRY_REF),
        "symbol": "BTCUSDT",
        "quoteAsset": "USDC",
        "isAlgo": False,
        "status": "FILLED",
        "executedQty": ".028518",
        "origQty": ".028518",
        "side": "BUY",
        "reduceOnly": False,
        "transactTime": int(started.timestamp() * 1000),
    }
    exit_order = {
        **entry,
        "orderId": CLOSE_ORDER,
        "clientOrderId": wire_ref(CLOSE_REF),
        "side": "SELL",
        "reduceOnly": True,
        "transactTime": int(closed.timestamp() * 1000),
    }
    accounts = SimpleNamespace(
        account=account,
        order=AsyncMock(return_value=entry),
        order_by_client=AsyncMock(return_value=exit_order),
        positions=AsyncMock(return_value=[]),
        open_orders=AsyncMock(return_value=[]),
        conditional_orders=AsyncMock(return_value=[]),
    )
    return accounts, exit_order


@pytest.mark.asyncio
async def test_risex_stale_dca_and_old_stop_archive_only_after_exact_flat_evidence(
    db_factory,
    monkeypatch,
):
    checkpoint, started, closed = await seed_interrupted_risex(db_factory)
    accounts, _ = synthetic_rise_close(started, closed)
    monkeypatch.setattr(rise_proof, "NativeAccounts", lambda *_a, **_kw: accounts)
    monkeypatch.setattr(
        OwnerProtocol, "verify_delegation", AsyncMock(return_value=True)
    )
    user = SimpleNamespace(id=USER, role="admin")
    assert await recovery.recover_fenced_native_testnet(user, KEY, sessions=db_factory)
    assert not await recovery.recover_fenced_native_testnet(
        user, KEY, sessions=db_factory
    )
    for read in (accounts.positions, accounts.open_orders, accounts.conditional_orders):
        assert read.await_count == 2

    async with db_factory() as db:
        owner = await db.get(models.TradingAccountOwner, KEY)
        assert (owner.state, owner.token, owner.generation, owner.checkpoint) == (
            "assigned",
            None,
            4,
            None,
        )
        saved = (await db.execute(select(recovery.recovery_records))).mappings().one()
        assert saved["checkpoint"] == checkpoint
        assert saved["exit_status"] == "venue_close_verified"
        assert saved["proof"]["entry_order_id"] == ENTRY_ORDER
        assert saved["proof"]["close_order_id"] == CLOSE_ORDER
        assert saved["proof"]["matched_quantity"] == "0.028518"
        assert {
            row["historical_outcome"] for row in saved["proof"]["retired_writes"]
        } == {
            "unverified_no_live_obligations",
            "venue_close_verified",
        }
        for cid in (STOP_REF, CLOSE_REF):
            row = await db.get(models.TradingOrderWrite, (KEY, "place:" + cid))
            assert row is not None and row.resolved_at is not None


@pytest.mark.parametrize(
    "problem",
    [
        "positions",
        "regular",
        "conditional",
        "ambiguous_exit",
        "partial_exit",
        "wrong_client_id",
        "new_stop",
        "unmatched_write",
        "sibling_close",
        "hedge_leg",
    ],
)
@pytest.mark.asyncio
async def test_risex_pending_stop_and_checkpoint_remain_on_unproven_risk(
    db_factory,
    monkeypatch,
    problem,
):
    checkpoint, started, closed = await seed_interrupted_risex(db_factory)
    accounts, exit_order = synthetic_rise_close(started, closed)
    monkeypatch.setattr(rise_proof, "NativeAccounts", lambda *_a, **_kw: accounts)
    monkeypatch.setattr(
        OwnerProtocol, "verify_delegation", AsyncMock(return_value=True)
    )
    async with db_factory.begin() as db:
        if problem == "positions":
            accounts.positions.side_effect = [[], [{"positionAmt": ".001"}]]
        elif problem == "regular":
            accounts.open_orders.return_value = [{"orderId": "still-live"}]
        elif problem == "conditional":
            accounts.conditional_orders.side_effect = [
                [],
                [{"orderId": "trigger-pending"}],
            ]
        elif problem == "ambiguous_exit":
            accounts.order_by_client.return_value = None
        elif problem == "partial_exit":
            exit_order["executedQty"] = ".01"
        elif problem == "wrong_client_id":
            exit_order["clientOrderId"] = "9"
        elif problem == "new_stop":
            (await db.get(models.TradingAccountOwner, KEY)).updated_at = now()
        elif problem == "unmatched_write":
            db.add(
                models.TradingOrderWrite(
                    api_key_id=KEY,
                    user_id=USER,
                    generation=4,
                    operation="place",
                    operation_id="place:unrelated",
                    client_order_ref="unrelated",
                    symbol="BTCUSDT",
                    is_algo=False,
                    created_at=now(),
                )
            )
        elif problem == "sibling_close":
            db.add(
                models.TradingHedgeClose(
                    request_id="paired-close",
                    user_id=USER,
                    target_key_id=KEY,
                    payload={},
                    created_at=now(),
                )
            )
        elif problem == "hedge_leg":
            db.add(
                models.TradingHedgeLeg(
                    user_id=USER,
                    key_id=KEY,
                    generation=4,
                    entry_id=ENTRY_REF,
                    group_ref="paired",
                    symbol="BTCUSDT",
                    quantity=0.01,
                    entered_at=now(),
                )
            )

    with pytest.raises(recovery.NativeRecoveryBlocked):
        await recovery.recover_fenced_native_testnet(
            SimpleNamespace(id=USER, role="admin"),
            KEY,
            sessions=db_factory,
        )
    async with db_factory() as db:
        owner = await db.get(models.TradingAccountOwner, KEY)
        assert owner.state == "recovery_needed" and owner.checkpoint == checkpoint
        assert (
            await db.get(models.TradingOrderWrite, (KEY, "place:" + STOP_REF))
        ).resolved_at is None
        assert not (await db.execute(select(recovery.recovery_records))).all()
    if problem in {"new_stop", "unmatched_write", "sibling_close", "hedge_leg"}:
        accounts.order.assert_not_awaited()


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Date": "malformed"},
        {"Date": formatdate(time.time() - 60, usegmt=True)},
        {"Date": formatdate(time.time(), usegmt=True), "Age": "30"},
    ],
)
@pytest.mark.asyncio
async def test_risex_recovery_requires_fresh_uncached_account_read(headers):
    params = SimpleNamespace(
        url=SimpleNamespace(path="/v1/orders/tpsl"),
        response=SimpleNamespace(status=200, headers=headers),
    )
    with pytest.raises(NativeVenueError, match="stale|freshness"):
        await rise_proof.require_fresh_risex_response(None, None, params)


@pytest.mark.parametrize(
    "path,body",
    [
        ("/v1/positions", {"positions": {}, "has_next_page": False}),
        ("/v1/positions", {"positions": [], "has_next_page": True}),
        ("/v1/orders/open", {"orders": {}, "total_orders": "0"}),
        ("/v1/orders/tpsl", {"orders": [{}], "total": "0"}),
    ],
)
@pytest.mark.asyncio
async def test_risex_malformed_account_rows_do_not_look_flat(monkeypatch, path, body):
    from bot_module.exchanges.native.public import NativePublicMarket

    monkeypatch.setattr(NativePublicMarket, "get", AsyncMock(return_value=body))
    public = rise_proof.RecoveryMarket("risex_testnet")
    with pytest.raises(NativeVenueError, match="malformed|incomplete|inconsistent"):
        await public.get(path)


def interrupted_checkpoint(status):
    from copy import deepcopy

    checkpoint = deepcopy(OLD)
    checkpoint["active_positions"] = {
        "futures_usdtm:BTCUSDT": {
            "mode": "live",
            "status": status,
            "symbol": "BTCUSDT",
            "direction": "LONG",
            "market_type": "futures_usdtm",
            "user_id": USER,
            "api_key_id": KEY,
            "entry_client_order_id": ENTRY_REF,
            "entry_order_id": ENTRY_ORDER,
            "remaining_quantity": 0.029288
            if status == "CLOSING"
            else 0.029699099827089338,
            "managed_native_close_order_id": CLOSE_ORDER
            if status == "CLOSING"
            else None,
            "dca_grid_init_in_progress": False,
            "sl_replacement_in_progress": False,
        }
    }
    return checkpoint


async def seed_fenced_interrupted(db_factory, *, venue, status, pending=False):
    checkpoint = interrupted_checkpoint(status)
    await seed(db_factory, venue=venue, fixture_checkpoint=checkpoint)
    moment = now() - timedelta(minutes=6)
    async with db_factory.begin() as db:
        owner = await db.get(models.TradingAccountOwner, KEY)
        owner.updated_at = moment + timedelta(seconds=42)
        db.add(
            models.TradingOrderWrite(
                api_key_id=KEY,
                user_id=USER,
                generation=4,
                operation="place",
                symbol="BTCUSDT",
                operation_id="place:" + ENTRY_REF,
                client_order_ref=ENTRY_REF,
                is_algo=False,
                created_at=moment,
                resolved_at=moment + timedelta(seconds=2),
            )
        )
        if pending:
            for ref, algo in ((LEGACY_PTP, False), (STOP_REF, True)):
                db.add(
                    models.TradingOrderWrite(
                        api_key_id=KEY,
                        user_id=USER,
                        generation=4,
                        operation="place",
                        symbol="BTCUSDT",
                        operation_id="place:" + ref,
                        client_order_ref=ref,
                        is_algo=algo,
                        created_at=moment + timedelta(seconds=3),
                    )
                )
    return checkpoint, moment


LEGACY_PTP = "x-ptp-" + "5" * 15


@pytest.mark.asyncio
@pytest.mark.parametrize("exposure", [False, True])
async def test_risex_stale_closing_after_zero_fill_preserves_unverified_history(
    db_factory,
    monkeypatch,
    exposure,
):
    checkpoint, _ = await seed_fenced_interrupted(
        db_factory,
        venue="risex_testnet",
        status="CLOSING",
    )
    monkeypatch.setattr(recovery, "AsyncSessionLocal", db_factory)
    monkeypatch.setattr(OwnerProtocol, "verify_delegation", AsyncMock())
    scoped = AsyncMock(return_value=[{"positionAmt": ".029288"}] if exposure else [])
    monkeypatch.setattr(NativeAccounts, "positions", scoped)
    open_orders = AsyncMock(return_value=[])
    stops = AsyncMock(return_value=[])
    monkeypatch.setattr(NativeAccounts, "open_orders", open_orders)
    monkeypatch.setattr(NativeAccounts, "conditional_orders", stops)

    async def activate():
        async with db_factory.begin() as db:
            owner = await db.get(models.TradingAccountOwner, KEY)
            assert owner.checkpoint is None and owner.state == "assigned"
            assert owner.token is None
            owner.state = "active"
        return True, None

    activate = AsyncMock(side_effect=activate)
    user = SimpleNamespace(id=USER, role="admin")
    if exposure:
        with pytest.raises(recovery.NativeRecoveryBlocked, match="positions or orders"):
            await recovery.prepare_native_testnet_strategy_worker(user, KEY, activate)
        activate.assert_not_awaited()
    else:
        assert await recovery.prepare_native_testnet_strategy_worker(
            user, KEY, activate
        )
        assert scoped.await_count == open_orders.await_count == stops.await_count == 2
        activate.assert_awaited_once()
    async with db_factory() as db:
        snapshot = (
            (await db.execute(select(recovery.recovery_records))).mappings().first()
        )
        if not exposure:
            assert snapshot["checkpoint"] == checkpoint
            assert snapshot["exit_status"] == "unverified"
        else:
            assert snapshot is None


@pytest.mark.parametrize(
    "scenario",
    [
        "good",
        "execution_aborted",
        "committed_stop",
        "committed_tp",
        "committed_stop_later_live",
        "committed_tp_later_live",
        "gapped_history",
        "unknown_payload",
        "unavailable",
        "risk_order",
        "early_ledger",
        "window_open",
        "changed_delegate_seq",
        "foreign_pending",
        "missing_entry_ref",
    ],
)
@pytest.mark.asyncio
async def test_decibel_legacy_pending_protection_recovers_only_with_chain_proof(
    db_factory,
    monkeypatch,
    scenario,
):
    checkpoint, start = await seed_fenced_interrupted(
        db_factory,
        venue="decibel_testnet",
        status="PENDING_ENTRY",
        pending=True,
    )
    if scenario in {"window_open", "foreign_pending", "missing_entry_ref"}:
        async with db_factory.begin() as db:
            owner = await db.get(models.TradingAccountOwner, KEY)
            if scenario == "window_open":
                owner.updated_at = now()
            elif scenario == "foreign_pending":
                row = await db.get(
                    models.TradingOrderWrite, (KEY, "place:" + LEGACY_PTP)
                )
                row.symbol = "ETHUSDT"
            else:
                row = await db.get(
                    models.TradingOrderWrite, (KEY, "place:" + ENTRY_REF)
                )
                await db.delete(row)
    network = network_for("decibel_testnet")
    package = recovery.decibel_package(network)
    account, _, delegate = WALLETS["decibel_testnet"]
    market = "0x" + "44" * 32
    current = time.time()
    start_seconds = start.timestamp()
    first = 500
    fresh = []
    tx_reads = []

    def receipt(index, timestamp, name, args, *, success=True):
        return {
            "type": "user_transaction",
            "sender": delegate,
            "sequence_number": str(index),
            "timestamp": str(int(timestamp * 1_000_000)),
            "version": str(100 + index),
            "hash": "0x" + format(index + 1, "064x"),
            "success": success,
            "payload": {
                "type": "entry_function_payload",
                "function": f"{package}::dex_accounts_entry::{name}",
                "type_arguments": [],
                "arguments": args,
            },
        }

    def ordinary(cid, reduce):
        return [
            account,
            market,
            "1",
            "1",
            False,
            2,
            reduce,
            [cid],
            [],
            [],
            [],
            [],
            [],
            [],
            [],
        ]

    txs = [
        receipt(
            0, start_seconds, "place_order_to_subaccount", ordinary(ENTRY_REF, False)
        ),
        # The emergency close used the same delegate after both reserved requests.
        receipt(
            1,
            start_seconds + 31,
            "place_order_to_subaccount",
            ordinary("x-close-known-emergency", True),
        ),
    ]
    if scenario.startswith("committed_stop"):
        txs[1] = receipt(
            1,
            start_seconds + 4,
            "place_tp_sl_order_for_position",
            [account, market] + [[]] * 8,
        )
    if scenario.startswith("committed_tp") or scenario == "execution_aborted":
        txs[1] = receipt(
            1,
            start_seconds + 4,
            "place_order_to_subaccount",
            ordinary(LEGACY_PTP, True),
            success=scenario.startswith("committed_tp"),
        )
    if scenario == "gapped_history":
        txs[1]["sequence_number"] = "2"
    if scenario == "unknown_payload":
        txs[1]["payload"] = {"type": "script_payload"}

    async def aptos(_self, method, path, payload=None):
        if method == "GET" and not path:
            version = first + len(fresh)
            fresh.append(version)
            at = start_seconds + 44 if scenario == "early_ledger" else current
            return {
                "chain_id": 2,
                "ledger_version": str(version),
                "ledger_timestamp": str(int(at * 1_000_000)),
            }
        if method == "GET" and path.startswith(f"/accounts/{delegate}?ledger_version="):
            changed = scenario == "changed_delegate_seq" and path.endswith("501")
            return {"sequence_number": str(3 if changed else 2)}
        if (
            method == "GET"
            and path == f"/accounts/{delegate}/transactions?start=0&limit=2"
        ):
            tx_reads.append(path)
            if scenario == "unavailable":
                raise NativeVenueError("Aptos delegate history pruned")
            return txs
        assert method == "POST" and path == f"/view?ledger_version={fresh[-1]}"
        assert payload["arguments"] == [account]
        if payload["function"].endswith("account_has_any_positions_or_orders"):
            return [
                scenario == "risk_order"
                or (scenario.endswith("_later_live") and fresh[-1] == 502)
            ]
        assert payload["function"].endswith("list_positions")
        return [[]]

    monkeypatch.setattr(OwnerProtocol, "_aptos", aptos)
    monkeypatch.setattr(OwnerProtocol, "verify_delegation", AsyncMock())
    user = SimpleNamespace(id=USER, role="admin")
    committed = scenario in {"committed_stop", "committed_tp"}
    allowed = scenario in {"good", "execution_aborted"} or committed
    if allowed:
        assert await recovery.recover_fenced_native_testnet(
            user, KEY, sessions=db_factory
        )
        assert fresh == ([500, 501, 502] if committed else [500, 501])
        assert len(tx_reads) == 1
    else:
        with pytest.raises(recovery.NativeRecoveryBlocked):
            await recovery.recover_fenced_native_testnet(user, KEY, sessions=db_factory)
        if scenario.endswith("_later_live"):
            assert fresh == [500, 501, 502] and len(tx_reads) == 1
    async with db_factory() as db:
        owner = await db.get(models.TradingAccountOwner, KEY)
        record = (
            (await db.execute(select(recovery.recovery_records))).mappings().first()
        )
        uncertain = [
            (await db.get(models.TradingOrderWrite, (KEY, "place:" + cid)))
            for cid in (LEGACY_PTP, STOP_REF)
        ]
        if allowed:
            assert (owner.state, owner.checkpoint, owner.token) == (
                "assigned",
                None,
                None,
            )
            assert (
                record["exit_status"] == "unverified"
                and record["checkpoint"] == checkpoint
            )
            if committed:
                # The historical transaction DID commit; never reinterpret
                # it as unsent/aborted. Two independent newer flat views
                # permit future-risk retirement, not a fabricated exit.
                assert record["proof"]["ledger_versions"] == [501, 502]
                assert (
                    record["proof"]["history_status"]
                    == "unverified_no_live_obligations"
                )
                assert "legacy_protection_history" not in record["proof"]
                expected_outcome = "unverified_no_live_obligations"
            else:
                assert (
                    record["proof"]["legacy_protection_history"]["delegate_sequence"]
                    == 2
                )
                expected_outcome = "no_successful_matching_transaction"
            assert len(record["proof"]["retired_writes"]) == 2
            assert {
                row["historical_outcome"] for row in record["proof"]["retired_writes"]
            } == {expected_outcome}
            assert all(row.resolved_at for row in uncertain)
        else:
            assert (owner.state, owner.checkpoint, owner.token) == (
                "recovery_needed",
                checkpoint,
                None,
            )
            assert record is None and all(row.resolved_at is None for row in uncertain)


# Generalized denials are tested at the real recovery/Start boundary. Only
# venue reads and the eventual new-worker activation are substituted.
POST_DCA_CLOSE_REF = "x-close-" + "9" * 24
DCA_FILLED_REF = OwnedExecutor.ladder_order_id(ENTRY_REF, "dca", 0)
DCA_PENDING_REF = OwnedExecutor.ladder_order_id(ENTRY_REF, "dca", 1)
CANCEL_OPERATION = "cancel:" + "e" * 32


async def seed_post_dca_fence(
    sessions, venue, *, pending_protection=False, cancel=False
):
    from copy import deepcopy

    checkpoint = deepcopy(interrupted_checkpoint("OPEN"))
    pos = checkpoint["active_positions"]["futures_usdtm:BTCUSDT"]
    is_rise = venue == "risex_testnet"
    entry_order = ENTRY_ORDER if is_rise else "170145168953956350538438236995487531008"
    dca_order = (
        "0x" + "c" * 48 if is_rise else "170145163883353951554157748498930335744"
    )
    stop_order = (
        "434d352b-8658-49d0-a27a-ba5098e84d04"
        if is_rise
        else "170145163883353950011708459161017647104"
    )
    pos.update(
        entry_order_id=entry_order,
        current_sl_order_id=stop_order,
        remaining_quantity=0.06773,
        initial_quantity=0.06773,
        entry_price=46918.17998,
        dca_orders=[
            {
                "order_id": dca_order,
                "client_order_id": DCA_FILLED_REF,
                "quantity": 0.03828,
                "target_price": 46836.0,
                "status": "FILLED",
            }
        ],
        managed_scale_in_fills={
            DCA_FILLED_REF: {
                "quantity": ".03828",
                "value": "1792.88208",
                "final": True,
            },
        },
        managed_native_close_order_id=None,
        dca_grid_init_in_progress=pending_protection,
        sl_replacement_in_progress=pending_protection,
    )
    await seed(sessions, venue=venue, fixture_checkpoint=checkpoint)
    started = now() - timedelta(minutes=9)
    fenced_at = started + timedelta(minutes=2)
    async with sessions.begin() as db:
        owner = await db.get(models.TradingAccountOwner, KEY)
        owner.updated_at = fenced_at
        owner.checkpoint_at = started + timedelta(seconds=45)
        for client, exchange_ref, at, resolved in (
            (ENTRY_REF, entry_order, started, True),
            (DCA_FILLED_REF, dca_order, started + timedelta(seconds=1), True),
            (POST_DCA_CLOSE_REF, None, started + timedelta(seconds=60), False),
        ):
            db.add(
                models.TradingOrderWrite(
                    api_key_id=KEY,
                    user_id=USER,
                    generation=3 if client == ENTRY_REF else 4,
                    operation="place",
                    symbol="BTCUSDT",
                    operation_id="place:" + client,
                    client_order_ref=client,
                    exchange_order_ref=exchange_ref,
                    is_algo=False,
                    created_at=at,
                    resolved_at=at if resolved else None,
                )
            )
        if pending_protection:
            for client, algo in ((STOP_REF, True), (DCA_PENDING_REF, False)):
                db.add(
                    models.TradingOrderWrite(
                        api_key_id=KEY,
                        user_id=USER,
                        generation=4,
                        operation="place",
                        symbol="BTCUSDT",
                        operation_id="place:" + client,
                        client_order_ref=client,
                        is_algo=algo,
                        created_at=started + timedelta(seconds=61),
                    )
                )
        if cancel:
            db.add(
                models.TradingOrderWrite(
                    api_key_id=KEY,
                    user_id=USER,
                    generation=4,
                    operation="cancel",
                    symbol="BTCUSDT",
                    operation_id=CANCEL_OPERATION,
                    client_order_ref=DCA_FILLED_REF,
                    exchange_order_ref=dca_order,
                    is_algo=False,
                    created_at=started + timedelta(seconds=62),
                )
            )
    return checkpoint, fenced_at


def patch_post_dca_flat_reads(monkeypatch, venue, scenario="flat"):
    """Actual strict RISEx reader or two chain-version-pinned Aptos view reads."""
    monkeypatch.setattr(OwnerProtocol, "verify_delegation", AsyncMock())
    wallet, owner, delegate = WALLETS[venue]
    reads = []
    if venue == "risex_testnet":

        async def account_row(kind):
            reads.append(kind)
            attempt = reads.count(kind)
            if scenario == "unavailable" and attempt == 2:
                raise NativeVenueError("internal fixture provider detail")
            if scenario == kind and attempt == 2:
                if kind == "positions":
                    return [{"positionAmt": ".001"}]
                return [{"orderId": "unrelated-live-order"}]
            if scenario == "malformed" and kind == "positions" and attempt == 2:
                return [{}]
            return []

        accounts = SimpleNamespace(
            positions=AsyncMock(side_effect=lambda: None),
            open_orders=AsyncMock(side_effect=lambda: None),
            conditional_orders=AsyncMock(side_effect=lambda: None),
        )

        async def positions():
            return await account_row("positions")

        async def open_orders():
            return await account_row("open_orders")

        async def conditional_orders():
            return await account_row("conditional_orders")

        accounts.positions.side_effect = positions
        accounts.open_orders.side_effect = open_orders
        accounts.conditional_orders.side_effect = conditional_orders

        def factory(public, *, account, owner_wallet):
            # Verify production read scopes and freshness wrapper, not a fake
            # RecoveryMarket HTTP payload: its malformed/freshness codec tests
            # are already exercised separately above.
            assert isinstance(public, recovery.RecoveryMarket)
            assert public.network.name == "testnet"
            assert (account, owner_wallet) == (wallet, owner)
            return accounts

        monkeypatch.setattr(recovery, "NativeAccounts", factory)
        return reads

    first = 700
    current = time.time()
    version_reads = []

    async def aptos(_self, method, path, payload=None):
        if method == "GET" and not path:
            version = first + len(version_reads)
            if scenario == "same_ledger":
                version = first
            version_reads.append(version)
            reads.append(("ledger", version))
            # Assert chain and current ledger timestamp checks in production.
            age = 75 if scenario == "stale" else 5 if scenario == "early_ledger" else 0
            return {
                "chain_id": 1 if scenario == "wrong_chain" else 2,
                "ledger_version": str(version),
                "ledger_timestamp": str(int((current - age) * 1_000_000)),
            }
        assert method == "POST" and path == f"/view?ledger_version={version_reads[-1]}"
        assert payload["arguments"] == [wallet]
        assert payload["function"].startswith(
            recovery.decibel_package(network_for(venue)) + "::perp_engine::"
        )
        obligations = payload["function"].endswith(
            "account_has_any_positions_or_orders"
        )
        reads.append(("obligations" if obligations else "positions", version_reads[-1]))
        if scenario == "unavailable" and len(version_reads) >= 2:
            raise NativeVenueError("internal fixture provider detail")
        if scenario == "malformed" and len(version_reads) >= 2:
            return [0] if obligations else [{}]
        if obligations:
            return [scenario == "open_orders" and len(version_reads) >= 2]
        assert payload["function"].endswith("list_positions")
        return (
            [[{"size": "1"}]]
            if scenario == "positions" and len(version_reads) >= 2
            else [[]]
        )

    monkeypatch.setattr(OwnerProtocol, "_aptos", aptos)
    return reads


@pytest.mark.parametrize("venue", list(WALLETS))
@pytest.mark.parametrize("pending_protection", [False, True])
@pytest.mark.asyncio
async def test_post_dca_flat_fence_start_retires_historical_writes_once(
    db_factory,
    monkeypatch,
    venue,
    pending_protection,
):
    checkpoint, _ = await seed_post_dca_fence(
        db_factory,
        venue,
        pending_protection=pending_protection,
        cancel=pending_protection,
    )
    reads = patch_post_dca_flat_reads(monkeypatch, venue)
    monkeypatch.setattr(recovery, "AsyncSessionLocal", db_factory)
    user = SimpleNamespace(id=USER, role="admin")

    async def activate():
        # Activation is permitted only AFTER the archive and all local
        # retirement records commit, even if the old exit cannot be priced.
        async with db_factory.begin() as db:
            row = await db.get(models.TradingAccountOwner, KEY)
            assert (row.state, row.token, row.checkpoint) == ("assigned", None, None)
            archive = (
                (await db.execute(select(recovery.recovery_records))).mappings().one()
            )
            assert (
                archive["exit_status"] == "unverified"
                and archive["checkpoint"] == checkpoint
            )
            row.state = "active"
        return True, None

    activate = AsyncMock(side_effect=activate)
    assert await recovery.prepare_native_testnet_strategy_worker(user, KEY, activate)
    activate.assert_awaited_once()
    assert not await recovery.recover_fenced_native_testnet(
        user, KEY, sessions=db_factory
    )
    if venue == "risex_testnet":
        assert reads == ["positions", "open_orders", "conditional_orders"] * 2
    else:
        assert reads == [
            ("ledger", 700),
            ("obligations", 700),
            ("positions", 700),
            ("ledger", 701),
            ("obligations", 701),
            ("positions", 701),
        ]

    async with db_factory() as db:
        record = (await db.execute(select(recovery.recovery_records))).mappings().one()
        assert record["generation"] == 4 and record["checkpoint"] == checkpoint
        assert record["exit_status"] == "unverified"
        expected = {"place:" + POST_DCA_CLOSE_REF}
        if pending_protection:
            expected.update(
                {"place:" + STOP_REF, "place:" + DCA_PENDING_REF, CANCEL_OPERATION}
            )
        archived = record["proof"]["retired_writes"]
        assert {row["operation_id"] for row in archived} == expected
        assert {row["historical_outcome"] for row in archived} == {
            "unverified_no_live_obligations"
        }
        for operation_id in expected:
            old = await db.get(models.TradingOrderWrite, (KEY, operation_id))
            assert old.resolved_at is not None
            assert old.generation == 4 and old.symbol == "BTCUSDT"
        assert (
            await db.get(models.TradingOrderWrite, (KEY, "place:" + POST_DCA_CLOSE_REF))
        ).exchange_order_ref is None
        assert (await db.get(models.TradingAccountOwner, KEY)).checkpoint is None


@pytest.mark.parametrize("venue", list(WALLETS))
@pytest.mark.parametrize(
    "blocker",
    [
        "fresh_fence",
        "post_fence_write",
        "post_fence_checkpoint",
        "entry_resolved_after_fence",
        "wrong_generation",
        "wrong_symbol",
        "bad_operation_id",
        "foreign_user_write",
        "missing_entry",
        "entry_mismatch",
        "identity",
        "negative_qty",
        "nonfinite_qty",
        "active_token",
        "requested_worker",
        "foreign_worker",
        "hedge",
        "hedge_close",
        "saved_hedge",
        "malformed_checkpoint",
    ],
)
@pytest.mark.asyncio
async def test_post_dca_local_scope_must_be_authoritative_before_read(
    db_factory,
    monkeypatch,
    venue,
    blocker,
):
    checkpoint, fenced_at = await seed_post_dca_fence(db_factory, venue)
    async with db_factory.begin() as db:
        owner = await db.get(models.TradingAccountOwner, KEY)
        write = await db.get(
            models.TradingOrderWrite, (KEY, "place:" + POST_DCA_CLOSE_REF)
        )
        if blocker == "fresh_fence":
            owner.updated_at = now()
        elif blocker == "post_fence_write":
            write.created_at = fenced_at + timedelta(seconds=1)
        elif blocker == "post_fence_checkpoint":
            owner.checkpoint_at = fenced_at + timedelta(seconds=1)
        elif blocker == "entry_resolved_after_fence":
            (
                await db.get(models.TradingOrderWrite, (KEY, "place:" + ENTRY_REF))
            ).resolved_at = fenced_at + timedelta(seconds=1)
        elif blocker == "wrong_generation":
            write.generation = 3
        elif blocker == "wrong_symbol":
            write.symbol = "ETHUSDT"
        elif blocker == "bad_operation_id":
            write.operation_id = "not-a-durable-order"
        elif blocker == "foreign_user_write":
            write.user_id = USER + 1
        elif blocker == "missing_entry":
            await db.delete(
                await db.get(models.TradingOrderWrite, (KEY, "place:" + ENTRY_REF))
            )
        elif blocker == "entry_mismatch":
            (
                await db.get(models.TradingOrderWrite, (KEY, "place:" + ENTRY_REF))
            ).exchange_order_ref = "other-entry"
        elif blocker in {
            "identity",
            "negative_qty",
            "nonfinite_qty",
            "saved_hedge",
            "malformed_checkpoint",
        }:
            from copy import deepcopy

            changed = deepcopy(owner.checkpoint)
            target = changed["active_positions"]["futures_usdtm:BTCUSDT"]
            if blocker == "identity":
                target["api_key_id"] = KEY + 1
            elif blocker == "negative_qty":
                target["remaining_quantity"] = -1
            elif blocker == "nonfinite_qty":
                target["remaining_quantity"] = "NaN"
            elif blocker == "saved_hedge":
                changed["running_strategies"][0]["config_data"]["hedge"] = {
                    "enabled": True
                }
            else:
                target["sl_replacement_in_progress"] = "true"
            owner.checkpoint = changed
        elif blocker == "active_token":
            owner.token = "active-owner-token"
        elif blocker == "requested_worker":
            owner.requested_worker = "another-worker"
        elif blocker == "foreign_worker":
            owner.worker = "another-worker"
        elif blocker == "hedge":
            db.add(
                models.TradingHedgeLeg(
                    user_id=USER,
                    key_id=KEY,
                    entry_id=ENTRY_REF,
                    group_ref="paired",
                    symbol="BTCUSDT",
                    generation=4,
                    entered_at=now(),
                    quantity=1,
                )
            )
        elif blocker == "hedge_close":
            db.add(
                models.TradingHedgeClose(
                    request_id="unbalanced-close",
                    user_id=USER,
                    target_key_id=KEY,
                    payload={},
                    created_at=now(),
                )
            )

    flat = AsyncMock(return_value={"source": "should-never-be-called"})
    monkeypatch.setattr(recovery, "_confirm_venue_flat", flat)
    user = SimpleNamespace(id=USER, role="admin")
    with pytest.raises(recovery.NativeRecoveryBlocked):
        await recovery.recover_fenced_native_testnet(user, KEY, sessions=db_factory)
    flat.assert_not_awaited()
    async with db_factory() as db:
        row = await db.get(models.TradingAccountOwner, KEY)
        assert row.state == "recovery_needed" and row.checkpoint is not None
        assert not (await db.execute(select(recovery.recovery_records))).all()
        operation = (
            "not-a-durable-order"
            if blocker == "bad_operation_id"
            else "place:" + POST_DCA_CLOSE_REF
        )
        assert (
            await db.get(models.TradingOrderWrite, (KEY, operation))
        ).resolved_at is None


@pytest.mark.parametrize(
    "venue,scenario",
    [
        ("risex_testnet", scenario)
        for scenario in (
            "positions",
            "open_orders",
            "conditional_orders",
            "malformed",
            "unavailable",
        )
    ]
    + [
        ("decibel_testnet", scenario)
        for scenario in (
            "positions",
            "open_orders",
            "malformed",
            "unavailable",
            "stale",
            "wrong_chain",
            "same_ledger",
        )
    ],
)
@pytest.mark.asyncio
async def test_post_dca_false_flat_and_unavailable_second_read_never_release(
    db_factory,
    monkeypatch,
    venue,
    scenario,
):
    checkpoint, _ = await seed_post_dca_fence(
        db_factory, venue, pending_protection=True
    )
    reads = patch_post_dca_flat_reads(monkeypatch, venue, scenario)
    with pytest.raises(recovery.NativeRecoveryBlocked) as exc:
        await recovery.recover_fenced_native_testnet(
            SimpleNamespace(id=USER, role="admin"), KEY, sessions=db_factory
        )
    assert "internal fixture provider detail" not in str(exc.value)
    assert reads
    async with db_factory() as db:
        row = await db.get(models.TradingAccountOwner, KEY)
        assert row.state == "recovery_needed" and row.checkpoint == checkpoint
        assert not (await db.execute(select(recovery.recovery_records))).all()
        for ref in (POST_DCA_CLOSE_REF, STOP_REF, DCA_PENDING_REF):
            assert (
                await db.get(models.TradingOrderWrite, (KEY, "place:" + ref))
            ).resolved_at is None


@pytest.mark.parametrize("venue", list(WALLETS))
@pytest.mark.asyncio
async def test_post_dca_archive_failure_rolls_back_pending_retirement(
    db_factory,
    monkeypatch,
    venue,
):
    checkpoint, _ = await seed_post_dca_fence(
        db_factory, venue, pending_protection=True
    )
    patch_post_dca_flat_reads(monkeypatch, venue)
    async with db_factory.begin() as db:
        conn = await db.connection()
        await conn.run_sync(lambda sync: recovery.recovery_records.drop(sync))
    from sqlalchemy.exc import OperationalError

    with pytest.raises(OperationalError):
        await recovery.recover_fenced_native_testnet(
            SimpleNamespace(id=USER, role="admin"),
            KEY,
            sessions=db_factory,
        )
    async with db_factory() as db:
        owner = await db.get(models.TradingAccountOwner, KEY)
        assert owner.state == "recovery_needed" and owner.checkpoint == checkpoint
        for ref in (POST_DCA_CLOSE_REF, STOP_REF, DCA_PENDING_REF):
            write = await db.get(models.TradingOrderWrite, (KEY, "place:" + ref))
            assert write.resolved_at is None


@pytest.mark.asyncio
async def test_historical_decibel_read_is_current_but_before_signing_window(
    db_factory,
    monkeypatch,
):
    checkpoint, _ = await seed_post_dca_fence(db_factory, "decibel_testnet")
    # The signing window has just ended, but a still-cached five-second-old
    # ledger view predates that deadline. Current age alone is insufficient.
    async with db_factory.begin() as db:
        owner = await db.get(models.TradingAccountOwner, KEY)
        owner.updated_at = now() - timedelta(
            seconds=recovery.FENCED_WRITE_AGE_SECONDS + 1
        )
    reads = patch_post_dca_flat_reads(monkeypatch, "decibel_testnet", "early_ledger")
    with pytest.raises(recovery.NativeRecoveryBlocked) as exc:
        await recovery.recover_fenced_native_testnet(
            SimpleNamespace(id=USER, role="admin"), KEY, sessions=db_factory
        )
    assert exc.value.status_code == 503 and reads == [("ledger", 700)]
    async with db_factory() as db:
        owner = await db.get(models.TradingAccountOwner, KEY)
        assert owner.checkpoint == checkpoint and owner.state == "recovery_needed"
        assert not (await db.execute(select(recovery.recovery_records))).all()


@pytest.mark.parametrize("venue", list(WALLETS))
@pytest.mark.asyncio
async def test_historical_flat_cannot_bypass_expired_binding(
    db_factory,
    monkeypatch,
    venue,
):
    checkpoint, _ = await seed_post_dca_fence(db_factory, venue)
    read = AsyncMock(return_value={"source": "must-not-read"})
    monkeypatch.setattr(recovery, "_confirm_venue_flat", read)
    async with db_factory.begin() as db:
        await db.execute(
            bindings.update()
            .where(bindings.c.runtime_key_id == KEY)
            .values(expires_at=int(time.time()) - 1)
        )
    with pytest.raises(recovery.NativeRecoveryBlocked):
        await recovery.recover_fenced_native_testnet(
            SimpleNamespace(id=USER, role="admin"), KEY, sessions=db_factory
        )
    read.assert_not_awaited()
    async with db_factory() as db:
        owner = await db.get(models.TradingAccountOwner, KEY)
        assert owner.checkpoint == checkpoint and owner.state == "recovery_needed"
        assert not (await db.execute(select(recovery.recovery_records))).all()


@pytest.mark.parametrize("venue", list(WALLETS))
@pytest.mark.parametrize("corruption", ["post_fence_pending", "post_fence_checkpoint"])
@pytest.mark.asyncio
async def test_exact_recovery_also_requires_stopped_worker_chronology(
    db_factory,
    monkeypatch,
    venue,
    corruption,
):
    if venue == "risex_testnet":
        checkpoint, _, _ = await seed_interrupted_risex(db_factory)
        pending_ref = CLOSE_REF
    else:
        checkpoint, _ = await seed_fenced_interrupted(
            db_factory,
            venue=venue,
            status="PENDING_ENTRY",
            pending=True,
        )
        pending_ref = LEGACY_PTP
    async with db_factory.begin() as db:
        owner = await db.get(models.TradingAccountOwner, KEY)
        if corruption == "post_fence_pending":
            row = await db.get(models.TradingOrderWrite, (KEY, "place:" + pending_ref))
            row.created_at = owner.updated_at + timedelta(seconds=1)
        else:
            owner.checkpoint_at = owner.updated_at + timedelta(seconds=1)

    exact = AsyncMock()
    flat = AsyncMock()
    monkeypatch.setattr(recovery, "reconcile_interrupted_risex", exact)
    monkeypatch.setattr(recovery, "_confirm_venue_flat", flat)
    with pytest.raises(recovery.NativeRecoveryBlocked):
        await recovery.recover_fenced_native_testnet(
            SimpleNamespace(id=USER, role="admin"),
            KEY,
            sessions=db_factory,
        )
    exact.assert_not_awaited()
    flat.assert_not_awaited()
    async with db_factory() as db:
        owner = await db.get(models.TradingAccountOwner, KEY)
        assert owner.state == "recovery_needed" and owner.checkpoint == checkpoint
        assert (
            await db.get(models.TradingOrderWrite, (KEY, "place:" + pending_ref))
        ).resolved_at is None
        assert not (await db.execute(select(recovery.recovery_records))).all()


@pytest.mark.asyncio
async def test_risex_exact_terminal_close_needs_no_artificial_wait_without_pending_stop(
    db_factory,
    monkeypatch,
):
    checkpoint, started, closed = await seed_interrupted_risex(db_factory)
    async with db_factory.begin() as db:
        owner = await db.get(models.TradingAccountOwner, KEY)
        # Valid just-fenced worker, but only the exact terminal close is
        # pending; no unresolved STOP_MARKET remains in its signing window.
        owner.updated_at = now() - timedelta(seconds=1)
        stop = await db.get(models.TradingOrderWrite, (KEY, "place:" + STOP_REF))
        stop.resolved_at = stop.created_at
    accounts, _ = synthetic_rise_close(started, closed)
    monkeypatch.setattr(rise_proof, "NativeAccounts", lambda *_a, **_kw: accounts)
    monkeypatch.setattr(
        OwnerProtocol, "verify_delegation", AsyncMock(return_value=True)
    )
    assert await recovery.recover_fenced_native_testnet(
        SimpleNamespace(id=USER, role="admin"),
        KEY,
        sessions=db_factory,
    )
    assert (
        accounts.positions.await_count
        == accounts.open_orders.await_count
        == accounts.conditional_orders.await_count
        == 2
    )
    async with db_factory() as db:
        record = (await db.execute(select(recovery.recovery_records))).mappings().one()
        assert (
            record["checkpoint"] == checkpoint
            and record["exit_status"] == "venue_close_verified"
        )
        assert record["proof"]["close_order_id"] == CLOSE_ORDER
        assert (
            record["proof"]["retired_writes"][0]["historical_outcome"]
            == "venue_close_verified"
        )
        assert (
            await db.get(models.TradingOrderWrite, (KEY, "place:" + CLOSE_REF))
        ).resolved_at is not None
