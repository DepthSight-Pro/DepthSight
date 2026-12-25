from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot_module.exchanges.native.catalog import (
    NativeReadUnavailable,
    NativeVenueError,
    network_for,
)
from bot_module.exchanges.native.order_evidence import NativeOrderEvidence
from bot_module.exchanges.native.ownership_bridge import (
    OwnershipJournalBridge,
    account_scope,
)
from bot_module.exchanges.native.public import NativePublicMarket
from bot_module.trading_ownership import (
    NativeWritePaused,
    OrderWrite,
    OwnedExecutor,
    TradingOwnership,
    TradingWriteBlocked,
)

NET = network_for("risex_testnet")
ACCOUNT = "0x" + "ab" * 20
SCOPE = account_scope(NET, ACCOUNT)
FLAT = {"active_positions": {}, "timestamp": 1}
EMPTY = ({}, {})
OPEN = ({"BTCUSDT": (Decimal("1"), Decimal("100"))}, {})


class Response:
    def __init__(self, status, text="{}"):
        self.status = status
        self.text = AsyncMock(return_value=text)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [408, 429, 500, 503])
async def test_native_get_retryable_status_is_typed(status):
    public = NativePublicMarket(
        "risex_testnet", session=SimpleNamespace(get=lambda *a, **kw: Response(status))
    )
    with pytest.raises(NativeReadUnavailable):
        await public.get("/v1/positions")


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 401, 403, 404])
async def test_native_get_non_retryable_status_stays_hard(status):
    public = NativePublicMarket(
        "risex_testnet", session=SimpleNamespace(get=lambda *a, **kw: Response(status))
    )
    with pytest.raises(NativeVenueError) as exc:
        await public.get("/v1/positions")
    assert not isinstance(exc.value, NativeReadUnavailable)


@pytest.mark.asyncio
async def test_native_get_timeout_not_schema():
    @asynccontextmanager
    async def timeout(*args, **kwargs):
        raise TimeoutError
        yield

    public = NativePublicMarket("risex_testnet", session=SimpleNamespace(get=timeout))
    with pytest.raises(NativeReadUnavailable):
        await public.get("/v1/positions")
    public._session = SimpleNamespace(get=lambda *a, **kw: Response(200, "not JSON"))
    with pytest.raises(ValueError) as exc:
        await public.get("/v1/positions")
    assert not isinstance(exc.value, NativeReadUnavailable)


def evidence_with(*snapshots):
    evidence = NativeOrderEvidence(
        SimpleNamespace(accounts=SimpleNamespace(network=NET, account=ACCOUNT))
    )
    evidence.account_scope = AsyncMock(return_value=SCOPE)
    evidence.obligations = AsyncMock(side_effect=snapshots)
    return evidence


@pytest.mark.asyncio
async def test_native_checkpoint_positive_mismatch_requires_identical_complete_snapshots():
    evidence = evidence_with(OPEN, EMPTY)
    with pytest.raises(NativeReadUnavailable):
        await evidence.verify_checkpoint(FLAT)
    assert evidence.obligations.await_count == 2
    evidence = evidence_with(OPEN, OPEN)
    with pytest.raises(TradingWriteBlocked):
        await evidence.verify_checkpoint(FLAT)
    assert evidence.obligations.await_count == 2
    evidence = evidence_with(EMPTY, EMPTY)
    assert await evidence.verify_checkpoint(FLAT) == EMPTY


class FakeDB:
    def __init__(self):
        self.items = {}

    async def scalar(self, query):
        return next((v for v in self.items.values() if v.resolved_at is None), None)

    async def scalars(self, query):
        return SimpleNamespace(
            all=lambda: [v for v in self.items.values() if v.resolved_at is None]
        )

    async def get(self, model, key):
        return self.items.get(key)

    def add(self, item):
        self.items[item.api_key_id, item.operation_id] = item

    async def delete(self, item):
        self.items.pop((item.api_key_id, item.operation_id))


class Sessions:
    def __init__(self):
        self.db = FakeDB()

    @asynccontextmanager
    async def __call__(self):
        yield self.db

    @asynccontextmanager
    async def begin(self):
        yield self.db


