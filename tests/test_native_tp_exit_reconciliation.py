"""Interleavings from a Decibel TP that arrives after the stop audit."""

import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api import models
from api.database import Base
from bot_module.controller import ActivePositionMap, DcaOrderInfo, LivePosition
from bot_module.controller import PartialTpOrderInfo, SignalDirection, TradingController
from bot_module.exchanges.native.catalog import network_for
from bot_module.exchanges.native.order_evidence import NativeOrderEvidence
from bot_module.trading_ownership import (
    OrderWrite,
    TradingOwnership,
    TradingWriteBlocked,
    now,
)


SYMBOL = "BTCUSDT"
MARKET = "futures_usdtm"
ENTRY = "x-entry-known"
TP = "known-exit"
STOP = "known-stop"
DCA = "known-entry-ladder"
SCOPE = "decibel:testnet:fixture"
AMOUNT = Decimal(".02896")


def scenario():
    owner = TradingOwnership(1, 1, "hub", sessions=None, account_scope=SCOPE)
    owner.quarantine = AsyncMock()
    owner.is_quarantined = AsyncMock(return_value=False)
    evidence = object.__new__(NativeOrderEvidence)
    evidence.network = network_for("decibel_testnet")
    evidence.account_scope = AsyncMock(return_value=SCOPE)
    evidence.stop_execution_ref = AsyncMock(return_value=None)
    venue = SimpleNamespace(
        exchange_id="decibel",
        sandbox=True,
        evidence=evidence,
        signed_stop_price=AsyncMock(
            side_effect=TradingWriteBlocked("old stop no longer on the position")
        ),
        fetch_order_event=AsyncMock(),
        managed_exit_trades=AsyncMock(),
        contain_quarantine=AsyncMock(),
        _cancel_for_replacement=AsyncMock(),
    )

    ctl = object.__new__(TradingController)
    ctl.loop = asyncio.get_running_loop()
    ctl._symbol_locks = {}
    ctl._positions_dict_lock = asyncio.Lock()
    ctl.api_key_name = "Decibel fixture"
    ctl._active_positions = ActivePositionMap()
    ctl.trading_checkpoint = owner, evidence
    ctl._executor_for_market_type = lambda *_args, **_kw: venue
    ctl._recover_native_entries = AsyncMock(return_value=False)
    ctl._publish_state_to_redis = AsyncMock()
    pos = LivePosition(
        symbol=SYMBOL,
        direction=SignalDirection.LONG,
        strategy="fixture",
        entry_time=1798003501,
        entry_price=47024,
        initial_quantity=float(AMOUNT),
        remaining_quantity=float(AMOUNT),
        current_sl_price=46318,
        current_sl_order_id=STOP,
        is_sl_algo_order=True,
        status="OPEN",
        entry_client_order_id=ENTRY,
        entry_order_id="venue-entry",
        partial_tp_orders=[
            PartialTpOrderInfo(
                target_price=47201,
                orig_fraction=1,
                quantity=float(AMOUNT),
                order_id=TP,
                status="PENDING",
            )
        ],
        dca_orders=[
            DcaOrderInfo(
                target_price=46835, quantity=0.03764, order_id=DCA, status="NEW"
            )
        ],
    )
    ctl._active_positions[SYMBOL] = pos
    return ctl, pos, owner, evidence, venue


def wire_order(ref, side, reduce):
    return {
        "o": {
            "s": SYMBOL,
            "i": ref,
            "c": "matching-native-cid",
            "S": side,
            "R": reduce,
            "X": "FILLED",
            "z": str(AMOUNT),
            "p": "47201",
        }
    }


