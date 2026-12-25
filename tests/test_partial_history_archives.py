"""Exercise the UTC archive worker, Hub verifier and immutable publisher offline."""

from base64 import b64encode
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from hashlib import sha256
import io
import json
import time
from types import SimpleNamespace
from urllib.parse import urlsplit
from zipfile import ZipFile

from botocore.exceptions import ClientError
from fastapi import HTTPException
import pandas as pd
import pytest
from requests import Response, Timeout
from requests.exceptions import HTTPError

from infra.aws.history_promotion import encode, publish_and_activate, validate_candidate
from infra.aws.storage import S3ObjectStore
from infra.history_incremental import ALLOW_ARCHIVE_GAPS, ARCHIVE_GAPS, plan_incremental
from infra.history_pipeline import stage_history
from scripts import download_pipeline as pipeline
from tests.test_history_promotion import MemoryS3, catalog

DAY = date(2026, 12, 2)
TASK = "c" * 32
OWNER = "123456789012"
BLOCKED = {"HIFIUSDT", "IPUSDT"}


def key(symbol, series, day=DAY):
    return f"binance/futures/{symbol}/{series}/{day}.parquet"


class ArchiveStore(MemoryS3):
    """In-memory S3 with the same not-found and immutable write semantics."""

    scheme = "s3"

    def head_object(self, **kwargs):
        kwargs.setdefault("ExpectedBucketOwner", OWNER)
        try:
            return super().head_object(**kwargs)
        except KeyError as exc:
            raise ClientError(
                {"ResponseMetadata": {"HTTPStatusCode": 404}}, "HeadObject"
            ) from exc

    def paginate(self, *, Bucket, Prefix, StartAfter):
        yield {
            "Contents": [
                {"Key": k, "Size": len(self.objects[Bucket, k][0])}
                for b, k in sorted(self.objects)
                if b == Bucket and k.startswith(Prefix) and k > StartAfter
            ]
        }

    def get_paginator(self, name):
        assert name == "list_objects_v2"
        return self

    def upload(self, bucket, path, file):
        self.put(bucket, path, file.read_bytes(), "*", {})

    def upload_with_sha256(self, bucket, path, file):
        self.upload(bucket, path, file)
        return b64encode(sha256(file.read_bytes()).digest()).decode("ascii")

    def manifest(self, task=TASK):
        return json.loads(
            self.objects["staging", f"candidates/{task}/candidate.json"][0]
        )

    def grants(self, task=TASK):
        prefix = f"candidates/{task}/"
        return {
            k.removeprefix(prefix): len(v[0])
            for (b, k), v in self.objects.items()
            if b == "staging" and k.startswith(prefix)
        }


@pytest.fixture
def store(monkeypatch):
    monkeypatch.setenv("CLOUD_HISTORY_BUCKET", "history")
    monkeypatch.setenv("CLOUD_HISTORY_VERSION", "base")
    monkeypatch.setenv("CLOUD_HISTORY_PREFIX", "history")
    monkeypatch.setenv("CLOUD_HISTORY_PIPELINE_BUCKET", "staging")
    monkeypatch.setenv("HUB_HISTORY_AUTO_PUBLISH", "true")
    s = ArchiveStore()
    s.objects["history", "history/base/catalog.json"] = (
        encode(catalog("2026-12-01")),
        {},
    )
    s.objects["history", "history/active.json"] = (encode({"version": "base"}), {})
    return s


def request_for(*symbols):
    return {
        "symbols": list(symbols),
        "data_types": ["klines", "aggTrades", "open_interest", "bookDepth"],
        "timeframes": ["1m"],
        "delete_aggtrades": True,
        "enrich_only": False,
        "auto_publish": True,
        ALLOW_ARCHIVE_GAPS: True,
    }


@lru_cache
def archive_zip(series, day):
    index = pd.date_range(pd.Timestamp(day, tz="UTC"), periods=1440, freq="min")
    millis = list(index.as_unit("ms").asi8)
    if series == "klines":
        df = pd.DataFrame(
            dict(
                open_time=millis,
                open=100.0,
                high=101.0,
                low=99.0,
                close=100.0,
                volume=12.0,
            )
        )
    elif series == "aggTrades":
        df = pd.DataFrame(
            dict(price=100.0, quantity=2.0, transact_time=millis, is_buyer_maker=False)
        )
    elif series == "metrics":
        df = pd.DataFrame(
            dict(
                create_time=index,
                symbol="BTCUSDT",
                sum_open_interest=2.0,
                sum_open_interest_value=200.0,
            )
        )
    else:
        assert series == "bookDepth"
        df = pd.DataFrame(
            dict(timestamp=index, percentage=1, depth=3.0, notional=300.0)
        )
    buffer = io.BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr("fixture.csv", df.to_csv(index=False))
    return buffer.getvalue()


