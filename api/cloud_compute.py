"""Admission and durable state shared by short-lived cloud research workers."""

import json
import hashlib
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import func, or_, select, text, update

from api import models
from infra.history_pipeline import TASK_NAME as PIPELINE_TASK
from infra.pipeline_execution import (
    OPTIONS as PIPELINE_OPTIONS,
    PROFILE_CLASSES,
    read_spot_rate,
)

from infra import research_execution

QUEUED = "QUEUED"
LAUNCHING = "LAUNCHING"
ATTACHED = "ATTACHED"
CLOSED = "CLOSED"
MAX_LAUNCH_ATTEMPTS = 3
STARTUP_SECONDS = 120
STOP_ALLOWANCE_SECONDS = 90
MAX_CHILDREN = 20
TRADING_RESERVATION_SECONDS = 3600

# Provisioning classes are independent of plans. Rates are reservation inputs
# in microdollars per hour and are configured for the deployment's region.
RESOURCE_CLASSES = {
    "small": (1, 2048, 75_000, 300),
    "medium": (2, 8192, 200_000, 900),
    "large": (4, 16384, 400_000, 1800),
    "xlarge": (8, 32768, 800_000, 3600),
    **{f"p-{name}": shape for name, shape in PROFILE_CLASSES.items()},
}
WORKLOADS = {
    "run_portfolio_backtest_task": ("portfolio_backtest", "large"),
    "run_optimization_task": ("optimization", "large"),
    "run_genetic_search_task": ("genetic_search", "large"),
    "tasks.generate_dataset": ("generate_dataset", "large"),
    "tasks.train_model": ("train_model", "large"),
    "run_simulation_inspector_task": ("simulation_inspector", "medium"),
    "tasks.run_simulation": ("simulation", "large"),
    "tasks.run_autopilot": ("autopilot", "xlarge"),
    "tasks.run_ai_workflow": ("ai_workflow", "medium"),
    PIPELINE_TASK: ("data_pipeline", "xlarge"),
}


class ComputeUnavailable(Exception):
    def __init__(self, detail, status_code=429):
        super().__init__(detail)
        self.status_code = status_code


def uses_cloud_compute():
    mode = os.getenv("HUB_COMPUTE_MODE", "local").strip().lower()
    if mode not in {"local", "fargate"}:
        raise ComputeUnavailable("The compute executor configuration is invalid.", 503)
    return mode == "fargate"


def cloud_backtest_enabled(engine):
    return engine in {"vector", "kline"} and uses_cloud_compute()


def isolated_jobs_required():
    return (
        os.getenv("HUB_COMPUTE_REQUIRE_JOB_ISOLATION", "false").strip().lower()
        != "false"
    )


def utc_now():
    return datetime.now(timezone.utc)


def ceil_cost(rate, seconds):
    return (rate * seconds + 3599) // 3600


@dataclass(frozen=True)
class Limits:
    budget: int
    max_workers: int
    max_pending: int
    rate: int
    max_job_cost: int
    run_seconds: int
    queue_seconds: int
    max_vcpu: int
    max_memory_mib: int

    @classmethod
    def from_env(cls):
        settings = (
            ("MONTHLY_MICROUSD", 0, 0, 1_000_000_000),
            ("MAX_WORKERS", 1, 1, 4),
            ("MAX_PENDING", 20, 1, 100),
            ("RATE_MICROUSD_HOUR", 75_000, 1, 10_000_000),
            ("MAX_JOB_MICROUSD", 1_000_000, 1, 10_000_000),
            ("RUN_SECONDS", 300, 30, 14400),
            ("QUEUE_SECONDS", 3600, 30, 86400),
            ("MAX_VCPU", 8, 1, 32),
            ("MAX_MEMORY_MIB", 32768, 2048, 131072),
        )
        return cls(*(read_limit(*setting) for setting in settings))


def read_limit(name, fallback, minimum, maximum, *, prefix="HUB_COMPUTE_"):
    try:
        value = int(os.getenv(f"{prefix}{name}", str(fallback)))
    except ValueError:
        value = -1
    if not minimum <= value <= maximum:
        raise ComputeUnavailable(f"Invalid compute limit: {name}.", 503)
    return value


