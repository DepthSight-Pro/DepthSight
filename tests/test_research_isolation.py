from datetime import datetime, timedelta, timezone
from contextlib import asynccontextmanager
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException

from infra.aws.compute import run_request
from infra.cloud_execution import ComputeRequest
from infra.research_execution import (
    OPTIONS,
    accepted,
    admitted,
    token_for,
    workload_for,
)


def test_pilot_release_gate_is_bound_to_job_owner(monkeypatch):
    monkeypatch.setenv("HUB_ISOLATED_RESEARCH_ACCEPTED", "turbo,precision")
    monkeypatch.setenv("HUB_ISOLATED_RESEARCH_PILOT_USER_ID", "12")
    monkeypatch.setenv("HUB_ISOLATED_RESEARCH_PILOT_WORKLOADS", "portfolio")
    job = SimpleNamespace(
        request={OPTIONS: {"version": 1, "workload": "portfolio"}},
        task_name="run_portfolio_backtest_task",
        user_id=12,
    )
    assert accepted("turbo", 13)
    assert not accepted("training", 12)
    assert not accepted("portfolio")
    assert admitted(job)
    job.user_id = 13
    assert not admitted(job)
    job.user_id = 12
    monkeypatch.delenv("HUB_ISOLATED_RESEARCH_PILOT_USER_ID")
    assert not admitted(job)


@pytest.mark.asyncio
async def test_inspector_progress_uses_the_same_keys_as_the_stream(monkeypatch):
    from api import redis_client
    from api.celery_app import (
        SIMULATION_INSPECTOR_STATE_TTL_SECONDS,
        _simulation_inspector_events_key,
        _simulation_inspector_state_key,
    )
    from api.research_jobs import SNAPSHOT, record_progress

    redis = AsyncMock()
    monkeypatch.setattr(redis_client, "get_redis_client", AsyncMock(return_value=redis))
    job = SimpleNamespace(
        task_id="test-inspector",
        task_name="run_simulation_inspector_task",
        request={
            OPTIONS: {"version": 1, "workload": "inspector"},
            SNAPSHOT: {"params": {"assets": ["0GUSDT"], "variants": ["oracle_entry"]}},
        },
    )
    event = {"type": "result", "asset": "0GUSDT", "variant": "oracle_entry"}
    await record_progress(
        None,
        job,
        None,
        {
            "inspector_event": event,
            "inspector_state": {"total": 1, "status": "SUCCESS"},
        },
    )

    key = _simulation_inspector_events_key(job.task_id)
    assert redis.eval.await_args.args[1:5] == (2, key, f"{key}:seen", 1)
    assert json.loads(redis.eval.await_args.args[5]) == event
    redis.setex.assert_awaited_once_with(
        _simulation_inspector_state_key(job.task_id),
        SIMULATION_INSPECTOR_STATE_TTL_SECONDS,
        json.dumps({"total": 1, "status": "PROGRESS", "task_id": job.task_id}),
    )
    redis.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_celery_watchdog_only_expires_local_jobs(
    monkeypatch, db_session, test_user
):
    import tasks
    from api.models import CloudComputeJob, Task

    owner = test_user.id
    now = datetime.now(timezone.utc)
    db_session.add_all(
        [
            Task(task_id="cloud-running", user_id=owner, status="RUNNING"),
            Task(task_id="local-zombie", user_id=owner, status="RUNNING"),
            CloudComputeJob(
                task_id="cloud-running",
                user_id=owner,
                state="ATTACHED",
                request={},
                priority=1,
                created_at=now,
                queue_until=now,
                reserved_microusd=10,
                rate_microusd_hour=10,
                execution_seconds=60,
            ),
        ]
    )
    await db_session.commit()

    @asynccontextmanager
    async def use_test_session():
        yield db_session

    monkeypatch.setattr(tasks, "get_isolated_worker_session", use_test_session)
    monkeypatch.setattr(tasks, "redis_client_for_tasks", None)
    monkeypatch.setattr(
        tasks.celery_app.control, "inspect", lambda: SimpleNamespace(active=lambda: {})
    )
    await tasks._async_watchdog_logic()

    from sqlalchemy import select

    statuses = dict(
        (await db_session.execute(select(Task.task_id, Task.status))).tuples().all()
    )
    assert statuses["cloud-running"] == "RUNNING"
    assert statuses["local-zombie"] == "FAILED"


