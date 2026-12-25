import pytest
import asyncio
from unittest.mock import MagicMock, AsyncMock, patch
from bot_module.controller import TradingController, LivePosition, PartialTpOrderInfo
from bot_module.strategy import SignalDirection


@pytest.fixture
def mock_deps():
    consumer = AsyncMock()
    executor = AsyncMock()
    executor.market_type = "futures_usdtm"
    executor.cancel_order = AsyncMock(return_value={"status": "CANCELED"})
    executor.cancel_all_open_orders = AsyncMock(return_value={"status": "OK"})
    risk_manager = AsyncMock()
    risk_manager._adjust_and_round_quantity = MagicMock(
        side_effect=lambda q, symbol, price, lot_params, min_notional: round(q, 6)
    )
    trade_logger = MagicMock()
    telegram_notifier = MagicMock()
    return {
        "consumer": consumer,
        "executor": executor,
        "risk_manager": risk_manager,
        "trade_logger": trade_logger,
        "telegram_notifier": telegram_notifier,
    }


@pytest.fixture
async def controller(mock_deps):
    with patch("bot_module.controller.get_strategy_instance", return_value=MagicMock()):
        ctrl = TradingController(
            loop=asyncio.get_running_loop(),
            data_consumer=lambda **kwargs: mock_deps["consumer"],
            live_executor=mock_deps["executor"],
            paper_executor=MagicMock(),
            risk_manager=mock_deps["risk_manager"],
            user_id=1,
            telegram_notifier=mock_deps["telegram_notifier"],
        )
        ctrl.trade_logger = mock_deps["trade_logger"]

        async def mock_gmi(symbol, key, **kwargs):
            if key == "tick_size":
                return 0.01
            if key == "lot_params":
                return {"stepSize": 0.001}
            if key == "min_notional":
                return 5.0
            return None

        ctrl._get_market_info = AsyncMock(side_effect=mock_gmi)
        return ctrl


@pytest.mark.asyncio
async def test_partial_sl_fill_triggers_emergency_close(controller, mock_deps):
    """Verify that a partial SL fill detects remainder and triggers emergency close with alert."""
    symbol = "ETHUSDT"
    pos = LivePosition(
        symbol=symbol,
        direction=SignalDirection.LONG,
        entry_price=2500.0,
        initial_quantity=0.017,
        remaining_quantity=0.017,
        entry_time=123.0,
        strategy="Test",
        status="OPEN",
        current_sl_order_id=555,
        current_sl_client_order_id="x-sl-test-123",
        current_sl_price=2480.0,
        mode="live",
        market_type="futures_usdtm",
    )
    controller._active_positions[symbol] = pos

    controller.close_position = AsyncMock()
    controller._handle_final_exit = AsyncMock()

    order_update_event = {
        "e": "ORDER_TRADE_UPDATE",
        "o": {
            "s": symbol,
            "i": 555,
            "c": "x-sl-test-123",
            "X": "FILLED",
            "x": "TRADE",
            "z": "0.011",  # Partial: 0.011 < 0.017!
            "q": "0.011",
            "ap": "2480.0",
            "L": "2480.0",
            "l": "0.011",
            "n": "0.01",
            "N": "USDT",
            "S": "SELL",
            "ot": "STOP_MARKET",
            "rp": "-0.22",
        },
    }

    await controller._handle_order_update(order_update_event)
    await asyncio.sleep(0.05)

    # Remainder should be 0.006
    assert pos.remaining_quantity == pytest.approx(0.006)
    # Emergency close should have been called for remainder
    controller.close_position.assert_called_once_with(
        symbol, reason="SL_PARTIAL_REMAINDER", market_type="futures_usdtm"
    )
    # _handle_final_exit should NOT have been called yet
    controller._handle_final_exit.assert_not_called()
    # Telegram alert should have been sent
    assert mock_deps["telegram_notifier"].bot_error.called
    assert (
        "PARTIAL SL DETECTED"
        in mock_deps["telegram_notifier"].bot_error.call_args[0][0]
    )
    # Trade logger event logged
    events = [
        call.kwargs.get("event_type")
        for call in mock_deps["trade_logger"].log_event.call_args_list
    ]
    assert "SL_PARTIAL_FILL_DETECTED" in events


