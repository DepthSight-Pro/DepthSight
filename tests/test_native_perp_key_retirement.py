"""Exercise RISEx key replacement through actual FastAPI routes."""

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, insert, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api import models
from api.auth import get_current_user
from api.database import Base, get_db
from api.native_wallet_store import bindings, metadata, sessions as wallet_sessions
from api.redis_client import get_redis_client
from api.routes.api_keys import api_keys_router
from api.security import encrypt_data, hash_data
from bot_module.exchanges.native.accounts import NativeAccounts
from bot_module.exchanges.native.catalog import NativeVenueError, network_for
from bot_module.exchanges.native.ownership_bridge import account_scope
from bot_module.exchanges.native.public import NativePublicMarket
from bot_module.exchanges.native.wallet_protocol import OwnerProtocol
from bot_module.trading_ownership import now

KEY_URL = "/api/v1/config/api-keys"
RISEx_OWNER = "0x" + "a1" * 20
RISEx_OLD = "0x" + "b2" * 20
RISEx_NEW = "0x" + "c3" * 20
DELEGATE_FIXTURE = "0x" + "31" * 32
BUILDER_FIXTURE = "0x" + "d4" * 20


@pytest_asyncio.fixture
async def api_session(monkeypatch):
    monkeypatch.setenv("DEPTH_NATIVE_WALLET_ONBOARDING", "both")
    for field, value in {
        "ID": "146",
        "SLUG": "fixture",
        "RECIPIENT": BUILDER_FIXTURE,
        "MAX_UNITS": "500",
    }.items():
        monkeypatch.setenv("DEPTH_RISEX_MAINNET_BUILDER_" + field, value)
    monkeypatch.setattr(OwnerProtocol, "verify_fee", AsyncMock(return_value=500))
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")

    @event.listens_for(engine.sync_engine, "connect")
    def enforce_foreign_keys(dbapi, _):
        dbapi.execute("PRAGMA foreign_keys=ON")

    async with engine.begin() as conn:
        await conn.run_sync(
            lambda db: Base.metadata.create_all(
                db,
                tables=[
                    m.__table__
                    for m in (
                        models.User,
                        models.ApiKey,
                        models.TradingAccountOwner,
                        models.TradingOrderWrite,
                        models.TradingHedgeClose,
                    )
                ],
            )
        )
        await conn.run_sync(
            lambda db: metadata.create_all(db, tables=[wallet_sessions, bindings])
        )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    user = models.User(
        id=1,
        username="wallet-fixture",
        email="wallet@fixture.example",
        hashed_password="not-a-password",
        is_active=True,
        role="admin",
        plan="pro",
    )
    async with sessions.begin() as db:
        db.add(user)
        await db.flush()
        # The production PostgreSQL sequence does not reuse a deleted ID.
        db.add(
            models.ApiKey(
                id=99,
                name="unrelated",
                user_id=user.id,
                exchange="bybit",
                encrypted_api_key="unrelated",
                encrypted_api_secret="unrelated",
                key_prefix="unrelated",
                is_active=False,
            )
        )

    async def get_test_db():
        async with sessions() as db:
            yield db

    api = FastAPI()
    api.include_router(api_keys_router)
    redis = SimpleNamespace(publish=AsyncMock(return_value=1))
    api.dependency_overrides.update(
        {
            get_db: get_test_db,
            get_current_user: lambda: user,
            get_redis_client: lambda: redis,
        }
    )
    try:
        async with AsyncClient(
            transport=ASGITransport(app=api), base_url="http://test"
        ) as client:
            yield client, sessions, user, redis
    finally:
        await engine.dispose()


