"""Resume only a fenced, verifiably flat native Testnet account on Start."""

import asyncio
import logging
import re
import time
from datetime import timezone
from functools import partial

import aiohttp
from sqlalchemy import (
    Column,
    DateTime,
    Integer,
    JSON,
    MetaData,
    String,
    Table,
    insert,
    select,
)

from api import models
from api.database import AsyncSessionLocal
from api.decibel_quarantine_proof import (
    FENCED_WRITE_AGE_SECONDS,
    PendingDecibelProtection,
    delegate_sequence,
    prove_no_committed_decibel_protection,
)
from api.native_canary_journal import canary_attempts
from api.native_wallet_store import WalletStore
from api.risex_quarantine_proof import (
    RecoveryMarket,
    reconcile_interrupted_risex,
    require_fresh_risex_response,
)
from api.security import decrypt_data
from bot_module.exchanges.native.accounts import NativeAccounts
from bot_module.exchanges.native.catalog import (
    NativeVenueError,
    aptos_address,
    decimal,
    integer,
    network_for,
)
from bot_module.exchanges.native.decibel_deployments import decibel_package
from bot_module.exchanges.native.ownership_bridge import account_scope
from bot_module.exchanges.native.public import NativePublicMarket
from bot_module.exchanges.native.runtime import native_testnet_hub_key_allowed
from bot_module.exchanges.native.wallet_protocol import OwnerProtocol
from bot_module.trading_ownership import OwnedExecutor, now

logger = logging.getLogger(__name__)
NATIVE_TESTNET_EXCHANGES = frozenset({"decibel_testnet", "risex_testnet"})
FENCED_STATES = frozenset({"quarantined", "recovery_needed"})
MAX_LEDGER_AGE_SECONDS = 60
MAX_U64 = 2**64 - 1
MAX_PENDING_NATIVE_WRITES = 256
# Native TP/SL requests sign a 60-second deadline. Start counting at the
# confirmed worker fence, not merely at a journal reserve (before signing).
RISEX_FENCED_WRITE_AGE = 120
STALE_POSITION_MESSAGE = (
    "The saved position or hedge is not settled. The account remains quarantined."
)
UNRESOLVED_MESSAGE = (
    "There are unresolved exchange requests. The account remains quarantined."
)
metadata = MetaData()
recovery_records = Table(
    "native_testnet_recovery_records",
    metadata,
    Column("api_key_id", Integer, primary_key=True),
    Column("generation", Integer, primary_key=True),
    Column("user_id", Integer, nullable=False),
    Column("account_scope", String(80), nullable=False),
    Column("recorded_at", DateTime(timezone=True), nullable=False),
    Column("checkpoint", JSON, nullable=True),
    Column("proof", JSON, nullable=False),
    Column("exit_status", String(24), nullable=False),
)


class NativeRecoveryBlocked(Exception):
    """A message that can be shown to the authenticated account owner."""

    def __init__(self, detail, status_code=409):
        self.status_code = status_code
        super().__init__(detail)


def _checkpoint_exit_status(
    checkpoint, *, interrupted_risex=False, interrupted_single=False
):
    if checkpoint is None:
        return "not_applicable"
    if not isinstance(checkpoint, dict) or not isinstance(
        checkpoint.get("active_positions"), dict
    ):
        raise NativeRecoveryBlocked(
            "The saved trading checkpoint needs reconciliation."
        )
    positions = checkpoint["active_positions"]
    strategies = checkpoint.get("running_strategies", [])
    supported_status = {"OPEN", "NATIVE_EXIT_UNVERIFIED"}
    if interrupted_risex or interrupted_single:
        supported_status.update({"PENDING_ENTRY", "CLOSING"})
    if not isinstance(strategies, list) or any(
        not isinstance(position, dict)
        or position.get("mode") != "live"
        or position.get("status") not in supported_status
        or position.get("sl_replacement_in_progress")
        or (position.get("dca_grid_init_in_progress") and not interrupted_risex)
        or position.get("hedge_group_id")
        for position in positions.values()
    ):
        raise NativeRecoveryBlocked(STALE_POSITION_MESSAGE)
    for strategy in strategies:
        config = strategy.get("config_data", {}) if isinstance(strategy, dict) else None
        if not isinstance(config, dict):
            raise NativeRecoveryBlocked(
                "The saved strategy state needs reconciliation."
            )
        hedge = config.get("hedge")
        if hedge is not None and (not isinstance(hedge, dict) or hedge.get("enabled")):
            raise NativeRecoveryBlocked(
                "A saved hedge requires paired reconciliation. The account remains quarantined."
            )
    return "unverified" if positions else "not_applicable"


def _write_scope(uid, key_id):
    return (
        models.TradingOrderWrite.user_id == uid,
        models.TradingOrderWrite.api_key_id == key_id,
    )


async def _pending_writes(db, uid, key_id):
    # Do not hide a corrupt/foreign unresolved journal row behind the user
    # filter, or silently retire only the first page of an old generation.
    pending = (
        await db.scalars(
            select(models.TradingOrderWrite)
            .where(
                models.TradingOrderWrite.api_key_id == key_id,
                models.TradingOrderWrite.resolved_at.is_(None),
            )
            .limit(MAX_PENDING_NATIVE_WRITES + 1)
        )
    ).all()
    if len(pending) > MAX_PENDING_NATIVE_WRITES or any(
        row.user_id != uid for row in pending
    ):
        raise NativeRecoveryBlocked(UNRESOLVED_MESSAGE)
    return pending


