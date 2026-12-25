"""Native trade truth and live view regressions; all venue reads are mocked."""

import asyncio
import json
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot_module.controller import SignalDirection, TradingController
from bot_module.exchanges.native.catalog import NativeVenueError
from bot_module.exchanges.native.order_events import OrderFeed
from bot_module.exchanges.native.position_lifecycle import inspect_exposure


def event(oid, side, *, status="FILLED", quantity="0.02968", reduce=False):
    return {
        "e": "ORDER_TRADE_UPDATE",
        "o": {
            "s": "BTCUSDT",
            "i": oid,
            "c": "145579021",
            "S": side,
            "o": "LIMIT",
            "ot": "LIMIT",
            "x": "TRADE",
            "X": status,
            "q": "0.02968",
            "z": quantity,
            "ap": "45649",
            "R": reduce,
        },
    }


def setup_state(raw_status="OPEN"):
    controller = object.__new__(TradingController)
    pos = SimpleNamespace(
        symbol="BTCUSDT",
        mode="live",
        status=raw_status,
        direction=SignalDirection.LONG,
        entry_client_order_id="x-entry-app",
        entry_order_id="venue-entry",
        sl_placement_initiated=False,
        sl_replacement_in_progress=False,
        remaining_quantity=0.02968,
        managed_stop_fills={},
        managed_tp_fills={},
        partial_tp_orders=[SimpleNamespace(order_id="venue-tp", status="PENDING")],
        dca_orders=[],
        grid_pending_orders=[],
        current_sl_order_id=None,
        is_sl_algo_order=False,
        managed_native_close_order_id=None,
    )
    controller._active_position_get = lambda *_: pos
    controller._active_position_pop = AsyncMock()
    controller._publish_state_to_redis = AsyncMock()
    controller._save_runtime_state = AsyncMock()
    controller._handle_final_exit = AsyncMock()
    controller._handle_entry_fill = AsyncMock()
    controller._get_lock_for_position = lambda *_: lock
    lock = asyncio.Lock()
    owner = SimpleNamespace(account_scope="scope-native", quarantine=AsyncMock())
    evidence = SimpleNamespace(
        account_scope=AsyncMock(return_value=owner.account_scope),
        obligations=AsyncMock(return_value=({}, {})),
        stop_execution_ref=AsyncMock(return_value=None),
    )
    controller.trading_checkpoint = owner, evidence
    executor = SimpleNamespace(
        fetch_order_event=AsyncMock(
            side_effect=lambda _, ref: (
                event(ref, "BUY") if ref == "venue-entry" else None
            )
        ),
        place_order=AsyncMock(),
        managed_exit_trades=AsyncMock(),
    )
    return controller, pos, owner, evidence, executor


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", ["EXPIRED", "CANCELED"])
async def test_native_expired_entry_is_not_an_open_deal(terminal):
    controller, pos, _, _, executor = setup_state("PENDING_ENTRY")
    executor.fetch_order_event.side_effect = None
    executor.fetch_order_event.return_value = event(
        "venue-entry", "BUY", status=terminal, quantity="0"
    )
    popped = []
    controller._active_position_pop = lambda *_: popped.append(True)
    controller._notify_confirmed_native_entry = AsyncMock()

    assert await controller._confirm_native_entry(
        executor,
        pos.symbol,
        pos.entry_order_id,
        pos.entry_client_order_id,
        "futures_usdtm",
    )
    assert popped == [True]
    controller._handle_entry_fill.assert_not_awaited()
    controller._notify_confirmed_native_entry.assert_not_awaited()
    controller._publish_state_to_redis.assert_awaited_once()


def test_risex_wire_numeric_cid_and_terminal_order_type_reach_futures_parser():
    feed = object.__new__(OrderFeed)
    feed._note = lambda *_: True
    market = SimpleNamespace(native_id="9", symbol="BTCUSDT")
    raw = feed._event(
        market=market,
        order="234567890123456789",
        client=5790216717689702796,
        side="BUY",
        kind="LIMIT",
        status="CANCELED",
        amount=D("0.029868"),
        filled=D(0),
        price=D("46025.7"),
        average=D(0),
        ts=1797915613000,
        cursor=(1, 0),
        reduce_only=False,
    )
    assert raw["e"] == "ORDER_TRADE_UPDATE"
    assert raw["o"]["c"] == "5790216717689702796"
    assert raw["o"]["i"] == "234567890123456789"
    assert raw["o"]["ot"] == "LIMIT"
    assert D(raw["o"]["z"]) == 0


@pytest.mark.asyncio
async def test_decibel_flat_without_an_exit_receipt_is_not_a_manual_trade():
    controller, pos, owner, _, executor = setup_state()
    await controller._reconcile_native_position_exit(
        executor, pos.symbol, "futures_usdtm", manual_reason="MANUAL_CLOSE_API"
    )
    assert pos.status == "NATIVE_EXIT_UNVERIFIED"
    assert pos.remaining_quantity == 0.02968
    owner.quarantine.assert_awaited_once()
    controller._handle_final_exit.assert_not_awaited()
    executor.place_order.assert_not_awaited()
    controller._publish_state_to_redis.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_or_disagreeing_venue_reads_never_discard_open_projection():
    controller, pos, _, evidence, executor = setup_state()
    evidence.obligations.side_effect = [
        ({}, {}),
        ({"BTCUSDT": (D(".02968"), D("45649"))}, {}),
    ]
    await controller._reconcile_native_position_exit(
        executor, pos.symbol, "futures_usdtm", manual_reason="MANUAL_CLOSE_API"
    )
    assert pos.status == "OPEN"
    controller._handle_final_exit.assert_not_awaited()
    controller._publish_state_to_redis.assert_not_awaited()
    executor.place_order.assert_not_awaited()
    with pytest.raises(NativeVenueError, match="scope changed"):
        await inspect_exposure(evidence, "another-account", pos.symbol)


