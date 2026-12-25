"""Regression for RISEx full TP private updates preceding the execution index.

Production event dispatch, managed ownership, native gateway and exact evidence
are used; only fixture-side writes/reads/persistence are simulated.
"""

import asyncio
import copy
from contextlib import asynccontextmanager
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from tests.test_native_perp_lifecycle import NOW
from tests.test_native_perp_risex_wire_lifecycle import (
    MARKET,
    SYMBOL,
    logged_rise as logged_rise,
    make_controller,
    setup_logged_dca,
    setup_position,
)
from tests.test_native_perp_decibel_wire_lifecycle import decibel as decibel


def finalizer(venue, ctl, monkeypatch):
    from bot_module import controller as module
    from bot_module.trading_ownership import TradingOwnership

    ctl.api_key_name = venue.net.venue
    ctl.user_id = 10
    ctl._last_position_close_time_per_symbol = {}
    ctl.executors = {"live": venue.executor}
    ctl.market_executors = {MARKET: venue.executor}
    ctl.rm.update_trade_result = AsyncMock()
    ctl._record_managed_hedge_close = AsyncMock()
    ctl._closing_managed_symbols = set()
    ctl.realtime_ml_logger = None
    ctl._publish_state_to_redis = AsyncMock()
    ctl._publish_trades_event = AsyncMock()
    ctl._accumulate_realized_pnl = Mock()
    ctl._capture_runtime_state = AsyncMock(
        side_effect=lambda: {
            "active_positions": {
                key: p.to_dict() for key, p in ctl._active_positions.items()
            }
        }
    )
    ctl.telegram_notifier = SimpleNamespace(
        position_closed=AsyncMock(),
        partial_tp_filled=AsyncMock(),
        bot_error=AsyncMock(),
    )
    ctl.user_telegram_chat_id = "fixture"
    venue.owner._native_exit_checks = 0
    venue.owner.hold_native_exit_check = (
        TradingOwnership.hold_native_exit_check.__get__(venue.owner)
    )

    @asynccontextmanager
    async def session():
        yield SimpleNamespace(commit=AsyncMock(), rollback=AsyncMock())

    ctl._owned_session = session
    records = AsyncMock()
    monkeypatch.setattr(
        module,
        "crud",
        SimpleNamespace(
            get_trade_by_uuid=AsyncMock(return_value=None),
            create_trade=records,
            get_config=AsyncMock(return_value=None),
        ),
    )
    return records


async def create_tp(venue, qty, entry_px, target):
    from bot_module.controller import (
        DcaOrderInfo,
        LivePosition,
        PartialTpOrderInfo,
        SignalDirection,
    )

    venue.require_replacement_before_cancel = False
    venue.mark = D(entry_px)
    entry = await venue.executor.place_order(
        SYMBOL,
        "BUY",
        "MARKET",
        quantity=qty,
        maxExecutionPrice=str(D(entry_px) + 100),
        newClientOrderId="x-entry-logged",
    )
    sl = await venue.stop("SELL", qty, str(D(entry_px) - 200), "x-sl-logged")
    tp = await venue.limit("SELL", qty, target, "x-ptp-logged", reduce=True)
    dcas = [
        await venue.limit("BUY", ".004318", str(D(entry_px) - n), f"x-dca-{n}")
        for n in (100, 180)
    ]
    pos = LivePosition(
        symbol=SYMBOL,
        direction=SignalDirection.LONG,
        status="OPEN",
        mode="live",
        entry_price=float(entry_px),
        managed_native_entry_price=entry_px,
        initial_quantity=float(qty),
        remaining_quantity=float(qty),
        entry_time=NOW,
        strategy="VisualBuilderStrategy",
        entry_client_order_id="x-entry-logged",
        entry_order_id=entry["orderId"],
        current_sl_order_id=sl["algoId"],
        current_sl_client_order_id="x-sl-logged",
        current_sl_price=float(D(entry_px) - 200),
        initial_stop_loss=float(D(entry_px) - 200),
        is_sl_algo_order=True,
        initial_take_profit=float(target),
        dca_active_sos=0,
        dca_order_ids=[r["orderId"] for r in dcas],
        dca_orders=[
            DcaOrderInfo(
                float(r["price"]), float(r["origQty"]), r["orderId"], r["clientOrderId"]
            )
            for r in dcas
        ],
        partial_tp_orders=[
            PartialTpOrderInfo(
                float(target),
                1.0,
                float(qty),
                tp["orderId"],
                "x-ptp-logged",
                native_limit_price=tp["price"],
                native_orig_quantity=tp["origQty"],
            )
        ],
    )
    return make_controller(venue, pos), pos