@pytest.mark.asyncio
async def test_decibel_close_history_after_stop_audit_does_not_quarantine():
    ctl, pos, owner, evidence, venue = scenario()
    requested_tp = asyncio.Event()
    open_dca = True
    have_terminal = False
    opening_order = ("BUY", False, False, "LIMIT", Decimal(".03764"), 0, 46835, 0)

    async def inventory():
        return {}, {(SYMBOL, False, DCA): opening_order} if open_dca else {}

    async def cancel_known(refs):
        nonlocal open_dca
        assert owner._native_exit_checks == 1  # No simultaneous new exposure.
        assert refs == {(SYMBOL, False, DCA)}
        open_dca = False
        return {}, {}

    async def order(symbol, ref):
        assert symbol == SYMBOL
        if ref == pos.entry_order_id:
            return wire_order(ref, "BUY", False)
        assert ref == TP
        requested_tp.set()
        return wire_order(ref, "SELL", True) if have_terminal else None

    async def finalize(symbol, reason, price, commission, asset, ref, cid, **kw):
        assert (symbol, reason, price, ref, cid) == (
            SYMBOL,
            "TAKE_PROFIT",
            47201,
            TP,
            "matching-native-cid",
        )
        assert kw["expected_native_entry"] == ENTRY
        assert Decimal(str(kw["closed_quantity"])) == AMOUNT
        ctl._active_position_pop(symbol, MARKET)

    evidence.obligations = inventory
    venue.contain_quarantine.side_effect = cancel_known
    venue.fetch_order_event.side_effect = order
    venue.managed_exit_trades.return_value = [
        {
            "id": "only-fill",
            "timestamp": 1798007169000,
            "amount": str(AMOUNT),
            "price": "47201",
            "side": "sell",
            "fee": {"cost": ".205041", "currency": "USDC"},
        }
    ]
    ctl._handle_final_exit = AsyncMock(side_effect=finalize)

    check = asyncio.create_task(ctl._check_and_close_positions_without_sl())
    await asyncio.wait_for(requested_tp.wait(), 1)
    ctl._handle_final_exit.assert_not_awaited()
    owner.quarantine.assert_not_awaited()
    have_terminal = True
    await check
    ctl._handle_final_exit.assert_awaited_once()
    venue.contain_quarantine.assert_awaited_once()
    owner.quarantine.assert_not_awaited()
    assert owner._native_exit_checks == 0


@pytest.mark.parametrize("problem", ["live", "unknown_order", "conflicting_snapshot"])
@pytest.mark.asyncio
async def test_real_exposure_or_unknown_inventory_is_not_deferred(problem):
    ctl, pos, owner, evidence, venue = scenario()
    exposure = {SYMBOL: (AMOUNT, Decimal("47024"))}
    unknown = {
        (SYMBOL, False, "not-ours"): ("BUY", False, False, "LIMIT", AMOUNT, 0, 46835, 0)
    }
    if problem == "live":
        evidence.obligations = AsyncMock(return_value=(exposure, {}))
    elif problem == "unknown_order":
        evidence.obligations = AsyncMock(return_value=({}, unknown))
    else:
        evidence.obligations = AsyncMock(side_effect=[({}, {}), (exposure, {})] * 2)
    ctl._handle_final_exit = AsyncMock()
    await ctl._check_and_close_positions_without_sl()
    owner.quarantine.assert_awaited_once()
    venue.contain_quarantine.assert_not_awaited()
    venue.fetch_order_event.assert_not_awaited()
    ctl._handle_final_exit.assert_not_awaited()
    assert owner._native_exit_checks == 0


@pytest.mark.asyncio
async def test_native_completed_tp_cleanup_uses_only_tracked_siblings():
    ctl, pos, owner, evidence, venue = scenario()
    opening = (SYMBOL, False, DCA)
    protective = (SYMBOL, True, STOP)
    active = {
        opening: ("BUY", False, False, "LIMIT", AMOUNT, 0, 46835, 0),
        protective: ("SELL", True, False, "STOP_MARKET", AMOUNT, 46318, 0, 0),
    }

    async def inventory():
        return {}, dict(active)

    async def cancel(refs):
        assert refs == {opening}
        active.pop(opening)
        return {}, dict(active)

    async def cancel_protection(symbol, ref, cid, algo):
        assert (symbol, ref, cid, algo) == (SYMBOL, STOP, None, True)
        active.pop(protective)

    evidence.obligations = inventory
    venue.contain_quarantine.side_effect = cancel
    venue._cancel_for_replacement.side_effect = cancel_protection
    assert await ctl._cleanup_verified_native_tp(venue, SYMBOL, {opening, protective})
    venue._cancel_for_replacement.assert_awaited_once()
    assert not active


