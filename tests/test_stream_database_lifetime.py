from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from api import simulation_router
from api.routes import mcp


@pytest.mark.asyncio
async def test_mcp_releases_authentication_session_before_streaming(monkeypatch):
    db = SimpleNamespace(close=AsyncMock())

    async def auth_db():
        yield db

    async def stream(session, _base_path):
        db.close.assert_awaited_once()
        assert session.user_id == 42
        yield "data: ready\n\n"

    lookup = AsyncMock(return_value=SimpleNamespace(id=42, is_active=True))
    monkeypatch.setattr(mcp, "get_current_user_from_token", lookup)
    monkeypatch.setattr(mcp.sse_session_manager, "stream_session", stream)
    app = FastAPI()
    app.include_router(mcp.mcp_router)
    app.dependency_overrides[mcp.get_db] = auth_db
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://fixture"
    ) as client:
        response = await client.get(
            "/mcp/sse", headers={"Authorization": "Bearer synthetic"}
        )
    assert response.status_code == 200
    assert response.text == "data: ready\n\n"
    lookup.assert_awaited_once_with("synthetic", db)


@pytest.mark.asyncio
async def test_inspector_releases_authentication_session_before_streaming(monkeypatch):
    db = SimpleNamespace(close=AsyncMock())
    ownership_check = AsyncMock()
    monkeypatch.setattr(simulation_router, "inspector_in_cloud", lambda: True)
    monkeypatch.setattr(simulation_router, "cloud_inspector_task", ownership_check)

    def stream(task_id, *, cloud_owner):
        db.close.assert_awaited_once()
        ownership_check.assert_awaited_once_with("test-task", 42)
        return task_id, cloud_owner

    monkeypatch.setattr(
        simulation_router, "_simulation_inspector_stream_response", stream
    )
    result = await simulation_router.stream_existing_inspector_task(
        "test-task",
        SimpleNamespace(id=42),
        db,
    )
    assert result == ("test-task", 42)
