"""PostgreSQL ownership and a write-ahead exchange journal for the trading canary."""

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import logging
import os
import re
from uuid import uuid4

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert

from api.database import AsyncSessionLocal
from api.models import ApiKey, TradingAccountOwner, TradingOrderWrite, User

logger = logging.getLogger(__name__)
ALGO_TYPES = {
    "STOP_MARKET",
    "TAKE_PROFIT_MARKET",
    "STOP",
    "TAKE_PROFIT",
    "TRAILING_STOP_MARKET",
}
MAINNET_MODES = {
    "binance": "binance-mainnet",
    "bybit": "bybit-mainnet",
    "bybit_linear": "bybit-mainnet",
    "okx": "okx-mainnet",
    "bitget": "bitget-mainnet",
    "weex": "weex-mainnet",
    "hyperliquid": "hyperliquid-mainnet",
}
NEW_MANAGED_VENUES = frozenset({"bitget", "weex", "hyperliquid"})
CEX_TESTNET_MODES = {
    "bybit_testnet": "bybit-testnet",
    "bybit_linear_testnet": "bybit-testnet",
    "okx_testnet": "okx-testnet",
    "bitget_testnet": "bitget-testnet",
    "hyperliquid_testnet": "hyperliquid-testnet",
}
ROTATION_HOLD = "rotation-hold"


class TradingWriteBlocked(RuntimeError):
    pass


class NativeWritePaused(TradingWriteBlocked):
    """The native read gate refused an exchange mutation before submission."""


def now():
    return datetime.now(timezone.utc)


def worker_name(value):
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", value):
        raise ValueError("Invalid trading worker name")
    return value


@dataclass(frozen=True)
class CanarySettings:
    worker: str
    key_ids: frozenset[int]
    mode: str = "binance-testnet"
    open_testnet_handoff: bool = False
    accepted_new_venues: frozenset[str] = frozenset()
    autoscale_venues: frozenset[str] = frozenset()

    @classmethod
    def from_env(cls):
        mode = os.getenv("HUB_TRADING_OWNERSHIP", "").strip()
        if not mode:
            return None
        autoscale = os.getenv("HUB_TRADING_AUTOSCALE", "false")
        if mode in {"binance-testnet", "cex-testnet"}:
            expected = "testnet"
            key_var = "HUB_TRADING_TESTNET_KEYS"
        elif mode == "native-testnet":
            from bot_module.exchanges.native.runtime import (
                native_testnet_runtime_enabled,
            )

            if not native_testnet_runtime_enabled() or autoscale != "false":
                raise ValueError(
                    "Native testnet worker requires isolated, explicit wallet admission"
                )
            expected = "testnet"
            key_var = "HUB_TRADING_NATIVE_TESTNET_KEYS"
        elif mode == "mainnet" or mode in MAINNET_MODES.values():
            expected = "mainnet"
            key_var = "HUB_TRADING_MANAGED_KEYS"
            if (
                os.getenv("HUB_TRADING_MAINNET_GATE") != "exchange-and-handoff-accepted"
                or autoscale not in {"true", "false"}
                or (
                    autoscale == "true"
                    and os.getenv("HUB_TRADING_EC2_CANARY") != "enabled-mainnet"
                )
            ):
                raise ValueError(
                    "Managed Mainnet requires explicit exchange acceptance"
                )
        else:
            raise ValueError("Unsupported trading ownership mode")
        if mode in {"binance-testnet", "cex-testnet"} and autoscale != "false":
            raise ValueError(
                "Use the isolated testnet fleet coordinator for testnet autoscaling"
            )
        if (
            mode == "cex-testnet"
            and os.getenv("HUB_TRADING_EC2_CANARY") != "enabled-testnet"
        ):
            raise ValueError("CEX Testnet requires the isolated fleet profile")
        if os.getenv("ACTIVE_TRADING_ENVIRONMENT", "").lower() != expected:
            raise ValueError(
                f"Trading ownership requires an isolated {expected} environment"
            )
        keys = frozenset(int(key) for key in os.environ[key_var].split(","))
        if not keys or min(keys) < 1:
            raise ValueError("Set the allowlist of managed API key IDs")
        if mode == "binance-testnet" and len(keys) != 1:
            raise ValueError(
                "Binance Testnet requires one inventoried key per isolated deployment"
            )
        open_testnet_handoff = (
            mode == "binance-testnet"
            and os.getenv("HUB_TRADING_TESTNET_OPEN_HANDOFF") == "true"
        )
        accepted = frozenset(
            venue.strip().lower()
            for venue in os.getenv("HUB_TRADING_NEW_VENUES_ACCEPTED", "").split(",")
            if venue.strip()
        )
        fleet_venues = frozenset()
        if autoscale == "true":
            fleet_venues = frozenset(
                venue.strip().lower()
                for venue in os.getenv("HUB_TRADING_MAINNET_FLEET_ACCEPTED", "").split(
                    ","
                )
                if venue.strip()
            )
            if not fleet_venues or any(
                venue not in MAINNET_MODES
                or mode not in {"mainnet", MAINNET_MODES[venue]}
                or (venue in NEW_MANAGED_VENUES and venue not in accepted)
                for venue in fleet_venues
            ):
                raise ValueError(
                    "Managed Mainnet requires explicit exchange acceptance for fleet recovery"
                )
            profiles = {MAINNET_MODES[venue] for venue in fleet_venues}
            fleet_venues = frozenset(
                venue for venue, profile in MAINNET_MODES.items() if profile in profiles
            )
        worker = worker_name(os.environ["HUB_TRADING_WORKER"])
        if worker == ROTATION_HOLD:
            raise ValueError("The rotation hold is not a trading worker")
        return cls(
            worker,
            keys,
            mode,
            open_testnet_handoff,
            accepted,
            fleet_venues,
        )

    def allows(self, key):
        return self.mode_for_key(key) is not None

    def mode_for_key(self, key):
        if key.id not in self.key_ids:
            return None
        exchange = key.exchange.strip().lower()
        if self.mode == "binance-testnet":
            return self.mode if exchange == "binance_testnet" else None
        if self.mode == "cex-testnet":
            return CEX_TESTNET_MODES.get(exchange)
        if self.mode == "native-testnet":
            return (
                self.mode if exchange in {"risex_testnet", "decibel_testnet"} else None
            )
        venue_mode = MAINNET_MODES.get(exchange)
        if exchange in NEW_MANAGED_VENUES and exchange not in self.accepted_new_venues:
            return None
        return venue_mode if self.mode in {"mainnet", venue_mode} else None

    def fleet_scope(self):
        if not self.autoscale_venues:
            return None
        identity = (self.mode, sorted(self.key_ids), sorted(self.autoscale_venues))
        return hashlib.sha256(repr(identity).encode()).hexdigest()


@dataclass(frozen=True)
class OrderWrite:
    operation_id: str
    operation: str
    symbol: str
    client_ref: str | None = None
    order_ref: str | None = None
    algo: bool = False
    increases_exposure: bool = False
    confirmed_entry_cancel: bool = False