def cloud_budget():
    return tuple(
        read_limit(name, default, 0, 1_000_000_000, prefix="HUB_CLOUD_")
        for name, default in (
            ("MONTHLY_MICROUSD", 10_000_000),
            ("INFRASTRUCTURE_MICROUSD", 0),
            ("TRADING_OBLIGATION_MICROUSD", 0),
        )
    )


async def budget_settings(db, limits):
    global_cap, infrastructure, reserve_floor = cloud_budget()
    policy = await db.get(models.CloudBudgetPolicy, 1)
    return {
        "revision": policy.revision if policy else 0,
        "global_microusd": min(global_cap, policy.global_microusd)
        if policy
        else global_cap,
        "research_microusd": min(limits.budget, policy.research_microusd)
        if policy
        else limits.budget,
        "trading_reserve_microusd": max(reserve_floor, policy.trading_reserve_microusd)
        if policy
        else reserve_floor,
        "global_ceiling_microusd": global_cap,
        "research_ceiling_microusd": limits.budget,
        "trading_reserve_floor_microusd": reserve_floor,
        "infrastructure_microusd": infrastructure,
    }


async def change_budget_settings(db, values, user_id):
    if not uses_cloud_compute():
        raise ComputeUnavailable("Budget controls require cloud compute mode.", 409)
    await hold_compute_lock(db)
    current = await budget_settings(db, Limits.from_env())
    if values["revision"] != current["revision"]:
        raise ComputeUnavailable("The budget changed. Reload before saving.", 409)
    if (
        values["global_microusd"] > current["global_ceiling_microusd"]
        or values["research_microusd"] > current["research_ceiling_microusd"]
        or values["trading_reserve_microusd"]
        < current["trading_reserve_floor_microusd"]
    ):
        raise ComputeUnavailable("The values exceed the deployment budget limits.", 422)
    await db.merge(
        models.CloudBudgetPolicy(
            id=1,
            revision=current["revision"] + 1,
            updated_by_user_id=user_id,
            updated_at=utc_now(),
            **{key: value for key, value in values.items() if key != "revision"},
        )
    )
    await db.flush()
    return await budget_settings(db, Limits.from_env())


async def trading_budget_usage(db, now):
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    instance = models.TradingFleetInstance
    rows = (
        await db.scalars(
            select(instance).where(
                or_(instance.closed_at.is_(None), instance.closed_at >= month_start),
            )
        )
    ).all()
    return trading_costs(rows, month_start, now)


def trading_costs(rows, month_start, now):
    spent = held = 0
    for row in rows:
        created_at = row.created_at.replace(
            tzinfo=row.created_at.tzinfo or timezone.utc
        )
        stopped_at = row.closed_at or now
        stopped_at = stopped_at.replace(tzinfo=stopped_at.tzinfo or timezone.utc)
        seconds = max(
            0,
            int((stopped_at - max(month_start, created_at)).total_seconds()),
        )
        spent += ceil_cost(row.rate_microusd_hour, seconds)
        if not row.closed_at:
            held += ceil_cost(row.rate_microusd_hour, TRADING_RESERVATION_SECONDS)
    return spent, held


async def research_budget(db, now, limits):
    budget = await budget_settings(db, limits)
    spent, held = await trading_budget_usage(db, now)
    available = (
        budget["global_microusd"]
        - budget["infrastructure_microusd"]
        - budget["trading_reserve_microusd"]
        - spent
        - held
    )
    return max(0, min(budget["research_microusd"], available))


