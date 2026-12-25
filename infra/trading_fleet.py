"""Coordinate the canary fleet without treating a VM as the owner of an account."""

import asyncio
import logging
from dataclasses import dataclass
from datetime import timedelta
from uuid import uuid4

from sqlalchemy import func, or_, select, text

from api.cloud_billing import calibrated_rates
from api.cloud_compute import (
    TRADING_RESERVATION_SECONDS,
    Limits,
    budget_settings,
    budget_usage,
    ceil_cost,
    hold_compute_lock,
    trading_costs,
)
from api.database import AsyncSessionLocal
from api.fleet_capacity import fleet_capacity_preview
from api.models import ApiKey, TradingAccountOwner, TradingFleetInstance
from bot_module.trading_ownership import now
from infra.trading_workers import TradingWorkerProvider, WorkerState

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class FleetLimits:
    max_workers: int
    strategies_per_host: int
    monthly_microusd: int
    rate_microusd_hour: int
    idle_grace_seconds: int = 900
    recover_terminated: bool = False
    launch_cooldown_seconds: int = 180
    accounts_per_host: int = 0
    streams_per_host: int = 0
    venues: frozenset[str] = frozenset({"binance_testnet"})
    mainnet_scope: str | None = None

    def __post_init__(self):
        if (
            not 1 <= self.max_workers <= 4
            or self.strategies_per_host < 1
            or self.monthly_microusd < 0
            or min(self.accounts_per_host, self.streams_per_host) < 0
            or min(
                self.idle_grace_seconds,
                self.rate_microusd_hour,
                self.launch_cooldown_seconds,
            )
            <= 0
        ):
            raise ValueError("Invalid trading fleet limits")


def fleet_cost(rows, at, limits):
    month_start = at.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    spent, held = trading_costs(rows, month_start, at)
    return {
        "spent_microusd": spent,
        "held_microusd": held,
        "available_microusd": max(0, limits.monthly_microusd - spent - held),
    }