def _utc_time(value):
    if value.tzinfo is None:
        # PostgreSQL TIMESTAMPTZ is aware; SQLite's isolated tests store UTC.
        value = value.replace(tzinfo=timezone.utc)
    return value.timestamp()


async def _interrupted_risex_plan(db, owner, pending):
    checkpoint = owner.checkpoint
    positions = (
        checkpoint.get("active_positions") if isinstance(checkpoint, dict) else None
    )
    interrupted = isinstance(positions, dict) and any(
        isinstance(pos, dict) and pos.get("dca_grid_init_in_progress") is True
        for pos in positions.values()
    )
    if not pending and not interrupted:
        return None
    if not isinstance(positions, dict) or len(positions) != 1 or len(pending) > 2:
        raise NativeRecoveryBlocked(
            UNRESOLVED_MESSAGE if pending else STALE_POSITION_MESSAGE
        )
    _checkpoint_exit_status(checkpoint, interrupted_risex=True)
    position = next(iter(positions.values()))
    symbol, entry_ref = position.get("symbol"), position.get("entry_client_order_id")
    direction = position.get("direction")
    if (
        not isinstance(symbol, str)
        or not re.fullmatch(r"[A-Z0-9]{3,32}", symbol)
        or not isinstance(entry_ref, str)
        or not re.fullmatch(r"x-entry-(?:[0-9a-f]{14}|[0-9a-f]{24})", entry_ref)
        or direction not in {"LONG", "SHORT"}
        or any(
            name in position and type(position[name]) is not bool
            for name in (
                "dca_grid_init_in_progress",
                "sl_replacement_in_progress",
                "sl_placement_initiated",
            )
        )
        or position.get("managed_scale_in_fills")
        or position.get("grid_pending_orders")
        or position.get("dca_orders")
    ):
        raise NativeRecoveryBlocked(STALE_POSITION_MESSAGE)

    close_ref = OwnedExecutor.ladder_order_id(entry_ref, "close", "native-manual")
    order_model = models.TradingOrderWrite
    writes = (
        await db.scalars(
            select(order_model).where(
                *_write_scope(owner.user_id, owner.api_key_id),
                order_model.operation_id.in_(
                    ("place:" + entry_ref, "place:" + close_ref)
                ),
                order_model.generation == owner.generation,
            )
        )
    ).all()
    by_cid = {write.client_order_ref: write for write in writes}
    if (
        len(writes) != 2
        or set(by_cid) != {entry_ref, close_ref}
        or any(
            write.operation != "place"
            or write.is_algo is not False
            or write.symbol != symbol
            or write.operation_id != "place:" + write.client_order_ref
            for write in writes
        )
    ):
        raise NativeRecoveryBlocked(
            "The saved RISEx entry and close need exact order references."
        )

    entry_order_id = str(position.get("entry_order_id") or "")
    close_order_id = str(position.get("managed_native_close_order_id") or "")
    for reference, write in (
        (entry_order_id, by_cid[entry_ref]),
        (close_order_id, by_cid[close_ref]),
    ):
        if (
            reference
            and write.exchange_order_ref
            and reference != write.exchange_order_ref
        ):
            raise NativeRecoveryBlocked(
                "The RISEx checkpoint and order journal disagree."
            )

    stop_writes = []
    for write in pending:
        if write.operation_id == by_cid[close_ref].operation_id:
            continue  # The exact terminal close is proven below.
        if (
            write.operation != "place"
            or write.is_algo is not True
            or write.symbol != symbol
            or write.generation != owner.generation
            or not write.client_order_ref
            or not re.fullmatch(r"x-sl-[0-9a-f]{16}", write.client_order_ref)
            or write.operation_id != "place:" + write.client_order_ref
            or write.exchange_order_ref is not None
            # Initial native RISEx STOP_MARKET is enforced reduce-only in the
            # adapter. Other unresolved orders/cancels are never retired here.
        ):
            raise NativeRecoveryBlocked(UNRESOLVED_MESSAGE)
        stop_writes.append(write)
    if len(stop_writes) > 1:
        raise NativeRecoveryBlocked(UNRESOLVED_MESSAGE)
    if stop_writes:
        if (
            owner.updated_at is None
            or _utc_time(owner.updated_at) > time.time() - RISEX_FENCED_WRITE_AGE
        ):
            raise NativeRecoveryBlocked(
                "The prior RISEx stop request is still within its safety window. Retry Start in two minutes."
            )
    return {
        "symbol": symbol,
        "entry_ref": entry_ref,
        "close_ref": close_ref,
        "entry_order_id": entry_order_id or by_cid[entry_ref].exchange_order_ref or "",
        "close_order_id": close_order_id or by_cid[close_ref].exchange_order_ref or "",
        "entry_side": "BUY" if direction == "LONG" else "SELL",
        "close_side": "SELL" if direction == "LONG" else "BUY",
        "stop_creations_ms": [
            int(_utc_time(write.created_at) * 1000) for write in stop_writes
        ],
    }