@pytest.mark.asyncio
@pytest.mark.parametrize("resting", [False, True])
async def test_managed_stop_keeps_inflight_or_confirmed_reference(
    controller, mock_deps, resting
):
    controller.trading_canary = object()
    position = LivePosition(
        symbol="ETHUSDT",
        direction=SignalDirection.LONG,
        entry_price=2500.0,
        initial_quantity=0.017,
        remaining_quantity=0.017,
        entry_time=123.0,
        strategy="Test",
        status="OPEN",
        sl_placement_initiated=not resting,
        current_sl_order_id="555" if resting else None,
        current_sl_price=2480.0,
        mode="live",
        market_type="futures_usdtm",
    )
    controller._active_position_set(position)
    assert await controller._place_stop_loss(position)
    mock_deps["executor"].place_order.assert_not_awaited()
    assert position.sl_placement_initiated is not resting
    assert position.current_sl_order_id == ("555" if resting else None)


@pytest.mark.asyncio
@pytest.mark.parametrize("confirmed", [True, False])
async def test_managed_stop_replacement_never_cancels_confirmed_protection(
    controller, mock_deps, confirmed
):
    from decimal import Decimal

    owner = AsyncMock()
    executor = mock_deps["executor"]
    executor.signed_stop_price = AsyncMock(return_value=Decimal("2480"))
    if not confirmed:
        executor.signed_stop_price.side_effect = TimeoutError()
    controller.trading_checkpoint = (owner, None)
    controller._get_executor_for_symbol = AsyncMock(return_value=executor)

    controller._place_stop_loss = AsyncMock(side_effect=TimeoutError)
    position = LivePosition(
        symbol="ETHUSDT",
        direction=SignalDirection.LONG,
        entry_price=2500.0,
        initial_quantity=0.017,
        remaining_quantity=0.017,
        entry_time=123.0,
        strategy="Test",
        status="OPEN",
        current_sl_order_id="stop",
        current_sl_client_order_id="client",
        current_sl_price=2480,
        mode="live",
        market_type="futures_usdtm",
        is_sl_algo_order=True,
    )
    controller._active_position_set(position)
    assert not await controller._replace_stop_loss("ETHUSDT", 2490, "futures_usdtm")
    executor.signed_stop_price.assert_awaited_once_with(
        "ETHUSDT", "stop", True, (Decimal("0.017"), Decimal("2500.0"))
    )
    executor.cancel_order.assert_not_awaited()
    controller._place_stop_loss.assert_not_awaited()
    assert owner.quarantine.await_count == (0 if confirmed else 1)
    assert position.current_sl_order_id == "stop" and position.current_sl_price == 2480


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", [None, "place", "unconfirmed", "missing", "changed", "cancel"]
)
async def test_binance_stop_replacement_keeps_old_until_signed_confirmation(failure):
    from decimal import Decimal as D
    from ccxt.base.errors import OrderNotFound
    from bot_module.trading_ownership import (
        BinanceCheckpointExchange,
        OwnedExecutor,
        TradingWriteBlocked,
    )

    symbol = "ETHUSDT"
    old_key, new_key = (symbol, True, "1"), (symbol, True, "2")
    amount, entry, old_price, new_price = D("0.017"), D("2500"), D("2480"), D("2490")
    raw = MagicMock(exchange_id="binance", market_type="futures_usdtm", sandbox=True)
    owner = AsyncMock(account_scope="demo")
    evidence = BinanceCheckpointExchange(raw, sandbox=True)
    executor = OwnedExecutor(raw, owner, evidence)
    client_id = executor.ladder_order_id("1", "sl", str(new_price.normalize()))
    positions = {symbol: (amount, entry)}
    old = ("SELL", True, False, "STOP_MARKET", amount, old_price, D(0), D(0))
    new = ("SELL", True, False, "STOP_MARKET", amount, new_price, D(0), D(0))
    snapshot = {old_key: old}
    calls = []

    async def obligations():
        calls.append(("obligations", set(snapshot)))
        return dict(positions), dict(snapshot)

    async def query(path, params):
        calls.append(("signed", params["algoId"]))
        ref = params["algoId"]
        if ref == "2" and (
            failure == "missing"
            or (failure is None and calls.count(("signed", "2")) == 1)
        ):
            raise OrderNotFound("Order does not exist.")
        return {
            "algoId": ref,
            "symbol": symbol,
            "workingType": "MARK_PRICE",
            "priceProtect": True,
            "clientAlgoId": client_id if ref == "2" else "original",
            "algoStatus": (
                "EXPIRED"
                if failure == "unconfirmed" and ref == "2"
                else "NEW"
                if (symbol, True, ref) in snapshot
                else "CANCELED"
            ),
        }

    async def place(symbol_arg, side, kind, **kwargs):
        calls.append(("place", symbol_arg))
        assert (
            side == "SELL" and kind == "STOP_MARKET" and kwargs["reduceOnly"] == "true"
        )
        assert (
            kwargs["workingType"] == "MARK_PRICE" and kwargs["priceProtect"] == "true"
        )
        if failure == "place":
            raise TimeoutError
        snapshot[new_key] = new
        if failure == "changed":
            positions[symbol] = D("0.034"), entry
        return {"algoId": "2"}

    async def cancel(symbol_arg, **kwargs):
        calls.append(("cancel", kwargs["orderId"]))
        assert new_key in snapshot
        if failure == "cancel":
            raise TimeoutError
        snapshot.pop(old_key)
        return {"status": "CANCELED"}

    evidence.obligations = obligations
    evidence.request = query
    raw.place_order = place
    raw.cancel_order = cancel
    if failure:
        with pytest.raises((TradingWriteBlocked, TimeoutError)):
            await executor.replace_binance_stop(symbol, "1", (amount, entry), new_price)
        assert old_key in snapshot
        assert ("cancel", "1") not in calls or failure == "cancel"
    else:
        assert await executor.replace_binance_stop(
            symbol, "1", (amount, entry), new_price
        ) == ("2", client_id)
        assert calls.count(("signed", "2")) == 2
        assert [i for i, call in enumerate(calls) if call == ("signed", "2")][
            -1
        ] < calls.index(("cancel", "1"))
        assert snapshot == {new_key: new}