class TradingOwnership:
    def __init__(
        self,
        user_id,
        key_id,
        worker,
        sessions=AsyncSessionLocal,
        *,
        account_scope=None,
        runtime_scope=None,
    ):
        self.user_id = user_id
        self.key_id = key_id
        self.worker = worker_name(worker)
        self.sessions = sessions
        self.account_scope = account_scope
        self.runtime_scope = runtime_scope
        self.token = uuid4().hex
        self.generation = None
        self.write_lock = asyncio.Lock()
        self._native_exit_checks = 0
        self._native_read_pause_generation = None
        self._native_read_pause_serial = 0
        self._native_hard_quarantine_generation = None

    def _native_scope(self):
        return isinstance(self.account_scope, str) and bool(
            re.fullmatch(
                r"(?:risex|decibel):(?:mainnet|testnet):[0-9a-f]{48}",
                self.account_scope,
            )
        )

    @property
    def native_read_paused(self):
        return (
            self._native_scope()
            and self.generation is not None
            and self._native_read_pause_generation == self.generation
        )

    def pause_native_reads(self):
        """Fence new risk in memory, without overwriting owner/checkpoint."""
        if (
            not self._native_scope()
            or self.generation is None
            or self._native_hard_quarantine_generation == self.generation
        ):
            return False
        newly_paused = not self.native_read_paused
        # Even a second outage during recovery invalidates an in-flight
        # verification; the newer failed observation must not be erased.
        self._native_read_pause_serial += 1
        self._native_read_pause_generation = self.generation
        return newly_paused

    def _ensure_native_writes_available(self):
        if self.native_read_paused:
            raise NativeWritePaused(
                "Native reads unavailable; all new exchange writes paused"
            )

    async def _check_native_resume_owner(self, db, *, allow_pending=False):
        owner = await self.owner(db)
        if (
            not self.matches(owner)
            or owner.state != "active"
            or owner.account_scope != self.account_scope
            or owner.requested_worker is not None
            or not await self.key_is_active(db)
            or (not allow_pending and await db.scalar(self.unresolved().limit(1)))
        ):
            raise TradingWriteBlocked(
                "Native read recovery has unresolved ownership or writes"
            )
        return owner

    async def resume_native_reads(self, evidence, snapshot, snapshot_current=None):
        """Clear only the same generation after fresh complete scoped proof."""
        from .exchanges.native.catalog import NativeReadUnavailable
        from .exchanges.native.order_evidence import NativeOrderEvidence

        if not self.native_read_paused:
            return False
        if not isinstance(evidence, NativeOrderEvidence):
            raise TradingWriteBlocked(
                "Native read recovery requires native account evidence"
            )
        async with self.write_lock:
            if not self.native_read_paused:
                return False
            serial = self._native_read_pause_serial
            async with self.sessions() as db:
                await self._check_native_resume_owner(db, allow_pending=True)
            try:
                if await evidence.account_scope() != self.account_scope:
                    raise TradingWriteBlocked(
                        "Native read recovery account scope changed"
                    )
            except NativeReadUnavailable:
                # An unidentified pending write is not an ordinary outage.
                async with self.sessions() as db:
                    await self._check_native_resume_owner(db)
                raise
            # Resolve only independently confirmed old writes under the same
            # lock. An unresolved mutation is not a harmless read outage.
            await self._reconcile_pending_locked(evidence)
            async with self.sessions() as db:
                await self._check_native_resume_owner(db)
            if not isinstance(snapshot, dict) or not isinstance(
                snapshot.get("active_positions"), dict
            ):
                raise TradingWriteBlocked(
                    "Native read recovery requires a complete runtime snapshot"
                )
            original = native_checkpoint_fingerprint(snapshot)
            try:
                confirmed = await evidence.verify_checkpoint(snapshot)
            except TradingWriteBlocked:
                if snapshot_current is not None:
                    current = await snapshot_current()
                    if native_checkpoint_fingerprint(current) != original:
                        raise NativeReadUnavailable(
                            "Native runtime obligations changed during verification"
                        )
                raise
            current = (
                await snapshot_current() if snapshot_current is not None else snapshot
            )
            if (
                native_checkpoint_fingerprint(current) != original
                or not checkpoint_matches(current, *confirmed)
                or self._native_read_pause_serial != serial
                or not self.native_read_paused
            ):
                raise NativeReadUnavailable(
                    "Native read recovery became stale during verification"
                )
            if await evidence.account_scope() != self.account_scope:
                raise TradingWriteBlocked("Native read recovery account scope changed")
            encoded = json.dumps(current, allow_nan=False)
            if len(encoded.encode()) > 8 * 1024 * 1024:
                raise TradingWriteBlocked("Trading checkpoint exceeds 8 MiB")
            async with self.sessions.begin() as db:
                owner = await self._check_native_resume_owner(db)
                if (
                    self._native_read_pause_serial != serial
                    or not self.native_read_paused
                ):
                    raise NativeReadUnavailable(
                        "Native read outage recurred during verification"
                    )
                owner.checkpoint = json.loads(encoded)
                owner.checkpoint_at = now()
            # A new read outage may have happened while committing the proved
            # checkpoint. Preserve the gate in that case; retry next pass.
            if self._native_read_pause_serial != serial or not self.native_read_paused:
                raise NativeReadUnavailable(
                    "Native read outage recurred during recovery"
                )
            self._native_read_pause_generation = None
            return True

    async def defer_native_read_startup(self):
        """Release an untouched native startup claim for a fresh verified retry."""
        if not self._native_scope() or self.generation is None:
            return False
        async with self.write_lock, self.sessions.begin() as db:
            owner = await self.owner(db)
            if (
                not self.matches(owner)
                or owner.state != "starting"
                or owner.account_scope != self.account_scope
                or owner.requested_worker is not None
                or not await self.key_is_active(db)
                or await db.scalar(self.unresolved().limit(1))
            ):
                return False
            owner.state = "assigned"
            owner.token = None
            owner.updated_at = now()
        return True

    @asynccontextmanager
    async def hold_native_exit_check(self):
        # Let already-reserved writes finish before assessing a flat account,
        # then admit only risk-reducing writes during the bounded history wait.
        async with asyncio.timeout(1.0):
            async with self.write_lock:
                self._native_exit_checks += 1
        try:
            yield
        finally:
            self._native_exit_checks -= 1

    async def owner(self, db):
        return await db.scalar(
            select(TradingAccountOwner)
            .where(
                TradingAccountOwner.api_key_id == self.key_id,
                TradingAccountOwner.user_id == self.user_id,
            )
            .with_for_update()
        )

    def matches(self, owner):
        return bool(
            owner
            and owner.worker == self.worker
            and owner.generation == self.generation
            and owner.token == self.token
        )

    async def claim(self, *, expected_generation=None):
        async with self.sessions.begin() as db:
            if db.get_bind().dialect.name != "postgresql":
                raise TradingWriteBlocked("Trading ownership requires PostgreSQL")
            if self.worker == "hub":
                await db.execute(
                    insert(TradingAccountOwner)
                    .values(
                        api_key_id=self.key_id,
                        user_id=self.user_id,
                        account_scope=self.account_scope,
                        worker="hub",
                        generation=0,
                        state="assigned",
                        updated_at=now(),
                    )
                    .on_conflict_do_nothing()
                )
            owner = await self.owner(db)
            if expected_generation is not None and (
                not owner or owner.generation != expected_generation
            ):
                return False
            previous_process_exited = bool(
                owner
                and self.runtime_scope
                and owner.runtime_scope == self.runtime_scope
                and owner.worker == self.worker
            )
            if previous_process_exited and owner.state == "quarantined":
                owner.state = "recovery_needed"
                owner.token = None
                owner.updated_at = now()
                return False
            if (
                not owner
                or owner.worker != self.worker
                or (
                    owner.state not in {"assigned", "inactive"}
                    and not (
                        previous_process_exited
                        and owner.state
                        in {"active", "starting", "drained", "drained_flat"}
                        and owner.requested_worker is None
                    )
                )
            ):
                return False
            if not await self.key_is_active(db):
                return False
            if owner.account_scope != self.account_scope:
                if (
                    owner.account_scope is not None
                    or self.account_scope != f"binance:testnet:key:{self.key_id}"
                ):
                    return False
                # A legacy testnet row can opt into checkpoints only while unclaimed.
                owner.account_scope = self.account_scope
            owner.generation += 1
            owner.runtime_scope = self.runtime_scope
            owner.token = self.token
            owner.state = "starting"
            owner.updated_at = now()
            self.generation = owner.generation
        return True

    async def key_is_active(self, db):
        return (
            await db.scalar(
                select(ApiKey.is_active).where(
                    ApiKey.id == self.key_id, ApiKey.user_id == self.user_id
                )
            )
            is True
        )

    async def disabled(self):
        async with self.sessions() as db:
            return not await self.key_is_active(db)

    def unresolved(self):
        return select(TradingOrderWrite).where(
            TradingOrderWrite.api_key_id == self.key_id,
            TradingOrderWrite.user_id == self.user_id,
            TradingOrderWrite.resolved_at.is_(None),
        )

    async def start(self, exchange, *, recovery=None):
        # The controller is not reachable by strategy tasks at this point.
        if recovery and not self.account_scope:
            raise TradingWriteBlocked(
                "Checkpoint recovery requires a verified account scope"
            )
        await self.reconcile_pending(exchange)
        if self.account_scope:
            checkpoint = await self.load_checkpoint()
            if recovery and recovery[0] != checkpoint:
                raise TradingWriteBlocked(
                    "Checkpoint changed during partial exit recovery"
                )
            await exchange.verify_checkpoint(recovery[1] if recovery else checkpoint)
        elif not await exchange.is_flat():
            raise TradingWriteBlocked(
                "Canary startup requires a confirmed flat futures account"
            )
        async with self.sessions.begin() as db:
            owner = await self.owner(db)
            if (
                not self.matches(owner)
                or owner.state != "starting"
                or (self.account_scope and owner.checkpoint != checkpoint)
                or await db.scalar(self.unresolved().limit(1))
            ):
                raise TradingWriteBlocked(
                    "Trading startup has unresolved ownership or exchange state"
                )
            if recovery:
                repaired = json.dumps(recovery[1], allow_nan=False)
                if len(repaired.encode()) > 8 * 1024 * 1024:
                    raise TradingWriteBlocked("Trading checkpoint exceeds 8 MiB")
                owner.checkpoint = json.loads(repaired)
                owner.checkpoint_at = now()
            owner.state = "active"
            owner.updated_at = now()

    async def load_checkpoint(self):
        async with self.sessions() as db:
            owner = await self.owner(db)
            if not self.matches(owner) or owner.state not in {"starting", "active"}:
                raise TradingWriteBlocked(
                    "Trading worker no longer owns this checkpoint"
                )
            return owner.checkpoint

    async def quarantine(self):
        """Fence new exposure while the same owner protects known obligations."""
        generation = self.generation
        async with self.sessions.begin() as db:
            owner = await self.owner(db)
            if not self.matches(owner) or owner.state not in {
                "starting",
                "active",
                "quarantined",
            }:
                return
            if self._native_scope() and owner.account_scope != self.account_scope:
                return
            if owner.state != "quarantined":
                owner.state = (
                    "quarantined" if owner.state == "active" else "recovery_needed"
                )
                if owner.state == "recovery_needed":
                    owner.token = None
                owner.requested_worker = None
                owner.updated_at = now()
        if self._native_scope() and self.generation == generation:
            self._native_hard_quarantine_generation = generation
            self._native_read_pause_generation = None

    async def is_quarantined(self):
        async with self.sessions() as db:
            owner = await self.owner(db)
            return bool(self.matches(owner) and owner.state == "quarantined")

    async def save_checkpoint(self, snapshot, captured_at):
        if self.native_read_paused:
            return  # Keep the last durable, proved checkpoint during an outage.
        # Normalize using the same JSON representation as the Redis checkpoint.
        # Reject non-portable payloads before they can replace the last known state.
        encoded = json.dumps(snapshot, allow_nan=False)
        if len(encoded.encode()) > 8 * 1024 * 1024:
            raise TradingWriteBlocked("Trading checkpoint exceeds 8 MiB")
        async with self.sessions.begin() as db:
            owner = await self.owner(db)
            if not self.matches(owner) or owner.state not in {
                "active",
                "drained",
                "drained_flat",
            }:
                raise TradingWriteBlocked(
                    "Trading worker no longer owns this checkpoint"
                )
            if self.native_read_paused:
                return
            if owner.checkpoint_at is None or captured_at > owner.checkpoint_at:
                owner.checkpoint = json.loads(encoded)
                owner.checkpoint_at = captured_at

    async def restore_after_confirmed_testnet_tp(
        self, evidence, snapshot, captured_at, *, entry_ref, exit_ref, trade_uuid
    ):
        """Repair only the same fenced generation after its known full TP."""
        from api.models import Trade, TradingHedgeClose, TradingHedgeLeg
        from .exchanges.native.order_evidence import NativeOrderEvidence

        if (
            not isinstance(evidence, NativeOrderEvidence)
            or evidence.network.name != "testnet"
            or evidence.network.venue not in {"risex", "decibel"}
            or not self.account_scope
            or not entry_ref
            or not exit_ref
            or not trade_uuid
            or snapshot.get("active_positions") != {}
        ):
            return False

        encoded = json.dumps(snapshot, allow_nan=False)
        if len(encoded.encode()) > 8 * 1024 * 1024:
            return False
        async with asyncio.timeout(7), self.write_lock, self.sessions.begin() as db:
            owner = await self.owner(db)
            if (
                not self.matches(owner)
                or owner.state != "quarantined"
                or owner.requested_worker is not None
                or owner.account_scope != self.account_scope
                or not await self.key_is_active(db)
                or await db.scalar(self.unresolved().limit(1))
            ):
                return False

            checkpoint = owner.checkpoint or {}
            old_positions = checkpoint.get("active_positions")
            if not isinstance(old_positions, dict) or len(old_positions) != 1:
                return False
            position = next(iter(old_positions.values()))
            if (
                position.get("mode") != "live"
                or position.get("entry_client_order_id") != entry_ref
                or position.get("hedge_group_id")
                or not any(
                    str(item.get("order_id")) == exit_ref
                    for item in position.get("partial_tp_orders", [])
                )
            ):
                return False
            if any(
                ((row.get("config_data") or {}).get("hedge") or {}).get("enabled")
                for row in snapshot.get("running_strategies", [])
            ):
                return False
            if await db.scalar(
                select(TradingHedgeClose.request_id)
                .where(
                    TradingHedgeClose.user_id == self.user_id,
                    TradingHedgeClose.target_key_id == self.key_id,
                    TradingHedgeClose.acknowledged_at.is_(None),
                )
                .limit(1)
            ) or await db.scalar(
                select(TradingHedgeLeg.entry_id)
                .where(
                    TradingHedgeLeg.user_id == self.user_id,
                    TradingHedgeLeg.key_id == self.key_id,
                    or_(
                        TradingHedgeLeg.entry_id == entry_ref,
                        TradingHedgeLeg.generation == self.generation,
                    ),
                )
                .limit(1)
            ):
                return False

            saved_trade = await db.scalar(
                select(Trade.id)
                .where(
                    Trade.user_id == self.user_id,
                    Trade.api_key_id == self.key_id,
                    Trade.trade_uuid == trade_uuid,
                    Trade.position_entry_id == entry_ref,
                    Trade.is_final_exit.is_(True),
                    Trade.exit_reason == "TAKE_PROFIT",
                )
                .limit(1)
            )
            if (
                saved_trade is None
                or await evidence.account_scope() != self.account_scope
            ):
                return False
            # Native evidence checks two matching complete snapshots, including
            # ordinary and conditional orders. Failure leaves the fence unchanged.
            await evidence.verify_checkpoint(snapshot)
            last = owner.checkpoint_at
            if last is not None and captured_at <= (
                last if last.tzinfo else last.replace(tzinfo=timezone.utc)
            ):
                return False
            owner.checkpoint = json.loads(encoded)
            owner.checkpoint_at = captured_at
            owner.state = "active"
            owner.updated_at = now()
        self._native_hard_quarantine_generation = None
        return True

    async def publish_native_view(self, publish):
        """Fence native UI snapshots without replacing a quarantined checkpoint."""
        async with self.sessions.begin() as db:
            owner = await self.owner(db)
            if not self.matches(owner) or owner.state not in {"active", "quarantined"}:
                raise TradingWriteBlocked(
                    "Trading worker no longer owns this live view"
                )
            await asyncio.wait_for(publish(), timeout=2)

    async def reconcile_pending(self, exchange):
        async with self.write_lock:
            await TradingOwnership._reconcile_pending_locked(self, exchange)

    async def _reconcile_pending_locked(self, exchange):
        async with self.sessions() as db:
            items = (await db.scalars(self.unresolved().limit(50))).all()
        for item in items:
            if item.operation not in {"place", "cancel"}:
                continue
            try:
                if item.operation == "place":
                    accepted = await exchange.has_order(
                        item.symbol, item.client_order_ref, item.is_algo
                    )
                else:
                    accepted = await exchange.cancel_is_terminal(item)
            except Exception:
                logger.warning(
                    "Exchange order outcome remains unknown for key %s", self.key_id
                )
                continue
            if accepted:
                await self.resolve(item.operation_id)

    async def reserve(self, write):
        self._ensure_native_writes_available()
        async with self.sessions.begin() as db:
            owner = await self.owner(db)
            if not self.matches(owner) or owner.state not in {"active", "quarantined"}:
                raise TradingWriteBlocked("Trading worker no longer owns this account")
            if owner.state == "quarantined" and (
                write.increases_exposure
                or (write.operation == "cancel" and not write.confirmed_entry_cancel)
            ):
                raise TradingWriteBlocked("Trading quarantine allows protection only")
            if write.increases_exposure and self._native_exit_checks:
                raise TradingWriteBlocked("Native exit confirmation is in progress")
            if write.increases_exposure and not await self.key_is_active(db):
                raise TradingWriteBlocked(
                    "The trading key can only manage existing exposure"
                )
            if write.increases_exposure and await db.scalar(self.unresolved().limit(1)):
                raise TradingWriteBlocked(
                    "Reconcile unresolved exchange writes before increasing exposure"
                )
            if (
                write.operation == "place"
                and write.algo
                and not write.increases_exposure
                and await db.scalar(
                    self.unresolved()
                    .where(
                        TradingOrderWrite.operation == "place",
                        TradingOrderWrite.symbol == write.symbol,
                        TradingOrderWrite.is_algo.is_(True),
                    )
                    .limit(1)
                )
            ):
                raise TradingWriteBlocked(
                    "Reconcile an unresolved conditional order before placing protection again"
                )
            if write.operation == "cancel":
                references = []
                if write.order_ref:
                    references.append(
                        TradingOrderWrite.exchange_order_ref == write.order_ref
                    )
                if write.client_ref:
                    references.append(
                        TradingOrderWrite.client_order_ref == write.client_ref
                    )
                if not references or await db.scalar(
                    self.unresolved()
                    .where(
                        TradingOrderWrite.operation == "cancel",
                        TradingOrderWrite.symbol == write.symbol,
                        TradingOrderWrite.is_algo == write.algo,
                        or_(*references),
                    )
                    .limit(1)
                ):
                    raise TradingWriteBlocked(
                        "Cancellation requires a reference with no pending request"
                    )
            prior = await db.get(TradingOrderWrite, (self.key_id, write.operation_id))
            if prior is not None:
                raise TradingWriteBlocked("Exchange write already recorded")
            self._ensure_native_writes_available()
            db.add(
                TradingOrderWrite(
                    api_key_id=self.key_id,
                    user_id=self.user_id,
                    generation=self.generation,
                    operation_id=write.operation_id,
                    operation=write.operation,
                    symbol=write.symbol,
                    exchange_order_ref=write.order_ref,
                    client_order_ref=write.client_ref,
                    is_algo=write.algo,
                    created_at=now(),
                )
            )

    async def release_proven_unsent(self, operation_id):
        """Release only this generation's journal slot, with the write lock held."""
        async with self.sessions.begin() as db:
            owner = await self.owner(db)
            if not self.matches(owner):
                raise TradingWriteBlocked("Trading worker no longer owns this account")
            item = await db.get(TradingOrderWrite, (self.key_id, operation_id))
            if (
                item is None
                or item.user_id != self.user_id
                or item.generation != self.generation
                or item.resolved_at is not None
            ):
                raise TradingWriteBlocked("Cannot release a different native write")
            await db.delete(item)

    async def resolve(self, operation_id):
        async with self.sessions.begin() as db:
            owner = await self.owner(db)
            if not self.matches(owner):
                raise TradingWriteBlocked("Trading worker no longer owns this account")
            item = await db.get(TradingOrderWrite, (self.key_id, operation_id))
            if item and item.user_id == self.user_id and item.resolved_at is None:
                item.resolved_at = now()

    async def recorded_place_intent(self, symbol, client_id):
        async with self.sessions() as db:
            owner = await self.owner(db)
            if not self.matches(owner):
                raise TradingWriteBlocked("Trading worker no longer owns this account")
            item = await db.get(TradingOrderWrite, (self.key_id, f"place:{client_id}"))
            return bool(
                item
                and item.user_id == self.user_id
                and item.generation == self.generation
                and item.symbol == symbol
                and item.operation == "place"
                and not item.is_algo
                and item.client_order_ref == client_id
            )

    async def entry_available(self, client_id):
        if self.native_read_paused:
            return False
        async with self.sessions.begin() as db:
            owner = await self.owner(db)
            if (
                not self.matches(owner)
                or owner.state != "active"
                or self._native_exit_checks
            ):
                return False
            if not await self.key_is_active(db):
                return False
            if await db.scalar(self.unresolved().limit(1)):
                return False
            prior = await db.get(TradingOrderWrite, (self.key_id, f"place:{client_id}"))
            return prior is None and not self.native_read_paused

    async def drain(self, exchange, capture=None, *, require_flat=False):
        """Close the write gate only after a successful exchange read and no outstanding writes."""
        async with self.write_lock:
            if self.native_read_paused:
                return False
            async with self.sessions() as db:
                owner = await self.owner(db)
                if not self.matches(owner):
                    return False
                if owner.state in {"drained", "drained_flat"}:
                    return not require_flat or owner.state == "drained_flat"
                if owner.state != "active":
                    return False
                if await db.scalar(self.unresolved().limit(1)):
                    return False
            if require_flat and not await exchange.is_flat():
                return False
            if self.account_scope:
                if capture is None:
                    raise TradingWriteBlocked(
                        "Managed handoff requires a runtime checkpoint"
                    )
                snapshot = await capture()
                await exchange.verify_checkpoint(snapshot)
            elif not require_flat and not await exchange.is_flat():
                return False
            async with self.sessions.begin() as db:
                owner = await self.owner(db)
                if (
                    not self.matches(owner)
                    or owner.state != "active"
                    or await db.scalar(self.unresolved().limit(1))
                ):
                    return False
                owner.state = "drained_flat" if require_flat else "drained"
                owner.updated_at = now()
            return True

    async def finish_handoff(self, *, disabled=False):
        """Call after the old controller has stopped. Its generation stays fenced."""
        async with self.sessions.begin() as db:
            owner = await self.owner(db)
            states = {"drained_flat"} if disabled else {"drained", "drained_flat"}
            if not self.matches(owner) or owner.state not in states:
                raise TradingWriteBlocked("The old controller has no confirmed drain")
            if self.account_scope and (
                not owner.checkpoint_at or owner.checkpoint_at < owner.updated_at
            ):
                raise TradingWriteBlocked(
                    "Final checkpoint missing after the write gate closed"
                )
            owner.worker = "hub" if disabled else owner.requested_worker or owner.worker
            owner.requested_worker = None
            owner.token = None
            owner.state = "inactive" if disabled else "assigned"
            if disabled:
                owner.checkpoint = None
                owner.checkpoint_at = None
            owner.updated_at = now()

    async def handoff_requested(self):
        async with self.sessions() as db:
            row = await db.get(TradingAccountOwner, self.key_id)
            return self.matches(row) and bool(row.requested_worker)