async def _native_key(
    sessions, uid, *, exchange="risex", active=False, owner_state="recovery_needed"
):
    network = network_for(exchange)
    address, owner, delegate = (
        (RISEx_OWNER, RISEx_OWNER, RISEx_OLD)
        if network.venue == "risex"
        else ("0x" + "11" * 32, "0x" + "22" * 32, "0x" + "33" * 32)
    )
    async with sessions.begin() as db:
        db.add(
            models.ApiKey(
                id=10,
                user_id=uid,
                name="old wallet",
                exchange=exchange,
                encrypted_api_key=encrypt_data("native-wallet-pointer:binding-fixture"),
                encrypted_api_secret=encrypt_data("native-binding-only"),
                api_key_hash=hash_data(exchange + ":" + address),
                key_prefix=address[:10],
                is_active=active,
                status="valid",
            )
        )
        await db.flush()
        await db.execute(
            insert(bindings).values(
                id="binding-fixture",
                user_id=uid,
                venue=network.venue,
                network=network.name,
                chain_id=network.chain_id,
                owner=owner,
                account=address,
                delegate=delegate,
                sealed_key=encrypt_data(DELEGATE_FIXTURE),
                runtime_key_id=10,
                fee_units=0,
                expires_at=int(time.time()) + (1800 if active else -10),
            )
        )
        if owner_state:
            db.add(
                models.TradingAccountOwner(
                    api_key_id=10,
                    user_id=uid,
                    account_scope=account_scope(network, address),
                    worker="hub",
                    generation=2,
                    state=owner_state,
                    updated_at=now(),
                    checkpoint=None,
                    token=None,
                )
            )


def _flat_reads(monkeypatch, *, delegate_status=2, nonflat=None):
    async def get(public, path, params):
        assert public.network.name == "mainnet"
        assert params == {"account": RISEx_OWNER, "signer": RISEx_OLD}
        assert path == "/v1/auth/session-key-status"
        return {"data": {"status": delegate_status}}

    monkeypatch.setattr(NativePublicMarket, "get", get)
    mocks = {}
    for name in ("positions", "open_orders", "conditional_orders"):
        mocks[name] = AsyncMock(
            return_value=[{"positionAmt": "1"}] if nonflat == name else []
        )
        monkeypatch.setattr(NativeAccounts, name, mocks[name])
    return mocks


@pytest.mark.asyncio
async def test_delete_expired_risex_then_import_replacement(api_session, monkeypatch):
    client, sessions, user, _ = api_session
    await _native_key(sessions, user.id)
    reads = _flat_reads(monkeypatch)
    async with sessions.begin() as db:
        db.add(
            models.TradingOrderWrite(
                api_key_id=10,
                operation_id="resolved-entry",
                generation=2,
                user_id=user.id,
                operation="place",
                symbol="BTCUSDT",
                is_algo=False,
                created_at=now(),
                resolved_at=now(),
            )
        )
    result = await client.delete(f"{KEY_URL}/10")
    assert result.status_code == 204, result.text
    assert {name: mock.await_count for name, mock in reads.items()} == {
        "positions": 2,
        "open_orders": 2,
        "conditional_orders": 2,
    }
    async with sessions() as db:
        old = await db.get(models.TradingAccountOwner, 10)
        assert old.generation == 3 and old.state == "inactive"
        assert old.account_scope is None and old.token is None
        assert await db.get(models.TradingOrderWrite, (10, "resolved-entry"))
        assert await db.get(models.ApiKey, 10) is None
    verify = AsyncMock(
        return_value=(RISEx_OWNER, RISEx_OWNER, RISEx_NEW, int(time.time()) + 1200)
    )
    monkeypatch.setattr(OwnerProtocol, "verify_imported_mainnet_delegate", verify)
    result = await client.post(
        KEY_URL,
        json={
            "name": "replacement",
            "exchange": "risex",
            "api_key": RISEx_OWNER,
            "api_secret": DELEGATE_FIXTURE,
            "api_password": "manual_api_wallet_verified_builder_fee",
            "native_builder_fee_units": 100,
        },
    )
    assert result.status_code == 201, result.text
    new_id = result.json()["data"]["id"]
    assert new_id != 10 and result.json()["data"]["isActive"] is False
    async with sessions() as db:
        selected = (await db.execute(select(bindings))).mappings().one()
        assert (
            selected["runtime_key_id"] == new_id and selected["delegate"] == RISEx_NEW
        )
        assert selected["builder"] == BUILDER_FIXTURE and selected["fee_units"] == 100
        OwnerProtocol.verify_fee.assert_awaited_once_with(
            {
                "owner": RISEx_OWNER,
                "account": RISEx_OWNER,
                "builder": BUILDER_FIXTURE,
                "fee_units": 100,
            }
        )