async def dispatch(ctl, event):
    task = await ctl._handle_order_update(event)
    if task is not None:
        await asyncio.wait_for(task, 15)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "qty,entry_px,target,lag",
    [
        (".003331", "47600.0", "47743.1", 1),
        (".003326", "47732.4", "47875.6", 2),
    ],
)
async def test_exact_terminal_tp_waits_for_index_under_owner_hold(
    logged_rise, monkeypatch, qty, entry_px, target, lag
):
    from bot_module.trading_ownership import TradingWriteBlocked

    venue = logged_rise
    ctl, pos = await create_tp(venue, qty, entry_px, target)
    records = finalizer(venue, ctl, monkeypatch)
    ptp = pos.partial_tp_orders[0]
    old_sl = pos.current_sl_order_id
    siblings = set(pos.dca_order_ids)
    prior = len(venue.writes)
    obligations_before = await venue.evidence.obligations()
    venue.match(ptp.order_id, qty, target)
    event = await venue.executor.fetch_order_event(SYMBOL, ptp.order_id)
    payload = event["o"]
    assert payload["X"] == "FILLED" and D(payload["z"]) == D(payload["q"]) == D(qty)
    assert D(payload["ap"]) == D(target)
    assert not {"l", "L", "rp", "t", "n"} & payload.keys()
    # One paired account read straddles the fill; a disagreement is never
    # itself flat evidence. Require a fresh consistent pair before cleanup.
    actual_obligations = venue.evidence.obligations
    stale_reads = 0

    async def briefly_stale_obligations():
        nonlocal stale_reads
        if stale_reads == 0:
            stale_reads += 1
            return obligations_before
        return await actual_obligations()

    monkeypatch.setattr(venue.evidence, "obligations", briefly_stale_obligations)
    # The private FILLED message reached the bot before the execution index.
    entered, release = asyncio.Event(), asyncio.Event()
    base = venue.public.get.side_effect
    missing = 0

    async def delayed_history(path, params=None):
        nonlocal missing
        value = await base(path, params)
        if (
            path == "/v1/trade-history"
            and missing < lag
            and any(row["order_id"] == ptp.order_id for row in value["trades"])
        ):
            missing += 1
            if missing == 1:
                entered.set()
                await release.wait()
            return {
                **value,
                "trades": [r for r in value["trades"] if r["order_id"] != ptp.order_id],
            }
        return value

    venue.public.get.side_effect = delayed_history
    task = await ctl._handle_order_update(event)
    try:
        await asyncio.wait_for(entered.wait(), 5)
        assert venue.owner._native_exit_checks > 0
        venue.owner.quarantine.assert_not_awaited()
        assert not pos.managed_tp_fills
        assert D(str(pos.remaining_quantity)) == D(qty)
        with pytest.raises(TradingWriteBlocked):
            await venue.limit("BUY", ".001", entry_px, "blocked-new-entry")
        await dispatch(
            ctl, event
        )  # Duplicate callback while the first check owns settlement.
        venue.owner.quarantine.assert_not_awaited()
    finally:
        release.set()
        if task is not None:
            await asyncio.wait_for(task, 20)

    assert missing == lag and stale_reads == 1
    assert ctl._active_position_get(SYMBOL, MARKET) is None
    assert await venue.evidence.is_flat()
    await venue.evidence.verify_checkpoint({})
    venue.owner.quarantine.assert_not_awaited()
    assert venue.owner._native_exit_checks == 0
    writes = venue.writes[prior:]
    assert len(writes) == 3
    assert {
        p["order_id"] for path, p in writes if path == "/v1/orders/cancel"
    } == siblings
    assert [
        p["order_id"] for path, p in writes if path == "/v1/orders/tpsl/cancel"
    ] == [old_sl]
    assert all(
        path in {"/v1/orders/cancel", "/v1/orders/tpsl/cancel"} for path, _ in writes
    )
    assert set(venue.owner.items) == venue.owner.resolved
    assert records.await_count == 1
    trade = records.await_args.kwargs["trade_data"]
    assert trade["exit_reason"] == "TAKE_PROFIT"
    assert trade["pnl"] == pytest.approx(float((D(target) - D(entry_px)) * D(qty)))
    assert trade["quantity"] == pytest.approx(float(qty))
    assert trade["commission"] == pytest.approx(0.001)
    assert trade["signal_details_json"]["price_source"] == "native_execution_history"
    await asyncio.sleep(0)
    ctl.telegram_notifier.position_closed.assert_awaited_once()
    await dispatch(ctl, event)  # replay must not close again or re-fence key
    venue.owner.quarantine.assert_not_awaited()
    assert records.await_count == 1 and len(venue.writes) == prior + 3
    # New risk is allowed only after exact old-position cleanup.
    reentry = await venue.executor.place_order(
        SYMBOL,
        "BUY",
        "MARKET",
        quantity=qty,
        maxExecutionPrice=str(D(entry_px) + 100),
        newClientOrderId="x-entry-after-verified-tp",
    )
    assert D(reentry["executedQty"]) == D(qty)