async def _verified_interrupted_checkpoint(db, owner):
    """Identify one interrupted native position without claiming its exit."""
    checkpoint = owner.checkpoint
    positions = (
        checkpoint.get("active_positions") if isinstance(checkpoint, dict) else None
    )
    if not isinstance(positions, dict):
        return None
    if not any(
        isinstance(p, dict) and p.get("status") in ("PENDING_ENTRY", "CLOSING")
        for p in positions.values()
    ):
        return None
    _checkpoint_exit_status(checkpoint, interrupted_single=True)
    if len(positions) != 1:
        raise NativeRecoveryBlocked(STALE_POSITION_MESSAGE)
    key, position = next(iter(positions.items()))
    symbol, entry_ref = position.get("symbol"), position.get("entry_client_order_id")
    if (
        not isinstance(symbol, str)
        or not re.fullmatch(r"[A-Z0-9]{3,32}", symbol)
        or key not in {symbol, f"futures_usdtm:{symbol}"}
        or not isinstance(entry_ref, str)
        or not re.fullmatch(r"x-entry-(?:[0-9a-f]{14}|[0-9a-f]{24})", entry_ref)
        or position.get("direction") not in ("LONG", "SHORT")
        or position.get("market_type") not in (None, "futures_usdtm")
        or position.get("api_key_id") not in (None, owner.api_key_id)
        or position.get("user_id") not in (None, owner.user_id)
    ):
        raise NativeRecoveryBlocked(STALE_POSITION_MESSAGE)
    try:
        if decimal(position["remaining_quantity"]) < 0:
            raise NativeVenueError("Negative saved quantity")
    except (NativeVenueError, KeyError, ArithmeticError):
        raise NativeRecoveryBlocked(STALE_POSITION_MESSAGE) from None
    row = await db.get(
        models.TradingOrderWrite, (owner.api_key_id, "place:" + entry_ref)
    )
    if (
        row is None
        or row.user_id != owner.user_id
        or not 0 < row.generation <= owner.generation
        or row.operation != "place"
        or row.symbol != symbol
        or row.is_algo is not False
        or row.client_order_ref != entry_ref
        or row.resolved_at is None
        or (
            row.exchange_order_ref
            and position.get("entry_order_id")
            and row.exchange_order_ref != str(position["entry_order_id"])
        )
    ):
        raise NativeRecoveryBlocked(
            "The saved entry needs its exact resolved exchange journal."
        )
    return position, row


def _legacy_decibel_plan(owner, pending, interrupted):
    if interrupted is None or not 1 <= len(pending) <= 2:
        raise NativeRecoveryBlocked(UNRESOLVED_MESSAGE)
    position, entry = interrupted
    if (
        position.get("status") != "PENDING_ENTRY"
        or position.get("managed_scale_in_fills")
        or position.get("dca_orders")
        or position.get("grid_pending_orders")
        or position.get("current_sl_order_id")
        or position.get("managed_native_close_order_id")
        or not isinstance(position.get("partial_tp_orders", []), list)
        or any(
            not isinstance(item, dict) or item.get("order_id")
            for item in position.get("partial_tp_orders", [])
        )
    ):
        raise NativeRecoveryBlocked(UNRESOLVED_MESSAGE)
    fenced_at = _utc_time(owner.updated_at)
    if time.time() < fenced_at + FENCED_WRITE_AGE_SECONDS:
        raise NativeRecoveryBlocked(
            "The previous Decibel requests are still within their signing safety window. Retry Start in three minutes."
        )
    ptp_refs, has_stop = set(), False
    first = fenced_at
    for row in pending:
        created = _utc_time(row.created_at)
        cid = row.client_order_ref or ""
        if (
            row.generation != owner.generation
            or row.operation != "place"
            or row.symbol != position["symbol"]
            or row.exchange_order_ref is not None
            or row.operation_id != "place:" + cid
            or not _utc_time(entry.created_at) <= created <= fenced_at
        ):
            raise NativeRecoveryBlocked(UNRESOLVED_MESSAGE)
        if (
            row.is_algo is True
            and re.fullmatch(r"x-sl-[0-9a-f]{16}", cid)
            and not has_stop
        ):
            has_stop = True
        elif (
            row.is_algo is False
            and re.fullmatch(r"x-ptp-[0-9a-f]{15,16}", cid)
            and not ptp_refs
        ):
            ptp_refs.add(cid)
        else:
            raise NativeRecoveryBlocked(UNRESOLVED_MESSAGE)
        first = min(first, created)
    return {
        "earliest_reservation_utc": first,
        "not_before_utc": fenced_at + FENCED_WRITE_AGE_SECONDS,
        "ptp_refs": ptp_refs,
        "has_stop": has_stop,
    }


# Controller-generated durable IDs for supported native place/cancel
# operations. This fallback is not a mechanism for abandoning arbitrary
# manual journal entries or requests from an unknown generation.
_NATIVE_ENTRY_REF = re.compile(r"x-entry-(?:[0-9a-f]{14}|[0-9a-f]{24})")
_NATIVE_PLACE_REF = re.compile(
    r"x-(?:entry|dca|grid|scalein|sl|ptp|tp|close)-[0-9a-f]{12,24}"
)
_NATIVE_SYMBOL = re.compile(r"[A-Z0-9]{3,32}")
_NATIVE_ORDER_REF = re.compile(r"[A-Za-z0-9._:/-]{1,64}")