async def fleet_tick(
    provider: TradingWorkerProvider,
    provider_config,
    samples,
    canary_keys,
    limits,
    *,
    sessions=AsyncSessionLocal,
):
    inventory = await asyncio.to_thread(provider.list_workers)
    observed = {}
    for worker in inventory:
        if worker.request_id in observed:
            raise ValueError("Multiple VM references have the same launch request ID")
        observed[worker.request_id] = worker
    launch = terminate = None
    termination_request = None
    at = now()
    async with sessions.begin() as db:
        if db.get_bind().dialect.name != "postgresql" or not await db.scalar(
            text(
                "SELECT pg_try_advisory_xact_lock(hashtext('depthsight:trading-fleet'))"
            )
        ):
            return {"status": "busy"}
        await hold_compute_lock(db)
        observed_rates = await calibrated_rates(db, at)
        worker_rate = max(limits.rate_microusd_hour, observed_rates.get("ec2", 0))
        model = TradingFleetInstance
        month_start = at.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        rows = (
            await db.scalars(
                select(model)
                .where(or_(model.closed_at.is_(None), model.closed_at >= month_start))
                .order_by(model.created_at)
                .with_for_update()
            )
        ).all()
        if any(
            row.provider_config != provider_config for row in rows if not row.closed_at
        ):
            return {
                "status": "another provider still owns active trading infrastructure"
            }
        positively_terminated = (
            {
                row.reference
                for row in rows
                if row.state == "closed"
                and row.reference
                and row.provider_config == provider_config
            }
            if limits.recover_terminated
            else set()
        )
        for row in rows:
            if row.provider_config != provider_config:
                continue
            worker = observed.get(row.request_id)
            if not worker:
                continue
            if row.reference and row.reference != worker.reference:
                raise ValueError("Provider reference changed for a journalled launch")
            if (
                limits.recover_terminated
                and row.reference == worker.reference
                and worker.state == WorkerState.TERMINATED
            ):
                positively_terminated.add(row.reference)
            if row.closed_at:
                continue
            row.reference = worker.reference
            if worker.state == WorkerState.TERMINATED:
                row.state, row.closed_at = "closed", at
            elif row.state == "launching":
                row.state = "attached"

        budget = fleet_cost(rows, at, limits)
        policy = await budget_settings(db, Limits.from_env())
        budget["available_microusd"] = max(
            0,
            min(
                budget["available_microusd"],
                policy["global_microusd"]
                - policy["infrastructure_microusd"]
                - policy["trading_reserve_microusd"]
                - budget["spent_microusd"]
                - budget["held_microusd"]
                - await budget_usage(db, at),
            ),
        )
        active = [row for row in rows if not row.closed_at]
        known_requests = {row.request_id for row in rows}
        untracked = sorted(
            worker.reference
            for worker in inventory
            if worker.request_id not in known_requests
            and worker.state != WorkerState.TERMINATED
        )
        if untracked:
            logger.error(
                "Untracked trading VMs require operator reconciliation: %s", untracked
            )
        accounts = TradingAccountOwner
        if limits.mainnet_scope:
            canary_keys = frozenset(
                await db.scalars(
                    select(ApiKey.id).where(
                        ApiKey.id.in_(canary_keys),
                        func.lower(func.trim(ApiKey.exchange)).in_(limits.venues),
                    )
                )
            )
            samples = [
                sample
                for sample in samples
                if isinstance(sample, dict)
                and sample.get("mainnet_fleet_scope") == limits.mainnet_scope
            ]
        if positively_terminated:
            fenced = (
                await db.scalars(
                    select(accounts)
                    .where(
                        accounts.api_key_id.in_(canary_keys),
                        or_(
                            accounts.worker.in_(positively_terminated),
                            accounts.requested_worker.in_(positively_terminated),
                        ),
                    )
                    .with_for_update()
                )
            ).all()
            for account in fenced:
                if account.worker in positively_terminated:
                    account.worker = "hub"
                    account.token = None
                    account.state = "assigned"
                account.requested_worker = None
                account.updated_at = at
        preview = fleet_capacity_preview(
            samples,
            at.timestamp(),
            limits.strategies_per_host,
            accounts_per_host=limits.accounts_per_host,
            streams_per_host=limits.streams_per_host,
        )
        by_worker = {sample["worker"]: sample for sample in samples}
        telemetry_ready = preview["state"] == "review" and "hub" in by_worker
        hub_pressure = (
            fleet_capacity_preview(
                [by_worker["hub"]],
                at.timestamp(),
                limits.strategies_per_host,
                accounts_per_host=limits.accounts_per_host,
                streams_per_host=limits.streams_per_host,
            )
            if telemetry_ready
            else {}
        )
        pressure = (
            telemetry_ready
            and max(
                preview.get("additional_hosts_estimate", 0),
                hub_pressure.get("additional_hosts_estimate", 0),
            )
            > 0
        )
        handoff = await db.scalar(
            select(accounts.api_key_id)
            .where(accounts.requested_worker.is_not(None))
            .limit(1)
        )
        for row in active:
            worker = observed.get(row.request_id)
            if not worker or worker.state not in {
                WorkerState.RUNNING,
                WorkerState.STOPPED,
            }:
                continue
            if row.created_at + timedelta(seconds=limits.idle_grace_seconds) > at:
                continue
            assignment = await db.scalar(
                select(accounts.api_key_id)
                .where(
                    or_(
                        accounts.worker == row.reference,
                        accounts.requested_worker == row.reference,
                    )
                )
                .limit(1)
            )
            if assignment:
                if (
                    not pressure
                    and telemetry_ready
                    and not handoff
                    and "hub" in by_worker
                    and (
                        by_worker.get(row.reference, {}).get("strategy_instances") == 0
                    )
                    and not by_worker.get(row.reference, {}).get(
                        "positions_under_management"
                    )
                ):
                    idle = await db.scalar(
                        select(accounts)
                        .where(
                            accounts.worker == row.reference,
                            accounts.api_key_id.in_(canary_keys),
                            accounts.state == "active",
                            accounts.requested_worker.is_(None),
                        )
                        .order_by(accounts.api_key_id)
                        .limit(1)
                        .with_for_update()
                    )
                    if idle:
                        idle.requested_worker = "hub"
                        handoff = idle.api_key_id
                continue
            if (
                not pressure
                or row.state == "terminating"
                or row.reference not in by_worker
            ) and (
                row.state != "terminating"
                or at - row.last_action_at >= timedelta(seconds=30)
            ):
                row.state = "terminating"
                row.last_action_at = at
                terminate = row.reference
                termination_request = row.request_id
                break

        if pressure and not handoff and not terminate and not untracked:
            target = next(
                (
                    row
                    for row in active
                    if row.state == "attached"
                    and row.reference in by_worker
                    and observed.get(row.request_id)
                    and observed[row.request_id].state == WorkerState.RUNNING
                    and by_worker[row.reference].get("strategy_instances", 0) == 0
                ),
                None,
            )
            source = await db.scalar(
                select(accounts)
                .join(
                    ApiKey,
                    (ApiKey.id == accounts.api_key_id)
                    & (ApiKey.user_id == accounts.user_id),
                )
                .where(
                    accounts.worker == "hub",
                    accounts.api_key_id.in_(canary_keys),
                    accounts.state == "active",
                    accounts.requested_worker.is_(None),
                    func.lower(func.trim(ApiKey.exchange)).in_(limits.venues),
                    ApiKey.is_active.is_(True),
                )
                .order_by(accounts.api_key_id)
                .limit(1)
                .with_for_update()
            )
            if target and source:
                source.requested_worker = target.reference
            elif source:
                pending = next(
                    (row for row in active if row.state == "launching"), None
                )
                if pending:
                    if (
                        pending.provider_config == provider_config
                        and pending.rate_microusd_hour >= worker_rate
                        and pending.attempts < 3
                        and at - pending.last_action_at >= timedelta(seconds=30)
                        and at - pending.created_at < timedelta(minutes=5)
                    ):
                        pending.attempts += 1
                        pending.last_action_at = at
                        launch = pending.request_id
                elif (
                    len(active) < limits.max_workers
                    and not any(
                        at - row.created_at
                        < timedelta(seconds=limits.launch_cooldown_seconds)
                        for row in rows
                    )
                    and not any(row.reference not in by_worker for row in active)
                    and budget["available_microusd"]
                    >= ceil_cost(worker_rate, TRADING_RESERVATION_SECONDS)
                ):
                    launch = uuid4().hex
                    db.add(
                        model(
                            request_id=launch,
                            provider_config=provider_config,
                            state="launching",
                            attempts=1,
                            rate_microusd_hour=worker_rate,
                            created_at=at,
                            last_action_at=at,
                        )
                    )

    if launch:
        # Unknown outcomes retain the original client token and reservation.
        worker = await asyncio.to_thread(provider.create, launch)
        async with sessions.begin() as db:
            row = await db.get(TradingFleetInstance, launch, with_for_update=True)
            if row and row.state == "launching" and worker.request_id == launch:
                row.reference, row.state = worker.reference, "attached"
    if terminate:
        await asyncio.to_thread(
            provider.terminate, terminate, request_id=termination_request
        )
    return {
        "status": "ready",
        "launch": launch,
        "terminate": terminate,
        "untracked_workers": untracked,
        "budget": budget,
    }