@pytest.mark.parametrize(
    "problem", [None, "unresolved", "orders", "no_trade", "wrong_token", "paired"]
)
@pytest.mark.asyncio
async def test_late_tp_checkpoint_repair_is_atomic_and_requires_full_proof(problem):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    tables = [
        models.User,
        models.ApiKey,
        models.TradingAccountOwner,
        models.Trade,
        models.TradingHedgeClose,
        models.TradingHedgeLeg,
        models.TradingOrderWrite,
    ]
    async with engine.begin() as conn:
        await conn.run_sync(
            lambda db: Base.metadata.create_all(
                db, tables=[t.__table__ for t in tables]
            )
        )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    owner = TradingOwnership(1, 1, "hub", sessions=sessions, account_scope=SCOPE)
    owner.generation = 2
    now_at = now()
    old = {
        "active_positions": {
            SYMBOL: {
                "mode": "live",
                "status": "OPEN",
                "entry_client_order_id": ENTRY,
                "partial_tp_orders": [{"order_id": TP}],
            }
        }
    }
    try:
        async with sessions.begin() as db:
            db.add(
                models.User(
                    id=1,
                    username="fixture",
                    email="fixture@example.invalid",
                    hashed_password="fixture",
                )
            )
            db.add(
                models.ApiKey(
                    id=1,
                    user_id=1,
                    name="fixture",
                    exchange="decibel_testnet",
                    encrypted_api_key="fixture",
                    encrypted_api_secret="fixture",
                    key_prefix="fixture",
                    is_active=True,
                    status="valid",
                )
            )
            db.add(
                models.TradingAccountOwner(
                    api_key_id=1,
                    user_id=1,
                    account_scope=SCOPE,
                    worker="hub",
                    generation=2,
                    token="old" if problem == "wrong_token" else owner.token,
                    state="quarantined",
                    updated_at=now_at,
                    checkpoint=old,
                    checkpoint_at=now_at,
                )
            )
            if problem != "no_trade":
                db.add(
                    models.Trade(
                        id=1,
                        user_id=1,
                        api_key_id=1,
                        trade_uuid=TP,
                        timestamp_close=now_at,
                        position_entry_id=ENTRY,
                        exit_reason="TAKE_PROFIT",
                        is_final_exit=True,
                    )
                )
            if problem == "unresolved":
                db.add(
                    models.TradingOrderWrite(
                        api_key_id=1,
                        user_id=1,
                        generation=2,
                        operation="place",
                        symbol=SYMBOL,
                        operation_id="unknown-request",
                        is_algo=False,
                        created_at=now_at,
                    )
                )
            if problem == "paired":
                db.add(
                    models.TradingHedgeLeg(
                        user_id=1,
                        key_id=1,
                        generation=2,
                        entry_id=ENTRY,
                        group_ref="pair",
                        symbol=SYMBOL,
                        quantity=AMOUNT,
                        entered_at=now_at,
                    )
                )

        evidence = object.__new__(NativeOrderEvidence)
        evidence.network = network_for("decibel_testnet")
        evidence.account_scope = AsyncMock(return_value=SCOPE)
        evidence.obligations = AsyncMock(
            return_value=(
                {},
                {(SYMBOL, True, STOP): object()} if problem == "orders" else {},
            )
        )
        fresh = {"active_positions": {}, "running_strategies": []}
        if problem == "orders":
            with pytest.raises(
                TradingWriteBlocked, match="Exchange obligations differ"
            ):
                await owner.restore_after_confirmed_testnet_tp(
                    evidence,
                    fresh,
                    now(),
                    entry_ref=ENTRY,
                    exit_ref=TP,
                    trade_uuid=TP,
                )
        else:
            assert await owner.restore_after_confirmed_testnet_tp(
                evidence,
                fresh,
                now(),
                entry_ref=ENTRY,
                exit_ref=TP,
                trade_uuid=TP,
            ) is (problem is None)
        async with sessions() as db:
            actual = await db.get(models.TradingAccountOwner, 1)
            assert actual.generation == 2
            assert (actual.state, actual.checkpoint) == (
                ("active", fresh) if problem is None else ("quarantined", old)
            )
            assert len((await db.scalars(select(models.Trade))).all()) == (
                problem != "no_trade"
            )
        if problem is None:
            assert evidence.obligations.await_count == 2
            assert not await owner.restore_after_confirmed_testnet_tp(
                evidence,
                fresh,
                now(),
                entry_ref=ENTRY,
                exit_ref=TP,
                trade_uuid=TP,
            )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_checkpoint_audit_does_not_quarantine_during_native_cleanup():
    ctl, pos, owner, evidence, venue = scenario()
    ctl._active_position_pop(SYMBOL, MARKET)
    ctl._native_tp_cleanups = {ctl._position_key(SYMBOL, MARKET)}
    ctl._capture_runtime_state = AsyncMock(return_value={"active_positions": {}})
    evidence.verify_checkpoint = AsyncMock(
        side_effect=TradingWriteBlocked("sibling cancel pending")
    )
    await ctl._reconcile_positions_with_exchange()
    evidence.verify_checkpoint.assert_not_awaited()
    owner.quarantine.assert_not_awaited()


