"""Exact same-ID Decibel stop resizing through the DCA controller."""

import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api import models
from api.database import Base
from bot_module.controller import (
    ActivePositionMap,
    DcaOrderInfo,
    LivePosition,
    PartialTpOrderInfo,
    SignalDirection,
    TradingController,
)
from bot_module.exchanges.native.adapter import NativePerpAdapter
from bot_module.exchanges.native.catalog import Market, network_for
from bot_module.exchanges.native.decibel_deployments import decibel_package
from bot_module.exchanges.native.decibel_gateway import DecibelGateway
from bot_module.exchanges.native.execution import RequestScope, _report
from bot_module.exchanges.native.order_evidence import NativeOrderEvidence
from bot_module.exchanges.native.ownership_bridge import (
    OwnershipJournalBridge,
    account_scope,
)
from bot_module.exchanges.native.protection import ProtectiveIntent
from bot_module.trading_ownership import (
    OwnedExecutor,
    TradingOwnership,
    TradingWriteBlocked,
    now,
)


SYMBOL, MARKET = "BTCUSDT", "futures_usdtm"
STOP = "170145163883353950011708459161017647104"
SO1, SO2, TP1, TP2 = "11", "22", "33", "44"
ACCOUNT, OWNER, DELEGATE, MKT = ["0x" + c * 64 for c in "1234"]
OLD_QTY, FILLED, NEW_QTY = Decimal(".02945"), Decimal(".03828"), Decimal(".06773")
NEW_AVG = Decimal("46918.17998")
TARGET = Decimal("47059")
TX = "0x" + "5" * 64
VERSION = 996248591


def book(order_id, side, qty, price, reduce, *, status="NEW", filled="0"):
    return {
        "symbol": SYMBOL,
        "orderId": order_id,
        "clientOrderId": "cid-" + order_id,
        "side": side,
        "type": "LIMIT",
        "status": status,
        "origQty": str(qty),
        "executedQty": str(filled),
        "price": str(price),
        "isAlgo": False,
        "reduceOnly": reduce,
        "transactTime": 1798048527000,
        "quoteAsset": "USDC",
    }