class BinanceFuturesEvidence:
    """Strict read-side evidence from the existing Binance Futures executor."""

    def __init__(self, executor, *, sandbox):
        if (executor.exchange_id, executor.market_type, executor.sandbox) != (
            "binance",
            "futures_usdtm",
            sandbox,
        ):
            raise TradingWriteBlocked(
                "Trading ownership requires the configured Binance USD-M network"
            )
        self.executor = executor

    async def request(self, path, params, *, api="fapiPrivate"):
        return await self.executor._call_exchange_method(
            [], params, fallback_path=path, fallback_api=api
        )

    async def is_flat(self):
        positions = await self.request("positionRisk", {}, api="fapiPrivateV3")
        if not isinstance(positions, list):
            raise TradingWriteBlocked(
                "Exchange returned an incomplete obligations snapshot"
            )
        return not await self.has_open_orders() and all(
            Decimal(str(position["positionAmt"])).is_finite()
            and Decimal(str(position["positionAmt"])) == 0
            for position in positions
        )

    async def has_open_orders(self, symbol=None):
        return bool(await self.open_order_refs(symbol))

    async def open_order_refs(self, symbol=None):
        params = {"symbol": symbol} if symbol else {}
        orders = await self.request("openOrders", params)
        conditional = await self.request("openAlgoOrders", params)
        if not isinstance(orders, list) or not isinstance(conditional, list):
            raise TradingWriteBlocked(
                "Exchange returned an incomplete open-order snapshot"
            )
        return [(str(item["orderId"]), False) for item in orders] + [
            (str(item["algoId"]), True) for item in conditional
        ]

    async def has_order(self, symbol, client_id, algo):
        if not client_id:
            return False
        if algo:
            result = await self.request("algoOrder", {"clientAlgoId": client_id})
            return result.get("clientAlgoId") == client_id and bool(
                result.get("algoId")
            )
        result = await self.request(
            "order", {"symbol": symbol, "origClientOrderId": client_id}
        )
        return result.get("clientOrderId") == client_id and bool(result.get("orderId"))

    async def stop_execution_ref(self, symbol, reference):
        result = await self.request("algoOrder", {"algoId": reference})
        if str(result.get("algoId")) != reference or result.get("symbol") != symbol:
            raise TradingWriteBlocked(
                "Binance stop order evidence does not match the journal"
            )
        ref = str(result.get("actualOrderId") or "")
        return ref if re.fullmatch(r"[1-9][0-9]*", ref) else None

    async def cancel_is_terminal(self, item):
        if not item.exchange_order_ref and not item.client_order_ref:
            return False
        path = "algoOrder" if item.is_algo else "order"
        id_field = "algoId" if item.is_algo else "orderId"
        client_field = "clientAlgoId" if item.is_algo else "origClientOrderId"
        params = {} if item.is_algo else {"symbol": item.symbol}
        if item.exchange_order_ref:
            params[id_field] = item.exchange_order_ref
        else:
            params[client_field] = item.client_order_ref
        result = await self.request(path, params)
        identity = (
            str(result.get(id_field)) == item.exchange_order_ref
            if item.exchange_order_ref
            else result.get("clientAlgoId" if item.is_algo else "clientOrderId")
            == item.client_order_ref
        )
        return identity and (result.get("algoStatus") or result.get("status")) in {
            "CANCELED",
            "EXPIRED",
            "FILLED",
            "FINISHED",
            "REJECTED",
            "EXPIRED_IN_MATCH",
        }