@pytest.fixture
def binance(monkeypatch):
    observed, missing = [], set(BLOCKED)

    def get(url, **kwargs):
        path = urlsplit(url).path.split("/")
        series, symbol, day = path[5], path[6], path[-1][-14:-4]
        observed.append((series, symbol, day))
        response = Response()
        response.url = url
        if symbol in missing and series != "klines":
            response.status_code = 404
            response._content = b""
        else:
            response.status_code = 200
            response._content = archive_zip(series, day)
        return response

    monkeypatch.setattr(pipeline.requests, "Session", lambda: SimpleNamespace(get=get))
    monkeypatch.setattr(
        pipeline, "time", SimpleNamespace(sleep=lambda _: None, time_ns=time.time_ns)
    )
    return observed, missing


def activate(store, task=TASK, *, request, base="base"):
    return publish_and_activate(
        store,
        OWNER,
        "staging",
        "history",
        "history",
        base,
        task,
        expected_request=request,
    )


def test_real_archives_to_verified_partial_publication(store, binance, monkeypatch):
    from api.routes import pipeline_worker

    plan = plan_incremental(
        request_for("BTCUSDT", "HIFIUSDT", "IPUSDT"),
        DAY,
        first=DAY,
        store=S3ObjectStore(store),
    )
    result = stage_history(TASK, plan, lambda *_: None, store=store)
    manifest = store.manifest()
    assert result["objects"] == 4
    expected = {
        key(symbol, series): source
        for symbol in BLOCKED
        for series, source in {
            "kline_1m": "aggTrade",
            "klines_1s": "aggTrade",
            "open_interest": "open_interest",
            "bookDepth": "bookDepth",
        }.items()
    }
    assert manifest[ARCHIVE_GAPS] == expected
    assert result[ARCHIVE_GAPS] == expected
    assert set(manifest["objects"]) == {
        key("BTCUSDT", t)
        for t in ("kline_1m", "klines_1s", "open_interest", "bookDepth")
    }
    assert all("/aggTrade/" not in k for k in store.grants())
    minute = io.BytesIO(
        store.objects["staging", f"candidates/{TASK}/" + key("BTCUSDT", "kline_1m")][0]
    )
    df = pd.read_parquet(minute)
    assert len(df) == 1440 and df[pipeline.ENRICHMENT_MARKER_COLUMN].notna().all()
    monkeypatch.setattr(pipeline_worker, "S3ObjectStore", lambda: S3ObjectStore(store))
    verified = pipeline_worker.verify_candidate(TASK, plan, store.grants())
    assert verified["coverage"] == "partial"
    assert verified["archive_gaps"] == expected
    assert verified["publication"] == "pending"
    with pytest.raises(HTTPException, match="unaccounted uploads"):
        pipeline_worker.verify_candidate(
            TASK, plan, {**store.grants(), key("HIFIUSDT", "bookDepth"): 1}
        )
    version = activate(store, request=plan)
    assert activate(store, request=plan) == version
    assert len(store.copies) == 4
    current = json.loads(store.objects["history", "history/active.json"][0])
    assert current["version"] == version
    rows = json.loads(store.objects["history", f"history/{version}/catalog.json"][0])
    assert len(rows) == 1 and rows[0]["symbol"] == "BTCUSDT"
    assert rows[0]["klines_1m"]["end_date"] == f"{DAY}T23:59:00+00:00"
    assert rows[0]["has_oi"] and rows[0]["has_depth"] and rows[0]["has_klines_1s"]


