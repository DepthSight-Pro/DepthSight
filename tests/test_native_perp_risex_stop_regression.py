"""RISEx native lifecycle regression tests using synthetic venue receipts only."""

import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot_module.controller import LivePosition, SignalDirection, TradingController
from bot_module.exchanges.native.order_evidence import NativeOrderEvidence
from bot_module.trading_ownership import TradingOwnership, TradingWriteBlocked


SYMBOL = "BTCUSDT"
MARKET = "futures_usdtm"
ENTRY = "x-entry-2013f3ea83d9c89cc54b5f78"
EXIT = "0x000000000003e25e0000000003c003440000000000000183"
REASON = "EMERGENCY_NO_SL_DETECTED_FOR_" + ENTRY


def make_controller(executor):
    ctl = object.__new__(TradingController)
    ctl.loop = asyncio.get_running_loop()
    ctl.trade_logger = Mock()
    ctl._is_sibling_order = lambda *_: False
    ctl._executor_for_market_type = lambda *_args, **_kwargs: executor
    ctl._symbol_locks = {}
    pos = LivePosition(
        symbol=SYMBOL,
        direction=SignalDirection.LONG,
        status="OPEN",
        entry_price=46745.949617785256,
        initial_quantity=0.028518,
        remaining_quantity=0.028518,
        entry_time=1798004117,
        strategy="VisualBuilderStrategy",
        initial_stop_loss=46050,
        current_sl_price=46044.6,
        entry_client_order_id=ENTRY,
        entry_order_id="entry-order-id",
    )
    ctl._active_position_get = lambda *_: pos
    return ctl, pos


def ladder_executor(acks):
    return SimpleNamespace(
        exchange_id="risex",
        evidence=object.__new__(NativeOrderEvidence),
        signed_stop_price=AsyncMock(return_value=Decimal("46044.6")),
        durable_order_ids=True,
        ladder_order_id=lambda entry, family, level: f"{entry}-{family}-{level}",
        get_ticker_price=AsyncMock(return_value={"price": 46784}),
        check_entry_protection=AsyncMock(),
        place_order=AsyncMock(side_effect=acks),
    )


