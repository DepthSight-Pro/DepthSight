# ruff: noqa: E402 -- construct the test module only with explicit PostgreSQL opt-in.
"""Opt-in actual PostgreSQL locking regression; venue boundaries are fixtures.

Example:
  NATIVE_QUARANTINE_PG_TEST_URL=postgresql+asyncpg://tester@127.0.0.1:55432/native_quarantine_test \\
    pytest -q tests/test_native_quarantine_postgres_concurrency.py

Use a new empty local database. This test creates and drops only its generated
schema. It never connects to an exchange or sends orders.
"""

import asyncio
import os
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

URL = os.getenv("NATIVE_QUARANTINE_PG_TEST_URL")
if not URL:
    pytest.skip("opt-in empty loopback PostgreSQL required", allow_module_level=True)

from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api import models
from api import native_quarantine_recovery as recovery
from api.database import Base
from api.native_canary_journal import canary_attempts
from api.native_wallet_store import bindings
from tests.test_native_testnet_quarantine_recovery import (
    CANCEL_OPERATION,
    DCA_PENDING_REF,
    KEY,
    POST_DCA_CLOSE_REF,
    STOP_REF,
    USER,
    WALLETS,
    patch_post_dca_flat_reads,
    seed_post_dca_fence,
)


def _isolated_url():
    url = make_url(URL)
    if (
        url.drivername != "postgresql+asyncpg"
        or url.host not in {"127.0.0.1", "::1"}
        or not url.port
        or not url.database
        or not re.fullmatch(r"[a-zA-Z0-9_-]{1,63}", url.database)
        or "test" not in url.database.lower()
        or url.query
    ):
        pytest.fail(
            "Only explicit loopback, non-default dedicated test database URLs are allowed"
        )
    return url


