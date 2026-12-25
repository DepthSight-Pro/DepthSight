from datetime import date, datetime, timedelta, timezone
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi import FastAPI
import httpx
import pytest
import yaml
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api import models
from api.cloud_compute import (
    ATTACHED,
    ComputeUnavailable,
    Limits,
    rate_and_timeout,
    reserve_job,
)
from api.routes import pipeline_worker
from infra.aws.compute import FargateProvider, execution, run_request
from infra.cloud_execution import ComputeRequest, Execution, LaunchResult
from infra.history_incremental import gap_batches, missing_partitions
from infra.history_pipeline import TASK_NAME
from infra.pipeline_execution import OPTIONS, settings, token_for
from infra import compute_dispatcher


SECRET = "local-pipeline-boundary-key-for-testing"
TASK = "a" * 32
OTHER = "b" * 32
REQUEST = {
    "symbols": ["BTCUSDT"],
    "data_types": ["klines", "aggTrades"],
    "timeframes": ["1m"],
    "start_date": "2026-11-01",
    "end_date": "2026-11-04",
    "enrich_only": False,
    "delete_aggtrades": False,
}


def test_hub_pipeline_admission_and_dispatch_share_network_and_spot_settings():
    compose = Path(__file__).resolve().parents[1] / "docker-compose.hub.yml"
    services = yaml.safe_load(compose.read_text(encoding="utf-8"))["services"]
    api_env = services["api"]["environment"]
    dispatcher_env = services["compute-control"]["environment"]
    for key in (
        "HUB_ECS_PUBLIC_IP",
        "HUB_COMPUTE_PROVIDER",
        "HUB_PIPELINE_ORIGIN",
        "HUB_PIPELINE_SIGNING_KEY",
        "HUB_PIPELINE_SPOT_RATE_REGION",
        "HUB_PIPELINE_SPOT_RATE_VALID_UNTIL",
        "HUB_PIPELINE_SPOT_CPU_MICROUSD_HOUR",
        "HUB_PIPELINE_SPOT_MEMORY_MICROUSD_GIB_HOUR",
    ):
        assert api_env[key] == dispatcher_env[key]