def init_ladder(ctl, pos):
    pos.dca_grid_init_in_progress = True
    ctl._get_market_info = AsyncMock(
        side_effect=lambda _, key, **kw: {
            "lot_params": {"stepSize": 0.000001},
            "tick_size": 0.1,
            "min_notional": 0.001,
        }[key]
    )
    ctl.rm = SimpleNamespace(_adjust_and_round_quantity=lambda qty, *_: qty)
    return {
        "max_safety_orders": 2,
        "step_type": "percentage",
        "step_value": 0.4,
        "step_multiplier": 1.3,
        "volume_multiplier": 1.3,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("second_blocked", [False, True])
@pytest.mark.parametrize("exchange", ["risex", "decibel"])
async def test_native_dca_waits_for_stop_and_keeps_accepted_legs(
    second_blocked, exchange
):
    acks = [
        {"orderId": "first", "origQty": ".037073", "price": "46558.9", "status": "NEW"},
        TradingWriteBlocked("Trading quarantine allows protection only")
        if second_blocked
        else {
            "orderId": "second",
            "origQty": ".048195",
            "price": "46315.8",
            "status": "NEW",
        },
    ]
    executor = ladder_executor(acks)
    executor.exchange_id = exchange
    controller, pos = make_controller(executor)
    params = init_ladder(controller, pos)
    stop = controller.loop.create_future()
    init = controller.loop.create_task(
        controller._initialize_native_dca_after_stop(pos, params, {}, stop)
    )
    await asyncio.sleep(0)
    executor.place_order.assert_not_awaited()
    pos.current_sl_order_id = "armed-stop"
    stop.set_result(True)
    await init
    assert not pos.dca_grid_init_in_progress
    assert executor.place_order.await_count == 2
    assert pos.dca_order_ids == (["first"] if second_blocked else ["first", "second"])
    assert (pos.dca_orders[0].quantity, pos.dca_orders[0].target_price) == (
        0.037073,
        46558.9,
    )


@pytest.mark.asyncio
async def test_risex_failed_stop_cannot_increase_exposure():
    executor = ladder_executor([])
    controller, pos = make_controller(executor)
    params = init_ladder(controller, pos)
    stop = controller.loop.create_future()
    stop.set_result(False)
    await controller._initialize_native_dca_after_stop(pos, params, {}, stop)
    assert not pos.dca_grid_init_in_progress
    await controller._execute_grid_ladder(
        pos,
        {"levels": 2, "upper_bound": 46600, "lower_bound": 46400},
    )
    executor.place_order.assert_not_awaited()


def websocket_order(ref, side, reduce):
    return {
        "e": "ORDER_TRADE_UPDATE",
        "o": {
            "s": SYMBOL,
            "i": ref,
            "c": "17814335090308311970",
            "x": "TRADE",
            "X": "FILLED",
            "S": side,
            "o": "LIMIT",
            "R": reduce,
            "q": ".028518",
            "z": ".028518",
            "ap": "46752.35038221",
        },
    }


@pytest.mark.asyncio
async def test_risex_emergency_close_survives_websocket_fill_before_ack():
    evidence = object.__new__(NativeOrderEvidence)
    evidence.account_scope = AsyncMock(return_value="risex-test-scope")
    owner = SimpleNamespace(account_scope="risex-test-scope", quarantine=AsyncMock())
    executor = SimpleNamespace(
        exchange_id="risex",
        evidence=evidence,
        ladder_order_id=lambda *_: "x-close-ours",
        fetch_order_event=AsyncMock(
            side_effect=[
                websocket_order("entry-order-id", "BUY", False),
                websocket_order(EXIT, "SELL", True),
            ]
        ),
        managed_exit_trades=AsyncMock(
            return_value=[
                {
                    "id": "matching-fill",
                    "side": "sell",
                    "timestamp": 1798004154000,
                    "amount": ".028518",
                    "price": "46752.35038221",
                    "fee": {"cost": ".01", "currency": "USDC"},
                }
            ]
        ),
    )
    ctl, pos = make_controller(executor)
    ctl.trading_checkpoint = owner, evidence
    ctl._save_runtime_state = AsyncMock()
    ctl._handle_final_exit = AsyncMock()
    sent = False

    async def snapshots():
        return (
            ({}, {})
            if sent
            else ({SYMBOL: (Decimal(".028518"), Decimal("46745.9"))}, {})
        )

    async def submit(*args, **kw):
        nonlocal sent
        assert args == (SYMBOL, "SELL", "MARKET")
        assert kw["reduceOnly"] is True
        sent = True
        await ctl._handle_order_update(websocket_order(EXIT, "SELL", True))
        await asyncio.sleep(0)  # WS handler has run, but no HTTP ACK yet.
        ctl._handle_final_exit.assert_not_awaited()
        return {"orderId": EXIT}

    evidence.obligations = snapshots
    executor.place_order = AsyncMock(side_effect=submit)
    await ctl.close_position(SYMBOL, REASON, MARKET)
    executor.place_order.assert_awaited_once()
    ctl._handle_final_exit.assert_awaited_once()
    assert ctl._handle_final_exit.await_args.args[:2] == (SYMBOL, REASON)
    assert ctl._handle_final_exit.await_args.args[5] == EXIT
    assert (
        ctl._handle_final_exit.await_args.kwargs["price_source"]
        == "native_execution_history"
    )
    pos.managed_native_entry_price = "46745.949617785258433270"
    restored = LivePosition.from_dict(pos.to_dict())
    assert restored.exit_reason == REASON
    assert restored.managed_native_close_order_id == EXIT
    assert restored.managed_native_entry_price == pos.managed_native_entry_price
    owner.quarantine.assert_not_awaited()


@pytest.mark.asyncio
async def test_risex_confirmed_entry_keeps_exact_venue_price_for_protection():
    average = "46745.949617785258433270"
    order = websocket_order("entry-order-id", "BUY", False)
    order["o"]["ap"] = average
    executor = SimpleNamespace(
        exchange_id="risex",
        fetch_order_event=AsyncMock(return_value=order),
    )
    ctl, pos = make_controller(executor)
    pos.status = "PENDING_ENTRY"
    ctl._notify_confirmed_native_entry = AsyncMock()

    async def handle_entry(*args, **kwargs):
        assert pos.managed_native_entry_price == average
        assert args[3] == float(average)
        assert args[4] == 0.028518
        pos.status = "OPEN"

    ctl._handle_entry_fill = AsyncMock(side_effect=handle_entry)
    assert await ctl._confirm_native_entry(
        executor, SYMBOL, pos.entry_order_id, ENTRY, MARKET
    )
    await asyncio.sleep(0)
    ctl._handle_entry_fill.assert_awaited_once()
    assert LivePosition.from_dict(pos.to_dict()).managed_native_entry_price == average


@pytest.mark.asyncio
@pytest.mark.parametrize("exchange", ["risex", "decibel"])
@pytest.mark.parametrize("acknowledged", [True, False])
async def test_native_slippage_close_uses_actual_quantity_never_an_unverified_entry(
    exchange, acknowledged
):
    evidence = object.__new__(NativeOrderEvidence)
    evidence.account_scope = AsyncMock(return_value="native-test-scope")
    owner = TradingOwnership(1, 2, "hub", account_scope="native-test-scope")
    owner.quarantine = AsyncMock()
    actual_qty = Decimal(".028995")
    fill_price = Decimal("46057.262614243835143990")
    exit_price = "46052.9"
    entry = websocket_order("entry-order-id", "BUY", False)
    entry["o"].update(z=str(actual_qty), q=str(actual_qty), ap=str(fill_price))
    terminal = websocket_order(EXIT, "SELL", True)
    terminal["o"].update(z=str(actual_qty), q=str(actual_qty), ap=exit_price)
    executor = SimpleNamespace(
        exchange_id=exchange,
        evidence=evidence,
        ladder_order_id=lambda *_: "x-close-ours",
        fetch_order_event=AsyncMock(
            side_effect=lambda symbol, ref: (
                entry if ref == "entry-order-id" else terminal
            )
        ),
        managed_exit_trades=AsyncMock(
            return_value=[
                {
                    "id": "exact-close",
                    "side": "sell",
                    "timestamp": 1798004154000,
                    "amount": str(actual_qty),
                    "price": exit_price,
                    "fee": {"cost": ".01", "currency": "USDC"},
                }
            ]
        ),
    )
    ctl, pos = make_controller(executor)
    ctl._get_executor_for_symbol = AsyncMock(return_value=executor)
    ctl._notify_confirmed_native_entry = AsyncMock()
    ctl._save_runtime_state = AsyncMock()
    ctl.trading_checkpoint = owner, evidence
    ctl._active_positions = {}
    ctl._active_position_get = lambda *_: ctl._active_positions.get(SYMBOL)
    ctl._active_positions[SYMBOL] = pos
    ctl._handle_final_exit = AsyncMock(
        side_effect=lambda *_a, **_k: ctl._active_positions.pop(SYMBOL)
    )
    ctl._publish_state_to_redis = AsyncMock()
    pos.status = "PENDING_ENTRY"
    pos.initial_quantity = pos.remaining_quantity = 0.028995975885804787
    pos.entry_price, pos.initial_take_profit = 45965.7, 46103.6
    submitted = False

    async def inventory():
        if submitted and acknowledged:
            return {}, {}
        return {SYMBOL: (actual_qty, fill_price)}, {}

    async def submit(*args, **kwargs):
        nonlocal submitted
        assert args == (SYMBOL, "SELL", "MARKET")
        assert (kwargs["quantity"], kwargs["reduceOnly"]) == (str(actual_qty), True)
        assert owner._native_exit_checks == 1
        assert pos.status == "CLOSING"
        submitted = True
        if not acknowledged:
            raise TimeoutError("unknown IOC result")
        return {"orderId": EXIT}

    evidence.obligations = inventory
    executor.place_order = AsyncMock(side_effect=submit)
    assert await ctl._confirm_native_entry(
        executor, SYMBOL, "entry-order-id", ENTRY, MARKET
    )
    close = next(
        task
        for task in asyncio.all_tasks()
        if task.get_name() == f"CloseSlippageGuard_{SYMBOL}"
    )
    await close
    executor.place_order.assert_awaited_once()
    ctl._notify_confirmed_native_entry.assert_not_awaited()
    assert owner._native_exit_checks == 0
    if acknowledged:
        ctl._handle_final_exit.assert_awaited_once()
        assert ctl._handle_final_exit.await_args.args[1:3] == (
            "ENTRY_SLIPPAGE_GUARD",
            float(exit_price),
        )
        owner.quarantine.assert_not_awaited()
        assert not ctl._active_positions
    else:
        owner.quarantine.assert_awaited_once()
        ctl._handle_final_exit.assert_not_awaited()
        assert pos.status == "CLOSING"


@pytest.mark.asyncio
async def test_decibel_dca_holds_on_unproven_open_exposure_even_if_stop_id_known():
    executor = ladder_executor([])
    executor.exchange_id = "decibel"
    executor.signed_stop_price.side_effect = TradingWriteBlocked(
        "Cannot confirm managed position"
    )
    ctl, pos = make_controller(executor)
    pos.current_sl_order_id = "stale-stop"
    await ctl._execute_dca_grid(pos, init_ladder(ctl, pos), {})
    executor.signed_stop_price.assert_awaited_once()
    executor.place_order.assert_not_awaited()
    assert not pos.dca_grid_init_in_progress


@pytest.mark.asyncio
async def test_decibel_late_dca_ack_is_cancelled_not_transferred_to_replacement():
    executor = ladder_executor([])
    executor.exchange_id = "decibel"
    executor.contain_quarantine = AsyncMock(return_value=({}, {}))
    ctl, pos = make_controller(executor)
    owner = SimpleNamespace(quarantine=AsyncMock())
    ctl.trading_checkpoint = owner, executor.evidence
    pos.current_sl_order_id = "armed-stop"
    params = init_ladder(ctl, pos)
    got_first = asyncio.Event()
    allow_second = asyncio.Event()

    async def ack(**kwargs):
        if not got_first.is_set():
            got_first.set()
            return {
                "orderId": "first",
                "origQty": ".037073",
                "price": "46558.9",
                "status": "NEW",
            }
        assert pos.dca_order_ids == ["first"]
        await allow_second.wait()
        return {
            "orderId": "second",
            "origQty": ".048195",
            "price": "46315.8",
            "status": "NEW",
        }

    executor.place_order.side_effect = ack
    fut = asyncio.create_task(ctl._execute_dca_grid(pos, params, {}))
    await asyncio.wait_for(got_first.wait(), 1)
    # Allow the second request to be sent, then let the position close before its ack.
    for _ in range(5):
        if executor.place_order.await_count == 2:
            break
        await asyncio.sleep(0)
    assert executor.place_order.await_count == 2
    ctl._active_position_get = lambda *_: None
    allow_second.set()
    await fut
    executor.contain_quarantine.assert_awaited_once_with({(SYMBOL, False, "second")})
    owner.quarantine.assert_not_awaited()


@pytest.mark.asyncio
async def test_decibel_confirmed_entry_waits_for_protection_before_sending_its_ladder():
    executor = ladder_executor(
        [
            {
                "orderId": "first",
                "origQty": ".037073",
                "price": "46558.9",
                "status": "NEW",
            },
            {
                "orderId": "second",
                "origQty": ".048195",
                "price": "46315.8",
                "status": "NEW",
            },
        ]
    )
    executor.exchange_id = "decibel"
    executor.fetch_order_event = AsyncMock(
        return_value=websocket_order("entry-order-id", "BUY", False)
    )
    ctl, pos = make_controller(executor)
    ctl._get_executor_for_symbol = AsyncMock(return_value=executor)
    ctl._notify_confirmed_native_entry = AsyncMock()
    ctl._place_exchange_trailing_stop = AsyncMock()
    ctl._place_partial_tp = AsyncMock()
    ctl._publish_state_to_redis = AsyncMock()
    pos.status = "PENDING_ENTRY"
    pos.initial_take_profit = 46900
    pos.dca_management_params = init_ladder(ctl, pos)
    pos.dca_grid_init_in_progress = False
    placing, armed = asyncio.Event(), asyncio.Event()

    async def protect(position):
        placing.set()
        await armed.wait()
        position.current_sl_order_id = "armed-stop"
        return True

    ctl._place_stop_loss = AsyncMock(side_effect=protect)
    assert await ctl._confirm_native_entry(
        executor, SYMBOL, "entry-order-id", ENTRY, MARKET
    )
    await asyncio.wait_for(placing.wait(), 1)
    executor.place_order.assert_not_awaited()
    ladder = next(
        task
        for task in asyncio.all_tasks()
        if task.get_name() == f"ExecuteDCAGridInitOnEntry_{SYMBOL}"
    )
    armed.set()
    await ladder
    assert pos.dca_order_ids == ["first", "second"]
    assert executor.signed_stop_price.await_count == 2
