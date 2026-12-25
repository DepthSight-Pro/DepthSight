"""OperatorHub testnet relay scope on a Mainnet-hosted Hub; no external writes."""

from decimal import Decimal
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import insert, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api import auth, security
from api.database import get_db
from api.native_wallet_operator_relay import relay_enabled
from api.native_wallet_store import WalletStore, metadata, bindings
from api.routes import native_wallets as routes
from bot_module.exchanges.native.risex_operator import (
    RiseOperatorReader,
    RISK_TESTNET,
    OPERATOR,
)


HUB = {
    "ACTIVE_TRADING_ENVIRONMENT": "mainnet",
    "DEPTH_NATIVE_WALLET_ONBOARDING": "both",
    "DEPTH_RISEX_OPERATORHUB_RELAY": "explicit-testnet",
    "HUB_NATIVE_TESTNET_TRADING": "true",
    "HUB_TRADING_WORKER": "hub",
    "HUB_TRADING_AUTOSCALE": "false",
}


@pytest.mark.parametrize(
    "changes,allowed",
    [
        ({}, True),
        ({"DEPTH_NATIVE_WALLET_ONBOARDING": "testnet"}, True),
        ({"DEPTH_NATIVE_WALLET_ONBOARDING": "mainnet"}, False),
        ({"DEPTH_RISEX_OPERATORHUB_RELAY": ""}, False),
        ({"HUB_NATIVE_TESTNET_TRADING": "false"}, False),
        ({"HUB_TRADING_AUTOSCALE": "true"}, False),
        ({"HUB_TRADING_WORKER": "fleet"}, False),
        ({"ACTIVE_TRADING_ENVIRONMENT": ""}, False),
        (
            {
                "ACTIVE_TRADING_ENVIRONMENT": "testnet",
                "DEPTH_NATIVE_WALLET_ONBOARDING": "testnet",
                "HUB_NATIVE_TESTNET_TRADING": "false",
            },
            True,
        ),
    ],
)
def test_explicit_testnet_relay_gate(changes, allowed):
    assert relay_enabled({**HUB, **changes}) is allowed


