import os
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api.cloud_compute import (
    ComputeUnavailable,
    Limits,
    budget_settings,
    change_budget_settings,
    hold_compute_lock,
    research_budget,
    utc_now,
)
from api.models import CloudBudgetPolicy, User


@pytest.mark.asyncio
async def test_policy_serializes_updates_and_enforces_environment_bounds(monkeypatch):
    dsn = os.getenv("HUB_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Requires a disposable PostgreSQL database")
    monkeypatch.setenv("HUB_COMPUTE_MODE", "fargate")
    monkeypatch.setenv("HUB_CLOUD_MONTHLY_MICROUSD", "10000000")
    monkeypatch.setenv("HUB_COMPUTE_MONTHLY_MICROUSD", "5000000")
    monkeypatch.setenv("HUB_CLOUD_TRADING_OBLIGATION_MICROUSD", "500000")
    engine = create_async_engine(dsn)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    name = uuid4().hex
    try:
        async with sessions.begin() as db:
            actor = User(
                username=name, email=f"{name}@example.test", hashed_password="unused"
            )
            db.add(actor)
            await db.flush()
        payload = {
            "revision": 0,
            "global_microusd": 2_000_000,
            "research_microusd": 1_000_000,
            "trading_reserve_microusd": 600_000,
        }
        async with sessions() as first, sessions() as second:
            updated = await change_budget_settings(first, payload, actor.id)
            assert updated["revision"] == 1
            with pytest.raises(ComputeUnavailable, match="queue is busy"):
                await hold_compute_lock(second)
            await second.rollback()
            await first.commit()
            with pytest.raises(ComputeUnavailable, match="Reload before saving"):
                await change_budget_settings(second, payload, actor.id)
            await second.rollback()
            with pytest.raises(ComputeUnavailable, match="deployment budget limits"):
                await change_budget_settings(
                    first,
                    dict(payload, revision=1, research_microusd=5_000_001),
                    actor.id,
                )
            await first.rollback()
            assert (
                await research_budget(second, utc_now(), Limits.from_env()) == 1_000_000
            )
            await second.rollback()
            await change_budget_settings(
                first, dict(payload, revision=1, global_microusd=0), actor.id
            )
            await first.commit()
            assert await research_budget(second, utc_now(), Limits.from_env()) == 0
            await second.rollback()
            monkeypatch.setenv("HUB_COMPUTE_MONTHLY_MICROUSD", "250000")
            assert (await budget_settings(second, Limits.from_env()))[
                "research_microusd"
            ] == 250_000
    finally:
        async with sessions.begin() as db:
            if row := await db.get(CloudBudgetPolicy, 1):
                await db.delete(row)
        await engine.dispose()
