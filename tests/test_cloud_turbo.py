from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from io import BytesIO
import os
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pandas as pd
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api import crud, models
from api import cloud_compute
from api.cloud_compute import (
    ATTACHED,
    CLOSED,
    LAUNCHING,
    ComputeUnavailable,
    claim_execution,
    reserve_backtest,
    utc_now,
    uses_cloud_compute,
)
from bot_module.cloud_history import CandleArchive
from bot_module.cloud_artifacts import artifact_key
from infra import compute_dispatcher, compute_worker
from infra.compute_dispatcher import reconcile_job, request_for
from infra.aws.compute import FargateProvider, run_request
from infra.aws.storage import S3ObjectStore
from scripts.export_cloud_klines import export_klines


PARAMS = {"symbol": "BTCUSDT", "start_date": "2026-01-01", "end_date": "2026-01-03"}


def test_local_mode_and_pinned_fargate_launch(monkeypatch):
    monkeypatch.delenv("HUB_COMPUTE_MODE", raising=False)
    assert not uses_cloud_compute()
    monkeypatch.setenv("HUB_COMPUTE_MODE", "fargate")
    assert uses_cloud_compute()
    job = models.CloudComputeJob(
        task_id="abc",
        launch_config={
            "cluster": "compute",
            "taskDefinition": "turbo:3",
            "region": "eu-central-1",
        },
        execution_seconds=45,
    )
    payload = run_request(job.launch_config, request_for(job))
    assert payload == run_request(job.launch_config, request_for(job))
    assert payload["clientToken"] == payload["startedBy"] == "abc"
    assert payload["overrides"]["cpu"] == "1024"
    assert payload["overrides"]["memory"] == "2048"
    assert payload["overrides"]["containerOverrides"][0]["command"][-2:] == [
        "infra.turbo_worker",
        "abc",
    ]
    job.resource_class = "xlarge"
    assert (
        run_request(job.launch_config, request_for(job))["overrides"]["cpu"] == "8192"
    )
    assert (
        run_request(job.launch_config, request_for(job))["overrides"]["memory"]
        == "32768"
    )


async def test_cloud_model_lab_admission_is_atomic_and_has_no_local_fallback(
    db_session,
    pro_user,
    pro_user_client,
    monkeypatch,
    mocker,
):
    from sqlalchemy import func, select

    monkeypatch.setenv("HUB_COMPUTE_MODE", "fargate")
    monkeypatch.setenv("HUB_COMPUTE_MONTHLY_MICROUSD", "0")
    monkeypatch.setattr(cloud_compute, "hold_compute_lock", AsyncMock())
    send_task = mocker.patch("api.routes.model_lab.celery_app.send_task")
    payload = {
        "name": "Cloud Dataset",
        "symbols": ["BTCUSDT"],
        "start_date": "2024-01-01T00:00:00Z",
        "end_date": "2024-01-31T00:00:00Z",
        "feature_data_types": ["kline_1m"],
        "target_variable": "Test",
    }
    denied = await pro_user_client.post("/api/v1/model-lab/datasets", json=payload)
    assert denied.status_code == 429, denied.text
    assert (
        await db_session.scalar(select(func.count()).select_from(models.DatasetRun))
        == 0
    )

    monkeypatch.setenv("HUB_COMPUTE_MONTHLY_MICROUSD", "10000000")
    accepted = await pro_user_client.post("/api/v1/model-lab/datasets", json=payload)
    assert accepted.status_code == 202, accepted.text
    run = accepted.json()
    job = await db_session.get(models.CloudComputeJob, run["celery_task_id"])
    assert (job.task_name, job.resource_class) == ("tasks.generate_dataset", "large")
    assert job.user_id == pro_user.id and job.request == {"run_id": run["id"]}
    send_task.assert_not_called()