class BinanceTestnetExchange(BinanceFuturesEvidence):
    def __init__(self, executor):
        super().__init__(executor, sandbox=True)


class BinanceCheckpointExchange(BinanceFuturesEvidence):
    async def account_scope(self):
        if self.executor.sandbox:
            raise TradingWriteBlocked(
                "Spot UID cannot verify the separate futures testnet account"
            )
        data = await self.request("account", {"omitZeroBalances": True}, api="private")
        uid = str(data["uid"])
        if data.get("accountType") != "SPOT" or not re.fullmatch(
            r"[1-9][0-9]{0,19}", uid
        ):
            raise TradingWriteBlocked("Binance account identity could not be verified")
        return "binance:mainnet:" + hashlib.sha256(uid.encode()).hexdigest()

    async def obligations(self):
        config = await self.request("accountConfig", {})
        if (
            config.get("dualSidePosition") is not False
            or config.get("multiAssetsMargin") is not False
        ):
            raise TradingWriteBlocked(
                "Managed trading requires one-way, single-asset USD-M"
            )
        raw_positions = await self.request("positionRisk", {}, api="fapiPrivateV3")
        orders = await self.request("openOrders", {})
        conditional = await self.request("openAlgoOrders", {})
        if not all(
            isinstance(items, list) for items in (raw_positions, orders, conditional)
        ):
            raise TradingWriteBlocked(
                "Exchange returned an incomplete obligations snapshot"
            )
        positions = {}
        for item in raw_positions:
            amount = Decimal(str(item["positionAmt"]))
            symbol = item["symbol"]
            if (
                item["positionSide"] != "BOTH"
                or not amount.is_finite()
                or symbol in positions
            ):
                raise TradingWriteBlocked("Invalid or unsupported Binance position")
            if amount:
                entry_price = Decimal(item["entryPrice"])
                if not entry_price.is_finite() or entry_price <= 0:
                    raise TradingWriteBlocked("Invalid Binance entry price")
                positions[symbol] = amount, entry_price
        live_orders = {}
        for items, algo in ((orders, False), (conditional, True)):
            for item in items:
                ref = item["algoId" if algo else "orderId"]
                if not ref or item["positionSide"] != "BOTH":
                    raise TradingWriteBlocked("Invalid Binance open order")
                key = item["symbol"], algo, str(ref)
                if key in live_orders:
                    raise TradingWriteBlocked("Duplicate Binance open order")
                live_orders[key] = (
                    item["side"],
                    item["reduceOnly"] is True,
                    item.get("closePosition") is True,
                    item["orderType" if algo else "type"],
                    Decimal(item["quantity" if algo else "origQty"]),
                    Decimal(item["triggerPrice" if algo else "stopPrice"]),
                    Decimal(item["price"]),
                    Decimal(item.get("executedQty", "0")),
                )
        return positions, live_orders

    async def verify_checkpoint(self, snapshot):
        await verify_obligations(self, snapshot)


def managed_cex_evidence(executor, mode):
    sandbox = mode in CEX_TESTNET_MODES.values()
    if sandbox:
        executor.verify_managed_demo_transport()
    if mode in {"bybit-mainnet", "bybit-testnet"}:
        from bot_module.exchanges.bybit_ownership import BybitMainnetExchange

        return BybitMainnetExchange(executor, sandbox=sandbox)
    if mode in {"okx-mainnet", "okx-testnet"}:
        from bot_module.exchanges.okx_ownership import OkxMainnetEvidence

        return OkxMainnetEvidence(executor, sandbox=sandbox)
    if mode in {"hyperliquid-mainnet", "hyperliquid-testnet"}:
        from bot_module.exchanges.hyperliquid_ownership import (
            HyperliquidMainnetEvidence,
        )

        return HyperliquidMainnetEvidence(executor, sandbox=sandbox)
    if mode in {"bitget-mainnet", "bitget-testnet"}:
        from bot_module.exchanges.bitget_ownership import BitgetClassicEvidence

        return BitgetClassicEvidence(executor, sandbox=sandbox)
    if mode == "weex-mainnet":
        from bot_module.exchanges.weex_ownership import WeexMainnetEvidence

        return WeexMainnetEvidence(executor)
    if mode == "binance-mainnet":
        return BinanceCheckpointExchange(executor, sandbox=False)
    raise TradingWriteBlocked("Unknown managed CEX profile")


def mainnet_evidence(executor, mode):
    if mode not in MAINNET_MODES.values():
        raise TradingWriteBlocked("Unknown managed Mainnet profile")
    return managed_cex_evidence(executor, mode)


async def verify_obligations(exchange, snapshot):
    positions, orders = await exchange.obligations()
    if not checkpoint_matches(snapshot, positions, orders):
        raise TradingWriteBlocked(
            "Exchange obligations differ from the durable checkpoint"
        )
    # A second pass detects fills while the first exchange snapshot was assembled.
    if (positions, orders) != await exchange.obligations():
        raise TradingWriteBlocked("Exchange obligations changed during verification")


def native_checkpoint_fingerprint(snapshot):
    if not isinstance(snapshot, dict) or not isinstance(
        snapshot.get("active_positions"), dict
    ):
        raise TradingWriteBlocked("Incomplete native runtime checkpoint")
    position_fields = (
        "mode",
        "market_type",
        "symbol",
        "status",
        "direction",
        "remaining_quantity",
        "managed_native_entry_price",
        "entry_price",
        "entry_client_order_id",
        "hedge_group_id",
        "current_sl_order_id",
        "current_sl_price",
        "is_sl_algo_order",
        "sl_replacement_in_progress",
        "dca_grid_init_in_progress",
        "sl_placement_initiated",
        "grid_order_ids",
    )
    order_fields = (
        "status",
        "order_id",
        "quantity",
        "target_price",
        "native_orig_quantity",
        "native_limit_price",
    )
    projection = {}
    for key, position in snapshot["active_positions"].items():
        item = {name: position.get(name) for name in position_fields}
        for name in ("partial_tp_orders", "dca_orders", "grid_pending_orders"):
            item[name] = [
                {field: row.get(field) for field in order_fields}
                for row in position.get(name, [])
            ]
        for name in (
            "managed_stop_fills",
            "managed_tp_fills",
            "managed_scale_in_fills",
        ):
            item[name] = {
                ref: {"quantity": fill.get("quantity"), "final": fill.get("final")}
                for ref, fill in position.get(name, {}).items()
            }
        projection[key] = item
    return json.dumps(
        projection, sort_keys=True, allow_nan=False, separators=(",", ":")
    )