@pytest.mark.asyncio
@pytest.mark.parametrize("venue", list(WALLETS))
async def test_real_postgres_serializes_native_quarantine_recovery(monkeypatch, venue):
    monkeypatch.setenv("HUB_NATIVE_TESTNET_TRADING", "true")
    monkeypatch.setenv("HUB_TRADING_WORKER", "hub")
    monkeypatch.setenv("HUB_TRADING_AUTOSCALE", "false")

    url = _isolated_url()
    admin = create_async_engine(url)
    schema = "native_qtest_" + uuid4().hex
    engine = None
    created = False
    tasks = []
    release = asyncio.Event()
    try:
        # Keep one session-level advisory lock for the entire isolated run,
        # including cleanup. Parallel opt-in runs serialize their DDL.
        async with admin.connect() as gate:
            identity = (
                await gate.execute(
                    text("SELECT current_database(), host(inet_server_addr())")
                )
            ).one()
            assert identity == (url.database, url.host)
            await gate.execute(
                text("SELECT pg_advisory_lock(hashtext('native-quarantine-pg-test'))")
            )
            await gate.commit()
            try:
                # Refuse a populated database, including objects in other
                # user schemas (not just the default public schema).
                non_system = await gate.scalar(
                    text("""
                    SELECT count(*) FROM pg_namespace
                    WHERE nspname <> 'public' AND nspname <> 'information_schema'
                      AND nspname NOT LIKE 'pg_%'
                """)
                )
                public_objects = await gate.scalar(
                    text("""
                    SELECT count(*) FROM pg_class c JOIN pg_namespace n
                    ON n.oid=c.relnamespace WHERE n.nspname='public'
                """)
                )
                assert not non_system and not public_objects, (
                    "PostgreSQL database must be empty"
                )
                await gate.execute(text(f'CREATE SCHEMA "{schema}"'))
                await gate.commit()
                created = True
                engine = create_async_engine(
                    url,
                    connect_args={"server_settings": {"search_path": schema}},
                )
                async with engine.begin() as conn:
                    assert await conn.scalar(text("SELECT current_schema()")) == schema
                    await conn.run_sync(
                        lambda sync: Base.metadata.create_all(
                            sync,
                            tables=[
                                model.__table__
                                for model in (
                                    models.User,
                                    models.ApiKey,
                                    models.TradingAccountOwner,
                                    models.TradingOrderWrite,
                                    models.TradingHedgeLeg,
                                    models.TradingHedgeClose,
                                )
                            ],
                        )
                    )
                    for table in (bindings, canary_attempts, recovery.recovery_records):
                        await conn.run_sync(
                            lambda sync, table=table: table.create(sync)
                        )

                factory = async_sessionmaker(engine, expire_on_commit=False)
                async with factory.begin() as db:
                    db.add(
                        models.User(
                            id=USER,
                            username="tester",
                            email="tester@example.invalid",
                            hashed_password="fixture",
                            plan="pro",
                            role="admin",
                        )
                    )
                checkpoint, _ = await seed_post_dca_fence(
                    factory,
                    venue,
                    pending_protection=True,
                    cancel=True,
                )
                other_key = KEY + 100
                async with factory.begin() as db:
                    db.add(
                        models.TradingAccountOwner(
                            api_key_id=other_key,
                            user_id=USER,
                            state="recovery_needed",
                            worker="hub",
                            generation=8,
                            runtime_scope="other",
                            updated_at=recovery.now(),
                            account_scope=venue + ":otherkey",
                            checkpoint={"untouched": True},
                        )
                    )
                    db.add(
                        models.TradingOrderWrite(
                            api_key_id=other_key,
                            user_id=USER,
                            generation=8,
                            operation_id="other",
                            operation="place",
                            symbol="BTCUSDT",
                            is_algo=False,
                            created_at=recovery.now(),
                        )
                    )

                reads = patch_post_dca_flat_reads(monkeypatch, venue)
                real_flat = recovery._confirm_venue_flat
                first_enter = asyncio.Event()

                async def held_flat(*args, **kwargs):
                    first_enter.set()
                    await release.wait()
                    return await real_flat(*args, **kwargs)

                held = AsyncMock(side_effect=held_flat)
                monkeypatch.setattr(recovery, "_confirm_venue_flat", held)
                args = SimpleNamespace(id=USER, role="admin"), KEY
                one = asyncio.create_task(
                    recovery.recover_fenced_native_testnet(*args, sessions=factory)
                )
                tasks.append(one)
                await asyncio.wait_for(first_enter.wait(), 5)
                two = asyncio.create_task(
                    recovery.recover_fenced_native_testnet(*args, sessions=factory)
                )
                tasks.append(two)
                blocked = False
                for _ in range(30):
                    async with engine.connect() as conn:
                        blocked = bool(
                            await conn.scalar(
                                text("""
                            SELECT count(*) FROM pg_stat_activity
                            WHERE datname=current_database() AND wait_event_type='Lock'
                              AND query LIKE '%trading_account_owners%'
                        """)
                            )
                        )
                    if blocked or two.done():
                        break
                    await asyncio.sleep(0.1)
                assert blocked and not two.done(), (
                    "Expected actual PostgreSQL row-lock wait"
                )
                release.set()
                assert await asyncio.wait_for(asyncio.gather(one, two), 10) == [
                    True,
                    False,
                ]
                held.assert_awaited_once()
                async with factory() as db:
                    archive = (
                        (await db.execute(select(recovery.recovery_records)))
                        .mappings()
                        .one()
                    )
                    assert (archive["api_key_id"], archive["generation"]) == (KEY, 4)
                    assert (
                        archive["checkpoint"] == checkpoint
                        and archive["exit_status"] == "unverified"
                    )
                    owner = await db.get(models.TradingAccountOwner, KEY)
                    assert (owner.state, owner.checkpoint, owner.generation) == (
                        "assigned",
                        None,
                        4,
                    )
                    rows = (
                        await db.scalars(
                            select(models.TradingOrderWrite).where(
                                models.TradingOrderWrite.api_key_id == KEY,
                            )
                        )
                    ).all()
                    expected = {
                        "place:" + POST_DCA_CLOSE_REF,
                        "place:" + STOP_REF,
                        "place:" + DCA_PENDING_REF,
                        CANCEL_OPERATION,
                    }
                    retired = archive["proof"]["retired_writes"]
                    assert {row["operation_id"] for row in retired} == expected
                    assert {row["historical_outcome"] for row in retired} == {
                        "unverified_no_live_obligations"
                    }
                    assert expected <= {row.operation_id for row in rows}
                    assert all(row.resolved_at is not None for row in rows)
                    other = await db.get(models.TradingAccountOwner, other_key)
                    assert (other.state, other.checkpoint, other.generation) == (
                        "recovery_needed",
                        {"untouched": True},
                        8,
                    )
                    assert (
                        await db.get(models.TradingOrderWrite, (other_key, "other"))
                    ).resolved_at is None
                    assert len(reads) == 6
            finally:
                release.set()
                for task in tasks:
                    if not task.done():
                        task.cancel()
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
                if engine is not None:
                    await engine.dispose()
                if created:
                    # Never DROP DATABASE, public, or an existing schema.
                    await gate.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
                    await gate.commit()
                await gate.execute(
                    text(
                        "SELECT pg_advisory_unlock(hashtext('native-quarantine-pg-test'))"
                    )
                )
                await gate.commit()
    finally:
        await admin.dispose()
