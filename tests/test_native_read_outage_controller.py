"""Regression: a failed Decibel account read is not a missing order or fill."""

import asyncio
from decimal import Decimal as D
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot_module.controller import (
    ActivePositionMap,
    DcaOrderInfo,
    LivePosition,
    PartialTpOrderInfo,
    SignalDirection,
    TradingController,
)
from bot_module.exchanges.native.catalog import NativeReadUnavailable, network_for
from bot_module.exchanges.native.order_evidence import NativeOrderEvidence
from bot_module.trading_ownership import OwnedExecutor, TradingWriteBlocked


# Exact quantities/order IDs from the reported two DCA cancellation receipts.
DCA_1 = "170145163883353952661751019251433472000"
DCA_2 = "170145168953956352640605736972956205056"
SYMBOL = "BTCUSDT"
SCOPE = "decibel:testnet:test-account"
SIZE = D("0.02926")
PRICE = D("47143")


class Owner:
    """Only replace the persistent DB boundary; exercise actual native read code."""

    def __init__(self):
        self.native_read_paused = False
        self.quarantined = False
        self.account_scope = SCOPE
        self.quarantine = AsyncMock(side_effect=self._quarantine)
        self.save_checkpoint = AsyncMock()
        self.resume_native_reads = AsyncMock(side_effect=self._resume)

    def pause_native_reads(self):
        if not self.quarantined:
            self.native_read_paused = True

    async def is_quarantined(self):
        return self.quarantined

    async def _quarantine(self):
        self.quarantined = True
        self.native_read_paused = False

    async def _resume(self, evidence, snapshot, snapshot_current=None):
        await evidence.verify_checkpoint(snapshot)
        latest = await snapshot_current()
        assert latest["active_positions"] == snapshot["active_positions"]
        self.native_read_paused = False
        return True


def obligations(include_stop=True):
    positions = {SYMBOL: (SIZE, PRICE)}
    orders = {
        (SYMBOL, False, "known-tp"): (
            "SELL",
            True,
            False,
            "LIMIT",
            SIZE,
            D(0),
            D("47300"),
            D(0),
        ),
        (SYMBOL, False, DCA_1): (
            "BUY",
            False,
            False,
            "LIMIT",
            D(".03803"),
            D(0),
            D("46954"),
            D(0),
        ),
        (SYMBOL, False, DCA_2): (
            "BUY",
            False,
            False,
            "LIMIT",
            D(".04944"),
            D(0),
            D("46709"),
            D(0),
        ),
    }
    if include_stop:
        orders[(SYMBOL, True, "known-stop")] = (
            "SELL",
            True,
            False,
            "STOP_MARKET",
            SIZE,
            D("46435"),
            D(0),
            D(0),
        )
    return positions, orders