async def test_cloud_simulation_returns_a_durable_task_id(
    db_session,
    pro_user,
    pro_user_client,
    mock_redis_client,
    monkeypatch,
):
    monkeypatch.setenv("HUB_COMPUTE_MODE", "fargate")
    monkeypatch.setenv("HUB_COMPUTE_MONTHLY_MICROUSD", "10000000")
    monkeypatch.setattr(cloud_compute, "hold_compute_lock", AsyncMock())
    mock_redis_client.aclose = AsyncMock()
    monkeypatch.setattr(
        "api.simulation_router.get_redis_client",
        AsyncMock(return_value=mock_redis_client),
    )
    response = await pro_user_client.post(
        "/api/simulation/backtest", json={"assets": ["BTCUSDT"], "strategy_json": {}}
    )
    assert response.status_code == 202, response.text
    job = await db_session.get(models.CloudComputeJob, response.json()["task_id"])
    assert job.user_id == pro_user.id
    assert job.task_name == "tasks.run_simulation"
    assert job.request["operation"] == "backtest"


@pytest.mark.parametrize(
    "name",
    ["run_portfolio_backtest_task", "run_optimization_task", "run_genetic_search_task"],
)
async def test_cloud_admission_checks_existing_plan_limits_inside_the_lock(
    name,
    db_session,
    pro_user,
    mock_redis_client,
    monkeypatch,
):
    from fastapi import HTTPException
    from api.plans import plans_config

    monkeypatch.setenv("HUB_COMPUTE_MODE", "fargate")
    monkeypatch.setenv("HUB_COMPUTE_MONTHLY_MICROUSD", "10000000")
    lock = AsyncMock()
    monkeypatch.setattr(cloud_compute, "hold_compute_lock", lock)
    limit = plans_config.get_plan(pro_user.plan)["limits"]["max_concurrent_tasks"]
    await mock_redis_client.set(f"concurrent_tasks:user:{pro_user.id}", str(limit))

    with pytest.raises(HTTPException) as denied:
        await cloud_compute.submit_workload(
            db_session, pro_user, mock_redis_client, name, {}, 9
        )
    assert denied.value.status_code == 429
    assert "concurrent" in denied.value.detail
    lock.assert_awaited_once_with(db_session)


def test_artifacts_only_resolve_refs_for_the_owner(monkeypatch):
    monkeypatch.setenv("CLOUD_ARTIFACT_BUCKET", "private-artifacts")
    monkeypatch.setenv("CLOUD_ARTIFACT_PREFIX", "artifacts")
    ref = "s3://private-artifacts/artifacts/12/run001/result.json"
    assert artifact_key(ref, 12) == (
        "private-artifacts",
        "artifacts/12/run001/result.json",
    )
    with pytest.raises(ValueError, match="Invalid cloud artifact reference"):
        artifact_key(ref, 1)


async def test_sweeper_only_stops_orphans_tagged_for_its_deployment(monkeypatch):
    owned = {"key": "DepthSightComputeDeployment", "value": "sandbox"}
    foreign = {**owned, "value": "somewhere-else"}
    client = Mock()
    client.list_tasks.return_value = {"taskArns": ["a", "b", "c", "d"]}
    client.describe_tasks.return_value = {
        "tasks": [
            {
                "taskArn": "a",
                "tags": [owned],
                "launchType": "FARGATE",
                "startedBy": "a" * 32,
            },
            {
                "taskArn": "b",
                "tags": [foreign],
                "launchType": "FARGATE",
                "startedBy": "b" * 32,
            },
            {
                "taskArn": "c",
                "tags": [owned],
                "launchType": "EC2",
                "startedBy": "c" * 32,
            },
            {
                "taskArn": "d",
                "tags": [owned],
                "launchType": "FARGATE",
                "startedBy": "d" * 32,
            },
        ]
    }
    db = Mock()
    db.get = AsyncMock(side_effect=[None, Mock(state=ATTACHED)])

    @asynccontextmanager
    async def session():
        yield db

    monkeypatch.setattr(compute_dispatcher, "AsyncSessionLocal", session)
    await compute_dispatcher.sweep_orphan_tasks(
        {"cluster": "test", "tags": [owned]}, FargateProvider(lambda _: client)
    )
    client.stop_task.assert_called_once()
    assert client.stop_task.call_args.kwargs["task"] == "a"


