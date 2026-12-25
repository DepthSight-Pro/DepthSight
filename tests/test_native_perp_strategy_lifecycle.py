"""Offline native strategy lifecycle evidence and order ownership regressions."""

import asyncio
from decimal import Decimal as D
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot_module.exchanges.native.catalog import NativeVenueError
from bot_module.exchanges.native.strategy_lifecycle import recover_entries


def entry(ref, quantity="0.03850", price="44838", *, status="PENDING"):
    return dict(order_id=ref, target_price=price, quantity=quantity, status=status)


def event(
    ref,
    side,
    *,
    quantity="0.03850",
    status="FILLED",
    filled="0.03850",
    price="44838",
    average="44838",
    kind="LIMIT",
    reduce=False,
):
    return {
        "o": {
            "i": ref,
            "s": "BTCUSDT",
            "S": side,
            "R": reduce,
            "X": status,
            "q": quantity,
            "z": filled,
            "p": price,
            "ap": average,
            "o": kind,
        }
    }


def position(side, size, average):
    return {
        "symbol": "BTCUSDT",
        "positionSide": "BOTH",
        "positionAmt": str(size if side == "BUY" else -size),
        "entryPrice": str(average),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(("venue", "side"), [("decibel", "BUY"), ("risex", "SELL")])
async def test_first_native_dca_fill_keeps_sibling_and_matches_signed_exposure(
    venue, side
):
    # The second resting order has not changed. It must not be canceled or replaced.
    expected = D("44916.702584")
    executor = SimpleNamespace(
        exchange_id=venue,
        fetch_order_event=AsyncMock(side_effect=[event("1", side), None]),
        get_open_positions=AsyncMock(
            return_value=[position(side, D(".06812"), expected)]
        ),
        get_tick_size=AsyncMock(return_value=D("0.1")),
        cancel_order=AsyncMock(),
        place_order=AsyncMock(),
    )
    start = (expected * D(".06812") - D("44838") * D(".03850")) / D(".02962")
    result = await recover_entries(
        executor,
        symbol="BTCUSDT",
        long=side == "BUY",
        size=".02962",
        average=start,
        orders=[entry("1"), entry("2", ".05005", "44604")],
        journal={},
    )
    assert result.size == D(".06812")
    assert result.average == expected
    assert [(c.reference, c.delta) for c in result.changes] == [("1", D(".03850"))]
    executor.cancel_order.assert_not_awaited()
    executor.place_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_lagging_position_and_sibling_absence_are_not_fills_or_cancels():
    executor = SimpleNamespace(
        fetch_order_event=AsyncMock(side_effect=[event("1", "BUY"), None]),
        get_open_positions=AsyncMock(
            return_value=[position("BUY", D(".02962"), D("45019"))]
        ),
    )
    result = await recover_entries(
        executor,
        symbol="BTCUSDT",
        long=True,
        size=".02962",
        average="45019",
        orders=[entry("1"), entry("2")],
        journal={},
    )
    assert result is None


@pytest.mark.asyncio
async def test_partial_fill_then_cancel_applies_only_unseen_cumulative_delta():
    executor = SimpleNamespace(
        fetch_order_event=AsyncMock(
            return_value=event("1", "BUY", status="CANCELED", filled=".025")
        ),
        get_open_positions=AsyncMock(
            return_value=[position("BUY", D(".05462"), D("44838"))]
        ),
        get_tick_size=AsyncMock(return_value=D("0.1")),
    )
    prior = {"1": {"quantity": ".01", "value": "448.38", "final": False}}
    result = await recover_entries(
        executor,
        symbol="BTCUSDT",
        long=True,
        size=".03962",
        average="44838",
        orders=[entry("1", status="PARTIALLY_FILLED")],
        journal=prior,
    )
    assert result.changes[0].delta == D(".015")
    assert result.changes[0].status == "CANCELED"
    prior["1"] = {"quantity": ".025", "value": "1120.95", "final": True}
    assert (
        await recover_entries(
            executor,
            symbol="BTCUSDT",
            long=True,
            size=".05462",
            average="44838",
            orders=[entry("1")],
            journal=prior,
        )
        is None
    )


@pytest.mark.asyncio
async def test_wrong_side_or_reduce_only_never_updates_entry_state():
    executor = SimpleNamespace(
        fetch_order_event=AsyncMock(return_value=event("1", "SELL", reduce=True)),
        get_open_positions=AsyncMock(),
    )
    with pytest.raises(NativeVenueError, match="tracked entry terms"):
        await recover_entries(
            executor,
            symbol="BTCUSDT",
            long=True,
            size=".02962",
            average="45019",
            orders=[entry("1")],
            journal={},
        )
    executor.get_open_positions.assert_not_awaited()


@pytest.mark.asyncio
async def test_known_market_scale_in_uses_ioc_residual_and_never_retries():
    order = {**entry("market"), "kind": "IOC"}
    executor = SimpleNamespace(
        fetch_order_event=AsyncMock(
            return_value=event(
                "market", "SELL", kind="IOC", status="CANCELED", filled=".01"
            )
        ),
        get_open_positions=AsyncMock(
            return_value=[position("SELL", D(".03962"), D("44838"))]
        ),
        get_tick_size=AsyncMock(return_value=D("0.1")),
        place_order=AsyncMock(),
    )
    result = await recover_entries(
        executor,
        symbol="BTCUSDT",
        long=False,
        size=".02962",
        average="44838",
        orders=[order],
        journal={},
    )
    assert result.changes[0].delta == D(".01")
    executor.place_order.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("venue", "side"), [("decibel", "BUY"), ("risex", "SELL")])