@pytest.mark.asyncio
async def test_managed_scale_in_partial_event_survives_replay(controller):
    controller.trading_canary = (AsyncMock(), None)
    controller.telegram_notifier = None
    controller._update_tp_after_scale_in = AsyncMock()
    position = LivePosition(
        symbol="ETHUSDT",
        direction=SignalDirection.LONG,
        entry_price=100.0,
        initial_quantity=2.0,
        remaining_quantity=2.0,
        entry_time=123.0,
        strategy="Test",
        status="OPEN",
        mode="live",
        market_type="futures_usdtm",
        grid_order_ids=["555"],
        grid_pending_orders=[{"order_id": "555", "status": "NEW"}],
    )
    controller._active_position_set(position)

    async def update(status, cumulative, average):
        await controller._handle_order_update(
            {
                "e": "ORDER_TRADE_UPDATE",
                "o": {
                    "s": "ETHUSDT",
                    "i": "555",
                    "c": "x-grid-test",
                    "X": status,
                    "x": "TRADE",
                    "z": str(cumulative),
                    "q": "2",
                    "ap": str(average),
                    "L": str(average),
                    "l": "1",
                    "N": "USDT",
                    "S": "BUY",
                    "ot": "LIMIT",
                },
            }
        )
        await asyncio.sleep(0)

    await update("PARTIALLY_FILLED", 1, 92)
    assert position.remaining_quantity == 3
    restored = LivePosition.from_dict(position.to_dict())
    controller._active_position_set(restored)
    await update("PARTIALLY_FILLED", 1, 92)
    await update("FILLED", 2, 93)
    await update("FILLED", 2, 93)
    assert restored.remaining_quantity == 4
    assert restored.entry_price == pytest.approx(96.5)
    assert restored.managed_scale_in_fills["555"]["final"]
    assert restored.grid_pending_orders[0]["status"] == "FILLED"
    controller._update_tp_after_scale_in.assert_awaited_once()