def rate_and_timeout(resource_class, limits, calibrated=None, *, pipeline=None):
    vcpu, memory_mib, rate, timeout = RESOURCE_CLASSES[resource_class]
    if resource_class == "small":
        rate, timeout = limits.rate, limits.run_seconds
    else:
        prefix = resource_class.replace("p-", "PIPELINE_").upper()
        rate = read_limit(f"{prefix}_RATE_MICROUSD_HOUR", rate, 1, 10_000_000)
        timeout = read_limit(f"{prefix}_RUN_SECONDS", timeout, 30, 14400)
    if calibrated and {"fargate_cpu", "fargate_memory"} <= calibrated.keys():
        memory_rate = (memory_mib * calibrated["fargate_memory"] + 1023) // 1024
        rate = max(rate, vcpu * calibrated["fargate_cpu"] + memory_rate)
    if pipeline:
        if pipeline["capacity"] != "ON_DEMAND":
            try:
                spot_rate = read_spot_rate(utc_now(), (vcpu, memory_mib))
            except ValueError as exc:
                raise ComputeUnavailable(str(exc), 503) from exc
            if spot_rate > pipeline["spot_rate"]:
                raise ComputeUnavailable(
                    "The Spot rate increased after admission. Resubmit the job.", 503
                )
            spot_rate = pipeline["spot_rate"]
            rate = (
                spot_rate
                if pipeline["capacity"] == "SPOT_ONLY"
                else max(rate, spot_rate)
            )
        rate += (pipeline["disk_gib"] - 20) * pipeline["disk_rate"]
        rate += 5_000 if pipeline["public_ip"] else 0
        timeout = pipeline["timeout_seconds"]
    return rate, timeout


def class_for_backtest(params, engine):
    start, end = (
        datetime.fromisoformat(params[key].replace("Z", "+00:00"))
        for key in ("start_date", "end_date")
    )
    start = start.replace(tzinfo=start.tzinfo or timezone.utc)
    end = end.replace(tzinfo=end.tzinfo or timezone.utc)
    days = (end - start).total_seconds() / 86400
    if days <= 0:
        raise ValueError("The backtest date range is empty")
    work = days * len(params["symbol"].split(","))
    if work > 180 or (
        engine == "kline" and (params.get("l2_storage_path") or work > 60)
    ):
        return "xlarge"
    if engine == "kline" or work > 31:
        return "large"
    return "small"


async def hold_compute_lock(db):
    # Serialize admission and reservations across all API/scheduler replicas.
    if db.get_bind().dialect.name != "postgresql":
        raise ComputeUnavailable("Cloud compute requires PostgreSQL.", 503)
    acquired = await db.scalar(
        text("SELECT pg_try_advisory_xact_lock(hashtext('depthsight:cloud-compute'))")
    )
    if not acquired:
        raise ComputeUnavailable("The compute queue is busy. Please retry.", 503)


def validate_backtest_request(params, engine):
    try:
        if not params["symbol"].strip():
            raise ValueError
        return class_for_backtest(params, engine)
    except (KeyError, TypeError, ValueError):
        raise ComputeUnavailable(
            "Specify symbols and a valid backtest date range.", 422
        ) from None


async def compute_costs(db, now):
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    job = models.CloudComputeJob
    reserved = await db.scalar(
        select(func.coalesce(func.sum(job.reserved_microusd), 0)).where(
            job.state != CLOSED
        )
    )
    closed = await db.execute(
        select(job.spent_microusd, job.observed_seconds, job.stopped_at).where(
            job.stopped_at >= month_start, job.spent_microusd > 0
        )
    )
    spent = sum(
        cost_after(cost, seconds, stopped, month_start)
        for cost, seconds, stopped in closed
    )
    return spent, reserved


def cost_after(total, seconds, stopped_at, boundary):
    if not seconds:
        return total
    stopped_at = stopped_at.replace(tzinfo=stopped_at.tzinfo or timezone.utc)
    current = max(0, min(seconds, int((stopped_at - boundary).total_seconds())))
    # Keep the rounding remainder with the month in which execution stopped.
    return total - total * (seconds - current) // seconds


async def budget_usage(db, now):
    return sum(await compute_costs(db, now))