def owner_with(state="active"):
    session = Sessions()
    owner = TradingOwnership(1, 5, "hub", session, account_scope=SCOPE)
    owner.generation = 3
    row = SimpleNamespace(
        worker=owner.worker,
        generation=owner.generation,
        token=owner.token,
        state=state,
        requested_worker=None,
        account_scope=SCOPE,
        checkpoint=FLAT.copy(),
        checkpoint_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    owner.owner = AsyncMock(return_value=row)
    owner.key_is_active = AsyncMock(return_value=True)
    return owner, row, session.db


def write_intent(operation="place", *, protective=False):
    return OrderWrite(
        "place:stable" if operation == "place" else "cancel:stable",
        operation,
        "BTCUSDT",
        client_ref="stable",
        order_ref="order-123" if operation == "cancel" else None,
        algo=protective,
        increases_exposure=operation == "place" and not protective,
    )


@pytest.mark.asyncio
async def test_pause_preserves_owner_and_checkpoint_blocks_every_mutation_then_resumes():
    owner, row, db = owner_with()
    old_checkpoint = row.checkpoint.copy()
    old_time = row.checkpoint_at
    assert owner.pause_native_reads() is True
    assert owner.native_read_paused
    assert not owner.pause_native_reads()
    assert not await owner.entry_available("stable")
    for intent in (
        write_intent(),
        write_intent(protective=True),
        write_intent("cancel"),
    ):
        with pytest.raises(NativeWritePaused):
            await owner.reserve(intent)
    await owner.save_checkpoint(
        {"active_positions": {}, "timestamp": 2}, datetime.now(timezone.utc)
    )
    assert row.checkpoint == old_checkpoint and row.checkpoint_at == old_time
    assert row.state == "active" and row.generation == 3 and not db.items
    evidence = evidence_with(EMPTY, EMPTY)
    current = AsyncMock(return_value={"active_positions": {}, "timestamp": 3})
    assert await owner.resume_native_reads(evidence, FLAT, current)
    assert not owner.native_read_paused and row.state == "active"
    assert row.generation == 3 and row.checkpoint["timestamp"] == 3
    assert await owner.entry_available("stable")


@pytest.mark.asyncio
async def test_resume_stale_local_snapshot_and_recurrent_outage_keep_fence():
    owner, row, db = owner_with()
    owner.pause_native_reads()
    changed = AsyncMock(return_value={"active_positions": {"x": {"symbol": "BTCUSDT"}}})
    with pytest.raises(NativeReadUnavailable):
        await owner.resume_native_reads(evidence_with(EMPTY, EMPTY), FLAT, changed)
    assert owner.native_read_paused and row.checkpoint == FLAT

    async def repeat():
        owner.pause_native_reads()
        return FLAT

    with pytest.raises(NativeReadUnavailable):
        await owner.resume_native_reads(evidence_with(EMPTY, EMPTY), FLAT, repeat)
    assert owner.native_read_paused and row.checkpoint == FLAT


@pytest.mark.asyncio
async def test_resume_unknown_mutation_and_account_change_fail_hard():
    owner, row, db = owner_with()
    await owner.reserve(write_intent())
    owner.pause_native_reads()
    evidence = evidence_with(EMPTY, EMPTY)
    evidence.has_order = AsyncMock(return_value=False)
    with pytest.raises(TradingWriteBlocked):
        await owner.resume_native_reads(evidence, FLAT)
    assert owner.native_read_paused and len(db.items) == 1
    assert evidence.obligations.await_count == 0
    evidence.account_scope.return_value = "wrong"
    with pytest.raises(TradingWriteBlocked, match="scope"):
        await owner.resume_native_reads(evidence, FLAT)
    assert owner.native_read_paused


@pytest.mark.asyncio
async def test_startup_deferral_requires_same_claim_and_no_pending_write():
    owner, row, db = owner_with("starting")
    old_time = row.checkpoint_at
    assert await owner.defer_native_read_startup()
    assert row.state == "assigned" and row.token is None and row.generation == 3
    assert row.checkpoint == FLAT and row.checkpoint_at == old_time
    owner, row, db = owner_with()
    await owner.reserve(write_intent())
    row.state = "starting"
    assert not await owner.defer_native_read_startup()
    assert row.state == "starting" and row.token == owner.token


@pytest.mark.asyncio
async def test_read_pause_after_reservation_releases_proven_unsent_slot():
    owner, row, db = owner_with()
    original = owner.reserve

    async def reserve_pause(intent):
        await original(intent)
        owner.pause_native_reads()

    owner.reserve = reserve_pause
    executor = OwnedExecutor(
        SimpleNamespace(market_type="futures_usdtm", exchange_id="risex"), owner
    )
    send = AsyncMock(return_value={"orderId": 1})
    with pytest.raises(NativeWritePaused):
        await executor.write(write_intent(), send)
    assert not send.await_count and not db.items and owner.native_read_paused


@pytest.mark.asyncio
async def test_pause_during_native_preflight_last_boundary_releases_unsent():
    owner, row, db = owner_with()
    executor = OwnedExecutor(
        SimpleNamespace(market_type="futures_usdtm", exchange_id="risex"), owner
    )
    bridge = OwnershipJournalBridge(NET, ACCOUNT)
    sent = []

    async def request():
        owner.pause_native_reads()
        await bridge.reserve_once(
            ("risex", "testnet", str(NET.chain_id), ACCOUNT, "stable"), ()
        )
        sent.append(True)
        return {"orderId": 1}

    with pytest.raises(NativeWritePaused):
        await executor.write(write_intent(), request)
    assert not sent and not db.items and owner.native_read_paused


@pytest.mark.asyncio
async def test_read_error_after_lease_consumed_keeps_durable_unknown_mutation():
    owner, row, db = owner_with()
    executor = OwnedExecutor(
        SimpleNamespace(market_type="futures_usdtm", exchange_id="risex"), owner
    )
    bridge = OwnershipJournalBridge(NET, ACCOUNT)

    async def request():
        await bridge.reserve_once(
            ("risex", "testnet", str(NET.chain_id), ACCOUNT, "stable"), ()
        )
        raise NativeReadUnavailable("post-write read unavailable")

    with pytest.raises(TimeoutError, match="awaiting reconciliation") as exc:
        await executor.write(write_intent(), request)
    assert not isinstance(exc.value, NativeWritePaused)
    assert len(db.items) == 1 and next(iter(db.items.values())).resolved_at is None


@pytest.mark.asyncio
async def test_quarantine_precedence_only_matching_owner_clears_ephemeral_pause():
    owner, row, db = owner_with()
    owner.pause_native_reads()
    await owner.quarantine()
    assert row.state == "quarantined" and not owner.native_read_paused
    assert not owner.pause_native_reads()
    owner, row, db = owner_with()
    owner.pause_native_reads()
    row.generation += 1
    await owner.quarantine()
    assert owner.native_read_paused


@pytest.mark.asyncio
async def test_signed_stop_requires_same_negative_native_snapshot():
    owner, _, _ = owner_with()
    evidence = evidence_with(EMPTY, OPEN)
    executor = OwnedExecutor(
        SimpleNamespace(market_type="futures_usdtm", exchange_id="risex"),
        owner,
        evidence,
    )
    with pytest.raises(NativeReadUnavailable):
        await executor.signed_stop_price("BTCUSDT", "sl", True, OPEN[0]["BTCUSDT"])
    assert evidence.obligations.await_count == 2
    evidence.obligations = AsyncMock(side_effect=[EMPTY, EMPTY])
    with pytest.raises(TradingWriteBlocked):
        await executor.signed_stop_price("BTCUSDT", "sl", True, OPEN[0]["BTCUSDT"])
    assert evidence.obligations.await_count == 2


@pytest.mark.asyncio
async def test_stop_replacement_read_outage_after_ack_is_hard(monkeypatch):
    monkeypatch.setattr("bot_module.trading_ownership.asyncio.sleep", AsyncMock())
    owner, _, _ = owner_with()
    positions = OPEN[0]
    old = (
        "SELL",
        True,
        False,
        "STOP_MARKET",
        Decimal(1),
        Decimal(90),
        Decimal(0),
        Decimal(0),
    )
    evidence = evidence_with(
        (positions, {("BTCUSDT", True, "old"): old}),
        NativeReadUnavailable("unavailable after placement"),
    )
    executor = OwnedExecutor(
        SimpleNamespace(market_type="futures_usdtm", exchange_id="risex"),
        owner,
        evidence,
    )

    async def read_forever_unavailable_after_first():
        if evidence.obligations.await_count == 1:
            return positions, {("BTCUSDT", True, "old"): old}
        raise NativeReadUnavailable("unavailable after placement")

    evidence.obligations.side_effect = read_forever_unavailable_after_first
    executor.place_order = AsyncMock(return_value={"algoId": "replacement"})
    with pytest.raises(
        TradingWriteBlocked, match="replacement outcome requires reconciliation"
    ) as exc:
        await executor.replace_native_stop(
            "BTCUSDT", "old", positions["BTCUSDT"], Decimal(95)
        )
    assert not isinstance(exc.value, NativeWritePaused)
    assert executor.place_order.await_count == 1


@pytest.mark.asyncio
async def test_stop_replacement_read_outage_before_first_write_is_typed(monkeypatch):
    monkeypatch.setattr("bot_module.trading_ownership.asyncio.sleep", AsyncMock())
    owner, _, _ = owner_with()
    evidence = evidence_with()
    evidence.obligations.side_effect = NativeReadUnavailable(
        "unavailable before placement"
    )
    executor = OwnedExecutor(
        SimpleNamespace(market_type="futures_usdtm", exchange_id="risex"),
        owner,
        evidence,
    )
    executor.place_order = AsyncMock()
    with pytest.raises(NativeReadUnavailable):
        await executor.replace_native_stop(
            "BTCUSDT", "old", OPEN[0]["BTCUSDT"], Decimal(95)
        )
    assert not executor.place_order.await_count


@pytest.mark.asyncio
async def test_cancel_replacement_after_ack_read_outage_hard(monkeypatch):
    monkeypatch.setattr("bot_module.trading_ownership.asyncio.sleep", AsyncMock())
    owner, _, _ = owner_with()
    evidence = evidence_with()
    evidence.cancel_is_terminal = AsyncMock(
        side_effect=NativeReadUnavailable("after cancel")
    )
    executor = OwnedExecutor(
        SimpleNamespace(market_type="futures_usdtm", exchange_id="risex"),
        owner,
        evidence,
    )
    executor.cancel_order = AsyncMock(return_value={"status": "CANCELED"})
    with pytest.raises(
        TradingWriteBlocked, match="cancellation outcome requires reconciliation"
    ):
        await executor._cancel_for_replacement("BTCUSDT", "old", None, False)
    assert executor.cancel_order.await_count == 1