@pytest.mark.asyncio
async def test_managed_partial_tp_counts_each_execution_and_fences_gaps(controller):
    owner = AsyncMock()
    controller.trading_canary = (owner, None)
    controller.telegram_notifier = None
    position = LivePosition(
        symbol="ETHUSDT",
        direction=SignalDirection.LONG,
        entry_price=100,
        initial_quantity=10,
        remaining_quantity=10,
        entry_time=123,
        strategy="Test",
        status="OPEN",
        mode="live",
        market_type="futures_usdtm",
        partial_tp_orders=[PartialTpOrderInfo(110, 0.4, 4, order_id="55")],
    )
    controller._active_position_set(position)

    async def apply(cumulative, latest, average, status):
        await controller._handle_partial_tp_fill(
            "ETHUSDT",
            0,
            average,
            0.5,
            "USDT",
            realized_pnl_from_exchange=20,
            market_type="futures_usdtm",
            managed_fill=("55", cumulative, latest, status),
        )

    await apply(2, 2, 110, "PARTIALLY_FILLED")
    assert position.remaining_quantity == 8
    assert position.partial_tp_orders[0].status == "PENDING"
    await apply(2, 2, 110, "PARTIALLY_FILLED")
    assert position.accumulated_realized_pnl_from_exchange == 20
    await apply(4, 1, 111, "FILLED")
    owner.quarantine.assert_awaited_once()
    assert position.remaining_quantity == 8
    assert position.partial_tp_orders[0].commission == 0.5


def exit_trade(ref, amount, price, fee, timestamp):
    return {
        "id": ref,
        "amount": amount,
        "price": price,
        "timestamp": timestamp,
        "side": "sell",
        "fee": {"cost": fee, "currency": "USDT"},
    }


@pytest.mark.asyncio
async def test_managed_tp_recovers_a_missing_execution_from_history(
    controller, mock_deps
):
    owner = AsyncMock()
    controller.trading_canary = (owner, None)
    controller.telegram_notifier = None
    position = LivePosition(
        symbol="ETHUSDT",
        direction=SignalDirection.LONG,
        entry_price=100,
        initial_quantity=10,
        remaining_quantity=10,
        entry_time=123,
        strategy="Test",
        status="OPEN",
        mode="live",
        market_type="futures_usdtm",
        partial_tp_orders=[PartialTpOrderInfo(110, 0.4, 4, order_id="55")],
    )
    controller._active_position_set(position)
    await controller._handle_partial_tp_fill(
        "ETHUSDT",
        0,
        110,
        0.1,
        "USDT",
        market_type="futures_usdtm",
        managed_fill=("55", 2, 2, "PARTIALLY_FILLED"),
    )
    trades = [
        exit_trade("a", 2, 110, 0.1, 100),
        exit_trade("b", 1, 111, 0.2, 200),
        exit_trade("c", 1, 113, 0.3, 300),
    ]
    mock_deps["executor"].managed_exit_trades = AsyncMock(return_value=trades)
    for _ in range(2):
        await controller._handle_partial_tp_fill(
            "ETHUSDT",
            0,
            111,
            0.3,
            "USDT",
            market_type="futures_usdtm",
            managed_fill=("55", 4, 1, "FILLED"),
        )
    owner.quarantine.assert_not_awaited()
    assert position.remaining_quantity == 6
    assert position.partial_tp_orders[0].fill_price == pytest.approx(111)
    assert position.partial_tp_orders[0].commission == pytest.approx(0.6)
    mock_deps["executor"].managed_exit_trades.assert_awaited_once_with("ETHUSDT", "55")