async def reserve_job(
    db,
    user_id,
    params,
    priority,
    *,
    task_type,
    resource_class,
    task_name=None,
    parent_task_id=None,
):
    params = {
        key: value for key, value in params.items() if key != research_execution.OPTIONS
    }
    workload = research_execution.workload_for(task_name, params)
    if task_name == PIPELINE_TASK:
        isolated = params.get(PIPELINE_OPTIONS, {}).get("isolated")
    else:
        isolated = research_execution.accepted(workload, user_id)
    if isolated_jobs_required() and not isolated:
        raise ComputeUnavailable(
            "This cloud workload is awaiting job isolation approval.", 503
        )

    from api import crud
    from api.cloud_billing import calibrated_rates

    max_request_mib = 12 if task_type == "ai_workflow" else 2
    if len(json.dumps(params).encode()) > max_request_mib * 1024 * 1024:
        raise ComputeUnavailable(
            f"The cloud job request exceeds {max_request_mib} MiB.", 422
        )
    limits = Limits.from_env()
    cpu, memory, _, _ = RESOURCE_CLASSES[resource_class]
    if cpu > limits.max_vcpu or memory > limits.max_memory_mib:
        raise ComputeUnavailable(
            "The job exceeds the configured cloud resource capacity."
        )
    now = utc_now()
    rate, runtime = rate_and_timeout(
        resource_class,
        limits,
        await calibrated_rates(db, now),
        pipeline=params.get(PIPELINE_OPTIONS) if task_name == PIPELINE_TASK else None,
    )
    reservation = ceil_cost(rate, STARTUP_SECONDS + runtime + STOP_ALLOWANCE_SECONDS)
    job = models.CloudComputeJob
    pending = await db.scalar(
        select(func.count()).select_from(job).where(job.state == QUEUED)
    )
    if pending >= limits.max_pending:
        raise ComputeUnavailable("The cloud compute queue is full.")
    if task_name == PIPELINE_TASK and await db.scalar(
        select(job.task_id)
        .where(job.task_name == PIPELINE_TASK, job.state != CLOSED)
        .limit(1)
    ):
        raise ComputeUnavailable("A cloud history job is already active.", 409)
    if parent_task_id:
        parent = await db.get(job, parent_task_id)
        if (
            not parent
            or parent.user_id != user_id
            or parent.parent_task_id
            or parent.cancel_requested
            or parent.state not in {ATTACHED, LAUNCHING}
        ):
            raise ComputeUnavailable("The parent job cannot start more cloud work.")
        children = await db.scalar(
            select(func.count())
            .select_from(job)
            .where(job.parent_task_id == parent_task_id)
        )
        if children >= MAX_CHILDREN:
            raise ComputeUnavailable("The cloud job reached its child-task limit.")
    if reservation > limits.max_job_cost or not limits.budget:
        raise ComputeUnavailable("The job exceeds the available compute budget.")
    if await budget_usage(db, now) + reservation > await research_budget(
        db, now, limits
    ):
        raise ComputeUnavailable("Cloud compute has reached the monthly budget.")
    task_id = uuid4().hex
    public_params = (
        {"operation": params["operation"]} if task_type == "ai_workflow" else params
    )
    if task_name == PIPELINE_TASK:
        public_params = {
            key: value for key, value in params.items() if key != PIPELINE_OPTIONS
        }
    await crud.create_task(db, user_id, task_id, task_type, public_params)
    db.add(
        job(
            task_id=task_id,
            user_id=user_id,
            state=QUEUED,
            request=(
                {
                    **params,
                    research_execution.OPTIONS: {"version": 1, "workload": workload},
                }
                if isolated and task_name != PIPELINE_TASK
                else params
            ),
            task_name=task_name,
            resource_class=resource_class,
            parent_task_id=parent_task_id,
            priority=priority,
            created_at=now,
            queue_until=now + timedelta(seconds=limits.queue_seconds),
            reserved_microusd=reservation,
            rate_microusd_hour=rate,
            execution_seconds=runtime,
        )
    )
    return task_id


async def reserve_backtest(
    db, user_id, params, priority, *, engine, parent_task_id=None
):
    params = {
        **params,
        "params": {**(params.get("params") or {}), "backtest_engine": engine},
    }
    return await reserve_job(
        db,
        user_id,
        params,
        priority,
        task_type="backtest",
        resource_class=validate_backtest_request(params, engine),
        parent_task_id=parent_task_id,
    )


