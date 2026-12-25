import os
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api import ai_workflows, models, schemas
from api.cloud_compute import LAUNCHING, Limits, research_budget, reserve_job, utc_now
from infra import compute_worker


@pytest.mark.asyncio
async def test_local_strategy_generation_needs_no_cloud_or_redis(monkeypatch):
    monkeypatch.delenv("HUB_COMPUTE_MODE", raising=False)
    get_redis = AsyncMock(side_effect=AssertionError("No Redis dependency here"))
    monkeypatch.setattr(ai_workflows, "get_redis_client", get_redis)
    result = await ai_workflows.schedule_ai_workflow(
        MagicMock(),
        MagicMock(),
        None,
        "generate",
        schemas.GenerateStrategyRequest(text_prompt="test"),
    )
    assert result is None
    get_redis.assert_not_called()


@pytest.mark.asyncio
async def test_cloud_memory_maintenance_deduplicates_and_rolls_back_on_cancel(
    monkeypatch,
):
    dsn = os.getenv("HUB_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Requires disposable PostgreSQL")
    engine = create_async_engine(dsn)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setenv("HUB_COMPUTE_MODE", "fargate")
    monkeypatch.setenv("HUB_COMPUTE_MONTHLY_MICROUSD", "5000000")
    monkeypatch.setattr(ai_workflows, "AsyncSessionLocal", sessions)
    monkeypatch.setattr(ai_workflows, "load_worker_settings", AsyncMock())
    name = uuid4().hex
    try:
        async with sessions.begin() as db:
            user = models.User(
                username=name,
                email=f"{name}@example.test",
                hashed_password="fake",
                is_active=True,
            )
            db.add(user)
            await db.flush()
            sources = [
                models.AgentMemory(
                    user_id=user.id,
                    memory_type="strategy_insight",
                    content=f"fixture {index}",
                    strategy_type="breakout",
                )
                for index in range(3)
            ]
            db.add_all(sources)
            await db.flush()
            user_id, source_id = user.id, sources[0].id
        task_id = await ai_workflows.schedule_memory_maintenance(
            user_id, source_id, "breakout"
        )
        assert (
            await ai_workflows.schedule_memory_maintenance(
                user_id, source_id, "breakout"
            )
            == "already_scheduled"
        )
        async with sessions.begin() as db:
            job = await db.get(models.CloudComputeJob, task_id)
            job.state, job.deadline = LAUNCHING, utc_now() + timedelta(minutes=5)
            params = job.request

        async def synthesize(user_id, strategy_type, *, transaction):
            transaction.add(
                models.AgentMemory(
                    user_id=user_id,
                    strategy_type=strategy_type,
                    memory_type="rule",
                    content="fixture rule",
                )
            )
            async with sessions.begin() as db:
                (await db.get(models.CloudComputeJob, task_id)).cancel_requested = True

        monkeypatch.setattr("api.agent_autopilot.run_rule_synthesis", synthesize)
        with pytest.raises(ValueError, match="stopped"):
            await ai_workflows.run_workflow(task_id, params, user_id)
        async with sessions() as db:
            assert not await db.scalar(
                select(models.AgentMemory).where(
                    models.AgentMemory.user_id == user_id,
                    models.AgentMemory.memory_type == "rule",
                )
            )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_cloud_chat_writes_messages_and_result_once_after_redelivery(
    monkeypatch, cancel
):
    dsn = os.getenv("HUB_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Requires disposable PostgreSQL")
    engine = create_async_engine(dsn)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setenv("HUB_COMPUTE_MONTHLY_MICROUSD", "5000000")
    monkeypatch.delenv("CLOUD_ARTIFACT_BUCKET", raising=False)
    monkeypatch.setattr(ai_workflows, "AsyncSessionLocal", sessions)
    monkeypatch.setattr(compute_worker, "AsyncSessionLocal", sessions)
    monkeypatch.setattr(ai_workflows, "load_worker_settings", AsyncMock())
    monkeypatch.setattr(
        ai_workflows, "get_redis_client", AsyncMock(return_value=AsyncMock())
    )
    monkeypatch.setattr(
        ai_workflows.plans_config,
        "get_plan",
        lambda plan: {"permissions": ["use_ai_assistant"]},
    )
    name = uuid4().hex

    async def reply(*, user, quota_db, **_):
        await quota_db.commit()
        async with sessions() as observer:
            assert (
                await observer.scalar(
                    select(models.AIChatMessage).where(
                        models.AIChatMessage.user_id == user.id
                    )
                )
                is None
            )
        if cancel:
            async with sessions.begin() as control:
                job = await control.get(models.CloudComputeJob, task_id)
                job.cancel_requested = True
        return schemas.AIChatResponse(text_response="done", session_id=name)

    advisor = AsyncMock(side_effect=reply)
    monkeypatch.setattr(ai_workflows.ai_assistant, "get_chat_response", advisor)
    try:
        async with sessions.begin() as db:
            user = models.User(
                username=name,
                email=f"{name}@example.test",
                hashed_password="fake",
                is_active=True,
            )
            db.add(user)
            await db.flush()
            user_id = user.id
            params = {
                "operation": "chat",
                "request": {
                    "text_prompt": "private question",
                    "session_id": name,
                    "mode": "generator",
                },
            }
            task_id = await reserve_job(
                db,
                user_id,
                params,
                9,
                task_type="ai_workflow",
                resource_class="medium",
                task_name=ai_workflows.TASK_NAME,
            )
            job = await db.get(models.CloudComputeJob, task_id)
            assert job is not None
            job.state, job.deadline = LAUNCHING, utc_now() + timedelta(minutes=5)

        if cancel:
            with pytest.raises(ValueError, match="stopped"):
                await compute_worker.run(task_id, "fake-execution")
        else:
            await compute_worker.run(task_id, "fake-execution")
        await compute_worker.run(task_id, "fake-execution")
        advisor.assert_awaited_once()
        async with sessions() as db:
            task = await db.scalar(
                select(models.Task).where(models.Task.task_id == task_id)
            )
            assert task.parameters == {"operation": "chat"}
            assert task.status == ("REVOKED" if cancel else "COMPLETED")
            messages = (
                await db.scalars(
                    select(models.AIChatMessage)
                    .where(models.AIChatMessage.user_id == user_id)
                    .order_by(models.AIChatMessage.created_at)
                )
            ).all()
            if cancel:
                assert not messages and task.results is None
            else:
                assert [row.role for row in messages] == ["user", "assistant"]
                assert task.results["text_response"] == "done"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_shared_budget_accounts_for_trading_and_infrastructure(
    monkeypatch, db_session
):
    monkeypatch.setenv("HUB_CLOUD_MONTHLY_MICROUSD", "1000000")
    monkeypatch.setenv("HUB_CLOUD_INFRASTRUCTURE_MICROUSD", "100000")
    monkeypatch.setenv("HUB_CLOUD_TRADING_OBLIGATION_MICROUSD", "200000")
    monkeypatch.setenv("HUB_COMPUTE_MONTHLY_MICROUSD", "1000000")
    now = utc_now().replace(day=15)
    db_session.add(
        models.TradingFleetInstance(
            request_id=uuid4().hex,
            provider_config="test",
            state="attached",
            attempts=1,
            rate_microusd_hour=60000,
            created_at=now - timedelta(minutes=30),
            last_action_at=now,
        )
    )
    await db_session.flush()
    assert await research_budget(db_session, now, Limits.from_env()) == 610000