async def test_budget_and_atomic_claim(db_session, test_user, monkeypatch):
    monkeypatch.setenv("HUB_COMPUTE_MONTHLY_MICROUSD", "10000")
    with pytest.raises(ComputeUnavailable, match="monthly"):
        await reserve_backtest(db_session, test_user.id, PARAMS, 9, engine="vector")
    monkeypatch.setenv("HUB_COMPUTE_MONTHLY_MICROUSD", "10000000")
    monkeypatch.setenv("HUB_COMPUTE_MAX_PENDING", "1")
    task_id = await reserve_backtest(
        db_session, test_user.id, PARAMS, 9, engine="vector"
    )
    await db_session.commit()
    assert await crud.get_task(db_session, test_user.id, task_id)
    with pytest.raises(ComputeUnavailable, match="queue is full"):
        await reserve_backtest(db_session, test_user.id, PARAMS, 9, engine="vector")
    assert await claim_execution(db_session, task_id) is None
    job = await db_session.get(models.CloudComputeJob, task_id)
    job.state = LAUNCHING
    job.deadline = utc_now() + timedelta(seconds=400)
    await db_session.commit()
    claimed = await claim_execution(db_session, task_id, "task-arn")
    assert claimed.state == ATTACHED
    assert claimed.execution_ref == "task-arn"
    assert await claim_execution(db_session, task_id) is None


async def test_postgres_serializes_cloud_admission():
    dsn = os.getenv("HUB_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Requires a disposable PostgreSQL database")
    engine = create_async_engine(dsn)
    sessions = async_sessionmaker(engine)
    try:
        async with sessions() as first, sessions() as second:
            await cloud_compute.hold_compute_lock(first)
            with pytest.raises(ComputeUnavailable, match="queue is busy"):
                await cloud_compute.hold_compute_lock(second)
            await first.rollback()
            await cloud_compute.hold_compute_lock(second)
    finally:
        await engine.dispose()


async def test_unknown_launch_preserves_reservation_and_later_recovers(db_session):
    now = utc_now()
    job = models.CloudComputeJob(
        task_id="abc",
        user_id=1,
        state=LAUNCHING,
        request=PARAMS,
        priority=9,
        created_at=now,
        queue_until=now,
        deadline=now - timedelta(seconds=2),
        launch_config={"cluster": "compute"},
        attempts=1,
        reserved_microusd=10000,
        rate_microusd_hour=75000,
        execution_seconds=300,
    )
    db_session.add(job)
    await db_session.commit()
    client = Mock()
    client.list_tasks.return_value = {"taskArns": []}
    await reconcile_job(db_session, job, FargateProvider(lambda _: client), now)
    assert job.state == LAUNCHING
    assert job.reserved_microusd == 10000
    client.run_task.assert_not_called()

    client.list_tasks.return_value = {"taskArns": ["task-arn"]}
    client.describe_tasks.return_value = {
        "tasks": [{"taskArn": "task-arn", "lastStatus": "RUNNING"}]
    }
    await reconcile_job(db_session, job, FargateProvider(lambda _: client), now)
    assert job.state == ATTACHED
    client.stop_task.assert_called_once()

    client.describe_tasks.return_value = {
        "tasks": [
            {
                "taskArn": "task-arn",
                "lastStatus": "STOPPED",
                "pullStartedAt": now - timedelta(seconds=70),
                "stoppedAt": now,
            }
        ]
    }
    await reconcile_job(db_session, job, FargateProvider(lambda _: client), now)
    assert job.state == CLOSED
    assert job.observed_seconds == 70
    assert job.spent_microusd == 1459


async def test_worker_claim_prevents_a_second_execution(
    db_session, test_user, monkeypatch
):
    monkeypatch.setenv("HUB_COMPUTE_MONTHLY_MICROUSD", "10000000")
    task_id = await reserve_backtest(
        db_session, test_user.id, PARAMS, 9, engine="vector"
    )
    await db_session.commit()
    job = await db_session.get(models.CloudComputeJob, task_id)
    job.state = LAUNCHING
    job.deadline = utc_now() + timedelta(seconds=400)
    await db_session.commit()

    @asynccontextmanager
    async def session():
        yield db_session

    monkeypatch.setattr(compute_worker, "AsyncSessionLocal", session)
    executor = AsyncMock()
    monkeypatch.setattr("tasks._async_backtest_logic", executor)
    await compute_worker.run(task_id, "task-arn")
    await compute_worker.run(task_id, "task-arn")
    executor.assert_awaited_once()
    expected_request = {**PARAMS, "params": {"backtest_engine": "vector"}}
    assert executor.await_args.args[1:] == (task_id, expected_request, test_user.id)
    assert executor.await_args.kwargs == {"cloud_job": True}
    assert job.execution_ref == "task-arn"


