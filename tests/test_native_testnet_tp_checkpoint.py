"""Exact Testnet TP checkpoint regression from an Open RISEx DCA position."""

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
from bot_module.exchanges.native.execution import _report
from bot_module.exchanges.native.order_evidence import NativeOrderEvidence
from bot_module.exchanges.native.ownership_bridge import (
    OwnershipJournalBridge,
    account_scope,
)
from bot_module.trading_ownership import (
    OwnedExecutor,
    TradingOwnership,
    _read_terminal_take_profit,
    checkpoint_matches,
    now,
)


SYMBOL, MARKET = "BTCUSDT", "futures_usdtm"
ENTRY = "x-entry-cf44050edfd8d1b5d4e6f7a4"
TP, STOP, FIRST, SECOND = "exact-tp", "exact-stop", "first-so", "second-so"
AMOUNT = Decimal(".028918")
AVERAGE = Decimal("46110.459589183207690711")
TARGET = 46248.75958918321
BOUND = Decimal("46248.8")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "variant",
    [
        "valid",
        "legacy",
        "genuine_mismatch",
        "ack_mismatch",
        "final_fallback",
        "decibel",
    ],
)
async def test_native_live_tp_ack_checkpoint_and_quarantine_with_dca(variant):
    decibel = variant == "decibel"
    venue = "decibel" if decibel else "risex"
    network = network_for(venue + "_testnet")
    account = "0x" + "aa" * (32 if decibel else 20)
    scope = account_scope(network, account)
    tick, lot = (
        (Decimal("1"), Decimal(".00001"))
        if decibel
        else (Decimal(".1"), Decimal(".000001"))
    )
    native_id = "0x" + "bb" * 32 if decibel else "1"
    m = Market(native_id, "BTC-USDC", "BTC", tick, lot, lot, "active", "crypto")
    catalog = SimpleNamespace(resolve=lambda _: m)
    public = SimpleNamespace(
        exchange_id=venue, sandbox=True, catalog=AsyncMock(return_value=catalog)
    )
    orders = {}
    amount = Decimal(".02942") if decibel else AMOUNT
    average = Decimal("46674") if decibel else AVERAGE
    target = 46814.0 if decibel else TARGET
    bound = Decimal("46814") if decibel else BOUND
    stop_price = "45974" if decibel else "45418.9"
    first = (".03824", "46487") if decibel else (".037593", "45926")
    second = (".04971", "46244") if decibel else (".048871", "45686.2")

    def row(oid, side, qty, limit, reduce, *, algo=False):
        return {
            "symbol": SYMBOL,
            "orderId": oid,
            "side": side,
            "origQty": qty,
            "executedQty": "0",
            "price": limit,
            "isAlgo": algo,
            "reduceOnly": reduce,
            "type": "STOP_MARKET" if algo else "LIMIT",
            "status": "NEW",
        }

    orders[FIRST] = row(FIRST, "BUY", *first, False)
    orders[SECOND] = row(SECOND, "BUY", *second, False)
    orders[STOP] = {
        **row(STOP, "SELL", str(amount), "0", True, algo=True),
        "triggerPrice": stop_price,
        "conditionArmed": True,
    }

    async def scoped_orders(_symbol=None):
        # RISEx open rows expose remaining steps, the adapter separately reads
        # the exact immutable limit order to establish its original size.
        regular = [r for r in orders.values() if not r["isAlgo"]]
        return (
            regular
            if decibel
            else [{**r, "remainingQty": r["origQty"], "origQty": None} for r in regular]
        )

    accounts = SimpleNamespace(
        network=network,
        account=account,
        public=public,
        verify_binding=AsyncMock(),
        positions=AsyncMock(
            return_value=[
                {
                    "symbol": SYMBOL,
                    "positionAmt": str(amount),
                    "positionSide": "BOTH",
                    "entryPrice": str(average),
                }
            ]
        ),
        open_orders=AsyncMock(side_effect=scoped_orders),
        conditional_orders=AsyncMock(side_effect=lambda *_: [orders[STOP]]),
        order=AsyncMock(side_effect=lambda _, ref: orders.get(ref)),
    )
    journal = OwnershipJournalBridge(network, account)
    identities = (network.venue, network.name, str(network.chain_id), account)

    async def send_limit(intent):
        await journal.reserve_once((*identities, intent.durable_id), ())
        assert intent.reduce_only and not intent.buy and intent.tif == "GTC"
        assert (intent.quantity, intent.price_bound) == (amount, bound)
        orders[TP] = row(TP, "SELL", str(amount), str(bound), True)
        answer = _report(
            intent,
            TP,
            status="NEW",
            requested=amount,
            filled=Decimal(0),
            price=bound if variant != "ack_mismatch" else Decimal("46249.8"),
            tx_hash="test-only",
        )
        await journal.record_confirmation((*identities, intent.durable_id), answer)
        return answer

    canceled = []

    async def cancel_known(active):
        oid = active["orderId"]
        assert (
            active["reduceOnly"] is False
        )  # TP and SL must remain protecting the real position.
        await journal.reserve_once((*identities, "cancel", oid), ())
        assert oid in (FIRST, SECOND)
        orders.pop(oid)
        canceled.append(oid)
        return {"status": "CANCELED", "symbol": SYMBOL, "orderId": oid}

    send = AsyncMock(side_effect=send_limit)
    adapter = NativePerpAdapter(
        accounts, place_protected=send, cancel_protected=cancel_known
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
        owner = TradingOwnership(1, 73, "hub", sessions=sessions, account_scope=scope)
        owner.generation = 4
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
                    id=73,
                    user_id=1,
                    name="test",
                    exchange=venue + "_testnet",
                    encrypted_api_key="test",
                    encrypted_api_secret="test",
                    key_prefix="test",
                    is_active=True,
                    status="valid",
                )
            )
            db.add(
                models.TradingAccountOwner(
                    api_key_id=73,
                    user_id=1,
                    account_scope=scope,
                    worker="hub",
                    generation=4,
                    token=owner.token,
                    state="active",
                    updated_at=now(),
                )
            )

        executor = OwnedExecutor(adapter, owner, evidence)
        ctl = object.__new__(TradingController)
        ctl.loop = asyncio.get_running_loop()
        ctl.trade_logger = Mock()
        ctl.telegram_notifier = None
        ctl.api_key_id = 73
        ctl._symbol_locks = {}
        ctl._positions_dict_lock = asyncio.Lock()
        ctl._active_positions = ActivePositionMap()
        ctl._executor_for_market_type = lambda *_args, **_kwargs: executor
        ctl._get_executor_for_symbol = AsyncMock(return_value=executor)
        ctl._get_market_info = AsyncMock(return_value=float(tick))
        ctl._position_has_exchange_spot_sl_lock = Mock(return_value=False)
        ctl._streamless_poll_once = AsyncMock()
        ctl._recover_native_entries = AsyncMock(return_value=False)
        ctl._try_native_exit_before_quarantine = AsyncMock(return_value=False)
        ctl._reconcile_native_position_exit = AsyncMock()
        ctl.trading_checkpoint = owner, evidence
        ctl.sl_placement_grace_period = 20
        pos = LivePosition(
            symbol=SYMBOL,
            direction=SignalDirection.LONG,
            status="OPEN",
            entry_price=float(average),
            initial_quantity=float(amount),
            remaining_quantity=float(amount),
            entry_time=1798041969,
            strategy="VisualBuilderStrategy",
            api_key_id=73,
            market_type=MARKET,
            managed_native_entry_price=str(average),
            current_sl_price=float(stop_price),
            current_sl_order_id=STOP,
            is_sl_algo_order=True,
            entry_client_order_id=ENTRY,
            partial_tp_orders=[]
            if variant == "final_fallback"
            else [
                PartialTpOrderInfo(
                    target, 1.0, float(amount), status="PENDING_PLACEMENT"
                ),
            ],
            dca_orders=[
                DcaOrderInfo(float(first[1]), float(first[0]), order_id=FIRST),
                DcaOrderInfo(float(second[1]), float(second[0]), order_id=SECOND),
            ],
            dca_order_ids=[FIRST, SECOND],
        )
        ctl._active_position_set(pos)

        async def capture():
            return {"active_positions": {f"{MARKET}:{SYMBOL}": pos.to_dict()}}

        async def durable_checkpoint():
            await owner.save_checkpoint(await capture(), now())

        ctl._capture_runtime_state = capture
        ctl._save_runtime_state = AsyncMock(side_effect=durable_checkpoint)
        await ctl._place_partial_tp(
            pos, target, float(amount), 1.0, None if variant == "final_fallback" else 0
        )
        send.assert_awaited_once()
        if variant == "ack_mismatch":
            assert not pos.partial_tp_orders[0].order_id
            assert pos.partial_tp_orders[0].native_limit_price is None
            ctl._save_runtime_state.assert_not_awaited()
            await ctl._place_partial_tp(pos, target, float(amount), 1.0, 0)
            send.assert_awaited_once()  # Unknown verified-side outcome: no duplicate wire send.
            return

        tp = pos.partial_tp_orders[0]
        assert tp.target_price == target and tp.order_id == TP
        assert Decimal(tp.native_limit_price) == bound
        assert Decimal(tp.native_orig_quantity) == amount
        ctl._save_runtime_state.assert_awaited_once()
        saved = await owner.load_checkpoint()
        restored = LivePosition.from_dict(
            next(iter(saved["active_positions"].values()))
        )
        assert restored.partial_tp_orders[0].target_price == target
        assert restored.partial_tp_orders[0].native_limit_price == tp.native_limit_price

        if variant == "legacy":
            tp.native_limit_price = tp.native_orig_quantity = (
                None  # Replay old serialized data.
            )
        if variant == "genuine_mismatch":
            orders[TP]["price"] = "46248.9"
        unchanged = variant in {"valid", "final_fallback", "decibel"}
        observed = await evidence.obligations()
        assert checkpoint_matches(await capture(), *observed) is unchanged
        await ctl._reconcile_positions_with_exchange()
        assert await owner.is_quarantined() is not unchanged
        assert set(canceled) == (set() if unchanged else {FIRST, SECOND})
        assert TP in orders and STOP in orders
        if unchanged:
            # The same snapshot must pass the real worker's startup gate.
            async with sessions.begin() as db:
                owner_row = await db.get(models.TradingAccountOwner, 73)
                owner_row.state = "starting"
            await owner.start(evidence)
            assert not await owner.is_quarantined()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("wrong", [None, "price", "quantity", "side"])