def rig(venue="decibel_testnet"):
    pos = LivePosition(
        symbol=SYMBOL,
        direction=SignalDirection.LONG,
        entry_price=float(PRICE),
        initial_quantity=float(SIZE),
        remaining_quantity=float(SIZE),
        entry_time=time.time() - 600,
        strategy="VisualBuilderStrategy",
        status="OPEN",
        time_status_open=time.time() - 600,
        mode="live",
        entry_order_id="entry-ref",
        entry_client_order_id="x-entry-observed",
        current_sl_order_id="known-stop",
        current_sl_price=46435,
        is_sl_algo_order=True,
        managed_native_entry_price=str(PRICE),
        dca_orders=[
            DcaOrderInfo(46954, 0.03803, DCA_1, "x-dca-1"),
            DcaOrderInfo(46709, 0.04944, DCA_2, "x-dca-2"),
        ],
        dca_order_ids=[DCA_1, DCA_2],
        partial_tp_orders=[
            PartialTpOrderInfo(
                47300,
                1.0,
                float(SIZE),
                "known-tp",
                "x-ptp",
                native_limit_price="47300",
                native_orig_quantity=str(SIZE),
            )
        ],
    )
    state = ActivePositionMap()
    state["futures_usdtm:" + SYMBOL] = pos
    owner = Owner()
    evidence = object.__new__(NativeOrderEvidence)
    evidence.network = network_for(venue)
    evidence.obligations = AsyncMock(return_value=obligations())
    evidence.account_scope = AsyncMock(return_value=SCOPE)
    executor = object.__new__(OwnedExecutor)
    executor.owner, executor.evidence = owner, evidence
    executor.executor = SimpleNamespace(exchange_id=evidence.network.venue)
    executor.cancel_order = AsyncMock()
    executor.place_order = AsyncMock()
    executor.contain_quarantine = AsyncMock()

    ctl = object.__new__(TradingController)
    ctl._active_positions = state
    ctl._positions_dict_lock = asyncio.Lock()
    ctl._get_lock_for_position = lambda *_: asyncio.Lock()
    ctl._executor_for_market_type = lambda *_a, **_k: executor
    ctl.trading_checkpoint = (owner, evidence)
    ctl.api_key_name, ctl.api_key_id, ctl.user_id = evidence.network.venue, 71, 186
    ctl.user_telegram_chat_id = None
    ctl.telegram_notifier = None
    ctl.loop = asyncio.get_running_loop()
    ctl.sl_placement_grace_period = 20
    ctl._recover_native_entries = AsyncMock(return_value=False)
    ctl._try_native_exit_before_quarantine = AsyncMock(return_value=False)
    ctl._reconcile_native_position_exit = AsyncMock()
    ctl._contain_managed_quarantine = AsyncMock()
    ctl._recover_stuck_closing_positions = AsyncMock()
    ctl._streamless_poll_once = AsyncMock()
    ctl._capture_runtime_state = AsyncMock(
        side_effect=lambda: {
            "active_positions": {f"futures_usdtm:{SYMBOL}": pos.to_dict()},
            "running_strategies": [],
            "timestamp": time.time(),
        }
    )
    return ctl, owner, evidence, executor, pos


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "venue", ["decibel_testnet", "risex_testnet", "decibel", "risex"]
)
async def test_protected_position_http500_repeat_and_exact_recovery(venue):
    ctl, owner, evidence, executor, pos = rig(venue)
    ctl.telegram_notifier = SimpleNamespace(bot_error=AsyncMock())
    initial = pos.to_dict()
    error = NativeReadUnavailable("HTTP 500: account read")
    evidence.obligations.side_effect = error
    # 02:49:06 first failed stop audit; no read is accepted as proof of absence.
    await ctl._check_and_close_positions_without_sl()
    assert owner.native_read_paused and not owner.quarantined
    ctl._recover_native_entries.assert_not_awaited()
    owner.quarantine.assert_not_awaited()
    ctl._contain_managed_quarantine.assert_not_awaited()
    # Reconciliation and another stop tick cannot restart containment.
    await ctl._reconcile_positions_with_exchange()
    await ctl._check_and_close_positions_without_sl()
    assert evidence.obligations.await_count == 1
    # 02:49:14 / 18 / 22 retry attempts remain read-only with backoff.
    for _ in range(3):
        await ctl._retry_native_read_pause()
        assert owner.native_read_paused
        assert ctl._native_read_pause_state["delay"] <= 30
    # User requests and normal checkpoint publication must not modify obligations.
    await ctl.close_position(SYMBOL, "MANUAL_CLOSE_API", "futures_usdtm")
    ctl._reconcile_native_position_exit.assert_not_awaited()
    ctl.redis_client = AsyncMock()
    ctl.redis_key_runtime_state = "synthetic-view"
    await ctl._save_runtime_state()
    owner.save_checkpoint.assert_not_awaited()
    assert pos.to_dict() == initial
    # 02:50:22 service returns. Two complete exact observations match the
    # actual old exposure and both surviving sibling orders, not a guessed flat.
    evidence.obligations.side_effect = [obligations(), obligations()]
    await ctl._retry_native_read_pause()
    assert not owner.native_read_paused and not owner.quarantined
    assert ctl._native_read_pause_state is None
    assert pos.to_dict() == initial
    owner.quarantine.assert_not_awaited()
    ctl._contain_managed_quarantine.assert_not_awaited()
    executor.cancel_order.assert_not_awaited()
    executor.place_order.assert_not_awaited()
    await asyncio.sleep(0)
    assert [
        call.kwargs["severity"]
        for call in ctl.telegram_notifier.bot_error.await_args_list
    ] == ["warning", "info"]