@pytest.mark.asyncio
async def test_terminal_tp_identity_fees_and_fill_price_survive_manual_cleanup_request():
    controller, pos, _, _, executor = setup_state("NATIVE_EXIT_UNVERIFIED")
    executor.fetch_order_event.side_effect = lambda _, ref: (
        event(ref, "BUY") if ref == "venue-entry" else event(ref, "SELL", reduce=True)
    )
    executor.managed_exit_trades.return_value = [
        {
            "id": "actual-fill",
            "order": "venue-tp",
            "timestamp": 123,
            "amount": "0.02968",
            "price": "45823",
            "side": "sell",
            "fee": {"cost": "0.01", "currency": "USDC"},
        }
    ]
    await controller._reconcile_native_position_exit(
        executor, pos.symbol, "futures_usdtm", manual_reason="MANUAL_CLOSE_API"
    )
    controller._handle_final_exit.assert_awaited_once_with(
        pos.symbol,
        "TAKE_PROFIT",
        45823.0,
        0.01,
        "USDC",
        "venue-tp",
        "145579021",
        market_type="futures_usdtm",
        price_source="native_execution_history",
        closed_quantity=0.02968,
        expected_native_entry="x-entry-app",
        expected_native_position=pos,
    )
    executor.place_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_reconciled_projection_replaces_positions_redis_snapshot_without_faking_history():
    controller, pos, owner, _, _ = setup_state("NATIVE_EXIT_UNVERIFIED")
    controller.redis_client = SimpleNamespace()
    payloads = {}
    events = {}
    pipe = SimpleNamespace(
        set=lambda key, value, **_: payloads.update({key: json.loads(value)}),
        publish=lambda channel, value: events.update({channel: json.loads(value)}),
        execute=AsyncMock(),
    )

    async def begin(*_):
        return pipe

    class Pipeline:
        __aenter__ = begin
        __aexit__ = AsyncMock(return_value=None)

    controller.redis_client.pipeline = Pipeline
    controller.executors = {
        "live": SimpleNamespace(exchange_id="decibel", sandbox=True)
    }
    controller._native_ladder_executor = lambda _: True
    controller._positions_dict_lock = asyncio.Lock()
    controller.instances_lock = asyncio.Lock()
    controller._active_positions = {pos.symbol: pos}
    controller.running_strategy_instances = {}
    controller._state_seq = 0
    controller.user_id, controller.api_key_id = 14, 3
    controller.rm = SimpleNamespace(
        stats=SimpleNamespace(current_balance=10, today_pnl=0, consecutive_losses=0)
    )

    async def fenced_publish(send):
        await send()

    owner.publish_native_view = AsyncMock(side_effect=fenced_publish)
    await controller._publish_state_to_redis_impl()
    assert events["depthsight:events:positions:14"]["data"] == []
    assert any(":positions:" in k and v == [] for k, v in payloads.items())
    assert (
        events["depthsight:events:portfolio:14"]["data"]["native_unverified_exit_count"]
        == 1
    )
    owner.publish_native_view.assert_awaited_once()
    pipe.execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_risex_wire_cancel_wakes_exact_order_even_with_different_client_id():
    controller, pos, _, _, executor = setup_state("PENDING_ENTRY")
    controller._executor_for_market_type = lambda *_a, **_kw: executor
    controller._native_ladder_executor = lambda e: e is executor
    controller.loop = asyncio.get_running_loop()
    controller.trade_logger = SimpleNamespace(log_event=lambda **_kw: None)
    controller._confirm_market_entry_short_poll = AsyncMock()
    raw = event(pos.entry_order_id, "BUY", status="CANCELED", quantity="0")
    raw["o"]["x"] = "CANCELED"
    raw["o"]["c"] = 5790216717689702796
    task = await controller._handle_order_update(raw)
    assert isinstance(task, asyncio.Task)
    await task
    controller._confirm_market_entry_short_poll.assert_awaited_once_with(
        pos.symbol,
        pos.entry_order_id,
        pos.entry_client_order_id,
        "futures_usdtm",
        delay=0,
    )


@pytest.mark.parametrize(("venue", "sandbox"), [("risex", True), ("decibel", False)])
def test_native_signal_cannot_use_another_venues_candle_or_global_fallback(
    venue, sandbox
):
    from bot_module.exchanges.native.position_lifecycle import native_signal_price

    exchange = f"{venue}_testnet" if sandbox else venue
    candle = {"type": "CANDLE_CLOSE", "price": "45649", "exchange_id": exchange}
    assert native_signal_price(candle, venue, sandbox) == D("45649")
    assert (
        native_signal_price({**candle, "exchange_id": "binance"}, venue, sandbox)
        is None
    )
    assert native_signal_price({**candle, "price": None}, venue, sandbox) is None
    assert native_signal_price(candle, venue, not sandbox) is None


@pytest.mark.asyncio
async def test_stale_owner_cannot_replace_native_redis_projection():
    from contextlib import asynccontextmanager
    from bot_module.trading_ownership import TradingOwnership, TradingWriteBlocked

    owner = object.__new__(TradingOwnership)

    @asynccontextmanager
    async def begin():
        yield object()

    owner.sessions = SimpleNamespace(begin=begin)
    owner.owner = AsyncMock(return_value=SimpleNamespace(state="quarantined"))
    owner.matches = lambda _row: False
    publish = AsyncMock()
    with pytest.raises(TradingWriteBlocked, match="no longer owns this live view"):
        await owner.publish_native_view(publish)
    publish.assert_not_awaited()
    owner.matches = lambda _row: True
    await owner.publish_native_view(publish)
    publish.assert_awaited_once()