def checkpoint_matches(snapshot, positions, orders):
    expected_positions, expected_orders = {}, {}
    for position in (snapshot or {}).get("active_positions", {}).values():
        if (
            position.get("mode") != "live"
            or position.get("market_type") != "futures_usdtm"
        ):
            return False
        symbol = position["symbol"]
        direction = position["direction"]
        amount = Decimal(str(position["remaining_quantity"]))
        if (
            position["status"] != "OPEN"
            or direction not in {"LONG", "SHORT"}
            or not amount.is_finite()
            or amount <= 0
            or symbol in expected_positions
            or position.get("sl_replacement_in_progress")
            or position.get("dca_grid_init_in_progress")
        ):
            return False
        entry = Decimal(
            str(position.get("managed_native_entry_price") or position["entry_price"])
        )
        expected_positions[symbol] = (amount if direction == "LONG" else -amount, entry)
        closing_side = "SELL" if direction == "LONG" else "BUY"
        stop = position.get("current_sl_order_id")
        if not stop or not position.get("current_sl_price"):
            return False
        key = symbol, bool(position.get("is_sl_algo_order")), str(stop)
        order = orders.get(key)
        if not order:
            return False
        side, reduce, close, order_type, quantity, trigger, _, filled = order
        applied_stop = position.get("managed_stop_fills", {}).get(key[2])
        known_filled = Decimal(applied_stop["quantity"]) if applied_stop else Decimal(0)
        if (
            side != closing_side
            or order_type != "STOP_MARKET"
            or (applied_stop and applied_stop["final"])
            or filled != known_filled
            or trigger != Decimal(str(position["current_sl_price"]))
            or (not close and (not reduce or quantity - filled != amount))
        ):
            return False
        expected_orders[key] = order
        grid_orders = position.get("grid_pending_orders", [])
        grid_refs = [str(ref) for ref in position.get("grid_order_ids", [])]
        if len(set(grid_refs)) != len(grid_refs) or sorted(grid_refs) != sorted(
            item["order_id"] for item in grid_orders
        ):
            return False
        for name, side, reduce in (
            ("partial_tp_orders", closing_side, True),
            ("dca_orders", "BUY" if direction == "LONG" else "SELL", False),
            ("grid_pending_orders", "BUY" if direction == "LONG" else "SELL", False),
        ):
            for order in position.get(name, []):
                if order["status"] in {"PENDING", "NEW", "PARTIALLY_FILLED"}:
                    if not order.get("order_id"):
                        return False
                    key = symbol, False, str(order["order_id"])
                    current = orders.get(key)
                    filled = Decimal(0)
                    fill_journal = (
                        "managed_tp_fills" if reduce else "managed_scale_in_fills"
                    )
                    applied = position.get(fill_journal, {}).get(key[2])
                    try:
                        order_quantity, limit_price = _checkpoint_limit_terms(order)
                    except (
                        TradingWriteBlocked,
                        KeyError,
                        ValueError,
                        InvalidOperation,
                    ):
                        return False
                    if applied:
                        if applied["final"]:
                            return False
                        filled = Decimal(applied["quantity"])
                        if not filled.is_finite() or not 0 < filled < order_quantity:
                            return False
                    elif order["status"] == "PARTIALLY_FILLED":
                        return False
                    if (
                        key in expected_orders
                        or not current
                        or current
                        != (
                            side,
                            reduce,
                            False,
                            "LIMIT",
                            order_quantity,
                            Decimal(0),
                            limit_price,
                            filled,
                        )
                    ):
                        return False
                    expected_orders[key] = current
                elif order["status"] in {
                    "VIRTUAL_TRIGGERING",
                    "PENDING_PLACEMENT",
                }:
                    return False
                elif name == "grid_pending_orders" and order["status"] not in {
                    "FILLED",
                    "CANCELED",
                    "EXPIRED",
                    "REJECTED",
                }:
                    return False
    return positions == expected_positions and orders == expected_orders


def _checkpoint_limit_terms(order):
    """Legacy orders use strategy values; new native TP stores its wire terms."""
    qty, price = order.get("native_orig_quantity"), order.get("native_limit_price")
    if qty is None and price is None:
        return Decimal(str(order["quantity"])), Decimal(str(order["target_price"]))
    if not isinstance(qty, str) or not isinstance(price, str):
        raise TradingWriteBlocked("Incomplete native take-profit wire terms")
    amount, limit = Decimal(qty), Decimal(price)
    if not all(n.is_finite() and n > 0 for n in (amount, limit)):
        raise TradingWriteBlocked("Invalid native take-profit wire terms")
    return amount, limit


def cumulative_fill_delta(previous, quantity, average_price, final):
    """Derive the unapplied part of a positive cumulative exchange fill."""
    quantity = Decimal(str(quantity))
    average = Decimal(str(average_price))
    if not (
        quantity.is_finite() and average.is_finite() and quantity > 0 and average > 0
    ):
        raise TradingWriteBlocked(
            "Fill does not have a valid cumulative price and quantity"
        )
    if previous and previous["final"]:
        return None
    old_qty = Decimal(previous["quantity"]) if previous else Decimal(0)
    old_value = Decimal(previous["value"]) if previous else Decimal(0)
    value = quantity * average
    delta = quantity - old_qty
    if delta < 0 and final:
        raise TradingWriteBlocked("Terminal quantity is below the applied fill")
    if delta < 0 or (delta == 0 and not final):
        return None
    if delta == 0 and value != old_value or delta > 0 and value <= old_value:
        raise TradingWriteBlocked("Cumulative fills disagree")
    return (
        float(delta),
        float((value - old_value) / delta) if delta else 0.0,
        {"quantity": str(quantity), "value": str(value), "final": final},
    )


def confirmed_exit_fill(previous, quantity, side, trades):
    """Prove the new part of a closing fill from complete, order-scoped history."""
    try:
        final_qty = Decimal(str(quantity))
        prior_qty = Decimal(previous["quantity"]) if previous else Decimal(0)
        fills = {}
        for trade in trades:
            reference = str(trade["id"] or "")
            timestamp = trade["timestamp"]
            amount = Decimal(str(trade["amount"]))
            price = Decimal(str(trade["price"]))
            fee = trade["fee"]
            commission = Decimal(str(fee["cost"]))
            asset = fee["currency"]
            if (
                not reference
                or type(timestamp) is not int
                or timestamp <= 0
                or trade["side"].upper() != side
                or not all(value.is_finite() for value in (amount, price, commission))
                or amount <= 0
                or price <= 0
                or (commission and not asset)
            ):
                raise ValueError("Invalid exit fill evidence")
            fill = (timestamp, amount, amount * price, commission, asset)
            if reference in fills and fills[reference] != fill:
                raise ValueError("Conflicting execution history")
            fills[reference] = fill
        ordered = sorted(fills.values(), key=lambda fill: fill[0])
        assets = {fill[4] for fill in ordered if fill[3]}
        if len(assets) > 1:
            raise ValueError("Exit fees use multiple currencies")
        asset = next(iter(assets), None)
        total = value = fees = prior_value = prior_fees = Decimal(0)
        prefix_verified = not prior_qty
        for idx, (timestamp, amount, cash, commission, _) in enumerate(ordered):
            total += amount
            value += cash
            fees += commission
            if prior_qty and total == prior_qty:
                if idx + 1 < len(ordered) and ordered[idx + 1][0] == timestamp:
                    raise ValueError(
                        "Cannot order executions at the checkpoint boundary"
                    )
                prior_value, prior_fees = value, fees
                prefix_verified = (
                    prior_value == Decimal(previous["value"])
                    and prior_fees == Decimal(previous["commission"])
                    and (not prior_fees or previous["commission_asset"] == asset)
                    and not previous["exchange_pnl"]
                )
        if not prefix_verified or total != final_qty or total <= prior_qty:
            raise ValueError("Exit history does not cover the cumulative execution")
    except (KeyError, TypeError, AttributeError, ValueError, InvalidOperation) as exc:
        raise TradingWriteBlocked("Cannot prove the missing exit executions") from exc
    return total, value, value - prior_value, fees, fees - prior_fees, asset


@dataclass(frozen=True)
class ManagedExitFill:
    quantity: float
    price: float
    commission: float
    asset: str | None
    pnl: float | None
    checkpoint: dict


async def managed_exit_delta(
    executor,
    symbol,
    ref,
    side,
    previous,
    cumulative,
    average,
    latest,
    final,
    commission,
    asset,
    pnl,
    *,
    exact_trade,
):
    if previous and previous["final"]:
        return None
    cumulative = Decimal(str(cumulative))
    prior_quantity = Decimal(previous["quantity"]) if previous else Decimal(0)
    if not cumulative.is_finite() or cumulative <= 0:
        raise TradingWriteBlocked("Invalid cumulative exit quantity")
    if cumulative > prior_quantity and (
        not exact_trade or cumulative - prior_quantity != Decimal(str(latest))
    ):
        try:
            history = await executor.managed_exit_trades(symbol, ref)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            raise TradingWriteBlocked("Exit execution history is unavailable") from exc
        total, value, new_value, fees, new_fee, asset = confirmed_exit_fill(
            previous, cumulative, side, history
        )
        new_quantity = total - prior_quantity
        checkpoint = {
            "quantity": str(total),
            "value": str(value),
            "commission": str(fees),
            "commission_asset": asset,
            "final": final,
            "exchange_pnl": False,
        }
        return ManagedExitFill(
            float(new_quantity),
            float(new_value / new_quantity),
            float(new_fee),
            asset,
            None,
            checkpoint,
        )
    if prior_quantity == cumulative and not exact_trade:
        if not final:
            return None
        checkpoint = {**previous, "final": True}
        return ManagedExitFill(
            0.0, 0.0, 0.0, previous.get("commission_asset"), None, checkpoint
        )
    update = cumulative_fill_delta(previous, cumulative, average, final)
    if update is None:
        return None
    delta, price, applied = update
    prior_fee = Decimal(previous.get("commission", "0")) if previous else Decimal(0)
    fee = Decimal(str(commission)) if delta else Decimal(0)
    prior_asset = previous.get("commission_asset") if previous else None
    if (
        not fee.is_finite()
        or (fee and not asset)
        or (fee and prior_fee and asset != prior_asset)
        or (delta and pnl is not None and not Decimal(str(pnl)).is_finite())
        or (
            delta
            and previous
            and bool(previous.get("exchange_pnl")) != (pnl is not None)
        )
    ):
        raise TradingWriteBlocked("Missing or inconsistent exit execution evidence")
    applied.update(
        commission=str(prior_fee + fee),
        commission_asset=prior_asset or asset,
        exchange_pnl=(pnl is not None)
        if delta
        else bool((previous or {}).get("exchange_pnl")),
    )
    return ManagedExitFill(
        delta,
        price,
        float(fee),
        applied["commission_asset"],
        pnl if delta else None,
        applied,
    )


