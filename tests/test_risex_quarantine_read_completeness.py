"""Recovery-only inventory reads: empty must mean complete, not malformed."""

from email.utils import formatdate
from types import SimpleNamespace
import time
from unittest.mock import AsyncMock

import pytest

from api.risex_quarantine_proof import RecoveryMarket, require_fresh_risex_response
from bot_module.exchanges.native.catalog import NativeVenueError
from bot_module.exchanges.native.public import NativePublicMarket


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path,params,body",
    [
        (
            "/v1/positions",
            {"page": "1", "page_size": "100"},
            {"positions": {}, "has_next_page": False},
        ),
        ("/v1/positions", {"page": "1"}, {"positions": [], "has_next_page": "false"}),
        ("/v1/positions", {"page": "1"}, {"positions": [], "has_next_page": True}),
        (
            "/v1/positions",
            {"page": "1", "page_size": "2"},
            {"positions": [{}], "has_next_page": True},
        ),
        ("/v1/positions", {"page": "2"}, {"positions": [], "has_next_page": False}),
        (
            "/v1/positions",
            {"page": "1", "page_size": "1"},
            {"positions": [{}, {}], "has_next_page": False},
        ),
        (
            "/v1/positions",
            {"page": "1"},
            {"positions": [], "has_next_page": False, "page": 2},
        ),
        ("/v1/orders/open", {"start_index": "0"}, {"orders": {}, "total_orders": 0}),
        ("/v1/orders/open", {"start_index": "0"}, {"orders": [], "total_orders": 1}),
        (
            "/v1/orders/open",
            {"start_index": "0"},
            {"orders": [], "total_orders": False},
        ),
        ("/v1/orders/open", {"start_index": "0"}, {"orders": []}),
        ("/v1/orders/open", {"start_index": "100"}, {"orders": [], "total_orders": 50}),
        (
            "/v1/orders/open",
            {"start_index": "100"},
            {"orders": [], "total_orders": 100},
        ),
        (
            "/v1/orders/open",
            {"start_index": "100"},
            {"orders": [{}, {}], "total_orders": 101},
        ),
        ("/v1/orders/open", {"limit": "2"}, {"orders": [{}], "total_orders": 2}),
        ("/v1/orders/open", {"limit": "1"}, {"orders": [{}, {}], "total_orders": 2}),
        (
            "/v1/orders/tpsl",
            [("page", "1"), ("limit", "100")],
            {"orders": {}, "total": "0"},
        ),
        ("/v1/orders/tpsl", [("page", "1")], {"orders": [], "total": "1"}),
        (
            "/v1/orders/tpsl",
            [("page", "2"), ("limit", "100")],
            {"orders": [], "total": 100},
        ),
        (
            "/v1/orders/tpsl",
            [("page", "2"), ("limit", "100")],
            {"orders": [{}, {}], "total": 101},
        ),
        (
            "/v1/orders",
            {"page": "1", "limit": "5"},
            {"orders": [], "has_next_page": True},
        ),
        (
            "/v1/orders",
            {"page": "1", "limit": "5"},
            {"orders": [{}], "has_next_page": True},
        ),
        (
            "/v1/orders",
            {"page": "1", "limit": "5"},
            {"orders": [None], "has_next_page": False},
        ),
        ("/v1/orders/open", {}, {"orders": [], "total_orders": "NaN"}),
        ("/v1/orders/open", {}, {"orders": [], "total_orders": "0.0"}),
        ("/v1/orders/open", {}, {"orders": [], "total_orders": 0.0}),
        ("/v1/orders/open", {}, {"orders": [], "total_orders": "0e2"}),
        (
            "/v1/orders/open",
            {},
            {"orders": [], "total_orders": 0, "has_next_page": True},
        ),
        ("/v1/orders/tpsl", {}, {"orders": [], "total": 0, "has_next_page": "false"}),
        ("/v1/orders/open", {}, {"data": []}),
    ],
)
async def test_recovery_rejects_incomplete_or_malformed_account_pages(
    monkeypatch, path, params, body
):
    monkeypatch.setattr(NativePublicMarket, "get", AsyncMock(return_value=body))
    with pytest.raises(NativeVenueError):
        await RecoveryMarket("risex_testnet").get(path, params=params)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path,params,body",
    [
        (
            "/v1/positions",
            {"page": "1", "page_size": "100"},
            {"positions": [], "has_next_page": False},
        ),
        (
            "/v1/orders",
            {"order_ids": "opaque-exact-id", "limit": "5"},
            {"orders": [{}], "has_next_page": False},
        ),
        (
            "/v1/orders/open",
            {"start_index": "0", "limit": "100"},
            {"orders": [], "total_orders": "0"},
        ),
        (
            "/v1/orders/tpsl",
            [
                ("page", "1"),
                ("limit", "100"),
                ("statuses", "ACCEPTED"),
                ("statuses", "TRIGGERED"),
                ("statuses", "PENDING"),
            ],
            {"orders": [], "total": 0},
        ),
        (
            "/v1/orders/open",
            {"start_index": "2", "limit": "2"},
            {"orders": [{}], "total_orders": 3},
        ),
        (
            "/v1/positions",
            {"page": "1", "page_size": "1"},
            {"positions": [{}], "has_next_page": True},
        ),
    ],
)
async def test_recovery_accepts_complete_well_shaped_pages(
    monkeypatch, path, params, body
):
    envelope = {"data": body}
    monkeypatch.setattr(NativePublicMarket, "get", AsyncMock(return_value=envelope))
    assert await RecoveryMarket("risex_testnet").get(path, params=params) is envelope


@pytest.mark.asyncio
async def test_ordinary_native_public_read_does_not_inherit_recovery_constraints(
    monkeypatch,
):
    # Mock only transport at the shared read boundary; RecoveryMarket adds
    # stricter policy, while the base adapter remains untouched.
    malformed = {"orders": {}, "total_orders": "0"}
    monkeypatch.setattr(NativePublicMarket, "get", AsyncMock(return_value=malformed))
    assert await NativePublicMarket("risex_testnet").get("/v1/orders/open") is malformed
    with pytest.raises(NativeVenueError):
        await RecoveryMarket("risex_testnet").get("/v1/orders/open")


@pytest.mark.asyncio
@pytest.mark.parametrize("age", ["-1", "1", "invalid"])
async def test_recovery_rejects_invalid_or_cached_age(age):
    params = SimpleNamespace(
        url=SimpleNamespace(path="/v1/orders/open"),
        response=SimpleNamespace(
            status=200,
            headers={
                "Date": formatdate(time.time(), usegmt=True),
                "Age": age,
            },
        ),
    )
    with pytest.raises(NativeVenueError):
        await require_fresh_risex_response(None, None, params)


@pytest.mark.asyncio
async def test_recovery_fresh_date_still_must_postdate_fenced_window():
    observed = int(time.time()) - 3
    params = SimpleNamespace(
        url=SimpleNamespace(path="/v1/orders/open"),
        response=SimpleNamespace(
            status=200,
            headers={
                "Date": formatdate(observed, usegmt=True),
                "Age": "0",
            },
        ),
    )
    # Fresh delivery but still too old for this recovery's signing cutoff.
    with pytest.raises(NativeVenueError, match="predates"):
        await require_fresh_risex_response(None, None, params, not_before=observed + 1)
    await require_fresh_risex_response(None, None, params, not_before=observed)