def test_all_404_is_not_a_publication_then_retries_exact_older_partitions(
    store, binance
):
    request = request_for("HIFIUSDT")
    plan = plan_incremental(request, DAY, first=DAY, store=S3ObjectStore(store))
    outcome = stage_history(TASK, plan, lambda *_: None, store=store)
    assert outcome["objects"] == 0 and len(outcome[ARCHIVE_GAPS]) == 4
    assert activate(store, request=plan) == "base"
    assert not store.copies and not any("overlay-" in k for _, k in store.objects)
    cooldown = plan_incremental(
        request,
        DAY,
        first=DAY,
        cooldown=outcome[ARCHIVE_GAPS],
        store=S3ObjectStore(store),
    )
    assert (
        not cooldown["missing_partitions"] and len(cooldown["deferred_partitions"]) == 4
    )
    binance[1].clear()
    newer = DAY + timedelta(days=19)
    seq = plan_incremental(
        request,
        newer,
        first=newer,
        retries=outcome[ARCHIVE_GAPS],
        store=S3ObjectStore(store),
    )
    assert len(seq["retry_partitions"]) == 4
    retry = "d" * 32
    stage_history(retry, seq, lambda *_: None, store=store)
    version = activate(store, retry, request=seq)
    assert len(store.copies) == 8
    rows = json.loads(store.objects["history", f"history/{version}/catalog.json"][0])
    hifi = next(entry for entry in rows if entry["symbol"] == "HIFIUSDT")
    assert hifi["klines_1m"]["end_date"] == f"{DAY}T23:59:00+00:00"
    assert (
        plan_incremental(
            request,
            newer,
            first=newer,
            retries=outcome[ARCHIVE_GAPS],
            store=S3ObjectStore(store),
        )["missing_partitions"]
        == []
    )


@pytest.mark.parametrize("status", [403, 429, 500])
def test_non_404_is_not_a_gap(status):
    response = Response()
    response.status_code = status
    response.url = "https://data.binance.vision/"
    observed = []
    with pytest.raises(HTTPError):
        pipeline.download_and_process(
            SimpleNamespace(get=lambda *a, **k: response),
            "HIFIUSDT",
            "aggTrades",
            None,
            DAY,
            "daily",
            on_archive_404=lambda *entry: observed.append(entry),
        )
    assert not observed


@pytest.mark.parametrize("error", [Timeout, ValueError])
def test_timeout_or_parse_error_is_not_a_gap(monkeypatch, error):
    response = Response()
    response.status_code = 200
    response.url = "https://data.binance.vision/"
    response._content = b"invalid ZIP"

    def fail(*a, **k):
        raise error("fixture")

    get = fail if error is Timeout else lambda *a, **k: response
    if error is ValueError:
        monkeypatch.setattr(pipeline.zipfile, "ZipFile", fail)
    observed = []
    with pytest.raises(error):
        pipeline.download_and_process(
            SimpleNamespace(get=get),
            "IPUSDT",
            "aggTrades",
            None,
            DAY,
            "daily",
            on_archive_404=lambda *entry: observed.append(entry),
        )
    assert not observed


def test_manifest_rejects_extra_overlap_fake_and_unreported_partitions(store):
    p = plan_incremental(
        request_for("BTCUSDT"), DAY, first=DAY, store=S3ObjectStore(store)
    )
    objects = dict.fromkeys(p["missing_partitions"], 101)
    base = {"request": p, "objects": objects, ARCHIVE_GAPS: {}}
    assert validate_candidate(base) == objects
    removed = key("BTCUSDT", "kline_1m")
    subset = {k: v for k, v in objects.items() if k != removed}
    for manifest in [
        {**base, "objects": {**objects, key("IPUSDT", "kline_1m"): 1}},
        {**base, ARCHIVE_GAPS: {removed: "aggTrade"}},
        {**base, "objects": subset},
        {**base, "objects": subset, ARCHIVE_GAPS: {removed: "open_interest"}},
        {**base, "request": {k: v for k, v in p.items() if k != ALLOW_ARCHIVE_GAPS}},
    ]:
        with pytest.raises(ValueError):
            validate_candidate(manifest)


def test_partial_publish_rejects_request_and_does_not_replace_existing(store, binance):
    p = plan_incremental(
        request_for("BTCUSDT"), DAY, first=DAY, store=S3ObjectStore(store)
    )
    stage_history(TASK, p, lambda *_: None, store=store)
    with pytest.raises(ValueError, match="does not match the admitted job"):
        activate(store, request={**p, "symbols": ["ETHUSDT"]})
    store.objects["history", "history/base/" + key("BTCUSDT", "kline_1m")] = (
        b"good",
        {},
    )
    with pytest.raises(ValueError, match="replace an existing partition"):
        activate(store, request=p)
    assert not store.copies