@pytest.mark.parametrize(
    "blocker",
    [
        "active",
        "valid_delegate",
        "positions",
        "open_orders",
        "conditional_orders",
        "unavailable",
        "pending",
        "checkpoint",
    ],
)
@pytest.mark.asyncio
async def test_delete_keeps_unsafe_risex_claim(api_session, monkeypatch, blocker):
    client, sessions, user, _ = api_session
    await _native_key(sessions, user.id, active=blocker == "active")
    reads = _flat_reads(
        monkeypatch,
        delegate_status=1 if blocker == "valid_delegate" else 2,
        nonflat=blocker,
    )
    if blocker == "unavailable":
        reads["positions"].side_effect = NativeVenueError("private upstream text")
    async with sessions.begin() as db:
        if blocker == "pending":
            db.add(
                models.TradingOrderWrite(
                    api_key_id=10,
                    operation_id="pending-entry",
                    generation=2,
                    user_id=user.id,
                    operation="place",
                    symbol="BTCUSDT",
                    is_algo=False,
                    created_at=now(),
                )
            )
        if blocker == "checkpoint":
            (await db.get(models.TradingAccountOwner, 10)).checkpoint = {
                "active_positions": {"BTCUSDT": {"status": "OPEN"}}
            }
    result = await client.delete(f"{KEY_URL}/10")
    assert result.status_code == (503 if blocker == "unavailable" else 409), result.text
    assert "private upstream text" not in result.text
    async with sessions() as db:
        assert await db.get(models.ApiKey, 10)
        still = await db.get(models.TradingAccountOwner, 10)
        assert still.generation == 2 and still.account_scope
    if blocker in {"active", "valid_delegate", "pending", "checkpoint"}:
        reads["positions"].assert_not_awaited()


@pytest.mark.asyncio
async def test_import_repairs_only_a_legacy_inactive_tombstone(
    api_session, monkeypatch
):
    client, sessions, user, _ = api_session
    await _native_key(sessions, user.id, owner_state="inactive")
    async with sessions.begin() as db:
        await db.delete(await db.get(models.ApiKey, 10))
    verify = AsyncMock(
        return_value=(RISEx_OWNER, RISEx_OWNER, RISEx_NEW, int(time.time()) + 1200)
    )
    monkeypatch.setattr(OwnerProtocol, "verify_imported_mainnet_delegate", verify)
    payload = {
        "name": "replacement",
        "exchange": "risex",
        "api_key": RISEx_OWNER,
        "api_secret": DELEGATE_FIXTURE,
        "api_password": "manual_api_wallet_verified_builder_fee",
        "native_builder_fee_units": 100,
    }
    async with sessions.begin() as db:
        (await db.get(models.TradingAccountOwner, 10)).state = "quarantined"
    blocked = await client.post(KEY_URL, json=payload)
    assert blocked.status_code == 409, blocked.text
    assert "Deactivate and remove the previous API key" in blocked.text
    OwnerProtocol.verify_fee.assert_awaited_once()
    async with sessions.begin() as db:
        old = await db.get(models.TradingAccountOwner, 10)
        assert old.account_scope
        old.state = "inactive"
    assert (await client.post(KEY_URL, json=payload)).status_code == 201
    async with sessions() as db:
        assert (await db.get(models.TradingAccountOwner, 10)).account_scope is None