@pytest.mark.asyncio
async def test_native_exit_proof_holds_real_owner_write_gate():
    from contextlib import asynccontextmanager

    owner = TradingOwnership(1, 1, "hub", sessions=None, account_scope=SCOPE)
    owner.generation = 4
    locked = SimpleNamespace(
        worker="hub", generation=4, token=owner.token, state="active"
    )

    @asynccontextmanager
    async def begin():
        yield object()

    owner.sessions = SimpleNamespace(begin=begin)
    owner.owner = AsyncMock(return_value=locked)
    write = OrderWrite("place:opening", "place", SYMBOL, increases_exposure=True)
    async with owner.hold_native_exit_check():
        with pytest.raises(TradingWriteBlocked, match="Native exit confirmation"):
            await owner.reserve(write)
    assert owner._native_exit_checks == 0


@pytest.mark.asyncio
async def test_flat_decibel_delayed_history_hides_position_and_contains_only_known_entries():
    ctl, pos, owner, evidence, venue = scenario()
    known = (SYMBOL, False, DCA)
    unknown = (SYMBOL, False, "outside-order")
    orders = {
        ref: ("BUY", False, False, "LIMIT", AMOUNT, 0, 46835, 0)
        for ref in (known, unknown)
    }
    evidence.obligations = AsyncMock(return_value=({}, orders))
    ctl._handle_final_exit = AsyncMock()
    ctl._publish_state_to_redis = AsyncMock()
    # Stable flat does not tell us the exit price or cause, nor authorize
    # touching the unrelated order. Retain the position for evidence.
    await ctl._reconcile_native_position_exit(venue, SYMBOL, MARKET)
    assert pos.status == "NATIVE_EXIT_UNVERIFIED"
    assert ctl._active_position_get(SYMBOL, MARKET) is pos
    ctl._publish_state_to_redis.assert_awaited_once()
    owner.quarantine.assert_awaited_once()
    venue.contain_quarantine.assert_awaited_once_with({known})
    ctl._handle_final_exit.assert_not_awaited()


@pytest.mark.asyncio
async def test_flat_native_view_is_hidden_even_when_entry_index_is_temporarily_unavailable():
    ctl, pos, owner, evidence, venue = scenario()
    evidence.obligations = AsyncMock(return_value=({}, {}))
    venue.fetch_order_event.side_effect = TimeoutError
    ctl._publish_state_to_redis = AsyncMock()
    ctl._handle_final_exit = AsyncMock()
    await ctl._reconcile_native_position_exit(venue, SYMBOL, MARKET)
    assert pos.status == "NATIVE_EXIT_UNVERIFIED"
    ctl._handle_final_exit.assert_not_awaited()
    owner.quarantine.assert_awaited_once()
    ctl._publish_state_to_redis.assert_awaited_once()