@pytest.mark.asyncio
async def test_daily_schedule_retries_one_failed_job_after_cooldown():
    from api import history_schedule

    now = datetime(2026, 12, 25, 6, 15, tzinfo=timezone.utc)
    marker = SimpleNamespace(
        value={"date": str(now.date()), "task_id": TASK, "attempt": 1}
    )
    job = SimpleNamespace(
        state="CLOSED", created_at=now, stopped_at=now - timedelta(minutes=29)
    )
    task = SimpleNamespace(status="FAILED", completed_at=job.stopped_at, results={})

    async def get(*args):
        return job

    async def scalar(*args):
        return task

    db = SimpleNamespace(get=get, scalar=scalar)
    assert await history_schedule.daily_attempt(db, marker, now) is None
    assert (
        await history_schedule.daily_attempt(db, marker, now + timedelta(minutes=1))
        == 2
    )
    marker.value["attempt"] = 2
    assert (
        await history_schedule.daily_attempt(db, marker, now + timedelta(days=1)) == 1
    )
    assert (
        await history_schedule.daily_attempt(db, marker, now + timedelta(hours=1))
        is None
    )
    marker.value["attempt"] = 1
    task.status = "COMPLETED"
    task.results = {"publication": "deferred"}
    assert (
        await history_schedule.daily_attempt(db, marker, now + timedelta(hours=1))
        is None
    )


@pytest.mark.asyncio
async def test_isolated_complete_and_dispatcher_publish_exact_scoped_result(
    store,
    binance,
    monkeypatch,
):
    import httpx
    from fastapi import FastAPI
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from api import models
    from api.cloud_compute import ATTACHED, CLOSED
    from api.cloud_history_pipeline import archive_retry_state
    from api.routes import pipeline_worker
    from infra import history_maintenance
    from infra.history_pipeline import TASK_NAME
    from infra.pipeline_execution import OPTIONS, UPLOADS, token_for

    secret = "offline-test-isolated-history-capability-secret"
    now = datetime(2026, 12, 25, 6, tzinfo=timezone.utc)
    monkeypatch.setenv("HUB_PIPELINE_ISOLATED", "true")
    monkeypatch.setenv("HUB_PIPELINE_SIGNING_KEY", secret)
    monkeypatch.setenv("HUB_HISTORY_PUBLISH_ACCOUNT", OWNER)
    monkeypatch.setattr(pipeline_worker, "utc_now", lambda: now)
    monkeypatch.setattr(pipeline_worker, "S3ObjectStore", lambda: S3ObjectStore(store))
    monkeypatch.setattr(
        history_maintenance, "S3ObjectStore", lambda: S3ObjectStore(store)
    )
    p = plan_incremental(
        request_for("BTCUSDT", "HIFIUSDT"), DAY, first=DAY, store=S3ObjectStore(store)
    )
    stage_history(TASK, p, lambda *_: None, store=store)

    engine = create_async_engine("sqlite+aiosqlite://")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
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
        db.add(
            models.User(
                id=1,
                username="offline",
                email="fixture@example.invalid",
                hashed_password="fixture",
                role="admin",
                is_active=True,
            )
        )
        db.add(
            models.Task(
                task_id=TASK, user_id=1, task_type="data_pipeline", status="RUNNING"
            )
        )
        db.add(
            models.CloudComputeJob(
                task_id=TASK,
                user_id=1,
                task_name=TASK_NAME,
                state=ATTACHED,
                request={**p, OPTIONS: {"isolated": True}, UPLOADS: store.grants()},
                priority=9,
                created_at=now,
                queue_until=now,
                claimed_at=now,
                deadline=now + timedelta(minutes=90),
                execution_ref="offline-fixture",
                reserved_microusd=100,
                rate_microusd_hour=100,
                execution_seconds=5400,
            )
        )
        await db.commit()

    async def session():
        async with sessions() as db:
            yield db

    app = FastAPI()
    app.include_router(pipeline_worker.router)
    app.dependency_overrides[pipeline_worker.get_db] = session
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://fixture.invalid",
    ) as client:
        root = f"/api/internal/v1/history-worker/{TASK}/"
        auth = {"Authorization": "Bearer " + token_for(TASK, secret)}
        payload = {"ref": "offline-fixture"}
        assert (await client.post(root + "complete", json=payload)).status_code == 403
        response = await client.post(root + "complete", json=payload, headers=auth)
        assert response.status_code == 200, response.text

    async with sessions() as db:
        from sqlalchemy import select

        task = await db.scalar(select(models.Task).where(models.Task.task_id == TASK))
        assert task.status == "COMPLETED" and task.results["coverage"] == "partial"
        assert task.results["publication"] == "pending"
        job = await db.get(models.CloudComputeJob, TASK)
        job.state = CLOSED
        await db.commit()
    monkeypatch.setattr(history_maintenance, "AsyncSessionLocal", sessions)
    await history_maintenance.publish_pending()
    async with sessions() as db:
        task = await db.scalar(select(models.Task).where(models.Task.task_id == TASK))
        assert task.results["publication"] == "active"
        assert str(task.results["history_version"]).startswith("overlay-")
        gaps = set(task.results[ARCHIVE_GAPS])
        assert not (await archive_retry_state(db, now))["retries"]
        assert (await archive_retry_state(db, now))["cooldown"] == gaps
        assert (await archive_retry_state(db, now + timedelta(days=4)))[
            "retries"
        ] == gaps
    assert len(store.copies) == 4
    await engine.dispose()