@pytest.mark.asyncio
async def test_partial_tp_does_not_retire_live_position(logged_rise, monkeypatch):
    venue = logged_rise
    ctl, pos = await create_tp(venue, ".003331", "47600.0", "47743.1")
    records = finalizer(venue, ctl, monkeypatch)
    ptp = pos.partial_tp_orders[0]
    venue.match(ptp.order_id, ".001", "47743.1")
    event = await venue.executor.fetch_order_event(SYMBOL, ptp.order_id)
    assert event["o"]["X"] == "PARTIALLY_FILLED"
    await dispatch(ctl, event)
    await dispatch(ctl, event)
    assert ctl._active_position_get(SYMBOL, MARKET) is pos
    assert D(str(pos.remaining_quantity)) == venue.position == D(".002331")
    assert records.await_count == 0
    assert not pos.managed_tp_fills or D(
        pos.managed_tp_fills[ptp.order_id]["quantity"]
    ) == D(".001")
    venue.owner.quarantine.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement_kind", ["position", "same-position-tp"])
async def test_stale_scheduled_tp_cannot_retire_replacement(
    logged_rise, monkeypatch, replacement_kind
):
    venue = logged_rise
    ctl, pos = await create_tp(venue, ".003331", "47600.0", "47743.1")
    records = finalizer(venue, ctl, monkeypatch)
    ptp = pos.partial_tp_orders[0]
    venue.match(ptp.order_id, ".003331", "47743.1")
    event = await venue.executor.fetch_order_event(SYMBOL, ptp.order_id)
    entered, release = asyncio.Event(), asyncio.Event()
    real = ctl._handle_partial_tp_fill

    async def gated(*args, **kwargs):
        entered.set()
        await release.wait()
        return await real(*args, **kwargs)

    ctl._handle_partial_tp_fill = gated
    before = len(venue.writes)
    task = await ctl._handle_order_update(event)
    try:
        await asyncio.wait_for(entered.wait(), 3)
        if replacement_kind == "position":
            replacement = copy.deepcopy(pos)
            replacement.entry_order_id = "different-entry"
            replacement.entry_client_order_id = "different-client-entry"
            ctl._active_positions[MARKET + ":" + SYMBOL] = replacement
        else:
            replacement = pos
            replacement.partial_tp_orders[0].order_id = "different-tp"
            replacement.partial_tp_orders[0].client_order_id = "different-client-tp"
    finally:
        release.set()
        if task is not None:
            await asyncio.wait_for(task, 15)
    assert ctl._active_position_get(SYMBOL, MARKET) is replacement
    assert replacement.status == "OPEN"
    venue.owner.quarantine.assert_not_awaited()
    assert records.await_count == 0 and before == len(venue.writes)


@pytest.mark.asyncio
async def test_full_tp_after_verified_dca_and_remaining_sibling(
    logged_rise, monkeypatch
):
    venue = logged_rise
    ctl, pos, dca1, dca2 = await setup_logged_dca(venue)
    records = finalizer(venue, ctl, monkeypatch)
    venue.match(dca1, ".013742", "47092")
    assert await ctl._recover_native_entries(venue.executor, SYMBOL, MARKET)
    ptp = pos.partial_tp_orders[-1]
    remaining = D(str(pos.remaining_quantity))
    assert remaining == D(".024313") == D(ptp.native_orig_quantity)
    exposure, orders = await venue.evidence.obligations()
    assert orders[(SYMBOL, True, pos.current_sl_order_id)][4] == remaining
    assert orders[(SYMBOL, False, dca2)][4:7] == (D(".017864"), D(0), D("46969.3"))
    venue.require_replacement_before_cancel = False
    venue.match(ptp.order_id, remaining, ptp.native_limit_price)
    await dispatch(ctl, await venue.executor.fetch_order_event(SYMBOL, ptp.order_id))
    assert ctl._active_position_get(SYMBOL, MARKET) is None
    assert await venue.evidence.is_flat()
    venue.owner.quarantine.assert_not_awaited()
    assert records.await_count == 1