@pytest.mark.asyncio
async def test_isolated_pipeline_cannot_access_other_jobs_or_history_writes(
    monkeypatch,
):
    monkeypatch.setenv("HUB_PIPELINE_ISOLATED", "true")
    monkeypatch.setenv("HUB_PIPELINE_SIGNING_KEY", SECRET)
    monkeypatch.setenv("CLOUD_HISTORY_PIPELINE_BUCKET", "sandbox-staging")
    dsn = os.getenv("HUB_PIPELINE_TEST_PG_DSN", "sqlite+aiosqlite://")
    if not (dsn.startswith("sqlite+") or dsn.endswith("/lab_pipeline_boundary")):
        pytest.fail("Use a disposable PostgreSQL database named lab_pipeline_boundary")
    engine = create_async_engine(dsn)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    async with engine.begin() as conn:
        await conn.run_sync(
            models.Base.metadata.create_all,
            tables=[
                models.User.__table__,
                models.Task.__table__,
                models.CloudComputeJob.__table__,
            ],
        )
    async with sessions() as db:
        for identifier, user in ((TASK, 1), (OTHER, 2)):
            db.add(
                models.User(
                    id=user,
                    username=f"lab-{user}",
                    email=f"lab-{user}@example.invalid",
                    hashed_password="fixture",
                )
            )
            await db.flush()
            db.add(
                models.Task(task_id=identifier, user_id=user, task_type="data_pipeline")
            )
            db.add(
                models.CloudComputeJob(
                    task_id=identifier,
                    user_id=user,
                    task_name=TASK_NAME,
                    state=ATTACHED,
                    request={**REQUEST, OPTIONS: {"isolated": True}},
                    priority=0,
                    created_at=now,
                    queue_until=now,
                    deadline=now + timedelta(minutes=5),
                    execution_ref=f"ref-{identifier}",
                    reserved_microusd=100,
                    rate_microusd_hour=100,
                    execution_seconds=120,
                )
            )
        await db.commit()

    async def session():
        async with sessions() as db:
            yield db

    app = FastAPI()
    app.include_router(pipeline_worker.router)
    app.dependency_overrides[pipeline_worker.get_db] = session
    s3 = Mock()
    s3.generate_presigned_url.return_value = "https://storage.example.invalid/object"
    monkeypatch.setattr(
        pipeline_worker, "S3ObjectStore", lambda: SimpleNamespace(client=s3)
    )
    auth = {"Authorization": "Bearer " + token_for(TASK, SECRET)}
    root = "/api/internal/v1/history-worker/"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://lab"
    ) as client:

        async def call(operation, *, job=TASK, ref=None, **payload):
            return await client.post(
                root + job + "/" + operation,
                json={"ref": ref or f"ref-{job}", **payload},
                headers=auth,
            )

        assert (await call("claim", job=OTHER)).status_code == 403
        assert (await call("claim", ref="wrong-execution")).status_code == 409
        too_large = await client.post(
            root + TASK + "/claim", content=b"x" * 4097, headers=auth
        )
        assert too_large.status_code == 413
        assert (await call("claim")).json()["params"] == REQUEST
        assert (await call("progress", progress=42)).status_code == 200
        assert (await call("progress", job=OTHER, progress=99)).status_code == 403
        for key in (
            f"candidates/{OTHER}/candidate.json",
            "../../history/a",
            "trading/orders",
            "binance/futures/ETHUSDT/kline_1m/2026-11-03.parquet",
        ):
            assert (await call("write", key=key, size=123)).status_code == 403
        assert (
            await call(
                "read", key="binance/futures/BTCUSDT/kline_1m/2026-11-03.parquet"
            )
        ).status_code == 403
        assert (await call("secrets")).status_code == 404
        checksum = "A" * 43 + "="
        assert (
            await call("write", key="catalog.json", size=123, checksum=checksum)
        ).status_code == 200
        assert (await call("write", key="catalog.json", size=124)).status_code == 409
    s3.generate_presigned_url.assert_called_once_with(
        "put_object",
        Params={
            "Bucket": "sandbox-staging",
            "Key": f"candidates/{TASK}/catalog.json",
            "ContentLength": 123,
            "IfNoneMatch": "*",
            "ChecksumSHA256": checksum,
        },
        ExpiresIn=120,
    )
    async with sessions() as db:
        assert (await db.get(models.Task, 1)).results == {"progress": 42}
        assert (await db.get(models.Task, 2)).status == "PENDING"
    await engine.dispose()


def test_pinned_read_is_limited_to_requested_symbol_dates_and_series(monkeypatch):
    monkeypatch.setenv("CLOUD_HISTORY_BUCKET", "sandbox-history")
    s3 = Mock()
    monkeypatch.setattr(
        pipeline_worker, "S3ObjectStore", lambda: SimpleNamespace(client=s3)
    )
    key = "binance/futures/BTCUSDT/aggTrade/2026-11-02.parquet"
    job = SimpleNamespace(
        request={**REQUEST, "enrich_only": True, "source_version": "approved"},
        launch_config={"historyVersion": "approved"},
        deadline=datetime.now(timezone.utc) + timedelta(minutes=5),
    )
    pipeline_worker.signed_object(
        job, "read", pipeline_worker.Command(ref="fixture", key=key)
    )
    s3.generate_presigned_url.assert_called_once_with(
        "get_object",
        Params={"Bucket": "sandbox-history", "Key": f"history/approved/{key}"},
        ExpiresIn=120,
    )
    with pytest.raises(pipeline_worker.HTTPException):
        pipeline_worker.signed_object(
            job,
            "read",
            pipeline_worker.Command(ref="fixture", key=key.replace("11-02", "11-05")),
        )