async def test_terminal_native_tp_keeps_exact_wire_terms(wrong):
    tp = PartialTpOrderInfo(
        TARGET,
        1.0,
        float(AMOUNT),
        order_id=TP,
        native_limit_price=str(BOUND),
        native_orig_quantity=str(AMOUNT),
    ).to_dict()
    event = {
        "e": "ORDER_TRADE_UPDATE",
        "o": {
            "i": TP,
            "s": SYMBOL,
            "S": "SELL",
            "X": "FILLED",
            "ot": "LIMIT",
            "R": True,
            "q": str(AMOUNT),
            "z": str(AMOUNT),
            "p": str(BOUND),
        },
    }
    if wrong:
        field, value = {
            "price": ("p", "46248.9"),
            "quantity": ("q", ".028919"),
            "side": ("R", False),
        }[wrong]
        event["o"][field] = value
    ex = SimpleNamespace(fetch_order_event=AsyncMock(return_value=event))
    if wrong:
        from bot_module.trading_ownership import TradingWriteBlocked

        with pytest.raises(TradingWriteBlocked):
            await _read_terminal_take_profit(ex, SYMBOL, TP, "SELL", tp)
    else:
        assert await _read_terminal_take_profit(ex, SYMBOL, TP, "SELL", tp) == (
            AMOUNT,
            "FILLED",
        )
