"""Durable admission, dispatch, and reconciliation of finite compute jobs."""

import asyncio
import logging
from datetime import timedelta, timezone
from time import monotonic

from sqlalchemy import select, update

from api import models
from api.cloud_billing import calibrated_rates
from api.cloud_compute import (
    ATTACHED,
    CLOSED,
    LAUNCHING,
    MAX_LAUNCH_ATTEMPTS,
    QUEUED,
    RESOURCE_CLASSES,
    STARTUP_SECONDS,
    ComputeUnavailable,
    Limits,
    active_job_filter,
    budget_usage,
    ceil_cost,
    hold_compute_lock,
    isolated_jobs_required,
    rate_and_timeout,
    research_budget,
    utc_now,
)
from api.database import AsyncSessionLocal
from infra.cloud_execution import ComputeProvider, ComputeRequest, Execution
from infra.pipeline_execution import OPTIONS as PIPELINE_OPTIONS
from infra.history_pipeline import TASK_NAME as PIPELINE_TASK
from infra import research_execution

logger = logging.getLogger(__name__)


def as_utc(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


async def close_job(db, job, message, *, execution: Execution | None = None):
    now = utc_now()
    task = await db.scalar(
        select(models.Task)
        .where(
            models.Task.task_id == job.task_id,
            models.Task.user_id == job.user_id,
        )
        .with_for_update()
    )
    if task and task.status not in (
        "SUCCESS",
        "COMPLETED",
        "FAILURE",
        "FAILED",
        "REVOKED",
    ):
        task.status = "REVOKED" if job.cancel_requested else "FAILED"
        task.error_message = message
        task.completed_at = now
        run = models.BacktestRun
        await db.execute(
            update(run)
            .where(
                run.task_id == job.task_id,
                run.user_id == job.user_id,
                run.status.in_(("PENDING", "RUNNING")),
            )
            .values(status="FAILED", error_message=message, completed_at=now)
        )
    domain_runs = {
        "run_genetic_search_task": models.GeneticRun,
        "tasks.generate_dataset": models.DatasetRun,
        "tasks.train_model": models.TrainingRun,
    }
    if run_model := domain_runs.get(job.task_name):
        await db.execute(
            update(run_model)
            .where(
                run_model.celery_task_id == job.task_id,
                run_model.user_id == job.user_id,
                run_model.status.in_(("PENDING", "QUEUED", "RUNNING")),
            )
            .values(status="FAILED", error_message=message, completed_at=now)
        )
    if job.cancel_requested:
        if task and (task.results or {}).get("publication") == "pending":
            task.results = {**task.results, "publication": "cancelled"}
        await db.execute(
            update(models.CloudComputeJob)
            .where(
                models.CloudComputeJob.parent_task_id == job.task_id,
                models.CloudComputeJob.user_id == job.user_id,
                models.CloudComputeJob.state != CLOSED,
            )
            .values(cancel_requested=True)
        )
    if execution is not None:
        rate = job.rate_microusd_hour
        options = pipeline_options(job)
        if options.get("capacity") == "SPOT_PREFERRED" and not (
            job.launch_config or {}
        ).get("spotFallback"):
            rate = (
                options["spot_rate"] + (options["disk_gib"] - 20) * options["disk_rate"]
            )
            rate += 5_000 if options["public_ip"] else 0
        job.observed_seconds = execution.billable_seconds
        job.spent_microusd = (
            ceil_cost(rate, execution.billable_seconds)
            if execution.billable_seconds is not None
            else job.reserved_microusd
        )
    job.state = CLOSED
    job.stopped_at = (
        min(as_utc(execution.stopped_at), now)
        if execution and execution.stopped_at
        else now
    )


def request_for(job):
    cpu, memory, _, _ = RESOURCE_CLASSES[job.resource_class or "small"]
    options = pipeline_options(job)
    capacity = options.get("capacity", "ON_DEMAND")
    if (job.launch_config or {}).get("spotFallback"):
        capacity = "ON_DEMAND"
    research = research_execution.OPTIONS in (job.request or {})
    return ComputeRequest(
        job.task_id,
        cpu,
        memory,
        job.execution_seconds,
        disk_gib=options.get("disk_gib", 20),
        capacity=capacity,
        isolated_pipeline=options.get("isolated", False),
        ai_worker=job.task_name == "tasks.run_ai_workflow" and not research,
        isolated_research=research,
    )


def pipeline_options(job):
    return (
        (job.request or {}).get(PIPELINE_OPTIONS, {})
        if job.task_name == PIPELINE_TASK
        else {}
    )


async def reconcile_job(db, job, provider: ComputeProvider, now, *, allow_launch=True):
    config = job.launch_config
    deadline = as_utc(job.deadline)
    startup_until = deadline - timedelta(seconds=job.execution_seconds)
    should_stop = (
        job.cancel_requested
        or deadline <= now
        or (not job.claimed_at and startup_until <= now)
        or (
            job.heartbeat_at and as_utc(job.heartbeat_at) <= now - timedelta(seconds=90)
        )
    )
    if not job.execution_ref:
        if not job.attempts:
            if should_stop or not allow_launch:
                await close_job(db, job, "Cloud workload was stopped before launch.")
            return
        refs = await provider.find(config, job.task_id)
        if not refs:
            # Missing is inconclusive. Preserve the reservation until the
            # provider positively identifies a stopped execution.
            if should_stop or not allow_launch or job.attempts >= MAX_LAUNCH_ATTEMPTS:
                if stopped := await provider.find_stopped(config, job.task_id):
                    job.execution_ref = stopped.ref
                    await close_job(
                        db,
                        job,
                        "Cloud workload stopped before producing a result.",
                        execution=stopped,
                    )
                else:
                    logger.error(
                        "Cloud workload %s holds a reservation pending operator/provider evidence",
                        job.task_id,
                    )
            return
        if len(refs) > 1:
            for ref in refs:
                await provider.cancel(
                    config, ref, "Multiple executions for one DepthSight task"
                )
            logger.error("Cloud workload %s has multiple executions", job.task_id)
            return
        job.execution_ref = refs[0]
        job.state = ATTACHED
    execution = await provider.inspect(config, job.execution_ref)
    if execution and execution.stopped:
        await close_job(
            db,
            job,
            "Fargate Spot interrupted this job. Submit it again after reviewing its candidates."
            if execution.interrupted
            else "Cloud workload stopped before producing a result.",
            execution=execution,
        )
    elif should_stop and (not execution or not execution.stopping):
        await provider.cancel(
            config, job.execution_ref, "DepthSight job deadline or cancellation"
        )


async def launch_reserved(job, provider: ComputeProvider):
    if utc_now() >= as_utc(job.deadline) - timedelta(seconds=job.execution_seconds):
        return
    try:
        result = await provider.launch(job.launch_config, request_for(job))
    except Exception as exc:
        logger.warning(
            "Execution launch for %s is uncertain (%s)", job.task_id, type(exc).__name__
        )
        return

    async with AsyncSessionLocal() as db:
        current = await db.scalar(
            select(models.CloudComputeJob)
            .where(models.CloudComputeJob.task_id == job.task_id)
            .with_for_update()
        )
        if not current or current.state != LAUNCHING or current.execution_ref:
            return
        if result.execution_ref:
            current.execution_ref = result.execution_ref
            current.state = ATTACHED
        elif current.attempts == job.attempts == 1 and result.rejected:
            if (
                result.spot_unavailable
                and request_for(current).capacity == "SPOT_PREFERRED"
            ):
                # ECS explicitly rejected the original call without creating a task.
                # Clear the rejected phase so timing, cancellation and admission are rechecked.
                current.launch_config = {**current.launch_config, "spotFallback": True}
                current.attempts = 0
                current.deadline = utc_now() + timedelta(
                    seconds=STARTUP_SECONDS + current.execution_seconds
                )
            else:
                await close_job(
                    db,
                    current,
                    "Fargate Spot capacity is unavailable."
                    if result.spot_unavailable
                    else "Cloud workload capacity is unavailable.",
                )
        await db.commit()


async def dispatch_tick(settings, provider: ComputeProvider):
    job_model = models.CloudComputeJob
    try:
        limits = Limits.from_env()
    except ComputeUnavailable as exc:
        logger.warning("New cloud launches disabled: %s", exc)
        limits = None
    launches = []
    async with AsyncSessionLocal() as db:
        now = utc_now()
        rates = await calibrated_rates(db, now)
        within_budget = (
            settings is not None
            and limits is not None
            and limits.budget > 0
            and await budget_usage(db, now) <= await research_budget(db, now, limits)
        )
        active = (
            await db.scalars(select(job_model).where(active_job_filter(job_model)))
        ).all()

        def allow_by_budget(job):
            if not within_budget or job.reserved_microusd > limits.max_job_cost:
                return False
            try:
                options = pipeline_options(job)
                scoped = research_execution.OPTIONS in (job.request or {})
                if scoped and not research_execution.admitted(job):
                    return False
                if isolated_jobs_required() and not (scoped or options.get("isolated")):
                    return False
                if (
                    scoped
                    and settings.get("provider", "aws") == "aws"
                    and not settings.get("researchDefinition")
                ):
                    return False
                if job.task_name == PIPELINE_TASK:
                    version = job.request.get("source_version") or job.request.get(
                        "base_version"
                    )
                    if version and settings.get("historyVersion") != version:
                        return False
                if options and "networkConfiguration" in settings:
                    public_ip = (
                        settings["networkConfiguration"]["awsvpcConfiguration"][
                            "assignPublicIp"
                        ]
                        == "ENABLED"
                    )
                    if public_ip != options["public_ip"]:
                        return False
                if (
                    options.get("isolated")
                    and settings.get("provider", "aws") == "aws"
                    and not settings.get("pipelineDefinition")
                ):
                    return False
                if (
                    not scoped
                    and job.task_name == "tasks.run_ai_workflow"
                    and settings.get("provider", "aws") == "aws"
                    and not settings.get("aiDefinition")
                ):
                    return False
                required_rate, _ = rate_and_timeout(
                    job.resource_class or "small",
                    limits,
                    rates,
                    pipeline=options,
                )
            except ComputeUnavailable:
                return False
            return job.rate_microusd_hour >= required_rate

        ids = [job.task_id for job in active]

    for task_id in ids:
        # External evidence cannot serialize the entire cloud budget. Lock only
        # this job so a concurrent dispatcher will skip it and won't duplicate a retry.
        async with AsyncSessionLocal() as db:
            job = await db.scalar(
                select(job_model)
                .where(job_model.task_id == task_id, active_job_filter(job_model))
                .with_for_update(skip_locked=True)
            )
            if job is None:
                continue
            # Legacy persisted launch configurations belong to AWS. A new
            # provider must never reinterpret an old active execution.
            if (job.launch_config or {}).get("provider", "aws") != provider.name:
                continue
            allow_launch = allow_by_budget(job)
            try:
                await reconcile_job(
                    db,
                    job,
                    provider,
                    now,
                    allow_launch=allow_launch,
                )
                await db.commit()
            except Exception as exc:
                logger.warning(
                    "Provider result for job %s is uncertain (%s)",
                    job.task_id,
                    type(exc).__name__,
                )

    async with AsyncSessionLocal() as db:
        await hold_compute_lock(db)
        now = utc_now()
        rates = await calibrated_rates(db, now)
        within_budget = (
            settings is not None
            and limits is not None
            and limits.budget > 0
            and await budget_usage(db, now) <= await research_budget(db, now, limits)
        )
        active = (
            await db.scalars(select(job_model).where(active_job_filter(job_model)))
        ).all()
        for job in active:
            if (
                job.state != LAUNCHING
                or (job.launch_config or {}).get("provider", "aws") != provider.name
                or job.attempts >= MAX_LAUNCH_ATTEMPTS
                or job.cancel_requested
                or not allow_by_budget(job)
                or now
                >= as_utc(job.deadline) - timedelta(seconds=job.execution_seconds)
            ):
                continue
            candidate = await db.scalar(
                select(job_model)
                .where(
                    job_model.task_id == job.task_id,
                    job_model.state == LAUNCHING,
                    job_model.attempts == job.attempts,
                    job_model.cancel_requested.is_(False),
                    job_model.execution_ref.is_(None),
                )
                .with_for_update(skip_locked=True)
            )
            if candidate is not None:
                candidate.attempts += 1
                launches.append(candidate)

        max_workers = limits.max_workers if limits else 0
        running_classes = [
            RESOURCE_CLASSES[job.resource_class or "small"]
            for job in active
            if job.state != CLOSED
        ]
        slots = max(0, max_workers - len(running_classes))
        cpu_available = (
            limits.max_vcpu - sum(shape[0] for shape in running_classes)
            if limits
            else 0
        )
        memory_available = (
            limits.max_memory_mib - sum(shape[1] for shape in running_classes)
            if limits
            else 0
        )
        queued = (
            await db.scalars(
                select(job_model)
                .where(job_model.state == QUEUED)
                .order_by(job_model.priority, job_model.created_at)
            )
        ).all()
        for job in queued:
            cpu, memory, _, _ = RESOURCE_CLASSES[job.resource_class or "small"]
            if job.cancel_requested or as_utc(job.queue_until) <= now:
                await close_job(
                    db, job, "Cloud workload was cancelled or expired in the queue."
                )
            elif (
                slots
                and cpu <= cpu_available
                and memory <= memory_available
                and allow_by_budget(job)
            ):
                slots -= 1
                cpu_available -= cpu
                memory_available -= memory
                job.state = LAUNCHING
                job.deadline = now + timedelta(
                    seconds=STARTUP_SECONDS + job.execution_seconds
                )
                job.launch_config = settings
        # Intent and original launch parameters must survive a crash before the provider call.
        await db.commit()
    for job in launches:
        await launch_reserved(job, provider)
    return any(job.state != CLOSED for job in (*active, *queued))


async def sweep_orphan_tasks(settings, provider: ComputeProvider):
    async for task_id, ref in provider.owned_executions(settings):
        async with AsyncSessionLocal() as db:
            job = await db.get(models.CloudComputeJob, task_id)
        if job is None or job.state == CLOSED:
            await provider.cancel(
                settings, ref, "No active DepthSight job owns this container"
            )


async def _dispatch_loop(settings, provider, *, active_version=None):
    next_sweep = 0
    while True:
        delay_seconds = 3
        try:
            current = settings
            if settings and active_version:
                try:
                    version = await asyncio.to_thread(active_version)
                    current = {**settings, "historyVersion": version}
                except Exception as exc:
                    logger.warning(
                        "New launches await the history catalogue (%s)",
                        type(exc).__name__,
                    )
                    current = None
            if not await dispatch_tick(current, provider):
                delay_seconds = 12
            if settings and monotonic() >= next_sweep:
                next_sweep = monotonic() + 60
                await sweep_orphan_tasks(settings, provider)
        except ComputeUnavailable as exc:
            logger.warning("Compute dispatcher paused: %s", exc)
        except Exception:
            logger.exception("Cloud compute reconciliation failed")
        await asyncio.sleep(delay_seconds)


async def run_dispatcher(settings, provider: ComputeProvider):
    import os

    if os.getenv("HUB_HISTORY_AUTO_PUBLISH") != "true":
        await _dispatch_loop(settings, provider)
        return
    from infra.history_layout import active_history_version
    from infra.history_maintenance import run_history_maintenance

    async with asyncio.TaskGroup() as group:
        group.create_task(run_history_maintenance())
        group.create_task(
            _dispatch_loop(settings, provider, active_version=active_history_version)
        )