@pytest.mark.asyncio
async def test_managed_stop_recovers_cumulative_report_and_finishes_once(
    controller, mock_deps
):
    owner = AsyncMock()
    controller.trading_checkpoint = (owner, AsyncMock())
    controller._handle_final_exit = AsyncMock()
    position = LivePosition(
        symbol="ETHUSDT",
        direction=SignalDirection.LONG,
        entry_price=2500,
        initial_quantity=0.017,
        remaining_quantity=0.017,
        entry_time=123,
        strategy="Test",
        status="OPEN",
        current_sl_order_id=555,
        current_sl_client_order_id="x-sl-555",
        current_sl_price=2480,
        mode="live",
        market_type="futures_usdtm",
    )
    controller._active_position_set(position)
    history = mock_deps["executor"].managed_exit_trades = AsyncMock()
    history.return_value = [exit_trade("first", 0.011, 2481, 0.01, 100)]

    async def deliver(status, quantity):
        task = await controller._handle_order_update(
            {
                "e": "ORDER_TRADE_UPDATE",
                "o": {
                    "s": "ETHUSDT",
                    "i": 555,
                    "c": "x-sl-555",
                    "S": "SELL",
                    "x": "TRADE",
                    "X": status,
                    "ot": "STOP_MARKET",
                    "z": quantity,
                    "l": quantity,
                    "L": "2480",
                    "t": -1,
                },
            }
        )
        if task:
            await task

    await deliver("PARTIALLY_FILLED", "0.011")
    await deliver("PARTIALLY_FILLED", "0.011")
    assert position.remaining_quantity == 0.006
    restored = LivePosition.from_dict(position.to_dict())
    controller._active_position_set(restored)
    history.return_value.append(exit_trade("second", 0.006, 2479, 0.02, 200))
    await deliver("FILLED", "0.017")
    await deliver("FILLED", "0.017")
    assert history.await_count == 2
    owner.quarantine.assert_not_awaited()
    controller._handle_final_exit.assert_awaited_once()
    args = controller._handle_final_exit.await_args
    assert args.args[2] == pytest.approx((0.011 * 2481 + 0.006 * 2479) / 0.017)
    assert args.args[3] == pytest.approx(0.03)
    assert args.kwargs["closed_quantity"] == 0.017


@pytest.mark.asyncio
@pytest.mark.parametrize("linked", [False, True])
async def test_managed_conditional_stop_requires_venue_order_link(
    controller, mock_deps, linked
):
    owner = AsyncMock()
    evidence = AsyncMock()
    evidence.stop_execution_ref.return_value = "556" if linked else "888"
    controller.trading_checkpoint = (owner, evidence)
    controller._handle_final_exit = AsyncMock()
    controller._active_position_set(
        LivePosition(
            symbol="ETHUSDT",
            direction=SignalDirection.LONG,
            entry_price=2500,
            initial_quantity=1,
            remaining_quantity=1,
            entry_time=123,
            strategy="Test",
            status="OPEN",
            mode="live",
            market_type="futures_usdtm",
            current_sl_order_id=555,
            current_sl_client_order_id="x-sl-555",
            current_sl_price=2480,
            is_sl_algo_order=True,
        )
    )
    mock_deps["executor"].managed_exit_trades = AsyncMock(
        return_value=[
            exit_trade("first", 1, 2481, 0.01, 100),
        ]
    )
    result = await controller._handle_order_update(
        {
            "e": "ORDER_TRADE_UPDATE",
            "o": {
                "s": "ETHUSDT",
                "i": 556,
                "c": "" if linked else "x-sl-555",
                "S": "SELL",
                "x": "TRADE",
                "X": "FILLED",
                "ot": "MARKET",
                "z": "1",
                "l": "1",
                "L": "2481",
            },
        }
    )
    evidence.stop_execution_ref.assert_awaited_once_with("ETHUSDT", "555")
    if linked:
        await result
        controller._handle_final_exit.assert_awaited_once()
        mock_deps["executor"].managed_exit_trades.assert_awaited_once_with(
            "ETHUSDT", "556"
        )
        owner.quarantine.assert_not_awaited()
    else:
        assert result is None
        owner.quarantine.assert_awaited_once()
        controller._handle_final_exit.assert_not_awaited()