@pytest.mark.asyncio
async def test_decibel_full_private_tp_event_remains_exact(decibel, monkeypatch):
    venue = decibel
    ctl, pos = await setup_position(venue, "BUY")
    records = finalizer(venue, ctl, monkeypatch)
    ptp = pos.partial_tp_orders[-1]
    venue.match(ptp.order_id, ".02", ptp.native_limit_price)
    await dispatch(ctl, await venue.executor.fetch_order_event(SYMBOL, ptp.order_id))
    assert ctl._active_position_get(SYMBOL, MARKET) is None
    assert await venue.evidence.is_flat()
    venue.owner.quarantine.assert_not_awaited()
    assert records.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "contradiction", ["wrong-size", "wrong-price", "not-reduce-only", "unknown-sibling"]
)
async def test_terminal_event_contradiction_never_cleans_unrelated_orders(
    logged_rise, monkeypatch, contradiction
):
    venue = logged_rise
    ctl, pos = await create_tp(venue, ".003331", "47600.0", "47743.1")
    records = finalizer(venue, ctl, monkeypatch)
    ptp = pos.partial_tp_orders[0]
    if contradiction == "unknown-sibling":
        await venue.limit("BUY", ".001", "47400.0", "untracked-order")
    venue.match(ptp.order_id, ".003331", "47743.1")
    event = await venue.executor.fetch_order_event(SYMBOL, ptp.order_id)
    if contradiction == "wrong-size":
        event["o"]["q"] = ".003332"
    elif contradiction == "wrong-price":
        event["o"]["p"] = "47743.2"
    elif contradiction == "not-reduce-only":
        event["o"]["R"] = False
    before = len(venue.writes)
    await dispatch(ctl, event)
    assert ctl._active_position_get(SYMBOL, MARKET) is pos
    assert records.await_count == 0 and before == len(venue.writes)
    venue.owner.quarantine.assert_awaited()


@pytest.mark.asyncio
async def test_managed_ccxt_exact_tp_still_uses_existing_delta(
    logged_rise, monkeypatch
):
    """Compare only dispatcher/delta/finalizer call, with finalizer stubbed."""
    ctl, pos = await create_tp(logged_rise, ".003331", "47600.0", "47743.1")
    finalizer(logged_rise, ctl, monkeypatch)
    ptp = pos.partial_tp_orders[0]
    cex_executor = SimpleNamespace(
        exchange_id="binance", managed_exit_trades=AsyncMock()
    )
    ctl._executor_for_market_type = lambda *_a, **_kw: cex_executor
    ctl._try_native_exit_before_quarantine = AsyncMock()
    ctl._handle_final_exit = AsyncMock()
    event = {
        "e": "ORDER_TRADE_UPDATE",
        "o": {
            "s": SYMBOL,
            "i": ptp.order_id,
            "c": ptp.client_order_id,
            "S": "SELL",
            "o": "LIMIT",
            "ot": "LIMIT",
            "X": "FILLED",
            "x": "TRADE",
            "R": True,
            "q": ".003331",
            "z": ".003331",
            "p": "47743.1",
            "ap": "47743.1",
            "l": ".003331",
            "L": "47743.1",
            "n": ".001",
            "N": "USDT",
            "rp": ".4766661",
            "t": 1234,
        },
    }
    await dispatch(ctl, event)
    ctl._try_native_exit_before_quarantine.assert_not_awaited()
    cex_executor.managed_exit_trades.assert_not_awaited()
    assert pos.remaining_quantity == 0
    assert pos.managed_tp_fills[ptp.order_id]["final"]
    assert D(pos.managed_tp_fills[ptp.order_id]["quantity"]) == D(".003331")
    assert D(pos.managed_tp_fills[ptp.order_id]["commission"]) == D(".001")
    ctl._handle_final_exit.assert_awaited_once()
    assert ctl._handle_final_exit.await_args.args[1] == "ALL_TP_CLOSED_BY_TP_1"
    logged_rise.owner.quarantine.assert_not_awaited()