@pytest.mark.asyncio
async def test_checkpoint_http500_pauses_instead_of_fencing():
    ctl, owner, evidence, _, _ = rig()
    evidence.obligations.side_effect = NativeReadUnavailable("HTTP 500")
    await ctl._reconcile_positions_with_exchange()
    assert owner.native_read_paused
    owner.quarantine.assert_not_awaited()
    ctl._streamless_poll_once.assert_not_awaited()
    ctl._contain_managed_quarantine.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_stop_then_second_read_outage_does_not_confirm_absence():
    ctl, owner, evidence, _, _ = rig()
    evidence.obligations.side_effect = [
        obligations(include_stop=False),
        NativeReadUnavailable("HTTP 503"),
    ]
    await ctl._check_and_close_positions_without_sl()
    assert owner.native_read_paused
    owner.quarantine.assert_not_awaited()


@pytest.mark.asyncio
async def test_consistent_confirmed_missing_stop_still_hard_fences():
    ctl, owner, evidence, _, _ = rig()
    evidence.obligations.return_value = obligations(include_stop=False)
    await ctl._check_and_close_positions_without_sl()
    owner.quarantine.assert_awaited_once()
    assert owner.quarantined and not owner.native_read_paused


@pytest.mark.asyncio
async def test_resume_with_genuine_ladder_mismatch_keeps_hard_safety():
    ctl, owner, evidence, _, _ = rig()
    evidence.obligations.side_effect = NativeReadUnavailable("HTTP 500")
    await ctl._check_and_close_positions_without_sl()
    pos, orders = obligations()
    orders.pop((SYMBOL, False, DCA_2))
    evidence.obligations.side_effect = [(pos, orders), (pos, orders)]
    await ctl._retry_native_read_pause()
    owner.quarantine.assert_awaited_once()
    ctl._contain_managed_quarantine.assert_awaited_once()
    assert owner.quarantined


@pytest.mark.asyncio
async def test_prolonged_unavailability_warns_without_claiming_or_cancelling_stop():
    ctl, owner, evidence, executor, _ = rig()
    ctl.telegram_notifier = SimpleNamespace(bot_error=AsyncMock())
    evidence.obligations.side_effect = NativeReadUnavailable("HTTP 500")
    await ctl._check_and_close_positions_without_sl()
    await asyncio.sleep(0)
    ctl._native_read_pause_state["started"] -= 125
    ctl._native_read_pause_state["warning_at"] -= 125
    await ctl._retry_native_read_pause()
    await asyncio.sleep(0)
    assert ctl.telegram_notifier.bot_error.await_count == 2
    assert all(
        call.kwargs["severity"] == "warning"
        for call in ctl.telegram_notifier.bot_error.await_args_list
    )
    assert owner.native_read_paused
    owner.quarantine.assert_not_awaited()
    executor.cancel_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_managed_ccxt_positive_mismatch_unchanged():
    ctl, owner, evidence, executor, _ = rig()
    # A non-native managed executor keeps its preexisting safety behavior.
    executor.evidence = SimpleNamespace()
    executor.signed_stop_price = AsyncMock(
        side_effect=TradingWriteBlocked("stop missing")
    )
    await ctl._check_and_close_positions_without_sl()
    owner.quarantine.assert_awaited_once()
    assert not owner.native_read_paused