@pytest.mark.asyncio
async def test_managed_periodic_reconciliation_does_not_adopt_unknown_positions(
    controller, mock_deps
):
    owner = AsyncMock()
    owner.is_quarantined.return_value = False
    evidence = AsyncMock()
    evidence.verify_checkpoint.side_effect = ValueError("exchange positions differ")
    controller.trading_checkpoint = (owner, evidence)
    controller._capture_runtime_state = AsyncMock(return_value={"active_positions": {}})
    await controller._reconcile_positions_with_exchange()
    assert evidence.verify_checkpoint.await_count == 2
    owner.quarantine.assert_awaited_once()
    mock_deps["executor"].get_open_positions.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "order_id", "replacement", "needs_review"),
    [
        ("CANCELED", 555, False, True),
        ("CANCELED", 555, True, False),
        ("CANCELED", 444, False, False),
        ("PARTIALLY_FILLED", 555, False, True),
        ("FILLED", 555, False, True),
    ],
)
async def test_managed_unverified_stop_events_do_not_send_exchange_writes(
    controller, status, order_id, replacement, needs_review
):
    owner = AsyncMock()
    controller.trading_checkpoint = (owner, AsyncMock())
    controller._place_stop_loss = AsyncMock()
    controller.close_position = AsyncMock()
    controller._handle_final_exit = AsyncMock()
    position = LivePosition(
        symbol="ETHUSDT",
        direction=SignalDirection.LONG,
        entry_price=2500.0,
        initial_quantity=0.017,
        remaining_quantity=0.017,
        entry_time=123.0,
        strategy="Test",
        status="OPEN",
        current_sl_order_id=555,
        current_sl_client_order_id="x-sl-555",
        current_sl_price=2480.0,
        sl_replacement_in_progress=replacement,
        mode="live",
        market_type="futures_usdtm",
    )
    controller._active_positions[position.symbol] = position
    await controller._handle_order_update(
        {
            "e": "ORDER_TRADE_UPDATE",
            "o": {
                "s": position.symbol,
                "i": order_id,
                "c": f"x-sl-{order_id}",
                "X": status,
                "x": "CANCELED" if status == "CANCELED" else "TRADE",
                "z": "0" if status == "CANCELED" else "0.011",
                "q": "0.017",
                "ap": "2480.0",
                "L": "2480.0",
                "l": "0.011",
                "S": "SELL",
                "ot": "STOP_MARKET",
            },
        }
    )
    assert owner.quarantine.await_count == int(needs_review)
    assert position.current_sl_order_id == 555
    assert position.remaining_quantity == 0.017
    controller._place_stop_loss.assert_not_called()
    controller.close_position.assert_not_called()
    controller._handle_final_exit.assert_not_called()


@pytest.mark.asyncio
async def test_full_sl_fill_normal_exit(controller, mock_deps):
    """Verify that a full SL fill triggers _handle_final_exit normally."""
    symbol = "ETHUSDT"
    pos = LivePosition(
        symbol=symbol,
        direction=SignalDirection.LONG,
        entry_price=2500.0,
        initial_quantity=0.017,
        remaining_quantity=0.017,
        entry_time=123.0,
        strategy="Test",
        status="OPEN",
        current_sl_order_id=555,
        current_sl_client_order_id="x-sl-test-123",
        current_sl_price=2480.0,
        mode="live",
        market_type="futures_usdtm",
    )
    controller._active_positions[symbol] = pos

    controller.close_position = AsyncMock()
    controller._handle_final_exit = AsyncMock()

    order_update_event = {
        "e": "ORDER_TRADE_UPDATE",
        "o": {
            "s": symbol,
            "i": 555,
            "c": "x-sl-test-123",
            "X": "FILLED",
            "x": "TRADE",
            "z": "0.017",  # Full: 0.017 == 0.017
            "q": "0.017",
            "ap": "2480.0",
            "L": "2480.0",
            "l": "0.017",
            "n": "0.01",
            "N": "USDT",
            "S": "SELL",
            "ot": "STOP_MARKET",
            "rp": "-0.34",
        },
    }

    await controller._handle_order_update(order_update_event)
    await asyncio.sleep(0.05)

    controller._handle_final_exit.assert_called_once()
    controller.close_position.assert_not_called()