def stop(qty, version):
    return {
        **book(STOP, "SELL", qty, 0, True),
        "isAlgo": True,
        "type": "STOP_MARKET",
        "triggerPrice": "46319",
        "chainVersion": version,
        "conditionArmed": True,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "proof",
    [
        "exact",
        "wrong_size",
        "wrong_account",
        "no_event",
        "no_change",
        "changed_sibling",
    ],
)
async def test_decibel_actual_dca_sizes_preserve_second_order_and_reprice_tp(proof):
    net = network_for("decibel_testnet")
    m = Market(
        MKT,
        "BTC-USDC",
        "BTC",
        Decimal(1),
        Decimal(".00001"),
        Decimal(".00001"),
        "ACTIVE",
        "crypto",
        px_decimals=6,
        sz_decimals=9,
    )
    public = SimpleNamespace(
        exchange_id="decibel",
        sandbox=True,
        catalog=AsyncMock(return_value=SimpleNamespace(resolve=lambda _: m)),
        get_mark_price_exact=AsyncMock(return_value=Decimal("46830")),
        get_tick_size=AsyncMock(return_value=1.0),
    )
    old_stop, new_stop = stop(OLD_QTY, VERSION - 1), stop(NEW_QTY, VERSION)
    live = {
        STOP: old_stop,
        SO2: book(SO2, "BUY", ".04977", "46592", False),
        TP1: book(TP1, "SELL", OLD_QTY, "47167", True),
    }
    history = {
        SO1: book(SO1, "BUY", FILLED, "46836", False, status="FILLED", filled=FILLED)
    }
    unchanged_sibling = dict(live[SO2])
    sent, canceled = [], []
    wire_pending, allow_wire = asyncio.Event(), asyncio.Event()

    async def conditional(symbol=None, *, version=None):
        if version == VERSION - 1:
            return [new_stop if proof == "no_change" else old_stop]
        if version == VERSION:
            return [new_stop]
        return [live[STOP]]

    accounts = SimpleNamespace(
        network=net,
        account=ACCOUNT,
        owner_wallet=OWNER,
        public=public,
        verify_binding=AsyncMock(),
        positions=AsyncMock(
            return_value=[
                {
                    "symbol": SYMBOL,
                    "positionSide": "BOTH",
                    "positionAmt": str(NEW_QTY),
                    "entryPrice": str(NEW_AVG),
                }
            ]
        ),
        open_orders=AsyncMock(
            side_effect=lambda *_: [o for o in live.values() if not o["isAlgo"]]
        ),
        conditional_orders=conditional,
        decibel_protection_snapshot=conditional,
        order=AsyncMock(side_effect=lambda _, ref: live.get(ref) or history.get(ref)),
    )
    identity = ("decibel", "testnet", "2", ACCOUNT)
    journal = OwnershipJournalBridge(net, ACCOUNT)
    gateway = object.__new__(DecibelGateway)
    gateway.accounts, gateway.scope = (
        accounts,
        RequestScope(net, ACCOUNT, DELEGATE, True, OWNER),
    )
    gateway.journal, gateway.package = journal, decibel_package(net)

    # Keep this fixture focused on the actual signed receipt/position proof;
    # the SDK's gas cap and exact draft are independently tested in the gas suite.
    gateway._lock = asyncio.Lock()
    gateway._fee, gateway._builder, gateway._verified_fee = "0", "", None
    gateway._clock = lambda: 1798048527
    gateway._authorize = AsyncMock()
    signed_draft = object()
    gateway._prepare_gas_submission = AsyncMock(return_value=signed_draft)

    async def submit_protection(payload, *, signed):
        assert signed is signed_draft
        gateway._prepare_gas_submission.assert_awaited_once_with(payload)
        sent.append("SL")
        live[STOP] = new_stop
        if proof == "changed_sibling":
            live[SO2] = {**live[SO2], "price": "46593"}
        evt = {
            "type": gateway.package + "::perp_positions::PositionUpdateEvent",
            "data": {
                "__variant__": "V1",
                "user": OWNER if proof == "wrong_account" else ACCOUNT,
                "market": {"inner": MKT},
                "size": "67730000",
                "is_long": True,
                "fixed_sized_sls": [
                    {
                        "order_id": STOP,
                        "trigger_price": "46319000000",
                        "size": "29450000" if proof == "wrong_size" else "67730000",
                        "limit_price": {"vec": []},
                    }
                ],
            },
        }
        return {
            "type": "user_transaction",
            "success": True,
            "sender": DELEGATE,
            "hash": TX,
            "version": str(VERSION),
            "payload": {
                **payload,
                "type": "entry_function_payload",
                "arguments": [
                    {"inner": a} if i < 2 else {"vec": a}
                    for i, a in enumerate(payload["arguments"])
                ],
            },
            "events": [] if proof == "no_event" else [evt],
        }

    gateway._submit_transaction_once = submit_protection

    async def place(intent):
        if isinstance(intent, ProtectiveIntent):
            assert intent.replace_order_id == STOP
            return await gateway.place(intent)
        assert (
            intent.quantity,
            intent.price_bound,
            intent.reduce_only,
            intent.buy,
        ) == (
            NEW_QTY,
            TARGET,
            True,
            False,
        )
        await journal.reserve_once((*identity, intent.durable_id), ())
        sent.append("TP")
        wire_pending.set()
        await allow_wire.wait()
        live[TP2] = {
            **book(TP2, "SELL", NEW_QTY, TARGET, True),
            "clientOrderId": intent.durable_id,
        }
        answer = _report(
            intent,
            TP2,
            status="NEW",
            requested=NEW_QTY,
            filled=Decimal(0),
            price=TARGET,
            tx_hash=TX,
        )
        await journal.record_confirmation((*identity, intent.durable_id), answer)
        return answer

    async def cancel(order):
        ref = order["orderId"]
        assert ref == TP1, "In-place stop and still-resting SO2 must not be cancelled."
        await journal.reserve_once((*identity, "cancel", ref), ())
        canceled.append(ref)
        history[ref] = {**live.pop(ref), "status": "CANCELED"}
        return history[ref]

    adapter = NativePerpAdapter(
        accounts,
        place_protected=place,
        cancel_protected=cancel,
        execution_price=AsyncMock(return_value="46836"),
    )
    evidence = NativeOrderEvidence(adapter)
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        tables = [
            models.User,
            models.ApiKey,
            models.TradingAccountOwner,
            models.TradingOrderWrite,
        ]
        async with engine.begin() as conn:
            await conn.run_sync(
                lambda db: Base.metadata.create_all(
                    db, tables=[t.__table__ for t in tables]
                )
            )
        sessions = async_sessionmaker(engine)
        scoped = account_scope(net, ACCOUNT)
        owner = TradingOwnership(1, 71, "hub", sessions=sessions, account_scope=scoped)
        owner.generation = 13
        async with sessions.begin() as db:
            db.add(
                models.User(
                    id=1,
                    username="test",
                    email="test@example.invalid",
                    hashed_password="test",
                )
            )
            db.add(
                models.ApiKey(
                    id=71,
                    user_id=1,
                    name="test",
                    exchange="decibel_testnet",
                    encrypted_api_key="test",
                    encrypted_api_secret="test",
                    key_prefix="test",
                    is_active=True,
                    status="valid",
                )
            )
            db.add(
                models.TradingAccountOwner(
                    api_key_id=71,
                    user_id=1,
                    worker="hub",
                    account_scope=scoped,
                    generation=13,
                    token=owner.token,
                    state="active",
                    updated_at=now(),
                )
            )

        executor = OwnedExecutor(adapter, owner, evidence)
        ctl = object.__new__(TradingController)
        ctl.loop, ctl.api_key_id, ctl.user_id = asyncio.get_running_loop(), 71, 1
        ctl.api_key_name, ctl.trade_logger, ctl.telegram_notifier = (
            "Decibel",
            Mock(),
            None,
        )
        ctl._symbol_locks, ctl._active_positions = {}, ActivePositionMap()
        ctl._positions_dict_lock = asyncio.Lock()
        ctl.trading_checkpoint = owner, evidence
        ctl._executor_for_market_type = lambda *_a, **_k: executor
        ctl._get_executor_for_symbol = AsyncMock(return_value=executor)
        ctl._get_market_info = AsyncMock(
            side_effect=lambda _, key, **kw: {
                "tick_size": 1.0,
                "lot_params": {"stepSize": 0.00001},
            }[key]
        )
        ctl._check_spot_virtual_tp_triggers = AsyncMock(return_value=False)
        ctl._position_has_exchange_spot_sl_lock = Mock(return_value=False)
        ctl.consumer = SimpleNamespace(
            get_active_pair_by_symbol=AsyncMock(
                return_value={"high": 47025, "low": 46830, "timestamp_dt": now()},
            )
        )
        ctl._gather_market_data_for_strategy = AsyncMock(return_value={})
        ctl.redis_client = None
        ctl._save_runtime_state = AsyncMock()
        pos = LivePosition(
            symbol=SYMBOL,
            direction=SignalDirection.LONG,
            status="OPEN",
            mode="live",
            entry_price=47025.0,
            managed_native_entry_price="47025",
            initial_quantity=float(OLD_QTY),
            remaining_quantity=float(OLD_QTY),
            market_type=MARKET,
            entry_time=1798048265,
            current_sl_price=46319.0,
            initial_stop_loss=46319.0,
            current_sl_order_id=STOP,
            is_sl_algo_order=True,
            entry_client_order_id="x-entry-dca",
            strategy="VisualBuilderStrategy",
            config_id="example",
            api_key_id=71,
            dca_active_sos=0,
            initial_take_profit=47167.0,
            partial_tp_orders=[
                PartialTpOrderInfo(
                    47167.0,
                    1.0,
                    float(OLD_QTY),
                    order_id=TP1,
                    client_order_id="cid-" + TP1,
                    native_limit_price="47167",
                    native_orig_quantity=str(OLD_QTY),
                ),
            ],
            dca_orders=[
                DcaOrderInfo(46836, float(FILLED), order_id=SO1),
                DcaOrderInfo(46592, 0.04977, order_id=SO2),
            ],
            dca_order_ids=[SO1, SO2],
        )
        ctl._active_position_set(pos)

        async def snapshot():
            return {
                "active_positions": {SYMBOL: pos.to_dict()},
                "running_strategies": [],
            }

        def strategy_recalc(position, *_args):
            assert position.initial_take_profit is None
            assert position.remaining_quantity == float(NEW_QTY)
            # Test fixture uses the same percentage-from-entry strategy rule.
            position.initial_take_profit = float(
                Decimal(str(position.entry_price)) * Decimal("1.003")
            )
            return position, None

        ctl._capture_runtime_state = snapshot
        strategy = SimpleNamespace(
            manage_position=AsyncMock(side_effect=strategy_recalc)
        )
        ctl._find_running_instance_by_symbol = AsyncMock(
            return_value=("example", strategy, {})
        )
        if proof == "exact":
            job = asyncio.create_task(
                ctl._recover_native_entries(executor, SYMBOL, MARKET)
            )
            await asyncio.wait_for(wire_pending.wait(), 2)
            assert ctl._native_entry_recovery  # Auditor must not fence an in-flight TP.
            await ctl._reconcile_positions_with_exchange()
            assert not await owner.is_quarantined()
            allow_wire.set()
            assert await job
            assert not ctl._native_entry_recovery
            assert (pos.remaining_quantity, pos.current_sl_order_id) == (
                float(NEW_QTY),
                STOP,
            )
            assert Decimal(live[STOP]["origQty"]) == NEW_QTY
            assert (live[TP2]["price"], live[TP2]["origQty"]) == (
                str(TARGET),
                str(NEW_QTY),
            )
            assert sent == ["SL", "TP"] and canceled == [TP1]
            assert live[SO2] == unchanged_sibling
            assert (
                pos.dca_orders[0].status == "FILLED"
                and pos.dca_orders[1].order_id == SO2
            )
            await evidence.verify_checkpoint(await snapshot())
            assert not await owner.is_quarantined()
        else:
            assert not await ctl._recover_native_entries(executor, SYMBOL, MARKET)
            assert sent == ["SL"] and not canceled and TP1 in live and SO2 in live
            assert await owner.is_quarantined()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("repair", [True, False])