# Decibel Testnet 05:24 UTC: the filled TP flattened the position, but two
# signed DCA cancels consumed the watchdog's former shared proof deadline.
_TP_RACE_ENTRY = "x-entry-38af9c27fe424bde25d994f8"
_TP_RACE_FILL = "170145168953956352389261236706067087360"
_TP_RACE_STOP = "170145174024558753497343669551119728640"
_TP_RACE_MARKET = "futures_usdtm"


def _exit_watchdog_rig():
    from contextlib import asynccontextmanager

    from bot_module.trading_ownership import TradingOwnership

    ctl, owner, evidence, executor, pos = rig()
    pos.entry_client_order_id = _TP_RACE_ENTRY
    pos.entry_price = 47159.0
    pos.managed_native_entry_price = "47159"
    pos.initial_quantity = pos.remaining_quantity = 0.01093
    pos.current_sl_order_id = _TP_RACE_STOP
    pos.current_sl_price = 46876.0
    pos.partial_tp_orders[0].order_id = _TP_RACE_FILL
    pos.partial_tp_orders[0].quantity = 0.01093
    pos.partial_tp_orders[0].target_price = 47301.0
    pos.partial_tp_orders[0].native_orig_quantity = ".01093"
    pos.partial_tp_orders[0].native_limit_price = "47301"
    pos.dca_orders[0].order_id = "170145168953956349561472633884595191808"
    pos.dca_orders[0].quantity, pos.dca_orders[0].target_price = 0.0142, 47064.0
    pos.dca_orders[1].order_id = "170145168953956351719100490511665856512"
    pos.dca_orders[1].quantity, pos.dca_orders[1].target_price = 0.01847, 46942.0
    pos.dca_order_ids = [dca.order_id for dca in pos.dca_orders]
    owner._native_exit_checks = 0
    owner.write_lock = asyncio.Lock()
    owner.hold_native_exit_check = TradingOwnership.hold_native_exit_check.__get__(
        owner
    )

    ctl._symbol_locks = {}
    del ctl._get_lock_for_position
    del ctl._try_native_exit_before_quarantine
    del ctl._reconcile_native_position_exit
    ctl._last_position_close_time_per_symbol = {}
    ctl.executors = {"live": executor}
    ctl.market_executors = {_TP_RACE_MARKET: executor}
    ctl.rm = SimpleNamespace(update_trade_result=AsyncMock())
    ctl.trade_logger = SimpleNamespace(log_event=lambda **_: None)
    ctl._record_managed_hedge_close = AsyncMock()
    ctl._closing_managed_symbols = set()
    ctl.realtime_ml_logger = None
    ctl._publish_state_to_redis = AsyncMock()
    ctl._publish_trades_event = AsyncMock()
    ctl._save_runtime_state = AsyncMock()
    ctl._accumulate_realized_pnl = lambda *_: None

    @asynccontextmanager
    async def session():
        yield SimpleNamespace(commit=AsyncMock())

    ctl._owned_session = session

    executor.executor.sandbox = True
    executor.cancel_all_open_orders = AsyncMock()
    executor._cancel_for_replacement = AsyncMock()
    evidence.stop_execution_ref = AsyncMock(return_value=None)
    return ctl, owner, evidence, executor, pos