@pytest.mark.asyncio
async def test_sl_replace_failure_retries_and_alerts(controller, mock_deps):
    """Verify that SL replacement failure retries 3 times, sets sl_coverage_incomplete, and alerts."""
    symbol = "ETHUSDT"
    pos = LivePosition(
        symbol=symbol,
        direction=SignalDirection.LONG,
        entry_price=2500.0,
        initial_quantity=0.017,
        remaining_quantity=0.017,
        entry_time=123.0,
        strategy="Test",
        status="OPEN",
        current_sl_order_id=111,
        current_sl_client_order_id="x-sl-old",
        current_sl_price=2480.0,
        mode="live",
        market_type="futures_usdtm",
    )
    controller._active_positions[symbol] = pos

    # Simulate _place_stop_loss always failing
    controller._place_stop_loss = AsyncMock(return_value=False)
    controller.close_position = AsyncMock()

    with patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
        res = await controller._replace_stop_loss(
            symbol, 2485.0, market_type="futures_usdtm"
        )

    assert res is False
    # Initial call + 3 retries = 4 attempts
    assert controller._place_stop_loss.call_count == 4
    # 1 sleep during cancel_old_sl (0.1s) + 3 retries (2.0s, 4.0s, 8.0s) = 4 sleep calls
    assert mock_sleep.call_count == 4
    # Emergency market close scheduled
    controller.close_position.assert_called_once_with(
        symbol, reason="EMERGENCY_SL_REPLACE_FAILED", market_type="futures_usdtm"
    )
    # Telegram alert is scheduled via loop.create_task: let pending tasks run.
    await asyncio.sleep(0.05)
    # Telegram alert sent
    assert mock_deps["telegram_notifier"].bot_error.called
    assert (
        "CRITICAL: SL PLACEMENT FAILED"
        in mock_deps["telegram_notifier"].bot_error.call_args[0][0]
    )
    # Trade logger logged failure
    events = [
        call.kwargs.get("event_type")
        for call in mock_deps["trade_logger"].log_event.call_args_list
    ]
    assert "SL_ORDER_MOVED_FAILED" in events


@pytest.mark.asyncio
async def test_dca_grid_skips_orders_beyond_current_market_price(controller, mock_deps):
    """Verify that DCA grid skips orders whose limit price is at or beyond current market price."""
    symbol = "BTCUSDT"
    position = LivePosition(
        symbol=symbol,
        direction=SignalDirection.LONG,
        entry_price=100.0,
        initial_quantity=1.0,
        remaining_quantity=1.0,
        status="OPEN",
        entry_client_order_id="x-entry-123",
        entry_time=123.0,
        strategy="Test",
        initial_stop_loss=90.0,
        current_sl_price=90.0,
        initial_take_profit=110.0,
        mode="live",
        market_type="futures_usdtm",
    )
    controller._active_positions[symbol] = position

    dca_params = {
        "max_safety_orders": 2,
        "step_type": "percentage",
        "step_value": 2.0,  # SO 1: 98.0
        "step_multiplier": 1.5,  # SO 2: 95.0
        "volume_multiplier": 2.0,
    }

    mock_deps["executor"].place_order.return_value = {"orderId": 999, "status": "NEW"}

    # Market price has already dropped to 96.0!
    # SO 1 price is 98.0 >= 96.0 -> MUST BE SKIPPED (would fill as taker)
    # SO 2 price is 95.0 < 96.0 -> MUST BE PLACED
    pair_info = {"last_price": 96.0, "symbol": symbol, "atr": 1.0}

    await controller._execute_dca_grid(position, dca_params, pair_info)

    # Only 1 order placed (SO 2), SO 1 was skipped
    assert mock_deps["executor"].place_order.call_count == 1
    call = mock_deps["executor"].place_order.call_args
    assert float(call.kwargs["price"]) == 95.0