async def test_controller_repairs_stop_before_strategy_tp_and_preserves_sibling(
    venue, side
):
    from bot_module.controller import SignalDirection, TradingController

    controller = object.__new__(TradingController)
    first, second = [
        SimpleNamespace(
            order_id=row["order_id"],
            status="PENDING",
            to_dict=lambda row=row: dict(row),
        )
        for row in (entry("1"), entry("2", ".05005", "44604"))
    ]
    state = SimpleNamespace(
        mode="live",
        status="OPEN",
        sl_placement_initiated=False,
        sl_replacement_in_progress=False,
        dca_orders=[first, second],
        grid_pending_orders=[],
        partial_tp_orders=[],
        entry_client_order_id="open",
        remaining_quantity=0.02962,
        initial_quantity=0.02962,
        entry_price=44838,
        managed_native_entry_price=None,
        managed_scale_in_fills={},
        direction=SignalDirection.LONG if side == "BUY" else SignalDirection.SHORT,
        dca_active_sos=0,
        current_sl_price=44343,
        current_sl_order_id="old",
        is_sl_algo_order=True,
    )
    executor = SimpleNamespace(
        exchange_id=venue,
        fetch_order_event=AsyncMock(side_effect=[event("1", side), None]),
        get_open_positions=AsyncMock(
            return_value=[position(side, D(".06812"), D("44838"))]
        ),
        get_tick_size=AsyncMock(return_value=D("0.1")),
        signed_stop_price=AsyncMock(return_value=D("44343")),
    )
    controller._position_key = lambda *_: "btc"
    lock = asyncio.Lock()
    controller._get_lock_for_position = lambda *_: lock
    controller._active_position_get = lambda *_: state
    controller._append_execution_event = lambda *_args, **_kw: None

    @asynccontextmanager
    async def protection_fence():
        yield

    owner = SimpleNamespace(
        quarantine=AsyncMock(), hold_native_exit_check=protection_fence
    )
    controller.trading_checkpoint = owner, object()
    trace = []

    async def replace(*args):
        assert state.remaining_quantity == 0.06812
        trace.append("stop")
        state.current_sl_order_id = "new"
        return True

    async def recalc(*args):
        trace.append("tp")

    controller._replace_stop_loss = replace
    controller._update_tp_after_scale_in = recalc
    assert await controller._recover_native_entries(
        executor, "BTCUSDT", "futures_usdtm"
    )
    assert trace == ["stop", "tp"]
    assert first.status == "FILLED"
    assert second.status == "PENDING"
    assert state.managed_scale_in_fills["1"]["final"] is True
    executor.signed_stop_price.assert_awaited_once_with(
        "BTCUSDT",
        "new",
        True,
        (D(".06812") if side == "BUY" else D("-.06812"), D("44838")),
        settle_read=True,
    )
    owner.quarantine.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("replacement_visible", "side"), [(True, "BUY"), (False, "SELL")]
)
async def test_native_stop_replacement_only_retires_confirmed_old_id(
    replacement_visible, side
):
    from bot_module.exchanges.native.order_evidence import NativeOrderEvidence
    from bot_module.trading_ownership import OwnedExecutor, TradingWriteBlocked

    symbol = "BTCUSDT"
    size = D(".06812") if side == "SELL" else D("-.06812")
    exposure = size, D("44916.702584")
    old = (side, True, False, "STOP_MARKET", D(".02962"), D("44343"), D(0), D(0))
    new = (side, True, False, "STOP_MARKET", abs(size), D("44343"), D(0), D(0))
    old_orders = {(symbol, True, "old"): old}
    new_orders = {(symbol, True, "new"): new}

    async def obligations():
        if executor._cancel_for_replacement.await_count:
            return {symbol: exposure}, new_orders
        if replacement_visible and executor.place_order.await_count:
            return {symbol: exposure}, old_orders | new_orders
        return {symbol: exposure}, old_orders

    evidence = object.__new__(NativeOrderEvidence)
    evidence.obligations = obligations
    executor = object.__new__(OwnedExecutor)
    executor.owner = SimpleNamespace(account_scope="test-scope")
    executor.evidence = evidence
    executor.place_order = AsyncMock(return_value={"algoId": "new"})
    executor._cancel_for_replacement = AsyncMock()
    if replacement_visible:
        ref, _ = await executor.replace_native_stop(symbol, "old", exposure, D("44343"))
        assert ref == "new"
        executor._cancel_for_replacement.assert_awaited_once_with(
            symbol, "old", None, True
        )
    else:
        with pytest.raises(TradingWriteBlocked, match="old stop retained"):
            await executor.replace_native_stop(symbol, "old", exposure, D("44343"))
        executor._cancel_for_replacement.assert_not_awaited()
    assert D(executor.place_order.await_args.kwargs["quantity"]) == D(".06812")
    assert executor.place_order.await_args.kwargs["reduceOnly"] is True
    executor.place_order.assert_awaited_once()