@pytest.mark.asyncio
async def test_mainnet_hub_testnet_operator_exact_admin_linked_binding(monkeypatch):
    for k, v in HUB.items():
        monkeypatch.setenv(k, v)
    now = int(time.time())
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(metadata.create_all)
        await conn.execute(insert(metadata.tables["users"]), [{"id": 1}, {"id": 2}])
        await conn.execute(insert(metadata.tables["api_keys"]), [{"id": 10}])
    maker = async_sessionmaker(engine, expire_on_commit=False)
    owner = "0x" + "11" * 20
    delegate = "0x" + "22" * 20
    async with maker.begin() as db:
        store = WalletStore(db)
        assert await store.store_binding(
            1,
            {
                "id": "a" * 32,
                "venue": "risex",
                "network": "testnet",
                "chain_id": RISK_TESTNET.chain_id,
                "owner": owner,
                "account": owner,
                "delegate": delegate,
                "sealed_key": "mock-only",
                "builder": None,
                "fee_units": 0,
                "expires_at": now + 86400,
            },
        )
        await db.execute(
            update(bindings).where(bindings.c.id == "a" * 32).values(runtime_key_id=10)
        )
        assert await store.store_binding(
            1,
            {
                "id": "b" * 32,
                "venue": "risex",
                "network": "mainnet",
                "chain_id": 4153,
                "owner": owner,
                "account": owner,
                "delegate": delegate,
                "sealed_key": "mock-only",
                "builder": None,
                "fee_units": 0,
                "expires_at": now + 86400,
            },
        )
        assert await store.store_binding(
            2,
            {
                "id": "c" * 32,
                "venue": "risex",
                "network": "testnet",
                "chain_id": RISK_TESTNET.chain_id,
                "owner": "0x" + "33" * 20,
                "account": "0x" + "33" * 20,
                "delegate": delegate,
                "sealed_key": "mock-only",
                "builder": None,
                "fee_units": 0,
                "expires_at": now + 86400,
            },
        )

    async def lookup(_db, username):
        return {
            "admin": SimpleNamespace(id=1, role="admin", is_active=True),
            "regular": SimpleNamespace(id=2, role="user", is_active=True),
        }.get(username)

    monkeypatch.setattr(auth.crud, "get_user_by_username", lookup, raising=False)
    observed = {
        "owner": owner,
        "expires_at": 0,
        "remaining_usd": Decimal(0),
        "observed_at": now,
    }
    finalized = dict(observed)

    async def read(self, scope):
        assert (
            scope.network == RISK_TESTNET
            and scope.account == owner
            and scope.delegate == delegate
        )
        assert scope.allow_submit is False
        return SimpleNamespace(**observed)

    read_mock = AsyncMock(side_effect=read)
    # Retain actual route and DB scope lookup; replace only public RPC read.
    monkeypatch.setattr(
        RiseOperatorReader,
        "read_latest",
        lambda self, scope, operator=None: read_mock(self, scope),
    )

    async def read_finalized(self, scope, operator=None):
        assert scope.network == RISK_TESTNET and scope.account == owner
        return SimpleNamespace(**finalized)

    monkeypatch.setattr(RiseOperatorReader, "read", read_finalized)

    async def dep():
        async with maker() as db:
            yield db

    app = FastAPI()
    app.include_router(routes.native_wallet_router)
    app.dependency_overrides[get_db] = dep

    def headers(name):
        return {
            "Authorization": "Bearer " + security.create_access_token({"sub": name})
        }

    base = "/api/v1/config/native-wallets"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://offline.test"
    ) as client:
        admin = headers("admin")
        regular = headers("regular")
        result = await client.get(base, headers=admin)
        assert result.status_code == 200, result.text
        profiles = result.json()["profiles"]
        assert (
            next(
                p
                for p in profiles
                if p["venue"] == "risex" and p["network"] == "testnet"
            )["operator_hub_preview"]["relay_available"]
            is True
        )
        assert (
            next(
                p
                for p in profiles
                if p["venue"] == "risex" and p["network"] == "mainnet"
            )["operator_hub_preview"]
            is None
        )
        status = await client.get(
            base + "/" + "a" * 32 + "/operator-hub", headers=admin
        )
        assert status.status_code == 200, status.text
        assert (
            status.json()["operator"] == OPERATOR and status.json()["active"] is False
        )
        for bid in ["b" * 32, "c" * 32]:
            denied = await client.get(base + "/" + bid + "/operator-hub", headers=admin)
            assert denied.status_code == 409
        # Every entrypoint directly addressed by nonadmin must fail before
        # any actual RPC, challenge, signed relay or audit lookup.
        root = base + "/" + "c" * 32 + "/operator-hub"
        request = {"notional_usd": "100", "ttl_seconds": 3600, "explicit": True}
        for response in [
            await client.get(root, headers=regular),
            await client.post(root + "/preview", json=request, headers=regular),
            await client.post(root + "/challenge", json=request, headers=regular),
            await client.post(
                root + "/approvals/" + "e" * 32 + "/submit",
                json={"signature": "0x" + "11" * 65},
                headers=regular,
            ),
            await client.get(root + "/approvals/" + "e" * 32, headers=regular),
        ]:
            assert response.status_code == 403, response.text
        assert read_mock.await_count == 1
        assert (
            status.json()["ready"] is False
            and status.json()["readiness"] == "absent_or_expired"
        )
        # Explicit relay flag off: read-only admission/status remains visible,
        # but no challenge/submit pathway is enabled.
        monkeypatch.setenv("DEPTH_RISEX_OPERATORHUB_RELAY", "")
        profile = (await client.get(base, headers=admin)).json()["profiles"]
        op = next(
            p for p in profile if p["venue"] == "risex" and p["network"] == "testnet"
        )["operator_hub_preview"]
        assert op["relay_available"] is False and op["max_notional_usd"] == "100000"
        admin_root = base + "/" + "a" * 32 + "/operator-hub"
        response = await client.post(
            admin_root + "/challenge", json=request, headers=admin
        )
        assert response.status_code == 404
        observed.update(expires_at=now + 3600, remaining_usd=Decimal("0"))
        status = (await client.get(admin_root, headers=admin)).json()
        assert (
            status["active"] is True
            and status["ready"] is False
            and status["readiness"] == "spent"
        )
        observed.update(remaining_usd=Decimal("100"))
        status = (await client.get(admin_root, headers=admin)).json()
        assert (
            status["ready"] is False
            and status["readiness"] == "pending_finality_or_unverified"
        )
        finalized.update(observed)
        status = (await client.get(admin_root, headers=admin)).json()
        assert status["ready"] is True and status["readiness"] == "ready"
        observed.update(expires_at=now + 60)
        status = (await client.get(admin_root, headers=admin)).json()
        assert status["ready"] is False and status["readiness"] == "expires_soon"
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "isolated,relay_flag",
    [(False, "explicit-testnet"), (False, ""), (True, "explicit-testnet")],
)
async def test_actual_native_worker_accepts_existing_hub_allowance_without_local_relay_audit(
    monkeypatch, isolated, relay_flag
):
    """Exercise runner's real per-key function and read callback, not a copied gate."""
    import ast
    from contextlib import asynccontextmanager
    from pathlib import Path
    from api import native_wallet_operator, native_wallet_operator_relay
    from bot_module.exchanges.native import runtime
    from bot_module.exchanges.native.catalog import NativeVenueError
    from bot_module.exchanges.native.execution import RequestScope

    for name, value in HUB.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("DEPTH_RISEX_OPERATORHUB_RELAY", relay_flag)
    if isolated:
        monkeypatch.setenv("ACTIVE_TRADING_ENVIRONMENT", "testnet")
        monkeypatch.setenv("DEPTH_NATIVE_WALLET_ONBOARDING", "testnet")
        monkeypatch.setenv("HUB_NATIVE_TESTNET_TRADING", "false")
    owner, delegate = "0x" + "11" * 20, "0x" + "22" * 20
    row = dict(
        id="a" * 32,
        owner=owner,
        account=owner,
        delegate=delegate,
        fee_units=0,
        builder=None,
        sealed_key="offline",
        expires_at=int(time.time()) + 3600,
    )
    linked = AsyncMock(return_value=row)
    monkeypatch.setattr(WalletStore, "linked_worker", linked)

    @asynccontextmanager
    async def session_scope():
        yield object()

    proof = object()
    existing = AsyncMock(return_value=proof)
    audit = AsyncMock(return_value=proof)
    monkeypatch.setattr(
        native_wallet_operator,
        "risex_operator_reader",
        lambda session: SimpleNamespace(read_existing=existing),
    )
    monkeypatch.setattr(
        native_wallet_operator_relay,
        "OperatorRelay",
        lambda *args, **kwargs: SimpleNamespace(current_for_canary=audit),
    )
    prepare = AsyncMock(
        side_effect=lambda *args, **kwargs: kwargs["operator_budget_reader"]
    )
    monkeypatch.setattr(runtime, "prepare_native_worker", prepare)
    scope = RequestScope(RISK_TESTNET, owner, delegate, owner_wallet=owner)
    source = Path(__file__).resolve().parents[1] / "bot_runner.py"
    tree = ast.parse(source.read_text())
    (node,) = [
        item
        for item in tree.body
        if getattr(item, "name", None) == "_prepare_native_key"
    ]
    namespace = dict(
        time=time,
        security=SimpleNamespace(
            decrypt_data=lambda value: "native-wallet-pointer:" + row["id"]
        ),
        session_scope=session_scope,
        CanarySettings=SimpleNamespace(
            from_env=lambda: (
                SimpleNamespace(worker="hub", mode="native-testnet")
                if isolated
                else None
            )
        ),
    )
    exec(
        compile(ast.Module(body=[node], type_ignores=[]), str(source), "exec"),
        namespace,
    )
    callback = await namespace["_prepare_native_key"](
        SimpleNamespace(id=1, role="admin"),
        SimpleNamespace(id=10, exchange="risex_testnet", encrypted_api_key="offline"),
        object(),
        object(),
    )
    assert await callback(scope, OPERATOR) is proof
    if isolated:
        audit.assert_awaited_once_with(row["id"], "1")
        existing.assert_not_awaited()
    else:
        existing.assert_awaited_once_with(scope, OPERATOR)
        audit.assert_not_awaited()
        wrong_delegate = RequestScope(
            RISK_TESTNET, owner, "0x" + "33" * 20, owner_wallet=owner
        )
        with pytest.raises(NativeVenueError, match="scope mismatch"):
            await callback(wrong_delegate, OPERATOR)
        linked.return_value = dict(row, expires_at=row["expires_at"] - 1)
        with pytest.raises(NativeVenueError, match="binding changed"):
            await callback(scope, OPERATOR)
        existing.assert_awaited_once()