async def submit_workload(
    db,
    user,
    redis_client,
    name,
    params,
    priority,
    *,
    quota_feature=None,
    commit=True,
    idempotency_key=None,
):
    from api.dependencies import (
        check_concurrent_task_limit,
        check_usage_quota,
        increment_usage_quota,
    )

    feature, resource_class = WORKLOADS[name]
    concurrency_feature = {
        "portfolio_backtest": "run_portfolio_backtest",
        "optimization": "run_optimization",
        "genetic_search": "run_genetic_search",
    }.get(feature, feature)
    await hold_compute_lock(db)
    key, fingerprint, previous = await request_replay(
        db, user.id, name, params, idempotency_key
    )
    if previous:
        if commit:
            await db.commit()
        return previous
    await check_concurrent_task_limit(concurrency_feature)(user, redis_client, db)
    if quota_feature:
        await check_usage_quota(quota_feature)(user, redis_client)
    task_id = await reserve_job(
        db,
        user.id,
        params,
        priority,
        task_type=feature,
        resource_class=resource_class,
        task_name=name,
    )
    if quota_feature:
        await increment_usage_quota(user.id, quota_feature, redis_client)
    if key:
        db.add(
            models.SystemSetting(
                key=key, value={"task_id": task_id, "fingerprint": fingerprint}
            )
        )
    if commit:
        await db.commit()
    return task_id


async def request_replay(db, user_id, operation, params, supplied):
    if supplied is None:
        return None, None, None
    if not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", supplied):
        raise ComputeUnavailable("Invalid Idempotency-Key.", 422)
    encoded = json.dumps([user_id, operation, supplied], separators=(",", ":")).encode()
    key = "compute_request:" + hashlib.sha256(encoded).hexdigest()
    fingerprint = hashlib.sha256(
        json.dumps(params, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    receipt = await db.get(models.SystemSetting, key)
    if receipt and receipt.value["fingerprint"] != fingerprint:
        raise ComputeUnavailable("Idempotency-Key belongs to a different request.", 409)
    return key, fingerprint, receipt.value["task_id"] if receipt else None


async def submit_backtest(
    db, user, redis_client, params, priority, *, engine, idempotency_key=None
):
    from api.dependencies import (
        check_concurrent_task_limit,
        check_usage_quota,
        increment_usage_quota,
    )

    if db is None or redis_client is None:
        raise ComputeUnavailable(
            "Cloud backtest admission is temporarily unavailable.", 503
        )
    quota_feature = f"run_{engine}_backtest"
    try:
        await hold_compute_lock(db)
        key, fingerprint, previous = await request_replay(
            db, user.id, quota_feature, params, idempotency_key
        )
        if previous:
            await db.commit()
            return previous
        await check_concurrent_task_limit("run_backtest")(user, redis_client, db)
        await check_usage_quota(quota_feature)(user, redis_client)
        task_id = await reserve_backtest(db, user.id, params, priority, engine=engine)
        await increment_usage_quota(user.id, quota_feature, redis_client)
        if key:
            db.add(
                models.SystemSetting(
                    key=key, value={"task_id": task_id, "fingerprint": fingerprint}
                )
            )
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    return task_id


async def claim_execution(db, task_id, execution_ref=None):
    now = utc_now()
    job = models.CloudComputeJob
    claim = update(job).where(
        job.task_id == task_id,
        job.state.in_((LAUNCHING, ATTACHED)),
        job.claimed_at.is_(None),
        job.cancel_requested.is_(False),
        job.deadline > now,
    )
    if execution_ref:
        claim = claim.where(
            or_(job.execution_ref.is_(None), job.execution_ref == execution_ref)
        )
        claim = claim.values(execution_ref=execution_ref, state=ATTACHED)
    result = await db.execute(
        claim.values(claimed_at=now, heartbeat_at=now).returning(job)
    )
    return result.scalar_one_or_none()


def active_job_filter(job):
    return or_(job.state == LAUNCHING, job.state == ATTACHED)