def _known_historical_write(row, owner, fenced_at):
    if (
        row.user_id != owner.user_id
        or row.api_key_id != owner.api_key_id
        or row.generation != owner.generation
        or type(row.is_algo) is not bool
        or not isinstance(row.symbol, str)
        or not _NATIVE_SYMBOL.fullmatch(row.symbol)
        or row.created_at is None
        or not 0 < _utc_time(row.created_at) <= fenced_at
        or row.resolved_at is not None
    ):
        return False
    cid, oid = row.client_order_ref, row.exchange_order_ref
    if oid is not None and (
        not isinstance(oid, str) or not _NATIVE_ORDER_REF.fullmatch(oid)
    ):
        return False
    if row.operation == "place":
        if (
            not isinstance(cid, str)
            or not _NATIVE_PLACE_REF.fullmatch(cid)
            or row.operation_id != "place:" + cid
        ):
            return False
        # Initial/ladder entries, bounded closes and ordinary LIMIT partial
        # TPs cannot be conditional orders. Native SLs are conditional.
        family = cid.split("-", 2)[1]
        if (
            family in {"entry", "dca", "grid", "scalein", "ptp", "close"}
            and row.is_algo
            or family == "sl"
            and not row.is_algo
        ):
            return False
        return True
    if row.operation == "cancel":
        return (
            isinstance(row.operation_id, str)
            and re.fullmatch(r"cancel:[0-9a-f]{32}", row.operation_id) is not None
            and (cid is not None or oid is not None)
            and (
                cid is None
                or isinstance(cid, str)
                and _NATIVE_PLACE_REF.fullmatch(cid) is not None
            )
        )
    return False


def _validate_fenced_write_scope(owner, pending):
    """Require valid write chronology even for an otherwise exact proof."""
    if (
        owner.updated_at is None
        or type(owner.generation) is not int
        or owner.generation <= 0
    ):
        raise NativeRecoveryBlocked(UNRESOLVED_MESSAGE)
    fenced_at = _utc_time(owner.updated_at)
    if (
        not 0 < fenced_at <= time.time()
        or (
            owner.checkpoint_at is not None
            and _utc_time(owner.checkpoint_at) > fenced_at
        )
        or any(not _known_historical_write(row, owner, fenced_at) for row in pending)
    ):
        raise NativeRecoveryBlocked(UNRESOLVED_MESSAGE)
    return fenced_at