async def test_dispatcher_persists_attempt_before_calling_ecs(
    db_session,
    test_user,
    monkeypatch,
):
    monkeypatch.setenv("HUB_COMPUTE_MONTHLY_MICROUSD", "10000000")
    task_id = await reserve_backtest(
        db_session, test_user.id, PARAMS, 9, engine="vector"
    )
    await db_session.commit()

    @asynccontextmanager
    async def session():
        yield db_session

    async def lock(_):
        return None

    monkeypatch.setattr(compute_dispatcher, "AsyncSessionLocal", session)
    monkeypatch.setattr(compute_dispatcher, "hold_compute_lock", lock)
    client = Mock()
    client.run_task.return_value = {"tasks": [{"taskArn": "task-arn"}]}
    settings = {
        "cluster": "compute",
        "taskDefinition": "turbo:3",
        "region": "eu-central-1",
    }
    await compute_dispatcher.dispatch_tick(settings, FargateProvider(lambda _: client))
    job = await db_session.get(models.CloudComputeJob, task_id)
    assert job.state == LAUNCHING
    assert job.attempts == 0
    client.run_task.assert_not_called()

    await compute_dispatcher.dispatch_tick(settings, FargateProvider(lambda _: client))
    assert job.attempts == 1
    assert job.state == ATTACHED
    assert job.execution_ref == "task-arn"
    assert client.run_task.call_args.kwargs["clientToken"] == task_id

    client.describe_tasks.return_value = {
        "tasks": [{"taskArn": "task-arn", "lastStatus": "RUNNING"}]
    }
    await compute_dispatcher.dispatch_tick(settings, FargateProvider(lambda _: client))
    client.run_task.assert_called_once()


async def test_cloud_api_queue_cancellation_and_tenant_status(
    db_session, free_user_client, pro_user_client, monkeypatch, mocker
):
    monkeypatch.setenv("HUB_COMPUTE_MODE", "fargate")
    monkeypatch.setenv("HUB_COMPUTE_MONTHLY_MICROUSD", "10000000")
    monkeypatch.setattr(cloud_compute, "hold_compute_lock", AsyncMock())
    monkeypatch.setattr(compute_dispatcher, "hold_compute_lock", AsyncMock())

    @asynccontextmanager
    async def session():
        yield db_session

    monkeypatch.setattr(compute_dispatcher, "AsyncSessionLocal", session)
    send_task = mocker.patch("api.routes.backtests.celery_app.send_task")
    response = await free_user_client.post(
        "/api/v1/backtests", json={"strategy_name": "FakeBreakout", **PARAMS}
    )
    assert response.status_code == 202, response.text
    task_id = response.json()["data"]["task_id"]
    status_path = f"/api/v1/tasks/{task_id}"
    assert (await pro_user_client.post(f"{status_path}/cancel")).status_code == 404
    assert (await free_user_client.post(f"{status_path}/cancel")).status_code == 202

    monkeypatch.setenv("HUB_COMPUTE_MONTHLY_MICROUSD", "invalid")
    client_factory = Mock()
    await compute_dispatcher.dispatch_tick({}, FargateProvider(client_factory))
    client_factory.assert_not_called()
    send_task.assert_not_called()
    response = await free_user_client.get(status_path)
    assert response.json()["data"]["status"] == "REVOKED"
    response = await free_user_client.get("/api/v1/tasks/all")
    assert response.json()["data"]["tasks"][0]["status"] == "REVOKED"