async def recover_partial_exit_checkpoint(exchange, executor, snapshot):
    """Rebuild provable partial exits before opening the write gate."""
    repaired = deepcopy(snapshot)
    positions, orders = await exchange.obligations()
    changed = False
    for position in (repaired or {}).get("active_positions", {}).values():
        if position.get("mode") != "live" or position.get("status") != "OPEN":
            continue
        symbol = position["symbol"]
        stop = position.get("current_sl_order_id")
        active_exits = [
            (str(tp["order_id"]), False, tp)
            for tp in position.get("partial_tp_orders", [])
            if tp.get("order_id")
            and tp["status"] in {"NEW", "PENDING", "PARTIALLY_FILLED"}
        ]
        if stop:
            active_exits.append(
                (str(stop), bool(position.get("is_sl_algo_order")), None)
            )
        for ref, algo, tp in active_exits:
            order = orders.get((symbol, algo, ref))
            side = "SELL" if position["direction"] == "LONG" else "BUY"
            terminal_status = None
            if order:
                cumulative = order[-1]
            elif tp is not None:
                result = await _read_terminal_take_profit(
                    executor, symbol, ref, side, tp
                )
                if result is None:
                    continue
                cumulative, terminal_status = result
                if (
                    terminal_status == "FILLED"
                    and position.get("move_sl_to_be_enabled")
                    and not position.get("is_stop_at_be")
                    and not any(
                        item["status"] == "FILLED"
                        for item in position["partial_tp_orders"]
                    )
                ):
                    raise TradingWriteBlocked(
                        "The recovered take-profit requires a break-even stop adjustment"
                    )
            else:
                continue
            journal = position.setdefault(
                "managed_stop_fills" if tp is None else "managed_tp_fills", {}
            )
            previous = journal.get(ref)
            if terminal_status:
                tp["status"] = terminal_status
                changed = True
                if not cumulative and previous:
                    raise TradingWriteBlocked(
                        "Terminal take-profit quantity is below the recorded execution"
                    )
            if not cumulative or (
                not terminal_status
                and previous
                and cumulative <= Decimal(previous["quantity"])
            ):
                continue
            update = await managed_exit_delta(
                executor,
                symbol,
                ref,
                side,
                previous,
                cumulative,
                0,
                0,
                bool(terminal_status),
                0,
                None,
                None,
                exact_trade=False,
            )
            if update is None:
                raise TradingWriteBlocked(
                    "Terminal exit conflicts with the recorded execution"
                )
            quantity = Decimal(str(position["remaining_quantity"])) - Decimal(
                str(update.quantity)
            )
            if quantity <= 0:
                raise TradingWriteBlocked(
                    "Recovered partial exit exceeds open exposure"
                )
            position["remaining_quantity"] = float(quantity)
            journal[ref] = update.checkpoint
            if tp is not None:
                total = Decimal(update.checkpoint["quantity"])
                tp["fill_price"] = float(Decimal(update.checkpoint["value"]) / total)
                tp["commission"] = float(Decimal(update.checkpoint["commission"]))
                if update.quantity:
                    position.setdefault("execution_events", []).append(
                        {
                            "timestamp": now().isoformat(),
                            "type": "EXIT",
                            "execution_type": "PARTIAL_TAKE_PROFIT",
                            "order_id": tp["order_id"],
                            "client_order_id": tp.get("client_order_id"),
                            "price": update.price,
                            "quantity": update.quantity,
                            "commission": update.commission,
                            "commission_asset": update.asset,
                        }
                    )
            changed = True
    if (
        not changed
        or not checkpoint_matches(repaired, positions, orders)
        or (positions, orders) != await exchange.obligations()
    ):
        raise TradingWriteBlocked(
            "Recovered partial exits do not explain all exchange obligations"
        )
    return repaired


async def _read_terminal_take_profit(executor, symbol, ref, side, tp):
    event = await executor.fetch_order_event(symbol, ref)
    if not isinstance(event, dict):
        return None
    order = event.get("o") if event.get("e") == "ORDER_TRADE_UPDATE" else None
    if (
        not isinstance(order, dict)
        or str(order.get("i")) != ref
        or order.get("s") != symbol
        or order.get("S") != side
    ):
        return None
    status = order.get("X")
    if order.get("ot") != "LIMIT" or status not in {
        "FILLED",
        "CANCELED",
        "EXPIRED",
        "REJECTED",
    }:
        return None
    try:
        cumulative = Decimal(str(order["z"]))
        ordered, limit = _checkpoint_limit_terms(tp)
        if tp.get("native_orig_quantity") is not None and (
            order.get("R") is not True
            or Decimal(str(order["q"])) != ordered
            or Decimal(str(order["p"])) != limit
        ):
            raise ValueError(
                "Native terminal TP does not match its verified limit terms"
            )
        if (
            not cumulative.is_finite()
            or not 0 <= cumulative <= ordered
            or (status == "FILLED" and cumulative != ordered)
        ):
            raise ValueError("Unexpected terminal take-profit quantity")
    except (KeyError, ValueError, InvalidOperation) as exc:
        raise TradingWriteBlocked(
            "Cannot verify terminal take-profit quantity"
        ) from exc
    return cumulative, "FILLED" if status == "FILLED" else "CANCELLED"