async def test_native_stop_audit_reloads_current_snapshot_after_dca(repair):
    evidence = object.__new__(NativeOrderEvidence)
    evidence.network = network_for("decibel_testnet")
    owner = SimpleNamespace(
        quarantine=AsyncMock(), is_quarantined=AsyncMock(return_value=True)
    )
    ctl = object.__new__(TradingController)
    ctl.loop, ctl.api_key_id, ctl.api_key_name = (
        asyncio.get_running_loop(),
        71,
        "Decibel",
    )
    ctl._symbol_locks, ctl._positions_dict_lock = {}, asyncio.Lock()
    ctl._active_positions = ActivePositionMap()
    ctl.trading_checkpoint = owner, evidence
    ctl._try_native_exit_before_quarantine = AsyncMock(return_value=False)
    ctl._reconcile_native_position_exit = AsyncMock()
    pos = LivePosition(
        symbol=SYMBOL,
        direction=SignalDirection.LONG,
        status="OPEN",
        mode="live",
        entry_price=47025.0,
        managed_native_entry_price="47025",
        initial_quantity=float(OLD_QTY),
        remaining_quantity=float(OLD_QTY),
        market_type=MARKET,
        entry_time=1798048265,
        current_sl_price=46319,
        current_sl_order_id=STOP,
        is_sl_algo_order=True,
        entry_client_order_id="x-entry",
        strategy="fixture",
    )
    ctl._active_position_set(pos)

    async def verify(_symbol, _ref, _algo, qty_and_avg):
        if repair and qty_and_avg == (NEW_QTY, NEW_AVG):
            return Decimal("46319")
        raise TradingWriteBlocked("old stop snapshot")

    async def already_repaired(*_args, **_kwargs):
        pos.remaining_quantity = float(NEW_QTY)
        pos.managed_native_entry_price = str(NEW_AVG)
        return False  # Nothing more to recover after a concurrent signed resize.

    executor = SimpleNamespace(
        evidence=evidence, signed_stop_price=AsyncMock(side_effect=verify)
    )
    ctl._executor_for_market_type = lambda *_args, **_kwargs: executor
    ctl._recover_native_entries = AsyncMock(side_effect=already_repaired)
    await ctl._check_and_close_positions_without_sl()
    assert executor.signed_stop_price.await_args_list[-1].args[-1] == (NEW_QTY, NEW_AVG)
    assert owner.quarantine.await_count == (0 if repair else 1)
    assert owner.is_quarantined.await_count == (0 if repair else 1)
    assert ctl._reconcile_native_position_exit.await_count == (0 if repair else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("valid", [True, False])
async def test_native_conditional_cancel_accepts_gateways_exact_testnet_proof_not_absence(
    valid,
):
    evidence = object.__new__(NativeOrderEvidence)
    evidence.network = network_for("decibel_testnet")
    evidence.cancel_is_terminal = AsyncMock(
        return_value=False
    )  # No ordinary indexer row.
    ex = OwnedExecutor(SimpleNamespace(), SimpleNamespace(), evidence)
    ex.cancel_order = AsyncMock(
        return_value={
            "symbol": "BTCUSDT",
            "orderId": STOP,
            "isAlgo": True,
            "reduceOnly": True,
            "status": "CANCELED",
            "chainVersion": VERSION,
            "txHash": TX,
            "nativeCancellationProof": "aptos_pre_post" if valid else None,
        }
    )
    if valid:
        await ex._cancel_for_replacement(SYMBOL, STOP, None, True)
        evidence.cancel_is_terminal.assert_not_awaited()
    else:
        with pytest.raises(TradingWriteBlocked, match="no terminal evidence"):
            await ex._cancel_for_replacement(SYMBOL, STOP, None, True)
        assert evidence.cancel_is_terminal.await_count == 3
