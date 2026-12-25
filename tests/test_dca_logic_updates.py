import pytest
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from bot_module.controller import TradingController, LivePosition, PartialTpOrderInfo
from bot_module.strategy import SignalDirection


@pytest.fixture
def base_position():
    return LivePosition(
        symbol="BTCUSDT",
        direction=SignalDirection.LONG,
        status="OPEN",
        mode="live",
        market_type="futures_usdtm",
        entry_price=10000.0,
        initial_quantity=1.0,
        remaining_quantity=1.0,
        number_of_entries=1,
        initial_take_profit=11000.0,
        current_sl_price=9000.0,
        entry_time=time.time(),
        strategy="TestStrategy",
        partial_tp_orders=[
            PartialTpOrderInfo(
                target_price=10500.0,
                orig_fraction=0.5,
                quantity=0.5,
                status="PENDING",
                order_id=1,
            ),
            PartialTpOrderInfo(
                target_price=11000.0,
                orig_fraction=0.5,
                quantity=0.5,
                status="PENDING",
                order_id=2,
            ),
        ],
    )


@pytest.fixture
def mock_controller():
    # Execute the real controller's replace path with only exchange I/O and
    # logging substituted. No MagicMock controller (or auto-generated native
    # execution flags) and no database/venue calls.
    controller = object.__new__(TradingController)
    controller._active_positions = {}
    controller.trading_checkpoint = None
    controller._get_market_info = AsyncMock(return_value={"stepSize": "0.01"})
    executor = SimpleNamespace(
        cancel_order=AsyncMock(return_value={"status": "CANCELED"})
    )
    controller._get_executor_for_symbol = AsyncMock(return_value=executor)
    controller._executor_for_market_type = lambda *_args, **_kwargs: executor
    controller.trade_logger = SimpleNamespace(log_event=Mock())

    async def acknowledge_tp(**kwargs):
        pos = kwargs["position_obj_ref"]
        index = kwargs["ptp_internal_idx"]
        pos.partial_tp_orders[index].order_id = 100 + index

    controller._place_partial_tp = AsyncMock(side_effect=acknowledge_tp)

    lock = asyncio.Lock()
    controller._get_lock_for_position = lambda *_: lock
    controller._active_position_get = lambda symbol, market_type: (
        controller._active_positions.get(symbol)
    )

    return controller


@pytest.mark.asyncio
async def test_replace_take_profit_with_partial_targets(mock_controller, base_position):
    from unittest.mock import call

    # Setup
    mock_controller._active_positions["BTCUSDT"] = base_position

    # New partial targets: 30% at 10200, 70% at 10800
    new_partial_targets = [(10200.0, 0.3, False), (10800.0, 0.7, False)]

    # Execute
    success = await mock_controller._replace_take_profit(
        symbol="BTCUSDT", new_tp_price=10800.0, partial_targets=new_partial_targets
    )

    # Assert
    assert success is True
    assert len(base_position.partial_tp_orders) == 2
    mock_controller._get_executor_for_symbol.return_value.cancel_order.assert_has_awaits(
        [call(symbol="BTCUSDT", orderId=i, origClientOrderId=None) for i in (1, 2)],
        any_order=True,
    )
    assert (
        mock_controller._get_executor_for_symbol.return_value.cancel_order.await_count
        == 2
    )
    assert mock_controller._place_partial_tp.await_count == 2
    assert [tp.order_id for tp in base_position.partial_tp_orders] == [100, 101]

    # Check that new partial orders were created with correct fractions and prices
    assert base_position.partial_tp_orders[0].target_price == 10200.0
    assert base_position.partial_tp_orders[0].orig_fraction == 0.3
    assert base_position.partial_tp_orders[0].quantity == pytest.approx(
        0.3
    )  # 1.0 total qty * 0.3

    assert base_position.partial_tp_orders[1].target_price == 10800.0
    assert base_position.partial_tp_orders[1].orig_fraction == 0.7
    assert base_position.partial_tp_orders[1].quantity == pytest.approx(0.7)
    assert sum(tp.quantity for tp in base_position.partial_tp_orders) == pytest.approx(
        1.0
    )


@pytest.mark.asyncio
async def test_replace_take_profit_without_partial_targets(
    mock_controller, base_position
):
    # Setup
    mock_controller._active_positions["BTCUSDT"] = base_position

    # Execute without partial targets (fallback logic)
    success = await mock_controller._replace_take_profit(
        symbol="BTCUSDT", new_tp_price=10800.0
    )

    # Assert
    assert success is True
    assert len(base_position.partial_tp_orders) == 1
    assert (
        mock_controller._get_executor_for_symbol.return_value.cancel_order.await_count
        == 2
    )
    mock_controller._place_partial_tp.assert_awaited_once_with(
        position_obj_ref=base_position,
        target_price=10800.0,
        quantity_to_close=1.0,
        orig_fraction=1.0,
        ptp_internal_idx=0,
    )
    assert base_position.partial_tp_orders[0].order_id == 100

    # Check that a single order was created for 100% of the quantity
    assert base_position.partial_tp_orders[0].target_price == 10800.0
    assert base_position.partial_tp_orders[0].orig_fraction == 1.0
    assert base_position.partial_tp_orders[0].quantity == 1.0