@pytest.mark.asyncio
async def test_spot_request_budget_and_positive_capacity_rejection(monkeypatch):
    now = datetime.now(timezone.utc)
    env = {
        "HUB_PIPELINE_PROFILE": "expanded",
        "HUB_PIPELINE_CAPACITY": "SPOT_ONLY",
        "HUB_PIPELINE_ISOLATED": "true",
        "HUB_PIPELINE_SIGNING_KEY": SECRET,
        "HUB_PIPELINE_ORIGIN": "https://hub.example.invalid",
        "AWS_REGION": "eu-central-1",
        "HUB_PIPELINE_SPOT_RATE_REGION": "eu-central-1",
        "HUB_PIPELINE_DISK_GIB": "80",
        "HUB_PIPELINE_DISK_RATE_MICROUSD_GIB_HOUR": "132",
        "HUB_ECS_PUBLIC_IP": "ENABLED",
        "HUB_PIPELINE_SPOT_RATE_VALID_UNTIL": (
            now.date() + timedelta(days=1)
        ).isoformat(),
        "HUB_PIPELINE_SPOT_CPU_MICROUSD_HOUR": "17000",
        "HUB_PIPELINE_SPOT_MEMORY_MICROUSD_GIB_HOUR": "1900",
        "HUB_PIPELINE_RUN_SECONDS": "21600",
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    profile, options = settings(now)
    assert profile == "expanded"
    assert rate_and_timeout("p-expanded", Limits.from_env(), pipeline=options) == (
        126520,
        21600,
    )
    config = {
        "launchType": "FARGATE",
        "taskDefinition": "compute:4",
        "pipelineDefinition": "pipeline:5",
        "aiDefinition": "ai:3",
        "pipelineSecurityGroup": "sg-isolated",
        "networkConfiguration": {
            "awsvpcConfiguration": {"securityGroups": ["sg-shared"]}
        },
    }
    request = ComputeRequest(TASK, 4, 24576, 21600, 80, "SPOT_ONLY", True)
    for group in (None, "sg-shared"):
        with pytest.raises(ValueError, match="separate security group"):
            run_request({**config, "pipelineSecurityGroup": group}, request)
    with pytest.raises(ValueError, match="separate task definition"):
        run_request({**config, "pipelineDefinition": "ai:3"}, request)
    with pytest.raises(ValueError, match="separate task definition"):
        run_request(
            {
                **config,
                "pipelineDefinition": "arn:aws:ecs:ap-northeast-1:123456789012:task-definition/compute:9",
            },
            request,
        )
    payload = run_request(config, request)
    assert payload["networkConfiguration"]["awsvpcConfiguration"]["securityGroups"] == [
        "sg-isolated"
    ]
    assert "launchType" not in payload and payload["taskDefinition"] == "pipeline:5"
    assert payload["overrides"]["ephemeralStorage"] == {"sizeInGiB": 80}
    assert payload["capacityProviderStrategy"] == [
        {"capacityProvider": "FARGATE_SPOT", "weight": 1}
    ]
    assert not any(
        item["name"].startswith(("POSTGRES_", "REDIS_", "AWS_"))
        for item in payload["overrides"]["containerOverrides"][0]["environment"]
    )
    fallback = run_request(
        {**config, "spotFallback": True},
        ComputeRequest(TASK, 4, 24576, 21600, 80, "ON_DEMAND", True),
    )
    assert (
        fallback["clientToken"] != payload["clientToken"]
        and fallback["startedBy"] == payload["startedBy"]
    )
    assert (
        fallback["launchType"] == "FARGATE"
        and "capacityProviderStrategy" not in fallback
    )
    fake = Mock()
    fake.run_task.return_value = {
        "failures": [{"reason": "Capacity is unavailable at this time"}]
    }
    provider = FargateProvider(lambda _region: fake)
    invalid = await provider.launch(
        {**config, "pipelineSecurityGroup": "sg-shared"}, request
    )
    assert invalid.rejected and not invalid.spot_unavailable
    fake.run_task.assert_not_called()
    assert (await provider.launch(config, request)).spot_unavailable
    fake.run_task.return_value = {}
    assert not (await provider.launch(config, request)).rejected
    fake.run_task.side_effect = TimeoutError()
    with pytest.raises(TimeoutError):
        await provider.launch(config, request)
    stopped = execution(
        {
            "taskArn": "ref",
            "lastStatus": "STOPPED",
            "stopCode": "SpotInterruption",
            "createdAt": now,
            "stoppedAt": now + timedelta(seconds=181),
        }
    )
    assert stopped.interrupted and stopped.billable_seconds == 181
    monkeypatch.setenv("HUB_PIPELINE_SPOT_RATE_VALID_UNTIL", "2020-01-01")
    with pytest.raises(ValueError, match="expired"):
        settings(now)


@pytest.mark.asyncio
@pytest.mark.parametrize("setting", ["true", "misconfigured"])
async def test_pipeline_only_release_gate_blocks_existing_shared_worker(
    monkeypatch, setting
):
    monkeypatch.setenv("HUB_COMPUTE_REQUIRE_JOB_ISOLATION", setting)
    for name in (None, "tasks.run_ai_workflow", TASK_NAME):
        with pytest.raises(ComputeUnavailable, match="awaiting job isolation"):
            await reserve_job(
                None, 1, {}, 0, task_type="test", resource_class="small", task_name=name
            )


def test_incremental_finds_multiple_gaps_and_keeps_covered_days():
    dates = [date(2026, 11, day) for day in range(1, 5)]
    complete = {
        f"binance/futures/BTCUSDT/{series}/{day}.parquet"
        for day in (dates[0], dates[2])
        for series in ("kline_1m", "aggTrade", "klines_1s")
    }
    gaps = missing_partitions(REQUEST, dates[0], dates[-1], complete)
    assert len(gaps) == 6 and sorted(gap_batches(gaps)) == [
        ("BTCUSDT", dates[1], dates[1]),
        ("BTCUSDT", dates[3], dates[3]),
    ]


@pytest.mark.asyncio
async def test_uncertain_spot_launch_keeps_reservation_and_explicit_rejection_falls_back(
    monkeypatch,
):
    engine = create_async_engine("sqlite+aiosqlite://")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(models.CloudComputeJob.__table__.create)
    monkeypatch.setattr(compute_dispatcher, "AsyncSessionLocal", sessions)
    now = datetime.now(timezone.utc)
    async with sessions() as db:
        job = models.CloudComputeJob(
            task_id=TASK,
            user_id=1,
            task_name=TASK_NAME,
            state="LAUNCHING",
            request={OPTIONS: {"capacity": "SPOT_PREFERRED", "isolated": True}},
            launch_config={"provider": "aws"},
            priority=0,
            created_at=now,
            queue_until=now,
            deadline=now + timedelta(minutes=10),
            reserved_microusd=570_000,
            rate_microusd_hour=570_000,
            execution_seconds=180,
            attempts=1,
        )
        db.add(job)
        await db.commit()

    class Uncertain:
        async def launch(self, _config, _request):
            raise TimeoutError()

    await compute_dispatcher.launch_reserved(job, Uncertain())
    async with sessions() as db:
        held = await db.get(models.CloudComputeJob, TASK)
        assert held.attempts == 1 and held.reserved_microusd == 570_000
        assert "spotFallback" not in held.launch_config

    class Rejected:
        async def launch(self, _config, _request):
            return LaunchResult(rejected=True, spot_unavailable=True)

    await compute_dispatcher.launch_reserved(job, Rejected())
    async with sessions() as db:
        recorded = await db.get(models.CloudComputeJob, TASK)
        assert recorded.reserved_microusd == 570_000 and recorded.attempts == 0
        assert compute_dispatcher.request_for(recorded).capacity == "ON_DEMAND"
    await engine.dispose()


@pytest.mark.asyncio
async def test_interruption_cost_uses_spot_rate_and_preserves_full_charge_when_unknown():
    job = SimpleNamespace(
        task_id=TASK,
        user_id=1,
        task_name=TASK_NAME,
        launch_config={},
        request={
            OPTIONS: {
                "capacity": "SPOT_PREFERRED",
                "spot_rate": 110_000,
                "disk_gib": 20,
                "disk_rate": 0,
                "public_ip": True,
            }
        },
        rate_microusd_hour=450_000,
        reserved_microusd=490_000,
        cancel_requested=False,
    )

    class EmptySession:
        async def scalar(self, _statement):
            return None

    await compute_dispatcher.close_job(
        EmptySession(),
        job,
        "interrupted",
        execution=Execution(
            "ref", stopped=True, interrupted=True, billable_seconds=1800
        ),
    )
    assert job.spent_microusd == 57_500 and job.state == "CLOSED"
    await compute_dispatcher.close_job(
        EmptySession(), job, "unknown", execution=Execution("ref", stopped=True)
    )
    assert job.spent_microusd == job.reserved_microusd


def test_batch_definition_is_secretless_and_research_cannot_write_candidates():
    from pathlib import Path

    template = (Path(__file__).resolve().parents[1] / "infra/aws/stack.yml").read_text(
        encoding="utf-8"
    )
    pipeline = template.split("  PipelineDefinition:", 1)[1].split(
        "  TradingLaunchTemplate:", 1
    )[0]
    research = template.split("  ComputeDefinition:", 1)[1].split(
        "  AIComputeDefinition:", 1
    )[0]
    ai = template.split("  AIComputeDefinition:", 1)[1].split(
        "  PipelineExecutionRole:", 1
    )[0]
    role = template.split("  ComputeTaskRole:", 1)[1].split("  DispatcherPolicy:", 1)[0]
    assert all(
        marker not in pipeline
        for marker in ("TaskRoleArn", "Secrets:", "POSTGRES_", "REDIS_", "VERTEX")
    )
    assert "CLOUD_VERTEX_CREDENTIALS_JSON" not in research
    assert "CLOUD_VERTEX_CREDENTIALS_JSON" in ai
    assert "HistoryCandidates.Arn" not in role


def test_incremental_processes_two_noncontiguous_days_in_existing_month(
    tmp_path, monkeypatch
):
    from functools import partial
    from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    from zipfile import ZipFile

    import pandas as pd
    from scripts import download_pipeline as pipeline

    downloads = tmp_path / "downloads"
    market = tmp_path / "binance" / "futures"
    days = [date(2025, 6, 2), date(2025, 6, 4)]
    for day in days:
        candles = pd.date_range(str(day), periods=60, freq="1min", tz="UTC")
        trades = pd.date_range(
            candles[0] + pd.Timedelta(seconds=8), periods=360, freq="10s"
        )
        for kind, CSV, timeframe in [
            (
                "klines",
                pd.DataFrame(
                    {
                        "open_time": [int(t.timestamp() * 1000) for t in candles],
                        "open": 100.0,
                        "high": 102.0,
                        "low": 98.0,
                        "close": 101.0,
                        "volume": 3.0,
                    }
                ),
                "1m",
            ),
            (
                "aggTrades",
                pd.DataFrame(
                    {
                        "a": range(360),
                        "p": 101.0,
                        "q": 1.0,
                        "t": [int(t.timestamp() * 1000) for t in trades],
                        "m": False,
                    }
                ),
                None,
            ),
        ]:
            target = downloads / pipeline.TEMPLATES[kind]["daily"].format(
                symbol="BTCUSDT", timeframe=timeframe, date_str=day.isoformat()
            )
            target.parent.mkdir(parents=True, exist_ok=True)
            with ZipFile(target, "w") as saved:
                saved.writestr("data.csv", CSV.to_csv(index=False))
    with ThreadingHTTPServer(
        ("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=downloads)
    ) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            monkeypatch.setattr(
                pipeline,
                "BULK_DATA_DOWNLOAD_URL",
                f"http://127.0.0.1:{server.server_port}",
            )
            for day in days:
                pipeline.run_pipeline(
                    ["BTCUSDT"],
                    ["klines", "aggTrades"],
                    day,
                    day,
                    ["1m"],
                    base_path=market,
                    daily_archives=True,
                )
        finally:
            server.shutdown()
            thread.join(timeout=5)
    for kind in ("aggTrades", "klines_1s"):
        path = pipeline.get_target_path(
            "BTCUSDT", kind, partition_date=days[0], base_path=market
        )
        frame = pd.read_parquet(path)
        assert sorted(set(frame.index.date)) == days
        assert frame.index.is_unique
