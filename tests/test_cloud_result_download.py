from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import HTTPException, Response

from api import crud, models
from api.cloud_compute import ATTACHED, CLOSED, utc_now
from api.routes.tasks import get_cloud_result_artifact, get_task_status_endpoint
from bot_module import cloud_artifacts
from infra import compute_worker


@pytest.mark.asyncio
async def test_download_authorizes_only_owner_of_completed_cloud_result(
    db_session, test_user, monkeypatch
):
    monkeypatch.setenv("CLOUD_ARTIFACT_BUCKET", "fixture-objects")
    store = Mock()
    store.download_url.return_value = "https://fixture.test/signed"
    monkeypatch.setattr(cloud_artifacts, "store_for", lambda _: store)
    task_id = "fixture-compute-task"
    await crud.create_task(db_session, test_user.id, task_id, "backtest", {})
    db_session.add(
        models.CloudComputeJob(
            task_id=task_id,
            user_id=test_user.id,
            state=CLOSED,
            request={},
            priority=0,
            created_at=utc_now(),
            queue_until=utc_now(),
            reserved_microusd=1,
            rate_microusd_hour=1,
            execution_seconds=30,
            result_artifact=f"s3://fixture-objects/artifacts/{test_user.id}/{task_id}/result.json",
        )
    )
    await db_session.flush()
    response = Response()
    with pytest.raises(HTTPException) as processing:
        await get_cloud_result_artifact(task_id, response, test_user, db_session)
    assert processing.value.status_code == 404
    await crud.update_task_status(
        db_session, task_id, "COMPLETED", {"large": "value"}, None
    )
    with pytest.raises(HTTPException) as other_user:
        await get_cloud_result_artifact(
            task_id, response, SimpleNamespace(id=test_user.id + 1), db_session
        )
    assert other_user.value.status_code == 404
    store.download_url.assert_not_called()

    result = await get_cloud_result_artifact(task_id, response, test_user, db_session)
    assert result["data"] == {"url": "https://fixture.test/signed", "expires_in": 120}
    assert response.headers["Cache-Control"] == "private, no-store"
    store.download_url.assert_called_once_with(
        "fixture-objects",
        f"artifacts/{test_user.id}/{task_id}/result.json",
        f"depthsight-{task_id}.json",
        120,
    )


@pytest.mark.parametrize("target", ["another/result.json", "task/model.pkl"])
def test_download_rejects_another_task_or_model(target, monkeypatch):
    monkeypatch.setenv("CLOUD_ARTIFACT_BUCKET", "fixture-objects")
    with pytest.raises(ValueError, match="another result"):
        cloud_artifacts.result_download_url(
            f"s3://fixture-objects/artifacts/3/{target}", 3, "task", 120
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [False, True])
async def test_large_result_persisted_once_and_scoped_to_owner(
    db_session, test_user, monkeypatch, cancelled
):
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def session():
        yield db_session

    monkeypatch.setattr(compute_worker, "AsyncSessionLocal", session)
    monkeypatch.setenv("CLOUD_ARTIFACT_BUCKET", "fixture-objects")
    store = Mock()
    store.download_url.return_value = "https://fixture.test/signed"
    monkeypatch.setattr(cloud_artifacts, "store_for", lambda _: store)
    task_id = "synthetic-portfolio"
    reference = f"s3://fixture-objects/artifacts/{test_user.id}/{task_id}/result.json"
    await crud.create_task(db_session, test_user.id, task_id, "portfolio_backtest", {})
    job = models.CloudComputeJob(
        task_id=task_id,
        user_id=test_user.id,
        state=ATTACHED,
        request={},
        priority=0,
        created_at=utc_now(),
        queue_until=utc_now(),
        reserved_microusd=1,
        rate_microusd_hour=1,
        execution_seconds=30,
        cancel_requested=cancelled,
    )
    db_session.add(job)
    await db_session.commit()
    full = {"equity_curve": [["2026-12-05", 101]], "portfolio_kpis": {"total": 1}}
    assert (
        await compute_worker.persist_result(
            task_id, test_user.id, full, None, artifact=reference
        )
        is not cancelled
    )
    task = await crud.get_task(db_session, test_user.id, task_id)
    if cancelled:
        assert task.status == "REVOKED" and job.result_artifact is None
        return
    assert job.result_artifact == reference
    assert "equity_curve" not in task.results
    response = Response()
    result = await get_task_status_endpoint(
        task_id, response, test_user, db_session, True
    )
    assert result["data"].result_url == "https://fixture.test/signed"
    assert result["data"].results == {"portfolio_kpis": {"total": 1}}
    assert response.headers["Cache-Control"] == "private, no-store"
    another = SimpleNamespace(id=test_user.id + 1, username="synthetic-other")
    with pytest.raises(HTTPException) as unauthorized:
        await get_task_status_endpoint(task_id, Response(), another, db_session, True)
    assert unauthorized.value.status_code == 404