async def _historical_flat_plan(db, owner, pending, network):
    """Validate old local identity and expiry without asserting any fill."""
    if (
        network.name != "testnet"
        or network.venue not in {"risex", "decibel"}
        or owner.state != "recovery_needed"
        or owner.token is not None
        or owner.requested_worker is not None
        or owner.worker != "hub"
        or not owner.runtime_scope
        or owner.updated_at is None
        or type(owner.generation) is not int
        or owner.generation <= 0
    ):
        raise NativeRecoveryBlocked(UNRESOLVED_MESSAGE)
    fenced_at = _validate_fenced_write_scope(owner, pending)
    checkpoint = owner.checkpoint
    if checkpoint is None:
        positions, strategies = {}, []
    elif isinstance(checkpoint, dict):
        positions = checkpoint.get("active_positions")
        strategies = checkpoint.get("running_strategies", [])
    else:
        raise NativeRecoveryBlocked(STALE_POSITION_MESSAGE)
    if not isinstance(positions, dict) or not isinstance(strategies, list):
        raise NativeRecoveryBlocked(STALE_POSITION_MESSAGE)
    seen_symbols, seen_entries = set(), set()
    pending_ids = {row.operation_id for row in pending}
    for key, position in positions.items():
        if not isinstance(position, dict):
            raise NativeRecoveryBlocked(STALE_POSITION_MESSAGE)
        symbol, entry_ref = (
            position.get("symbol"),
            position.get("entry_client_order_id"),
        )
        if (
            position.get("mode") != "live"
            or position.get("status")
            not in {
                "OPEN",
                "PENDING_ENTRY",
                "CLOSING",
                "NATIVE_EXIT_UNVERIFIED",
                "UNKNOWN_ENTRY_STATE",
            }
            or not isinstance(symbol, str)
            or not _NATIVE_SYMBOL.fullmatch(symbol)
            or key not in {symbol, f"futures_usdtm:{symbol}"}
            or symbol in seen_symbols
            or not isinstance(entry_ref, str)
            or not _NATIVE_ENTRY_REF.fullmatch(entry_ref)
            or entry_ref in seen_entries
            or position.get("direction") not in {"LONG", "SHORT"}
            or position.get("market_type") not in (None, "futures_usdtm")
            or position.get("api_key_id") not in (None, owner.api_key_id)
            or position.get("user_id") not in (None, owner.user_id)
            or position.get("hedge_group_id")
            or any(
                name in position and type(position[name]) is not bool
                for name in (
                    "dca_grid_init_in_progress",
                    "sl_replacement_in_progress",
                    "sl_placement_initiated",
                )
            )
        ):
            raise NativeRecoveryBlocked(STALE_POSITION_MESSAGE)
        seen_symbols.add(symbol)
        seen_entries.add(entry_ref)
        for family in (
            "dca_orders",
            "grid_pending_orders",
            "partial_tp_orders",
            "execution_events",
        ):
            rows = position.get(family, [])
            if not isinstance(rows, list) or any(
                not isinstance(item, dict) for item in rows
            ):
                raise NativeRecoveryBlocked(STALE_POSITION_MESSAGE)
        for name in ("dca_order_ids", "grid_order_ids"):
            if not isinstance(position.get(name, []), list):
                raise NativeRecoveryBlocked(STALE_POSITION_MESSAGE)
        for name in (
            "managed_scale_in_fills",
            "managed_tp_fills",
            "managed_stop_fills",
        ):
            if not isinstance(position.get(name, {}), dict):
                raise NativeRecoveryBlocked(STALE_POSITION_MESSAGE)
        try:
            qty = decimal(position["remaining_quantity"])
            if qty < 0 or (position["status"] == "OPEN" and qty <= 0):
                raise NativeVenueError("Invalid historical quantity")
        except (NativeVenueError, KeyError, ArithmeticError):
            raise NativeRecoveryBlocked(STALE_POSITION_MESSAGE) from None

        # The checkpoint must identify a genuine journaled entry. An older
        # resolved entry can survive a worker handoff; any unresolved entry
        # must be one of the current generation's checked pending writes.
        entry = await db.get(
            models.TradingOrderWrite, (owner.api_key_id, "place:" + entry_ref)
        )
        if (
            entry is None
            or entry.user_id != owner.user_id
            or not 0 < entry.generation <= owner.generation
            or entry.operation != "place"
            or entry.symbol != symbol
            or entry.is_algo is not False
            or entry.client_order_ref != entry_ref
            or entry.created_at is None
            or not 0 < _utc_time(entry.created_at) <= fenced_at
            or (
                entry.resolved_at is not None
                and not _utc_time(entry.created_at)
                <= _utc_time(entry.resolved_at)
                <= fenced_at
            )
            or (
                entry.resolved_at is None
                and (
                    entry.operation_id not in pending_ids
                    or position["status"]
                    not in {"PENDING_ENTRY", "UNKNOWN_ENTRY_STATE"}
                )
            )
            or (
                entry.exchange_order_ref
                and position.get("entry_order_id")
                and entry.exchange_order_ref != str(position["entry_order_id"])
            )
        ):
            raise NativeRecoveryBlocked(
                "The saved entry needs its exact exchange journal."
            )
        for write in pending:
            if (
                write.symbol != symbol
                or write.operation != "place"
                or not write.exchange_order_ref
            ):
                continue
            if (
                write.client_order_ref.startswith("x-close-")
                and position.get("managed_native_close_order_id")
                and write.exchange_order_ref
                != str(position["managed_native_close_order_id"])
            ):
                raise NativeRecoveryBlocked(
                    "The saved close and order journal disagree."
                )
            for family in ("dca_orders", "grid_pending_orders", "partial_tp_orders"):
                for item in position.get(family, []):
                    if (
                        item.get("client_order_id") == write.client_order_ref
                        and item.get("order_id")
                        and str(item["order_id"]) != write.exchange_order_ref
                    ):
                        raise NativeRecoveryBlocked(
                            "The saved order and order journal disagree."
                        )
    if seen_symbols and any(write.symbol not in seen_symbols for write in pending):
        raise NativeRecoveryBlocked(UNRESOLVED_MESSAGE)
    for strategy in strategies:
        config = strategy.get("config_data", {}) if isinstance(strategy, dict) else None
        if not isinstance(config, dict):
            raise NativeRecoveryBlocked(STALE_POSITION_MESSAGE)
        hedge = config.get("hedge")
        if hedge is not None and (not isinstance(hedge, dict) or hedge.get("enabled")):
            raise NativeRecoveryBlocked(
                "A saved hedge requires paired reconciliation. The account remains quarantined."
            )

    # A tokenless normal worker fence means the old worker no longer owns
    # the generation, but a signed request can still arrive at the venue.
    # Measure from the actual stopped-worker fence, not reservation time.
    age = (
        RISEX_FENCED_WRITE_AGE if network.venue == "risex" else FENCED_WRITE_AGE_SECONDS
    )
    not_before = fenced_at + age
    if time.time() < not_before:
        raise NativeRecoveryBlocked(
            "The previous requests are still within their signing safety window. Retry Start after the window expires."
        )
    return {
        "fenced_at_utc": fenced_at,
        "not_before_utc": not_before,
        "exit_status": "unverified" if positions else "not_applicable",
    }


def _retired_historical_writes(pending):
    # Keep historical uncertainty explicit. resolved_at is the journal
    # future-risk gate, NOT an assertion that this order filled/rejected.
    return [
        {
            "operation_id": row.operation_id,
            "operation": row.operation,
            "symbol": row.symbol,
            "generation": row.generation,
            "client_ref": row.client_order_ref,
            "exchange_ref": row.exchange_order_ref,
            "is_algo": row.is_algo,
            "created_at_utc": _utc_time(row.created_at),
            "historical_outcome": "unverified_no_live_obligations",
        }
        for row in pending
    ]