@pytest.mark.asyncio
async def test_dca_grid_caps_base_qty_for_adopted_position(controller, mock_deps):
    """Verify that DCA grid on adopted position caps base_qty to remaining_quantity."""
    symbol = "ETHUSDT"
    position = LivePosition(
        symbol=symbol,
        direction=SignalDirection.LONG,
        entry_price=2500.0,
        initial_quantity=0.010,  # Blown-up initial_quantity
        remaining_quantity=0.006,  # Actual remaining quantity on exchange
        status="OPEN",
        entry_client_order_id="x-entry-123_orphan_abc123",
        entry_time=123.0,
        strategy="Test",
        initial_stop_loss=2400.0,
        current_sl_price=2400.0,
        initial_take_profit=2600.0,
        mode="live",
        market_type="futures_usdtm",
        is_adopted=True,
    )
    controller._active_positions[symbol] = position

    dca_params = {
        "max_safety_orders": 1,
        "step_type": "percentage",
        "step_value": 2.0,
        "step_multiplier": 1.0,
        "volume_multiplier": 1.3,
    }

    mock_deps["executor"].place_order.return_value = {"orderId": 999, "status": "NEW"}
    pair_info = {"last_price": 2500.0, "symbol": symbol, "atr": 10.0}

    await controller._execute_dca_grid(position, dca_params, pair_info)

    assert mock_deps["executor"].place_order.call_count == 1
    call = mock_deps["executor"].place_order.call_args
    # base_qty should be capped to 0.006, so SO 1 qty = 0.006 * 1.3 = 0.0078
    assert float(call.kwargs["quantity"]) == pytest.approx(0.0078)


@pytest.mark.asyncio
async def test_build_adopted_position_unique_client_id(controller, mock_deps):
    """Verify that _build_adopted_position generates unique client_id with _orphan_ and sets is_adopted."""
    symbol = "ETHUSDT"
    exch_data = {
        "positionAmt": 0.006,
        "entryPrice": 2500.0,
        "symbol": symbol,
    }

    mock_trade = MagicMock()
    mock_trade.strategy_config = MagicMock()
    mock_trade.strategy_config.name = "TestStrategy"
    mock_trade.strategy_config_id = 10
    mock_trade.trade_uuid = "x-entry-39a86f32cc7444"

    mock_deps["executor"].get_open_orders = AsyncMock(return_value=[])

    with patch(
        "api.crud.get_last_open_trade_for_symbol", AsyncMock(return_value=mock_trade)
    ):

        async def fake_session():
            yield MagicMock()

        controller.get_db_session = fake_session

        adopted = await controller._build_adopted_position(
            symbol, exch_data, "futures_usdtm", mock_deps["executor"]
        )

    assert adopted is not None
    assert adopted.is_adopted is True
    assert adopted.initial_quantity == 0.006
    assert adopted.remaining_quantity == 0.006
    assert adopted.entry_client_order_id.startswith("x-entry-39a86f32cc7444_orphan_")
    assert adopted.entry_client_order_id != "x-entry-39a86f32cc7444"


@pytest.mark.asyncio
async def test_scale_in_fill_sends_notification(controller, mock_deps):
    """Verify that a grid/DCA scale-in fill emits entry notifications."""
    symbol = "ETHUSDT"
    pos = LivePosition(
        symbol=symbol,
        direction=SignalDirection.LONG,
        entry_price=2500.0,
        initial_quantity=0.02,
        remaining_quantity=0.02,
        entry_time=123.0,
        strategy="Grid",
        status="OPEN",
        mode="live",
        market_type="futures_usdtm",
    )
    controller._active_positions[symbol] = pos

    await controller._handle_scale_in_fill(
        symbol, 2480.0, 0.01, "x-grid-abc123", market_type="futures_usdtm"
    )
    await asyncio.sleep(0.1)

    # Averaging math applied.
    assert pos.remaining_quantity == pytest.approx(0.03)
    assert pos.entry_price == pytest.approx((0.02 * 2500.0 + 0.01 * 2480.0) / 0.03)
    # Notification scheduled (forwarded through the UI mirror proxy).
    assert mock_deps["telegram_notifier"].scale_in_filled.called