class OwnedExecutor:
    """Guard the controller-facing exchange writes while keeping the read interface."""

    durable_order_ids = True

    def __init__(self, executor, owner, evidence=None):
        self.executor = executor
        self.owner = owner
        self.evidence = evidence
        self.executor.require_single_write_attempt = True

    def __getattr__(self, name):
        return getattr(self.executor, name)

    async def write(self, intent, request, *args, **kwargs):
        if self.executor.market_type != "futures_usdtm":
            raise TradingWriteBlocked(
                "The trading canary only submits USD-M futures writes"
            )
        async with self.owner.write_lock:
            # Persist before sending. Cancellation, lost connectivity and an
            # error dictionary all leave a durable unresolved operation.
            await self.owner.reserve(intent)
            native_lease = None
            native = getattr(self.executor, "exchange_id", None) in {"risex", "decibel"}
            try:
                if native:
                    self.owner._ensure_native_writes_available()
                    from .exchanges.native.ownership_bridge import leased_native_write

                    # This lease is private to the task and installed only
                    # after the existing durable DB reserve succeeds.
                    with leased_native_write(
                        self.owner.account_scope,
                        intent,
                        before_consume=self.owner._ensure_native_writes_available,
                    ) as native_lease:
                        result = await request(*args, **kwargs)
                else:
                    result = await request(*args, **kwargs)
                acknowledged = (
                    isinstance(result, dict)
                    and not result.get("error")
                    and (
                        (result.get("orderId") or result.get("algoId"))
                        if intent.operation == "place"
                        else result.get("status") == "CANCELED"
                    )
                )
                if acknowledged:
                    if intent.operation == "place" or not getattr(
                        self.evidence, "async_cancel", False
                    ):
                        await self.owner.resolve(intent.operation_id)
                elif intent.operation == "place":
                    raise TimeoutError("Exchange order is awaiting reconciliation")
            except Exception as exc:
                if native:
                    from .exchanges.native.catalog import NativeReadUnavailable
                    from .exchanges.native.ownership_bridge import (
                        NativeWriteNotSent,
                        NativeWriteRejected,
                    )

                    # A Decibel gas validation rejection from the exact SDK
                    # submit boundary is conclusive nonacceptance, even though
                    # the one-shot lease was consumed. No order/transaction can
                    # exist from this attempt. Keep all other consumed leases
                    # durable (including transport, index and receipt failures).
                    if (
                        type(exc) is NativeWriteRejected
                        and native_lease is not None
                        and native_lease.consumed
                        and getattr(self.executor, "exchange_id", None) == "decibel"
                        and native_lease.account_scope.startswith("decibel:")
                        and native_lease.task is asyncio.current_task()
                    ):
                        await self.owner.release_proven_unsent(intent.operation_id)
                        raise TradingWriteBlocked(str(exc)) from exc

                    if isinstance(exc, NativeWritePaused) and (
                        native_lease is None or not native_lease.consumed
                    ):
                        await self.owner.release_proven_unsent(intent.operation_id)
                        raise
                    if native_lease is not None and not native_lease.consumed:
                        if isinstance(exc, NativeReadUnavailable) or (
                            isinstance(exc, NativeWriteNotSent)
                            and isinstance(exc.__cause__, NativeReadUnavailable)
                        ):
                            self.owner.pause_native_reads()
                            await self.owner.release_proven_unsent(intent.operation_id)
                            raise NativeWritePaused(
                                "Native preflight read unavailable; write was not sent"
                            ) from exc
                        if isinstance(exc, NativeWriteNotSent):
                            await self.owner.release_proven_unsent(intent.operation_id)
                            raise TradingWriteBlocked(str(exc)) from exc
                    if (
                        native_lease is not None
                        and native_lease.consumed
                        and isinstance(exc, (NativeReadUnavailable, NativeWritePaused))
                    ):
                        if intent.operation == "place":
                            raise TimeoutError(
                                "Exchange order is awaiting reconciliation"
                            ) from exc
                        raise TradingWriteBlocked(
                            "Native mutation outcome requires durable reconciliation"
                        ) from exc
                if intent.operation == "place" and not isinstance(exc, TimeoutError):
                    raise TimeoutError(
                        "Exchange order is awaiting reconciliation"
                    ) from exc
                raise
            return result

    async def entry_available(self, client_id):
        return await self.owner.entry_available(client_id)

    @staticmethod
    def ladder_order_id(entry_client_id, family, level):
        if not isinstance(entry_client_id, str) or not entry_client_id:
            raise TradingWriteBlocked("Managed ladder requires a durable entry order")
        payload = json.dumps([entry_client_id, family, level], separators=(",", ":"))
        return f"x-{family}-{hashlib.sha256(payload.encode()).hexdigest()[:24]}"

    async def place_order(self, symbol, side, order_type, **kwargs):
        if getattr(self.executor, "exchange_id", None) in {"risex", "decibel"}:
            self.owner._ensure_native_writes_available()
            symbol = await self.evidence.canonical_symbol(symbol)
        client_id = kwargs.get("newClientOrderId") or f"x-{uuid4().hex[:24]}"
        if not isinstance(client_id, str) or not re.fullmatch(
            r"[a-zA-Z0-9._:/-]{1,36}", client_id
        ):
            raise TradingWriteBlocked("Order has no valid stable exchange client ID")
        kwargs["newClientOrderId"] = client_id
        protective = any(
            str(kwargs.get(key)).lower() == "true"
            for key in ("reduceOnly", "closePosition")
        )
        if (
            protective
            and getattr(self.evidence, "async_cancel", False)
            and str(kwargs.get("reduceOnly")).lower() != "true"
        ):
            raise TradingWriteBlocked("Managed protection requires explicit reduceOnly")
        if getattr(self.executor, "exchange_id", None) == "okx":
            self.evidence.validate_order(order_type, kwargs)
        if getattr(self.executor, "exchange_id", None) in {
            "bitget",
            "weex",
            "hyperliquid",
        }:
            await self.evidence.validate_order(symbol, order_type, kwargs)
        intent = OrderWrite(
            f"place:{client_id}",
            "place",
            symbol.upper(),
            client_ref=client_id,
            algo=str(order_type).upper() in ALGO_TYPES,
            increases_exposure=not protective,
        )
        return await self.write(
            intent, self.executor.place_order, symbol, side, order_type, **kwargs
        )

    async def cancel_order(
        self, symbol, orderId=None, origClientOrderId=None, is_algo_order=False
    ):
        return await self._cancel_order(
            symbol, orderId, origClientOrderId, is_algo_order
        )

    async def _cancel_order(
        self,
        symbol,
        orderId,
        origClientOrderId,
        is_algo_order,
        *,
        confirmed_entry=False,
    ):
        if getattr(self.executor, "exchange_id", None) in {"risex", "decibel"}:
            self.owner._ensure_native_writes_available()
            symbol = await self.evidence.canonical_symbol(symbol)
        intent = OrderWrite(
            f"cancel:{uuid4().hex}",
            "cancel",
            symbol.upper(),
            client_ref=origClientOrderId,
            order_ref=str(orderId) if orderId else None,
            algo=is_algo_order,
            confirmed_entry_cancel=confirmed_entry,
        )
        return await self.write(
            intent,
            self.executor.cancel_order,
            symbol,
            orderId=orderId,
            origClientOrderId=origClientOrderId,
            is_algo_order=is_algo_order,
        )

    async def _settled_native_protection_read(self, read):
        """Retry only temporary RISEx reads; never replay a protective mutation.

        Book and exact-order reads can momentarily disagree while a known
        resting entry fills. Keep the bounded protection transition and old
        stop until the two read models align. Structural/identity failures
        are not retryable evidence and still fail immediately.
        """
        from .exchanges.native.catalog import NativeReadUnavailable
        from .exchanges.native.order_evidence import NativeOrderEvidence

        if not (
            isinstance(self.evidence, NativeOrderEvidence)
            and getattr(getattr(self.evidence, "network", None), "venue", None)
            == "risex"
        ):
            return await read()
        try:
            async with asyncio.timeout(8):
                for attempt in range(8):
                    try:
                        return await read()
                    except NativeReadUnavailable:
                        if attempt == 7:
                            raise
                        await asyncio.sleep(0.35)
        except TimeoutError as exc:
            raise NativeReadUnavailable(
                "RISEx protective reconciliation read timed out"
            ) from exc

    async def signed_stop_price(
        self, symbol, ref, algo, exposure, *, settle_read=False
    ):
        """Read the existing stop without opening a gap in exchange protection."""
        symbol = symbol.upper()
        read = self.evidence.obligations
        positions, orders = (
            await self._settled_native_protection_read(read)
            if settle_read
            else await read()
        )
        try:
            if symbol not in positions:
                raise TradingWriteBlocked("Cannot confirm managed position")
            amount, _ = positions[symbol]
            stop = orders.get((symbol, bool(algo), str(ref)))
            if positions[symbol] != exposure or not stop:
                raise TradingWriteBlocked("Cannot confirm existing managed stop")
            side, reduce, close, kind, quantity, trigger, _, filled = stop
            if (
                side != ("SELL" if amount > 0 else "BUY")
                or kind != "STOP_MARKET"
                or trigger <= 0
                or not (close or (reduce and quantity - filled >= abs(amount)))
            ):
                raise TradingWriteBlocked(
                    "Existing stop does not cover managed exposure"
                )
            return trigger

        except TradingWriteBlocked:
            from .exchanges.native.order_evidence import NativeOrderEvidence
            from .exchanges.native.catalog import NativeReadUnavailable

            if isinstance(self.evidence, NativeOrderEvidence):
                if await self.evidence.obligations() != (positions, orders):
                    raise NativeReadUnavailable(
                        "Native obligations changed during stop verification"
                    )
            raise

    async def replace_binance_stop(self, symbol, old_ref, exposure, trigger):
        """Keep the prior reduce-only stop until the replacement is proven live."""
        from ccxt.base.errors import OrderNotFound

        evidence = self.evidence
        if (
            not isinstance(evidence, BinanceCheckpointExchange)
            or not self.owner.account_scope
        ):
            raise TradingWriteBlocked("Stop replacement requires managed Binance USD-M")
        symbol = symbol.upper()
        old_ref = str(old_ref)
        old_key = symbol, True, old_ref
        positions, orders = await evidence.obligations()
        old = orders.get(old_key)
        amount = exposure[0]
        side = "SELL" if amount > 0 else "BUY"
        if (
            positions.get(symbol) != exposure
            or not amount
            or not old
            or old
            != (
                side,
                True,
                False,
                "STOP_MARKET",
                abs(amount),
                old[5],
                Decimal(0),
                Decimal(0),
            )
            or any(
                key != old_key and key[0] == symbol and row[3] == "STOP_MARKET"
                for key, row in orders.items()
            )
        ):
            raise TradingWriteBlocked("Cannot verify the sole managed Binance stop")
        if old[5] == trigger:
            return None

        previous = await evidence.request("algoOrder", {"algoId": old_ref})
        working_type = previous.get("workingType")
        price_protect = previous.get("priceProtect")
        if (
            str(previous.get("algoId")) != old_ref
            or previous.get("symbol") != symbol
            or previous.get("algoStatus") != "NEW"
            or working_type not in {"CONTRACT_PRICE", "MARK_PRICE"}
            or not isinstance(price_protect, bool)
        ):
            raise TradingWriteBlocked(
                "Cannot verify the prior Binance stop trigger settings"
            )
        client_id = self.ladder_order_id(old_ref, "sl", str(trigger.normalize()))
        result = await self.place_order(
            symbol,
            side,
            "STOP_MARKET",
            quantity=str(abs(amount)),
            stopPrice=str(trigger),
            newClientOrderId=client_id,
            reduceOnly="true",
            workingType=working_type,
            priceProtect=str(price_protect).lower(),
        )
        new_ref = str(result.get("algoId") or "")
        if not new_ref or new_ref == old_ref:
            raise TradingWriteBlocked("Binance did not acknowledge a distinct stop")
        new_key = symbol, True, new_ref
        expected_orders = {
            **orders,
            new_key: (
                side,
                True,
                False,
                "STOP_MARKET",
                abs(amount),
                trigger,
                Decimal(0),
                Decimal(0),
            ),
        }
        for attempt in range(6):
            try:
                current = await evidence.request("algoOrder", {"algoId": new_ref})
            except OrderNotFound:
                current = None  # Newly acknowledged algo orders may not be visible yet.
            if current is not None and (
                str(current.get("algoId")) != new_ref
                or current.get("symbol") != symbol
                or current.get("clientAlgoId") != client_id
                or current.get("algoStatus") != "NEW"
                or current.get("workingType") != working_type
                or current.get("priceProtect") is not price_protect
            ):
                raise TradingWriteBlocked(
                    "Replacement stop has no signed live-order confirmation"
                )
            current_positions, current_orders = await evidence.obligations()
            if current_positions != positions or current_orders not in (
                orders,
                expected_orders,
            ):
                raise TradingWriteBlocked(
                    "Binance obligations changed before old stop cancellation"
                )
            if current is not None and current_orders == expected_orders:
                break
            if attempt < 5:
                await asyncio.sleep(0.35)
        else:
            raise TradingWriteBlocked(
                "Replacement stop did not become visible in signed Binance reads"
            )
        logger.info(
            "Signed Binance replacement stop %s confirmed before cancelling %s",
            new_ref,
            old_ref,
        )
        await self._cancel_for_replacement(symbol, old_ref, None, True)
        expected_orders.pop(old_key)
        if await evidence.obligations() != (positions, expected_orders):
            raise TradingWriteBlocked(
                "Binance obligations changed after old stop cancellation"
            )
        logger.info(
            "Signed Binance replacement complete: old=%s new=%s", old_ref, new_ref
        )
        return new_ref, client_id

    async def replace_native_stop(self, symbol, old_ref, exposure, trigger):
        """Confirm a full-size native reduce-only stop before removing its predecessor."""
        from bot_module.exchanges.native.order_evidence import NativeOrderEvidence
        from bot_module.exchanges.native.catalog import NativeReadUnavailable

        evidence = self.evidence
        if (
            not isinstance(evidence, NativeOrderEvidence)
            or not self.owner.account_scope
        ):
            raise TradingWriteBlocked(
                "Native stop replacement requires a verified owner"
            )
        symbol = symbol.upper()
        old_ref = str(old_ref)
        old_key = symbol, True, old_ref
        amount = exposure[0]
        side = "SELL" if amount > 0 else "BUY"
        positions, orders = await self._settled_native_protection_read(
            evidence.obligations
        )
        old = orders.get(old_key)
        if (
            not amount
            or positions.get(symbol) != exposure
            or not old
            or old[:4] != (side, True, False, "STOP_MARKET")
            or old[4] <= 0
            or old[5] <= 0
            or old[6:] != (Decimal(0), Decimal(0))
            or any(
                k != old_key and k[0] == symbol and o[3] == "STOP_MARKET"
                for k, o in orders.items()
            )
        ):
            raise TradingWriteBlocked(
                "Cannot confirm the previous native stop and position"
            )
        if old[4] == abs(amount) and old[5] == trigger:
            return None

        client_ref = self.ladder_order_id(
            old_ref, "sl", [str(trigger.normalize()), str(abs(amount).normalize())]
        )
        network = getattr(evidence, "network", None)
        decibel_testnet = (
            getattr(network, "venue", None) == "decibel"
            and getattr(network, "name", None) == "testnet"
        )
        report = await self.place_order(
            symbol,
            side,
            "STOP_MARKET",
            quantity=str(abs(amount)),
            stopPrice=str(trigger),
            newClientOrderId=client_ref,
            reduceOnly=True,
            workingType="MARK_PRICE",
            **({"nativeReplaceStopOrderId": old_ref} if decibel_testnet else {}),
        )
        try:
            new_ref = str(report.get("algoId") or "")
            if not new_ref:
                raise TradingWriteBlocked(
                    "Native replacement did not acknowledge a stop"
                )
            expected_orders = {
                **orders,
                (symbol, True, new_ref): (
                    side,
                    True,
                    False,
                    "STOP_MARKET",
                    abs(amount),
                    trigger,
                    Decimal(0),
                    Decimal(0),
                ),
            }
            if new_ref == old_ref:
                if (
                    not decibel_testnet
                    or report.get("nativeStopResizeProof") != "aptos_in_place"
                    or report.get("clientOrderId") != client_ref
                    or type(report.get("resizeVersion")) is not int
                    or report["resizeVersion"] < 2
                ):
                    raise TradingWriteBlocked(
                        "Native replacement reused an unproved stop ID"
                    )
                # The old ID is the newly resized stop. Canceling it would
                # remove live protection. Reconfirm all obligations twice.
                for attempt in range(5):
                    observed = await self._settled_native_protection_read(
                        evidence.obligations
                    )
                    if observed == (positions, expected_orders):
                        if (
                            await self._settled_native_protection_read(
                                evidence.obligations
                            )
                            == observed
                        ):
                            return new_ref, client_ref
                    if observed != (positions, orders):
                        break
                    if attempt < 4:
                        await asyncio.sleep(0.35)
                raise TradingWriteBlocked(
                    "In-place Decibel stop did not reconcile with scoped obligations"
                )

            for attempt in range(5):
                (
                    current_positions,
                    current_orders,
                ) = await self._settled_native_protection_read(evidence.obligations)
                if current_positions != positions or current_orders not in (
                    orders,
                    expected_orders,
                ):
                    raise TradingWriteBlocked(
                        "Native exposure or outstanding orders changed during stop replacement"
                    )
                if current_orders == expected_orders:
                    if getattr(network, "venue", None) != "risex":
                        break
                    # Retire the old RISEx stop only after a second fresh
                    # complete observation of the same position and both
                    # exact stops. A concurrent fill or unrelated order
                    # change cannot authorize this cancellation.
                    repeated = await self._settled_native_protection_read(
                        evidence.obligations
                    )
                    if repeated == (positions, expected_orders):
                        break
                    if repeated != (positions, orders):
                        raise TradingWriteBlocked(
                            "Native exposure or outstanding orders changed before old stop cancellation"
                        )
                if attempt < 4:
                    await asyncio.sleep(0.35)
            else:
                raise TradingWriteBlocked(
                    "New native stop was not independently confirmed; old stop retained"
                )
            await self._cancel_for_replacement(symbol, old_ref, None, True)
            expected_orders.pop(old_key)
            for attempt in range(5):
                (
                    current_positions,
                    current_orders,
                ) = await self._settled_native_protection_read(evidence.obligations)
                if current_positions == positions and current_orders == expected_orders:
                    return new_ref, client_ref
                if current_positions != positions or current_orders != {
                    **expected_orders,
                    old_key: old,
                }:
                    break
                if attempt < 4:
                    await asyncio.sleep(0.35)
            raise TradingWriteBlocked(
                "Native stop replacement did not reconcile after cancel"
            )

        except (NativeReadUnavailable, NativeWritePaused) as exc:
            raise TradingWriteBlocked(
                "Native replacement outcome requires reconciliation"
            ) from exc

    async def contain_quarantine(self, entry_refs):
        """Cancel only tracked orders that a signed read confirms can add exposure."""
        await self.owner.reconcile_pending(self.evidence)
        _, orders = await self.evidence.obligations()
        for symbol, algo, ref in sorted(entry_refs & orders.keys()):
            _, reduce, close, _, _, _, _, _ = orders[symbol, algo, ref]
            if reduce or close:
                continue
            await self._cancel_order(symbol, ref, None, algo, confirmed_entry=True)
        await self.owner.reconcile_pending(self.evidence)
        return await self.evidence.obligations()

    async def _cancel_for_replacement(self, symbol, ref, client_ref, algo):
        result = await self.cancel_order(
            symbol, orderId=ref, origClientOrderId=client_ref, is_algo_order=algo
        )
        from .exchanges.native.catalog import NativeReadUnavailable
        from .exchanges.native.order_evidence import NativeOrderEvidence

        try:
            if algo:
                network = getattr(self.evidence, "network", None)
                if (
                    isinstance(self.evidence, NativeOrderEvidence)
                    and getattr(network, "venue", None) == "decibel"
                    and getattr(network, "name", None) == "testnet"
                    and isinstance(result, dict)
                    and result.get("nativeCancellationProof") == "aptos_pre_post"
                    and result.get("status") == "CANCELED"
                    and result.get("symbol") == symbol
                    and str(result.get("orderId")) == ref
                    and result.get("isAlgo") is True
                    and result.get("reduceOnly") is True
                    and type(result.get("chainVersion")) is int
                    and result["chainVersion"] >= 2
                    and re.fullmatch(
                        r"0x[0-9a-fA-F]{64}", str(result.get("txHash") or "")
                    )
                ):
                    # Decibel conditional stops are proved in pinned Aptos views.
                    # A canceled stop is no longer visible there and can be
                    # absent from the ordinary-order index. Do not discard the
                    # gateway's already verified cancellation and demand absence
                    # to turn into a second, unrelated indexer acknowledgement.
                    return
            evidence = TradingOrderWrite(
                symbol=symbol,
                exchange_order_ref=ref,
                client_order_ref=client_ref,
                is_algo=algo,
            )
            for attempt in range(3):
                if await self._settled_native_protection_read(
                    lambda: self.evidence.cancel_is_terminal(evidence)
                ):
                    break
                if attempt < 2:
                    await asyncio.sleep(0.25)
            else:
                raise TradingWriteBlocked(
                    "Previous protective order has no terminal evidence"
                )

        except (NativeReadUnavailable, NativeWritePaused) as exc:
            if isinstance(self.evidence, NativeOrderEvidence):
                raise TradingWriteBlocked(
                    "Native cancellation outcome requires reconciliation"
                ) from exc
            raise

    async def cancel_take_profits_for_replacement(self, symbol, references, exposure):
        """Confirm that only the known reduce-only exits were removed."""
        symbol = symbol.upper()
        positions, orders = await self._settled_native_protection_read(
            self.evidence.obligations
        )
        expected_orders = dict(orders)
        if not self.owner.account_scope or positions.get(symbol) != exposure:
            raise TradingWriteBlocked(
                "Cannot verify exposure for take-profit replacement"
            )
        from .exchanges.native.catalog import NativeReadUnavailable
        from .exchanges.native.order_evidence import NativeOrderEvidence

        mutated = False
        try:
            for ref, _ in references:
                old = expected_orders.pop((symbol, False, str(ref)), None)
                if not old or not old[1] or old[2] or old[3] != "LIMIT":
                    raise TradingWriteBlocked(
                        "Cannot verify the prior take-profit order"
                    )
            for ref, client_ref in references:
                await self._cancel_for_replacement(symbol, str(ref), client_ref, False)
                mutated = True
            await self.owner.reconcile_pending(self.evidence)
            expected = positions, expected_orders
            for _ in range(2):
                if (
                    await self._settled_native_protection_read(
                        self.evidence.obligations
                    )
                    != expected
                ):
                    raise TradingWriteBlocked(
                        "Exchange obligations changed during take-profit replacement"
                    )

        except (NativeReadUnavailable, NativeWritePaused) as exc:
            if mutated and isinstance(self.evidence, NativeOrderEvidence):
                raise TradingWriteBlocked(
                    "Native replacement outcome requires reconciliation"
                ) from exc
            raise

    async def cancel_all_open_orders(self, symbol):
        # Use individually journalled cancels. A bulk request with an unknown
        # outcome could cancel a newly created order after controller recovery.
        exchange = self.evidence or BinanceTestnetExchange(self.executor)
        results = [
            await self.cancel_order(symbol, orderId=reference, is_algo_order=algo)
            for reference, algo in await exchange.open_order_refs(symbol)
        ]
        return {
            "status": "OK",
            "error": any(item.get("error") for item in results),
            "results": results,
        }

    async def create_market_order(self, *args, **kwargs):
        raise TradingWriteBlocked(
            "Use a tracked order with explicit risk flags in the testnet canary"
        )