async def test_mcp_preserves_results_and_memory_in_cloud_mode(
    db_session, pro_user_client, pro_user, monkeypatch, mocker
):
    monkeypatch.setenv("HUB_COMPUTE_MODE", "fargate")
    monkeypatch.setattr("api.mcp.tools._MCP_SESSION_STATE", {})
    mocker.patch(
        "api.mcp.tools.get_storage_symbols_info",
        new_callable=AsyncMock,
        return_value=[],
    )
    mocker.patch("api.agent_autopilot.run_rule_synthesis", new_callable=AsyncMock)
    mocker.patch("api.agent_autopilot.evaluate_rule_lifecycle", new_callable=AsyncMock)
    send_task = mocker.patch("api.mcp.tools.celery_app.send_task")

    async def complete(db, user, redis_client, params, priority, *, engine):
        assert engine == "vector"
        await crud.create_task(db, user.id, "cloud-mcp", "backtest", params)
        await db.flush()
        await crud.update_task_status(
            db,
            "cloud-mcp",
            "COMPLETED",
            {"BTCUSDT": {"total_pnl_pct": 7.5, "trades": 25, "max_drawdown": 3.5}},
            None,
        )
        await db.commit()
        return "cloud-mcp"

    mocker.patch("api.cloud_compute.submit_backtest", side_effect=complete)
    response = await pro_user_client.post(
        "/api/v1/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "run_backtest",
                "arguments": {
                    **PARAMS,
                    "strategy_config": {"name": "Cloud Turbo Smoke"},
                    "reasoning": "Cloud parity sample.",
                },
            },
        },
    )
    result = response.json()["result"]["content"][0]["text"]
    assert "`cloud-mcp`" in result
    assert "Memory Bank Auto-Recorded" in result
    memories = await crud.search_agent_memories(
        db_session, user_id=pro_user.id, symbol="BTCUSDT"
    )
    assert any("Cloud parity sample." in memory.content for memory in memories)
    send_task.assert_not_called()


@pytest.mark.parametrize(
    ("mode", "precision_enabled", "cloud"),
    [("local", "true", False), ("fargate", "false", True), ("fargate", "true", True)],
)
async def test_precision_preserves_local_and_plan_permissions(
    db_session,
    pro_user,
    pro_user_client,
    free_user_client,
    mock_redis_client,
    monkeypatch,
    mocker,
    mode,
    precision_enabled,
    cloud,
):
    monkeypatch.setenv("HUB_COMPUTE_MODE", mode)
    monkeypatch.setenv("HUB_COMPUTE_PRECISION_ENABLED", precision_enabled)
    monkeypatch.setenv("HUB_COMPUTE_MONTHLY_MICROUSD", "10000000")
    hold_lock = AsyncMock()
    monkeypatch.setattr(cloud_compute, "hold_compute_lock", hold_lock)
    send_task = mocker.patch(
        "api.routes.backtests.celery_app.send_task", return_value=Mock(id="local")
    )
    request = {
        "strategy_name": "FakeBreakout",
        "params": {"backtest_engine": "precision"},
        **PARAMS,
    }

    denied = await free_user_client.post("/api/v1/backtests", json=request)
    assert denied.status_code == 403
    response = await pro_user_client.post("/api/v1/backtests", json=request)
    assert response.status_code == 202, response.text
    task_id = response.json()["data"]["task_id"]
    job = await db_session.get(models.CloudComputeJob, task_id)
    if cloud:
        assert job.request["params"]["backtest_engine"] == "kline"
        hold_lock.assert_awaited_once()
        send_task.assert_not_called()
    else:
        assert job is None
        hold_lock.assert_not_awaited()
        send_task.assert_called_once()
        assert (
            send_task.call_args.kwargs["args"][0]["params"]["backtest_engine"]
            == "kline"
        )

    today = datetime.now().date().isoformat()
    assert (
        await mock_redis_client.get(
            f"usage_quota:user:{pro_user.id}:run_kline_backtest:{today}"
        )
        == "1"
    )
    assert (
        await mock_redis_client.get(
            f"usage_quota:user:{pro_user.id}:run_vector_backtest:{today}"
        )
        is None
    )


def test_cloud_precision_assigns_larger_resources_for_long_ranges():
    params = {**PARAMS, "end_date": "2026-04-01T00:00:00Z"}
    assert cloud_compute.validate_backtest_request(params, "vector") == "large"
    assert cloud_compute.validate_backtest_request(params, "kline") == "xlarge"