def _exit_order(ref, side, reduce, *, quantity=".01093", price="47301"):
    return {
        "e": "ORDER_TRADE_UPDATE",
        "o": {
            "s": SYMBOL,
            "i": ref,
            "c": "exact-" + ref,
            "S": side,
            "R": reduce,
            "x": "TRADE",
            "X": "FILLED",
            "q": quantity,
            "z": quantity,
            "ap": price,
        },
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_exit", [False, True])
async def test_flat_exit_with_slow_sibling_cancels_does_not_quarantine(
    monkeypatch, stop_exit
):
    from bot_module import controller as module

    # Scale the two independent time budgets to exercise the deadline without
    # sleeping for seconds of real exchange latency in the offline suite.
    monkeypatch.setattr(module, "_NATIVE_EXIT_PROOF_SECONDS", 0.08, raising=False)
    monkeypatch.setattr(
        module, "_NATIVE_EXIT_SIBLING_CLEANUP_SECONDS", 2.0, raising=False
    )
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
    ctl, owner, evidence, executor, pos = _exit_watchdog_rig()
    terminal_ref = "verified-stop-execution" if stop_exit else _TP_RACE_FILL
    exit_price = "46876" if stop_exit else "47301"
    reason = "STOP_LOSS" if stop_exit else "TAKE_PROFIT"
    if stop_exit:
        evidence.stop_execution_ref.return_value = terminal_ref
    entries = {
        (SYMBOL, False, order.order_id): (
            "BUY",
            False,
            False,
            "LIMIT",
            D(str(order.quantity)),
            D(0),
            D(str(order.target_price)),
            D(0),
        )
        for order in pos.dca_orders
    }
    remaining = entries.copy()
    protection_ref = (
        (SYMBOL, False, _TP_RACE_FILL) if stop_exit else (SYMBOL, True, _TP_RACE_STOP)
    )
    remaining[protection_ref] = (
        "SELL",
        True,
        False,
        "LIMIT" if stop_exit else "STOP_MARKET",
        D(".01093"),
        D(0) if stop_exit else D("46876"),
        D("47301") if stop_exit else D(0),
        D(0),
    )
    cleanup_entered = asyncio.Event()
    release_cleanup = asyncio.Event()

    async def cancel_siblings(refs):
        assert refs == entries.keys()
        assert owner._native_exit_checks == 1 and not owner.quarantined
        cleanup_entered.set()
        await release_cleanup.wait()
        for ref in sorted(refs):
            remaining.pop(ref)
        return {}, remaining.copy()

    async def cancel_protection(symbol, ref, client_ref, algo):
        assert owner._native_exit_checks >= 1
        assert (symbol, algo, ref) == protection_ref
        remaining.pop(protection_ref)

    async def order(symbol, ref):
        assert symbol == SYMBOL
        if ref == pos.entry_order_id:
            assert not (entries.keys() & remaining.keys())
            return _exit_order(ref, "BUY", False, price="47159")
        if ref == terminal_ref:
            return _exit_order(ref, "SELL", True, price=exit_price)
        return None

    evidence.obligations.side_effect = lambda: ({}, remaining.copy())
    executor.contain_quarantine.side_effect = cancel_siblings
    executor._cancel_for_replacement.side_effect = cancel_protection
    executor.fetch_order_event = AsyncMock(side_effect=order)
    executor.managed_exit_trades = AsyncMock(
        return_value=[
            {
                "id": "exact-fill",
                "side": "sell",
                "timestamp": 1798089854396,
                "amount": ".01093",
                "price": exit_price,
                "fee": {"cost": ".077549", "currency": "USDC"},
            }
        ]
    )

    check = asyncio.create_task(ctl._check_and_close_positions_without_sl())
    try:
        await asyncio.wait_for(cleanup_entered.wait(), 1.0)
        # An overlapping watchdog sees the existing proof owner, not a new
        # error, and must not start another DCA cancellation or finalizer.
        await ctl._check_and_close_positions_without_sl()
        await asyncio.sleep(0.1)
        assert not check.done() and owner._native_exit_checks == 1
        owner.quarantine.assert_not_awaited()
        records.assert_not_awaited()
    finally:
        release_cleanup.set()
        await check

    owner.quarantine.assert_not_awaited()
    ctl._contain_managed_quarantine.assert_not_awaited()
    executor.contain_quarantine.assert_awaited_once()
    executor._cancel_for_replacement.assert_awaited_once()
    executor.cancel_all_open_orders.assert_not_awaited()
    executor.place_order.assert_not_awaited()
    records.assert_awaited_once()
    trade = records.await_args.kwargs["trade_data"]
    assert (trade["exit_reason"], trade["exit_price"], trade["quantity"]) == (
        reason,
        float(exit_price),
        0.01093,
    )
    assert (
        not ctl._active_positions and not remaining and owner._native_exit_checks == 0
    )
    # A late copy of the same proven exit cannot write another closed trade.
    await ctl._handle_final_exit(
        SYMBOL,
        reason,
        float(exit_price),
        0.077549,
        "USDC",
        terminal_ref,
        "late-copy",
        market_type=_TP_RACE_MARKET,
        price_source="native_execution_history",
        expected_native_entry=_TP_RACE_ENTRY,
        closed_quantity=0.01093,
    )
    records.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("same_entry_id", [False, True])
async def test_old_watchdog_result_cannot_fence_or_cancel_for_new_position(
    same_entry_id,
):
    from copy import copy

    ctl, owner, evidence, executor, pos = _exit_watchdog_rig()
    new = copy(pos)
    if not same_entry_id:
        new.entry_client_order_id = "x-entry-next"
    observed = asyncio.Event()
    release_read = asyncio.Event()
    reads = 0

    async def stop_read(*_):
        nonlocal reads
        reads += 1
        if reads == 2:
            observed.set()
            await release_read.wait()
        raise TradingWriteBlocked("Cannot confirm managed position")

    executor.signed_stop_price = AsyncMock(side_effect=stop_read)
    check = asyncio.create_task(ctl._check_and_close_positions_without_sl())
    try:
        await asyncio.wait_for(observed.wait(), 1.0)
        async with ctl._get_lock_for_position(SYMBOL, _TP_RACE_MARKET):
            ctl._active_position_set(new)
    finally:
        release_read.set()
        await check

    owner.quarantine.assert_not_awaited()
    evidence.obligations.assert_not_awaited()
    executor.contain_quarantine.assert_not_awaited()
    assert ctl._active_position_get(SYMBOL, _TP_RACE_MARKET) is new


@pytest.mark.asyncio
async def test_duplicate_stop_check_defers_to_active_exit_reconciler():
    ctl, owner, evidence, executor, _ = _exit_watchdog_rig()
    ctl._native_exit_reconciles = {ctl._position_key(SYMBOL, _TP_RACE_MARKET)}
    evidence.obligations.return_value = ({}, {})
    await ctl._check_and_close_positions_without_sl()
    owner.quarantine.assert_not_awaited()
    executor.contain_quarantine.assert_not_awaited()
    assert owner._native_exit_checks == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("still_open", [False, True])
async def test_open_unprotected_or_unknown_sibling_still_fences(still_open):
    ctl, owner, evidence, executor, _ = _exit_watchdog_rig()
    evidence.obligations.return_value = (
        {SYMBOL: (D(".01093"), D("47159"))} if still_open else {},
        {
            (SYMBOL, False, "untracked-order"): (
                "BUY",
                False,
                False,
                "LIMIT",
                D(".0142"),
                D(0),
                D("47064"),
                D(0),
            )
        },
    )
    await ctl._check_and_close_positions_without_sl()
    owner.quarantine.assert_awaited_once()
    executor.contain_quarantine.assert_not_awaited()
    executor.place_order.assert_not_awaited()
    assert owner.quarantined and owner._native_exit_checks == 0


@pytest.mark.asyncio
async def test_missing_exit_proof_does_not_release_hard_safety(monkeypatch):
    from bot_module import controller as module

    monkeypatch.setattr(module, "_NATIVE_EXIT_PROOF_SECONDS", 0.05)
    ctl, owner, evidence, executor, pos = _exit_watchdog_rig()
    evidence.obligations.return_value = ({}, {})
    executor.fetch_order_event = AsyncMock(return_value=None)
    await ctl._check_and_close_positions_without_sl()
    owner.quarantine.assert_awaited_once()
    assert owner.quarantined and owner._native_exit_checks == 0
    assert pos.status == "NATIVE_EXIT_UNVERIFIED" and pos.remaining_quantity == 0.01093
    ctl.rm.update_trade_result.assert_not_awaited()
    executor.contain_quarantine.assert_not_awaited()
    executor.place_order.assert_not_awaited()