def candle_order_id(config_id, market, symbol, side, timeframe, timestamp):
    value = (
        timestamp.astimezone(timezone.utc)
        if timestamp.tzinfo
        else timestamp.replace(tzinfo=timezone.utc)
    )
    components = (config_id, market, symbol, side, timeframe, value.isoformat())
    return "x-entry-" + hashlib.sha256(repr(components).encode()).hexdigest()[:24]


def webhook_order_id(config_id, market, symbol, side, event_id):
    components = (config_id, market, symbol, side, event_id)
    return "x-entry-" + hashlib.sha256(repr(components).encode()).hexdigest()[:24]


def scale_in_order_id(entry_id, pair_info):
    if not entry_id:
        raise TradingWriteBlocked("Managed scale-in requires the entry order ID")
    event = pair_info.get("trading_webhook_event")
    timestamp = pair_info.get("timestamp_dt")
    if event:
        signal = ("webhook", str(event))
    elif not pair_info.get("trading_webhook") and isinstance(timestamp, datetime):
        utc_timestamp = (
            timestamp.replace(tzinfo=timezone.utc)
            if timestamp.tzinfo is None
            else timestamp.astimezone(timezone.utc)
        )
        signal = ("candle", pair_info.get("timeframe"), utc_timestamp.isoformat())
    else:
        raise TradingWriteBlocked("Managed scale-in requires a stable signal ID")
    # A replay of the same bar or webhook cannot open a second scale-in.
    components = (entry_id, signal)
    return "x-scalein-" + hashlib.sha256(repr(components).encode()).hexdigest()[:22]


async def refresh_canary_accounts(settings, controllers, attach):
    """Apply requests on each owner and attach subsequently assigned accounts."""
    while True:
        await asyncio.sleep(15)
        for user_id, accounts in list(controllers.items()):
            for key_id, controller in list(accounts.items()):
                if not hasattr(controller, "trading_canary"):
                    continue
                owner, exchange = controller.trading_canary
                try:
                    async with owner.sessions() as db:
                        recorded = await owner.owner(db)
                        fenced = not owner.matches(recorded)
                    if fenced:
                        await controller.stop()
                        accounts.pop(key_id, None)
                        if not accounts:
                            controllers.pop(user_id, None)
                        continue
                    await owner.reconcile_pending(exchange)
                    if owner.account_scope and await owner.is_quarantined():
                        snapshot = await controller._capture_runtime_state()
                        await controller._contain_managed_quarantine(
                            snapshot["active_positions"]
                        )
                        continue
                    disabled = await owner.disabled()
                    if (
                        disabled or await owner.handoff_requested()
                    ) and await owner.drain(
                        exchange,
                        controller._capture_runtime_state
                        if owner.account_scope
                        else None,
                        require_flat=disabled,
                    ):
                        await controller.stop()
                        await owner.finish_handoff(disabled=disabled)
                        accounts.pop(key_id, None)
                        if not accounts:
                            controllers.pop(user_id, None)
                except Exception:
                    logger.exception(
                        "Trading canary could not reconcile or drain key %s", key_id
                    )
        try:
            async with AsyncSessionLocal() as db:
                result = await db.execute(
                    select(User, ApiKey)
                    .join(ApiKey, ApiKey.user_id == User.id)
                    .join(
                        TradingAccountOwner,
                        (TradingAccountOwner.api_key_id == ApiKey.id)
                        & (TradingAccountOwner.user_id == ApiKey.user_id),
                    )
                    .where(
                        ApiKey.id.in_(settings.key_ids),
                        ApiKey.is_active.is_(True),
                        TradingAccountOwner.worker == settings.worker,
                        TradingAccountOwner.state.in_({"assigned", "inactive"}),
                    )
                )
                candidates = result.all()
            for user, key in candidates:
                if settings.allows(key) and key.id not in controllers.get(user.id, {}):
                    await attach(user, key)
        except Exception:
            logger.exception(
                "Trading canary could not read or attach assigned accounts"
            )