async def _confirm_no_local_hedge(db, uid, key_id, generation, checkpoint):
    hedge = await db.scalar(
        select(models.TradingHedgeClose.request_id)
        .where(
            models.TradingHedgeClose.user_id == uid,
            models.TradingHedgeClose.target_key_id == key_id,
            models.TradingHedgeClose.acknowledged_at.is_(None),
        )
        .limit(1)
    )
    if hedge is not None:
        raise NativeRecoveryBlocked(UNRESOLVED_MESSAGE)
    positions = (checkpoint or {}).get("active_positions", {})
    entry_ids = [
        position["entry_client_order_id"]
        for position in positions.values()
        if position.get("entry_client_order_id")
    ]
    from sqlalchemy import or_

    hedge_leg = await db.scalar(
        select(models.TradingHedgeLeg.entry_id)
        .where(
            models.TradingHedgeLeg.user_id == uid,
            models.TradingHedgeLeg.key_id == key_id,
            or_(
                models.TradingHedgeLeg.generation == generation,
                models.TradingHedgeLeg.entry_id.in_(entry_ids),
            ),
        )
        .limit(1)
    )
    manual_attempts = (
        await db.scalars(
            select(canary_attempts.c.plan)
            .where(
                canary_attempts.c.user_id == uid,
                canary_attempts.c.state.not_in(("PREPARED", "FLAT")),
            )
            .limit(51)
        )
    ).all()
    if hedge_leg is not None or len(manual_attempts) > 50:
        raise NativeRecoveryBlocked(
            "Paired orders need separate reconciliation. The account remains quarantined."
        )
    for plan in manual_attempts:
        legs = plan.get("legs") if isinstance(plan, dict) else None
        if not isinstance(legs, list) or any(
            not isinstance(leg, dict) or leg.get("key_id") == key_id for leg in legs
        ):
            raise NativeRecoveryBlocked(
                "A paired attempt still needs reconciliation. The account remains quarantined."
            )


async def _aptos_has_no_perp_obligations(rpc, network, account, *, not_before=None):
    package = decibel_package(network)
    ledger = await rpc("GET", "", None)
    if integer(ledger["chain_id"], 0, 255) != network.chain_id:
        raise NativeVenueError("Decibel recovery ledger mismatch")
    version = integer(ledger["ledger_version"], 1, MAX_U64)
    at_seconds = integer(ledger["ledger_timestamp"], 1, MAX_U64) / 1_000_000
    if not -5 <= time.time() - at_seconds <= MAX_LEDGER_AGE_SECONDS:
        raise NativeVenueError("Decibel recovery ledger is not current")
    if not_before is not None and at_seconds < not_before:
        raise NativeVenueError(
            "Decibel ledger is still inside the prior signing window"
        )
    args = {"type_arguments": [], "arguments": [account]}
    path = "/view?ledger_version=" + str(version)
    obligations, positions = await asyncio.gather(
        rpc(
            "POST",
            path,
            {
                **args,
                "function": f"{package}::perp_engine::account_has_any_positions_or_orders",
            },
        ),
        rpc(
            "POST",
            path,
            {**args, "function": f"{package}::perp_engine::list_positions"},
        ),
    )
    if (
        not isinstance(obligations, list)
        or len(obligations) != 1
        or type(obligations[0]) is not bool
        or not isinstance(positions, list)
        or len(positions) != 1
        or not isinstance(positions[0], list)
    ):
        raise NativeVenueError("Malformed Decibel recovery proof")
    if obligations[0] or positions[0]:
        raise NativeRecoveryBlocked(
            "Decibel Testnet still reports positions or orders. The account remains quarantined."
        )
    if not -5 <= time.time() - at_seconds <= MAX_LEDGER_AGE_SECONDS:
        raise NativeVenueError("Decibel recovery ledger expired during proof")
    return version


async def _confirm_venue_flat(
    network, binding, *, strict_risex=False, legacy_decibel=None, not_before=None
):
    # Both integrations read their own verified account; no signer is loaded.
    # All RISEx releases, even the clean/no-pending case, need complete
    # pagination and fresh uncached responses.
    strict_risex = network.venue == "risex"
    http_options = {"trust_env": False}
    if strict_risex:
        trace = aiohttp.TraceConfig()

        trace.on_request_end.append(
            partial(require_fresh_risex_response, not_before=not_before)
        )
        http_options.update(
            headers={"Cache-Control": "no-cache, no-store"},
            trace_configs=[trace],
        )
    async with asyncio.timeout(10), aiohttp.ClientSession(**http_options) as session:
        market_reader = RecoveryMarket if strict_risex else NativePublicMarket
        public = market_reader(network.venue, sandbox=True, session=session)
        protocol = OwnerProtocol(network, session, policy=None, public=public)
        await protocol.verify_delegation(binding, int(time.time()))
        if network.venue == "decibel":
            rpc = protocol._aptos
            scope = (rpc, network, binding["account"])
            if legacy_decibel:
                not_before = max(not_before or 0, legacy_decibel["not_before_utc"])
            options = {"not_before": not_before} if not_before is not None else {}
            first = await _aptos_has_no_perp_obligations(*scope, **options)
            history = (
                await prove_no_committed_decibel_protection(
                    rpc,
                    network,
                    binding,
                    version=first,
                    plan=legacy_decibel,
                )
                if legacy_decibel
                else None
            )
            # Reading the same immutable ledger twice is not an independent
            # later observation. Await a new pinned version within this
            # method's existing bounded request timeout.
            for attempt in range(5):
                second = await _aptos_has_no_perp_obligations(*scope, **options)
                if second > first:
                    break
                if second < first:
                    raise NativeVenueError("Decibel recovery ledger moved backwards")
                if attempt < 4:
                    await asyncio.sleep(0.25)
            else:
                raise NativeVenueError("Decibel recovery ledger did not advance")
            proof = {
                "source": "aptos_testnet_perp_views",
                "ledger_versions": [first, second],
            }
            if history is not None:
                delegate = aptos_address(binding["delegate"])
                if (
                    await delegate_sequence(rpc, delegate, second)
                    != history["delegate_sequence"]
                ):
                    raise NativeVenueError(
                        "Decibel delegate history changed during fenced recovery"
                    )
                proof["legacy_protection_history"] = history
            return proof
        accounts = NativeAccounts(
            public, account=binding["account"], owner_wallet=binding["owner"]
        )
        for _ in range(2):
            if (
                any(decimal(row["positionAmt"]) for row in await accounts.positions())
                or await accounts.open_orders()
                or await accounts.conditional_orders()
            ):
                raise NativeRecoveryBlocked(
                    "RISEx Testnet still reports positions or orders. The account remains quarantined."
                )
        return {"source": "risex_testnet_scoped_account_reads", "complete_reads": 2}


