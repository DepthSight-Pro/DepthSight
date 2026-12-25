import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from api import cloud_history_pipeline, simulation_router


@pytest.mark.asyncio
async def test_cloud_simulation_download_queues_user_candidate_only(monkeypatch):
    monkeypatch.setenv("HUB_COMPUTE_MODE", "fargate")
    monkeypatch.setenv("CLOUD_HISTORY_PIPELINE_BUCKET", "fixture-staging")
    queue = AsyncMock(return_value="queued-id")
    monkeypatch.setattr(cloud_history_pipeline, "queue_history_candidate", queue)

    def forbid_local(*args, **kwargs):
        pytest.fail("Cloud request reached the local downloader")

    monkeypatch.setattr(simulation_router, "ensure_data_for_period", forbid_local)
    request = simulation_router.DownloadDataRequest(
        symbols=["EthUsdt", " BTCUSDT ", "ethusdt"],
        start_date="2025-01-01",
        end_date="2025-01-02",
    )
    db = AsyncMock()
    response = await simulation_router.download_data(
        request, SimpleNamespace(id=99), db
    )
    assert response.status_code == 202
    assert json.loads(response.body) == {"status": "queued", "task_id": "queued-id"}
    args, kwargs = queue.await_args
    assert args[:2] == (db, 99)
    assert args[2]["symbols"] == ["BTCUSDT", "ETHUSDT"]
    assert args[2]["data_types"] == ["klines"]
    assert kwargs == {"operator": False}
    db.commit.assert_awaited_once()