async def test_cloud_precision_checks_for_required_depth_after_loading(
    db_session,
    pro_user,
    mocker,
):
    from tasks import _single_symbol_backtest_body

    await crud.create_task(
        db_session, pro_user.id, "precision-depth", "backtest", PARAMS
    )
    await db_session.commit()
    trainer = mocker.patch("bot_module.trainer.Trainer").return_value
    trainer.get_data_requirements_for_strategy.return_value = {"kline_1m", "bookDepth"}
    load_data = AsyncMock(return_value={"kline_1m": pd.DataFrame({"close": [1]})})
    trainer._load_historical_data = load_data
    with pytest.raises(ValueError, match="missing data sets bookDepth"):
        await _single_symbol_backtest_body(
            Mock(),
            "precision-depth",
            {
                **PARAMS,
                "strategy_name": "FakeBreakout",
                "params": {"backtest_engine": "kline"},
            },
            pro_user.id,
            "BTCUSDT",
            db_session,
            AsyncMock(),
            cloud_job=True,
        )
    load_data.assert_awaited_once()


async def test_cloud_precision_uses_existing_engine_and_persists_the_run(
    db_session,
    pro_user,
    mocker,
):
    from tasks import _single_symbol_backtest_body

    task_id = "precision-candles"
    await crud.create_task(db_session, pro_user.id, task_id, "backtest", PARAMS)
    await db_session.commit()
    trainer = mocker.patch("bot_module.trainer.Trainer").return_value
    trainer.get_data_requirements_for_strategy.return_value = {"kline_1m"}
    candles = pd.DataFrame({"close": [10, 11]})
    trainer._load_historical_data = AsyncMock(return_value={"kline_1m": candles})
    trainer._get_exchange_info.return_value = {}
    engine = mocker.patch("bot_module.depthsight_backtester.DepthSightBacktester")
    engine.return_value.strategy_instance = None
    engine.return_value.run_async = AsyncMock(return_value={"kpis": {"trades": 0}})

    result = await _single_symbol_backtest_body(
        Mock(),
        task_id,
        {
            **PARAMS,
            "strategy_name": "FakeBreakout",
            "params": {"backtest_engine": "kline"},
        },
        pro_user.id,
        "BTCUSDT",
        db_session,
        AsyncMock(),
        cloud_job=True,
    )

    engine.return_value.run_async.assert_awaited_once_with(cooperative=True)
    run = await crud.get_backtest_run(
        db_session, result["BTCUSDT"]["run_id"], pro_user.id
    )
    assert run.task_id == task_id
    assert run.status == "COMPLETED"
    assert run.kpi_results_json["kpis"]["trades"] == 0


def test_s3_reads_only_requested_dates_and_enforces_disk_limit(tmp_path):
    start = datetime(2026, 1, 2, 10, tzinfo=timezone.utc)
    end = start + timedelta(minutes=1)
    frame = pd.DataFrame(
        {"close": [0, 1, 2]},
        index=pd.date_range(
            start - timedelta(minutes=1),
            periods=3,
            freq="min",
            name="open_time",
        ),
    )
    parquet = frame.to_parquet()
    client = Mock()
    client.get_object.side_effect = lambda **_: {
        "Body": BytesIO(parquet),
        "ContentLength": len(parquet),
    }
    archive = CandleArchive(
        S3ObjectStore(client), "history", "raw", "v1", tmp_path, len(parquet)
    )
    path = Path("data_storage/binance/futures/BTCUSDT/kline_1m.parquet")
    assert archive.read_klines(path, start, end)["close"].tolist() == [1, 2]
    archive.read_klines(path, start, end)
    client.get_object.assert_called_once_with(
        Bucket="history",
        Key="raw/v1/binance/futures/BTCUSDT/kline_1m/2026-01-02.parquet",
    )
    with pytest.raises(ValueError, match="scratch limit"):
        archive.read_klines(path, start + timedelta(days=1), end + timedelta(days=1))


def test_export_preserves_two_utc_day_partitions(tmp_path):
    path = tmp_path / "source/binance/spot/BTCUSDT/kline_1m.parquet"
    path.parent.mkdir(parents=True)
    frame = pd.DataFrame(
        {"close": [1, 2]},
        index=pd.date_range(
            "2026-01-01 23:59Z",
            periods=2,
            freq="min",
            name="open_time",
        ),
    )
    frame.to_parquet(path)
    destination = tmp_path / "upload"
    assert export_klines(tmp_path / "source", destination, "v1") == 2
    folder = destination / "v1/binance/spot/BTCUSDT/kline_1m"
    assert pd.read_parquet(folder / "2026-01-02.parquet")["close"].tolist() == [2]
    with pytest.raises(FileExistsError):
        export_klines(tmp_path / "source", destination, "v1")