async def recover_fenced_native_testnet(user, key_id, *, sessions=None):
    """Archive an old checkpoint, not a fill. The worker re-verifies the flat state."""
    sessions = sessions or AsyncSessionLocal
    uid = int(user.id)
    async with sessions.begin() as db:
        owner = await db.scalar(
            select(models.TradingAccountOwner)
            .where(
                models.TradingAccountOwner.user_id == uid,
                models.TradingAccountOwner.api_key_id == key_id,
            )
            .with_for_update()
        )
        if owner is None or owner.state != "recovery_needed":
            return False
        # Only after the existing same-runtime claim fence cleared its token.
        # A still-running controller in quarantine must not be taken over.
        if (
            owner.token is not None
            or owner.requested_worker is not None
            or owner.worker != "hub"
            or not owner.runtime_scope
        ):
            raise NativeRecoveryBlocked(
                "The previous worker is not fenced. The account remains quarantined."
            )
        key = await db.scalar(
            select(models.ApiKey)
            .where(models.ApiKey.user_id == uid, models.ApiKey.id == key_id)
            .with_for_update()
        )
        if (
            key is None
            or key.exchange not in NATIVE_TESTNET_EXCHANGES
            or not native_testnet_hub_key_allowed(user, key)
        ):
            raise NativeRecoveryBlocked(
                "Recovery is limited to configured native Testnet accounts."
            )
        if not key.is_active or key.status == "invalid":
            raise NativeRecoveryBlocked(
                "Enable the verified Testnet wallet before restarting trading."
            )
        network = network_for(key.exchange)
        binding = await WalletStore(db).linked_worker(
            uid, key_id, network, int(time.time())
        )
        try:
            binding_matches = bool(
                binding
                and decrypt_data(key.encrypted_api_key)
                == "native-wallet-pointer:" + binding["id"]
                and account_scope(network, binding["account"]) == owner.account_scope
            )
        except (ValueError, TypeError, KeyError, AttributeError):
            binding_matches = False
        if not binding_matches:
            raise NativeRecoveryBlocked(
                "The verified wallet and saved account do not match. The account remains quarantined."
            )
        if (
            await db.scalar(
                select(models.TradingAccountOwner.api_key_id)
                .where(
                    models.TradingAccountOwner.account_scope == owner.account_scope,
                    models.TradingAccountOwner.api_key_id != key_id,
                )
                .limit(1)
            )
            is not None
        ):
            # The production unique account_scope constraint also prevents
            # another managed owner from adopting the same wallet concurrently.
            raise NativeRecoveryBlocked(
                "Another trading owner is linked to this account. The account remains quarantined."
            )
        pending = await _pending_writes(db, uid, key_id)
        _validate_fenced_write_scope(owner, pending)
        plan = interrupted = legacy_decibel = historical = None
        try:
            plan = (
                await _interrupted_risex_plan(db, owner, pending)
                if network.venue == "risex"
                else None
            )
            interrupted = (
                None if plan else await _verified_interrupted_checkpoint(db, owner)
            )
            exit_status = _checkpoint_exit_status(
                owner.checkpoint,
                interrupted_risex=bool(plan),
                interrupted_single=bool(interrupted),
            )
            if pending and plan is None:
                if network.venue != "decibel":
                    raise NativeRecoveryBlocked(UNRESOLVED_MESSAGE)
                legacy_decibel = _legacy_decibel_plan(owner, pending, interrupted)
        except NativeRecoveryBlocked:
            # The old special-case proof is locally inapplicable. No remote
            # contradiction has been observed. Re-validate local identity
            # and expiry independently before using the general flat proof.
            historical = await _historical_flat_plan(db, owner, pending, network)
            plan = legacy_decibel = None
        if (
            not plan
            and not legacy_decibel
            and historical is None
            and exit_status == "unverified"
        ):
            historical = await _historical_flat_plan(db, owner, pending, network)
        await _confirm_no_local_hedge(
            db, uid, key_id, owner.generation, owner.checkpoint
        )

        async def confirm_historical(plan):
            flat = await _confirm_venue_flat(
                network,
                binding,
                strict_risex=network.venue == "risex",
                not_before=plan["not_before_utc"],
            )
            flat.update(
                history_status="unverified_no_live_obligations",
                fenced_at_utc=plan["fenced_at_utc"],
                signing_window_ended_at_utc=plan["not_before_utc"],
                retired_writes=_retired_historical_writes(pending),
            )
            return flat

        try:
            if historical:
                proof = await confirm_historical(historical)
                exit_status = historical["exit_status"]
            elif plan:
                async with asyncio.timeout(10):
                    proof = await reconcile_interrupted_risex(network, binding, plan)
                exit_status = "venue_close_verified"
                proof["retired_writes"] = [
                    {
                        "operation_id": write.operation_id,
                        "operation": write.operation,
                        "symbol": write.symbol,
                        "generation": write.generation,
                        "client_ref": write.client_order_ref,
                        "created_at_utc": _utc_time(write.created_at),
                        "historical_outcome": (
                            "unverified_no_live_obligations"
                            if write.is_algo
                            else "venue_close_verified"
                        ),
                    }
                    for write in pending
                ]
            else:
                options = {"strict_risex": True} if network.venue == "risex" else {}
                if legacy_decibel:
                    options["legacy_decibel"] = legacy_decibel
                try:
                    proof = await _confirm_venue_flat(network, binding, **options)
                except PendingDecibelProtection:
                    # A prior matching transaction committed. Do not claim a
                    # negative historical result. It may nevertheless have
                    # settled, so require an entirely new, post-expiry
                    # double-flat proof for its verified subaccount.
                    if not legacy_decibel or network.venue != "decibel":
                        raise
                    historical = await _historical_flat_plan(
                        db, owner, pending, network
                    )
                    proof = await confirm_historical(historical)
                    exit_status = historical["exit_status"]
                if legacy_decibel and historical is None:
                    proof["retired_writes"] = [
                        {
                            "operation_id": write.operation_id,
                            "symbol": write.symbol,
                            "generation": write.generation,
                            "client_ref": write.client_order_ref,
                            "created_at_utc": _utc_time(write.created_at),
                            "historical_outcome": "no_successful_matching_transaction",
                        }
                        for write in pending
                    ]
        except PendingDecibelProtection:
            raise NativeRecoveryBlocked(
                "A prior Decibel protection request may have committed. Its exact outcome must be reconciled. The account remains quarantined."
            ) from None
        except (
            aiohttp.ClientError,
            OSError,
            TimeoutError,
            ImportError,
            ValueError,
            TypeError,
            KeyError,
            ArithmeticError,
            AttributeError,
        ) as exc:
            logger.warning(
                "Native Testnet flat proof unavailable key=%s error=%s",
                key_id,
                type(exc).__name__,
            )
            raise NativeRecoveryBlocked(
                "Testnet could not confirm a flat account and valid wallet. Trading remains paused.",
                503,
            ) from None
        # Reserve uses this same owner lock. Do not delete its journal or
        # manufacture any trade/PnL. The archive outlives future checkpoints.
        await db.execute(
            insert(recovery_records).values(
                api_key_id=key_id,
                generation=owner.generation,
                user_id=uid,
                account_scope=owner.account_scope,
                recorded_at=now(),
                checkpoint=owner.checkpoint,
                proof=proof,
                exit_status=exit_status,
            )
        )
        # The prior rows remain intact. An unacknowledged stop is retired for
        # future-risk purposes, not rewritten as accepted/rejected/filled.
        for write in pending:
            write.resolved_at = now()
        owner.state = "assigned"
        owner.checkpoint = None  # Do not implicitly restart any old strategies.
        owner.checkpoint_at = None
        owner.updated_at = now()
    logger.info(
        "Archived native Testnet checkpoint and verified flat account key=%s exit_status=%s",
        key_id,
        exit_status,
    )
    return True