@pytest.mark.asyncio
async def test_daily_admission_advances_past_stale_catalogue(
    binance,
    store,
    monkeypatch,
):
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock

    from api import cloud_history_pipeline, history_schedule, models
    from api.routes import admin
    from infra import history_incremental

    old = DAY - timedelta(days=90)
    pending = key("HIFIUSDT", "bookDepth", old)
    now = datetime.now(timezone.utc)
    yesterday = now.date() - timedelta(days=1)
    monkeypatch.setenv("HUB_PIPELINE_ISOLATED", "true")
    monkeypatch.setattr(history_schedule, "utc_now", lambda: now)
    monkeypatch.setattr(history_schedule, "hold_compute_lock", AsyncMock())
    monkeypatch.setattr(admin, "_uses_cloud_pipeline", lambda: True)
    monkeypatch.setattr(
        admin,
        "get_data_pipeline_storage_info",
        AsyncMock(
            return_value={
                "symbols": [
                    {"symbol": symbol, "klines_1m": {"end_date": str(old)}}
                    for symbol in ("BTCUSDT", "HIFIUSDT", "IPUSDT")
                ]
            }
        ),
    )
    monkeypatch.setattr(
        history_incremental, "S3ObjectStore", lambda: S3ObjectStore(store)
    )
    queue = AsyncMock(return_value=TASK)
    monkeypatch.setattr(cloud_history_pipeline, "queue_history_candidate", queue)
    monkeypatch.setattr(
        cloud_history_pipeline,
        "archive_retry_state",
        AsyncMock(return_value={"cooldown": set(), "retries": {pending}}),
    )

    admin_user = SimpleNamespace(id=6, is_active=True, role="admin")
    marker = None

    async def get(model, identifier):
        if model is models.User:
            return admin_user
        return (
            marker
            if model is models.SystemSetting
            else SimpleNamespace(state="ATTACHED")
        )

    async def merge(record):
        nonlocal marker
        marker = record

    db = SimpleNamespace(get=get, merge=merge, commit=AsyncMock())

    @asynccontextmanager
    async def sessions():
        yield db

    monkeypatch.setattr(history_schedule, "AsyncSessionLocal", sessions)
    await history_schedule.admit_daily_scan(admin_user.id)
    await history_schedule.admit_daily_scan(admin_user.id)
    queue.assert_awaited_once()
    request = queue.await_args.args[2]
    assert request["end_date"] == str(yesterday)
    assert request["start_date"] == str(yesterday - timedelta(days=30))
    assert request["retry_partitions"] == [pending]
    assert set(request["symbols"]) == {"BTCUSDT", "HIFIUSDT", "IPUSDT"}
    assert request[ALLOW_ARCHIVE_GAPS] is True and request["auto_publish"] is True
    assert pending in request["missing_partitions"]
    assert marker.value == {"date": str(now.date()), "task_id": TASK, "attempt": 1}