def test_generation_forwards_http_replay_key_to_cloud_admission(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api import ai_workflows
    from api.routes import strategies

    queue = AsyncMock(return_value="a" * 32)
    monkeypatch.setattr(ai_workflows, "queue_cloud_workload", queue)
    monkeypatch.setattr(ai_workflows, "uses_cloud_compute", lambda: True)
    monkeypatch.setattr(
        ai_workflows, "get_redis_client", AsyncMock(return_value=AsyncMock())
    )
    app = FastAPI()
    app.post("/generate")(strategies.generate_strategy_from_text_endpoint)
    app.dependency_overrides[strategies.get_current_user] = lambda: SimpleNamespace(
        id=42
    )
    app.dependency_overrides[strategies.get_db] = lambda: AsyncMock()
    with TestClient(app) as client:
        response = client.post(
            "/generate",
            json={"text_prompt": "Offline EMA example"},
            headers={"Idempotency-Key": "same-ai-request"},
        )
    assert response.status_code == 202
    assert queue.await_args.kwargs["idempotency_key"] == "same-ai-request"


def test_release_gates_and_secretless_fargate_launch(monkeypatch):
    assert workload_for(None, {"params": {"backtest_engine": "kline"}}) == "precision"
    request = {OPTIONS: {"version": 1, "workload": "turbo"}}
    job = SimpleNamespace(request=request, task_name=None, user_id=12)
    monkeypatch.delenv("HUB_ISOLATED_RESEARCH_ACCEPTED", raising=False)
    assert not admitted(job)
    monkeypatch.setenv("HUB_ISOLATED_RESEARCH_ACCEPTED", "turbo")
    assert admitted(job) and not accepted("precision")
    assert not admitted(SimpleNamespace(request=request, task_name="tasks.train_model"))
    monkeypatch.setenv("HUB_RESEARCH_ORIGIN", "https://hub.invalid")
    monkeypatch.setenv("HUB_RESEARCH_SIGNING_KEY", "s" * 32)
    task_id = "1" * 32
    settings = {
        "taskDefinition": "shared:1",
        "researchDefinition": "scoped:2",
        "pipelineSecurityGroup": "isolated",
        "networkConfiguration": {
            "awsvpcConfiguration": {
                "securityGroups": ["shared"],
                "subnets": ["sandbox"],
            }
        },
    }
    execution = ComputeRequest(task_id, 2, 8192, 120, isolated_research=True)
    payload = run_request(settings, execution)
    assert payload["taskDefinition"] == "scoped:2"
    assert payload["networkConfiguration"]["awsvpcConfiguration"]["securityGroups"] == [
        "isolated"
    ]
    env = {
        item["name"]: item["value"]
        for item in payload["overrides"]["containerOverrides"][0]["environment"]
    }
    assert env == {
        "RESEARCH_HUB_ORIGIN": "https://hub.invalid",
        "RESEARCH_JOB_TOKEN": token_for(task_id, "s" * 32),
    }
    with pytest.raises(ValueError, match="separate research"):
        run_request({**settings, "researchDefinition": "shared:2"}, execution)


def test_partition_cannot_escape_admitted_market_symbol_or_dates(monkeypatch):
    from api.research_jobs import SNAPSHOT, history_object, history_scope, output_limit

    monkeypatch.setenv("CLOUD_HISTORY_BUCKET", "sandbox")
    scope = history_scope(
        {
            "symbol": "ETHUSDT",
            "start_date": "2024-01-01",
            "end_date": "2024-01-02",
            "l2_storage_path": True,
        },
        "precision",
    )
    job = SimpleNamespace(
        request={
            OPTIONS: {"workload": "precision"},
            SNAPSHOT: {"history": scope, "history_version": "v1"},
        }
    )
    key = "binance/futures/ETHUSDT/kline_1m/2024-01-02.parquet"
    assert history_object(job, key, Mock()) == ("sandbox", f"history/v1/{key}")
    for foreign in (
        key.replace("ETHUSDT", "XRPUSDT"),
        key.replace("futures", "spot"),
        key.replace("01-02", "01-03"),
        "../result.json",
    ):
        with pytest.raises(HTTPException) as denied:
            history_object(job, foreign, Mock())
        assert denied.value.status_code == 403
    with pytest.raises(HTTPException):
        output_limit(job, "model.pkl")


@pytest.mark.asyncio
async def test_result_import_replay_does_not_create_backtest_twice(monkeypatch):
    from api.cloud_compute import ATTACHED, CLOSED, utc_now
    from api.research_jobs import SNAPSHOT
    from api.routes import research_worker as routes
    from infra.research_protocol import Result

    secret = "s" * 32
    task_id, ref = "a" * 32, "worker-A"
    monkeypatch.setenv("HUB_RESEARCH_SIGNING_KEY", secret)
    monkeypatch.setenv("HUB_ISOLATED_RESEARCH_ACCEPTED", "turbo")
    job = SimpleNamespace(
        request={OPTIONS: {"version": 1, "workload": "turbo"}, SNAPSHOT: {}},
        user_id=7,
        task_name=None,
        state=ATTACHED,
        deadline=utc_now() + timedelta(seconds=30),
        execution_ref=ref,
        cancel_requested=False,
        claimed_at=utc_now(),
    )
    task = SimpleNamespace(status="RUNNING")
    db = SimpleNamespace(
        scalar=AsyncMock(side_effect=[job, task, job, task, job, task, job]),
        commit=AsyncMock(),
    )
    importer = AsyncMock(return_value={"ETHUSDT": {"run_id": "test"}})
    monkeypatch.setattr(routes, "import_backtest", importer)
    monkeypatch.setattr(routes, "load_result", lambda _: Result(data={}))

    class Command:
        async def stream(self):
            yield b'{"ref":"worker-A"}'

    auth = "Bearer " + token_for(task_id, secret)
    for _ in range(2):
        assert (
            await routes.research_command(task_id, "complete", Command(), auth, db)
        )["accepted"]
    assert task.status == "COMPLETED"
    job.state, job.deadline = CLOSED, utc_now() - timedelta(seconds=1)
    assert (await routes.research_command(task_id, "complete", Command(), auth, db))[
        "accepted"
    ]
    importer.assert_awaited_once()
    db.commit.assert_awaited_once()
    job.execution_ref = "other-execution"
    with pytest.raises(HTTPException) as denied:
        await routes.research_command(task_id, "complete", Command(), auth, db)
    assert denied.value.status_code == 409


def test_worker_serializes_dates_without_emitting_non_finite_numbers():
    from infra.research_worker import json_safe

    stamp = datetime(2026, 1, 1, tzinfo=timezone.utc)
    assert json_safe({"fill": {"timestamp": stamp, "trace": [float("nan")]}}) == {
        "fill": {"timestamp": stamp.isoformat(), "trace": [None]},
    }


@pytest.mark.asyncio
async def test_autopilot_trial_sticks_to_owner_symbol_range_and_original_params(
    monkeypatch,
):
    from api.research_jobs import (
        SNAPSHOT,
        TRIALS,
        admit_trial,
        history_object,
        history_scope,
    )

    monkeypatch.setenv("CLOUD_HISTORY_BUCKET", "sandbox")
    owner = {"id": 7, "plan": "pro"}
    original = {
        "symbol": "ETHUSDT",
        "start_date": "2024-01-01",
        "end_date": "2024-01-31",
        "max_iterations": 1,
    }
    job = SimpleNamespace(
        task_id="b" * 32,
        request={
            OPTIONS: {"workload": "autopilot"},
            SNAPSHOT: {
                "params": original,
                "ai": {"user": owner},
                "history_version": "v1",
                "history": history_scope(original, "autopilot"),
            },
        },
    )
    monkeypatch.setattr(
        "api.research_jobs.read_trial_catalog",
        lambda _: [
            {
                "symbol": "ETHUSDT",
                "klines_1m": {"start_date": "2024-01-01", "end_date": "2024-01-31"},
            }
        ],
    )
    params = {
        "strategy_name": "VisualBuilderStrategy",
        "symbol": "ETHUSDT",
        "start_date": "2024-01-07",
        "end_date": "2024-01-12",
        "params": {"config": {"timeframe": "15m"}},
    }
    payload = {"iteration": 1, "params": params}
    first = await admit_trial(job, payload)
    assert await admit_trial(job, payload) == first
    assert list(job.request[TRIALS]) == ["1"]
    ok = "binance/futures/ETHUSDT/kline_1m/2024-01-12.parquet"
    assert history_object(job, ok, Mock())[1].endswith(ok)
    with pytest.raises(HTTPException, match="History partition"):
        history_object(job, ok.replace("01-12", "01-13"), Mock())
    with pytest.raises(HTTPException, match="already assigned"):
        await admit_trial(
            job, {"iteration": 1, "params": {**params, "end_date": "2024-01-11"}}
        )
    with pytest.raises(HTTPException, match="iteration limit"):
        await admit_trial(job, {"iteration": 2, "params": params})
    with pytest.raises(HTTPException, match="differs from the admitted target symbol"):
        await admit_trial(
            job, {"iteration": 1, "params": {**params, "symbol": "XRPUSDT"}}
        )

    intraday_job = SimpleNamespace(
        task_id="c" * 32,
        request={key: value for key, value in job.request.items() if key != TRIALS},
    )
    intraday = {
        **params,
        "start_date": "2024-01-07T06:00:00Z",
        "end_date": "2024-01-07T12:00:00Z",
    }
    record = await admit_trial(intraday_job, {"iteration": 1, "params": intraday})
    assert record["params"]["start_date"] == intraday["start_date"]
    assert record["params"]["end_date"] == intraday["end_date"]


@pytest.mark.asyncio
async def test_ai_capability_allows_only_admitted_steps_and_bounds_replays(monkeypatch):
    from api.cloud_compute import utc_now
    from api.research_ai import reserve_ai_step
    from api.research_jobs import SNAPSHOT

    monkeypatch.setenv("HUB_RESEARCH_AI_MAX_CALLS", "1")
    db = SimpleNamespace(commit=AsyncMock())
    job = SimpleNamespace(
        user_id=7,
        deadline=utc_now() + timedelta(seconds=30),
        request={SNAPSHOT: {"workload": "ai", "ai": {"operation": "chat"}}},
    )
    with pytest.raises(HTTPException, match="outside this workflow"):
        await reserve_ai_step(db, job, "memory-search", snapshot_key=SNAPSHOT)
    user_id, remaining, _ = await reserve_ai_step(
        db, job, "json", snapshot_key=SNAPSHOT
    )
    assert user_id == 7 and 0 < remaining <= 30
    with pytest.raises(HTTPException, match="operation limit"):
        await reserve_ai_step(db, job, "text", snapshot_key=SNAPSHOT)
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_autopilot_memory_replay_is_transactional_and_owner_bound(monkeypatch):
    from api.research_ai import write_ai_state
    from api.research_jobs import SNAPSHOT, TRIALS

    job = SimpleNamespace(
        user_id=7,
        request={
            SNAPSHOT: {"workload": "autopilot", "ai": {"operation": "autopilot"}},
            TRIALS: {"1": {"symbol": "ETHUSDT"}},
        },
    )
    insert = AsyncMock(return_value=SimpleNamespace(id="new"))
    monkeypatch.setattr("api.research_ai.crud.create_agent_memory", insert)
    db = SimpleNamespace(commit=AsyncMock())
    record = {
        "memory_type": "strategy_insight",
        "symbol": "ETHUSDT",
        "content": "owned",
        "outcome": "failure",
        "expires_at": (datetime.now(timezone.utc) + timedelta(days=30)).isoformat(),
    }
    command = {"iteration": 1, "kind": "strategy_insight", "record": record}
    with pytest.raises(HTTPException, match="requires an admitted trial"):
        await write_ai_state(db, job, "memory-write", {**command, "iteration": 2})
    with pytest.raises(HTTPException, match="outside the workflow policy"):
        await write_ai_state(
            db,
            job,
            "memory-write",
            {**command, "record": {**record, "symbol": "XRPUSDT"}},
        )
    for _ in range(2):
        assert await write_ai_state(db, job, "memory-write", command) == {"id": "new"}
    insert.assert_awaited_once()
    assert insert.await_args.kwargs["user_id"] == 7
    db.commit.assert_not_awaited()


def test_large_portfolio_result_uses_only_bounded_manifest_on_hub(monkeypatch):
    from contextlib import contextmanager
    from io import BytesIO
    from api import research_jobs
    from infra.object_storage import ObjectRead

    raw = b'{"files":[],"summary":{"portfolio_kpis":{"pnl":3,"other":"ignore"}}}'
    sizes = {"result.json": 128 * 1024**2, "manifest.json": len(raw)}
    job = SimpleNamespace(
        task_id="c" * 32,
        user_id=7,
        request={OPTIONS: {"workload": "portfolio"}, research_jobs.UPLOADS: sizes},
    )

    class Store:
        def size(self, bucket, key):
            return sizes[key.rsplit("/", 1)[1]]

        @contextmanager
        def open(self, bucket, key):
            assert key.endswith("/manifest.json"), (
                "large results must bypass Hub memory"
            )
            yield ObjectRead(BytesIO(raw), len(raw))

    monkeypatch.setenv("CLOUD_ARTIFACT_BUCKET", "fake")
    monkeypatch.setattr(research_jobs, "research_store", Store)
    result = research_jobs.load_result(job)
    assert result.archived and result.data == {"portfolio_kpis": {"pnl": 3}}


def test_enterprise_object_commands_preserve_condition_header():
    from infra.enterprise_storage import EnterpriseObjectStore

    client = Mock()
    client.request.side_effect = [{"url": "https://store.invalid/scoped"}, {"size": 12}]
    store = EnterpriseObjectStore(client)
    assert store.job_url("write", "artifacts", "owner/job/result.json", 120, size=12)
    assert store.size("artifacts", "owner/job/result.json") == 12
    assert client.request.call_args_list[0].kwargs["write_once"] is True
    assert client.request.call_args_list[0].kwargs["content_length"] == 12
    assert client.request.call_args_list[1].kwargs["operation"] == "size"


@pytest.mark.asyncio
async def test_backtest_import_persists_canonical_run_and_scoped_trade_ids(
    tmp_path, monkeypatch
):
    import json
    from contextlib import contextmanager
    from io import BytesIO
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from api import models, research_jobs
    from infra.object_storage import ObjectRead
    from infra.research_protocol import Result

    ts = datetime(2024, 1, 1, tzinfo=timezone.utc)
    trade = {
        "client_order_id": "worker-local-order",
        "direction": "LONG",
        "timestamp_entry": ts.isoformat(),
        "timestamp_exit": (ts + timedelta(minutes=1)).isoformat(),
        "entry_price": 100,
        "exit_price": 101,
        "quantity": 1,
        "pnl": 1,
        "commission": 0,
        "exit_reason": "TP",
    }
    fill = {"timestamp": ts.isoformat(), "price": 100, "quantity": 1, "type": "ENTRY"}
    spool = (
        json.dumps({"symbol": "ETHUSDT", "trade": trade, "fills": [fill]}) + "\n"
    ).encode()
    params = {
        "symbol": "ETHUSDT",
        "strategy_name": "VisualBuilderStrategy",
        "start_date": "2024-01-01",
        "end_date": "2024-01-02",
    }
    job = SimpleNamespace(
        task_id="d" * 32,
        user_id=7,
        request={
            OPTIONS: {"workload": "turbo"},
            research_jobs.SNAPSHOT: {"params": params, "initial_balance": 1000},
            research_jobs.UPLOADS: {"trades.ndjson": len(spool)},
        },
    )

    class Store:
        def size(self, bucket, key):
            return len(spool)

        @contextmanager
        def open(self, bucket, key):
            yield ObjectRead(BytesIO(spool), len(spool))

    monkeypatch.setenv("CLOUD_ARTIFACT_BUCKET", "fake")
    monkeypatch.setattr(research_jobs, "research_store", Store)
    monkeypatch.setattr(research_jobs, "finalize_runs", AsyncMock())
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'isolated.db'}")
    tables = [
        models.BacktestRun.__table__,
        models.BacktestTrade.__table__,
        models.BacktestTradeExecution.__table__,
    ]
    try:
        async with engine.begin() as conn:
            await conn.run_sync(
                lambda db: models.BacktestRun.metadata.create_all(db, tables=tables)
            )
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions.begin() as db:
            result = await research_jobs.import_backtest(
                db,
                job,
                Result(data={"ETHUSDT": {"trades": 1}}, files=["trades.ndjson"]),
                ts,
            )
        run_id = result["ETHUSDT"]["run_id"]
        async with sessions() as db:
            persisted_run = await db.get(models.BacktestRun, run_id)
            persisted_trade = await db.scalar(select(models.BacktestTrade))
            persisted_fill = await db.scalar(select(models.BacktestTradeExecution))
            assert persisted_run.status == "COMPLETED"
            assert persisted_trade.client_order_id == f"{run_id}:worker-local-order"
            assert persisted_trade.backtest_run_id == run_id
            assert persisted_fill.trade_id == persisted_trade.id
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_simulation_backtest_preserves_the_list_result_contract():
    from api.research_jobs import import_product
    from infra.research_protocol import Result

    job = SimpleNamespace(
        request={
            OPTIONS: {"workload": "simulation"},
            "operation": "backtest",
            "request": {"assets": ["ETHUSDT"]},
        }
    )
    data = [
        {"asset": "ETHUSDT", "kpis": {"trades": 1}, "trades": [], "equity_curve": []}
    ]
    now = datetime.now(timezone.utc)
    assert await import_product(None, job, Result(data=data), now) == data
    with pytest.raises(HTTPException, match="differs from the admitted assets"):
        await import_product(
            None, job, Result(data=[{**data[0], "asset": "XRPUSDT"}]), now
        )


@pytest.mark.asyncio
async def test_provider_proxy_refuses_external_media_before_calling_provider(
    monkeypatch,
):
    from api.research_ai import provider_turn

    connector = AsyncMock()
    monkeypatch.setattr("api.ai_assistant._strategy_chat_completion", connector)
    request = {
        "payload": {
            "max_tokens": 50,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image_url",
                            "image_url": {"url": "https://media.invalid/image"},
                        }
                    ],
                }
            ],
        }
    }
    with pytest.raises(HTTPException, match="Only inline research AI images"):
        await provider_turn(
            "chat-completion", request, {"provider": "openrouter", "model": "fixture"}
        )
    connector.assert_not_awaited()