async def prepare_native_testnet_strategy_worker(user, key_id, activate):
    recovered = await recover_fenced_native_testnet(user, key_id)
    ready, detail = await activate()
    if not ready and detail == "native_testnet_worker_quarantined":
        raise NativeRecoveryBlocked(
            "The previous Testnet worker is still quarantined. Stop its strategies, "
            "confirm no positions or orders remain on the exchange, and fence the "
            "previous worker before retrying Start after the signing safety window."
        )
    if not ready and detail == "native_testnet_worker_unavailable":
        raise NativeRecoveryBlocked(
            "The current Testnet worker ownership could not be verified. Trading remains paused.",
            503,
        )
    # A first ACTIVATE may be the call that fences an old quarantined process.
    # Retry only after the proof committed, never on timeout or rejection alone.
    if not ready and detail == "controller_init_failed":
        if not recovered:
            recovered = await recover_fenced_native_testnet(user, key_id)
            if recovered:
                ready, detail = await activate()
        if not ready:
            state = await _current_owner_state(user.id, key_id)
            if state in FENCED_STATES:
                raise NativeRecoveryBlocked(
                    "The previous worker or its exchange state is still unresolved. The account remains quarantined."
                )
    if recovered and ready and await _current_owner_state(user.id, key_id) != "active":
        raise NativeRecoveryBlocked(
            "The new worker has not verified the recovered account yet."
        )
    return ready


async def _current_owner_state(user_id, key_id):
    async with AsyncSessionLocal() as db:
        return await db.scalar(
            select(models.TradingAccountOwner.state).where(
                models.TradingAccountOwner.user_id == user_id,
                models.TradingAccountOwner.api_key_id == key_id,
            )
        )
