import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from eth_account import Account
from sqlalchemy import select

from api import models
from api.native_wallet_store import WalletStore, bindings, metadata, sessions
from api.routes import native_wallets
from bot_module.exchanges.native.catalog import NativeVenueError, network_for
from bot_module.exchanges.native.hedge_contract import native_hedge_pair
from bot_module.exchanges.native.public import NativePublicMarket
from bot_module.exchanges.native.runtime import (
    native_mainnet_hub_enabled,
    native_mainnet_hub_key_allowed,
)
from bot_module.exchanges.native.wallet_protocol import OwnerProtocol


CONFIG = {
    "HUB_NATIVE_MAINNET_TRADING": "true",
    "HUB_TRADING_MAINNET_GATE": "exchange-and-handoff-accepted",
    "ACTIVE_TRADING_ENVIRONMENT": "mainnet",
    "HUB_TRADING_AUTOSCALE": "false",
    "HUB_TRADING_WORKER": "hub",
}
OWNER = "0x" + "ab" * 20
CREDENTIAL = "0x" + "31" * 32  # synthetic test fixture, not a live key
DELEGATE = Account.from_key(CREDENTIAL).address.lower()


@pytest.mark.parametrize(
    "key,value",
    [
        ("HUB_NATIVE_MAINNET_TRADING", "false"),
        ("HUB_TRADING_MAINNET_GATE", ""),
        ("ACTIVE_TRADING_ENVIRONMENT", "testnet"),
        ("HUB_TRADING_AUTOSCALE", "true"),
        ("HUB_TRADING_WORKER", "fleet-worker"),
        ("HUB_TRADING_OWNERSHIP", "native-testnet"),
    ],
)
def test_opt_in_guard_rejects_wrong_runtime(key, value):
    assert native_mainnet_hub_enabled(CONFIG)
    assert not native_mainnet_hub_enabled({**CONFIG, key: value})
    assert not native_mainnet_hub_key_allowed(
        SimpleNamespace(exchange="risex_testnet"), CONFIG
    )


def test_mainnet_geomi_never_uses_testnet_token(monkeypatch):
    monkeypatch.setenv("DECIBEL_GEOMI_TESTNET_API_KEY", "mock-test-token")
    monkeypatch.delenv("DECIBEL_GEOMI_MAINNET_API_KEY", raising=False)
    assert NativePublicMarket("decibel")._token is None
    wallet = SimpleNamespace(exchange="decibel")
    assert not native_mainnet_hub_key_allowed(wallet, CONFIG)
    monkeypatch.setenv("DECIBEL_GEOMI_MAINNET_API_KEY", "mock-main-token")
    assert NativePublicMarket("decibel")._token == "mock-main-token"
    assert NativePublicMarket("decibel_testnet")._token == "mock-test-token"
    assert native_mainnet_hub_key_allowed(
        wallet, {**CONFIG, "DECIBEL_GEOMI_MAINNET_API_KEY": "mock-main-token"}
    )


def test_hedge_cannot_cross_networks_or_skip_mainnet_gate():
    with pytest.raises(NativeVenueError, match="disabled"):
        native_hedge_pair(
            "risex",
            "decibel",
            size_mode="SYNC_STEP",
            live=True,
            allow_live_testnet=True,
        )
    with pytest.raises(NativeVenueError, match="same network"):
        native_hedge_pair(
            "risex_testnet",
            "decibel",
            size_mode="SYNC_STEP",
            live=True,
            allow_live_mainnet=True,
        )
    assert native_hedge_pair(
        "risex", "decibel", size_mode="SYNC_STEP", live=True, allow_live_mainnet=True
    )


@pytest.mark.asyncio
async def test_risex_mainnet_import_uses_venue_status_and_rejects_owner_key():
    network = network_for("risex")
    public = SimpleNamespace(
        network=network, get=AsyncMock(return_value={"data": {"status": 1}})
    )
    sdk = OwnerProtocol(network, None, policy=None, public=public)
    assert await sdk.verify_imported_mainnet_delegate(OWNER, CREDENTIAL, 2000) == (
        OWNER,
        OWNER,
        DELEGATE,
        88000,
    )
    public.get.assert_awaited_once_with(
        "/v1/auth/session-key-status", {"account": OWNER, "signer": DELEGATE}
    )
    with pytest.raises(NativeVenueError, match="owner key"):
        await sdk.verify_imported_mainnet_delegate(DELEGATE, CREDENTIAL, 2000)
    public.get.return_value = {"data": {"status": 2}}
    with pytest.raises(NativeVenueError, match="not confirmed"):
        await sdk.verify_imported_mainnet_delegate(OWNER, CREDENTIAL, 2000)


@pytest.mark.asyncio
async def test_api_import_creates_encrypted_inactive_mainnet_key_and_hides_testnet(
    monkeypatch, db_session, authenticated_client, pro_user
):
    from api.security import decrypt_data
    from tests.conftest import test_engine

    monkeypatch.setenv("DEPTH_NATIVE_WALLET_ONBOARDING", "both")
    now = int(time.time())
    recipient = "0x" + "9" * 40
    for field, value in {
        "ID": "146",
        "SLUG": "fixture",
        "RECIPIENT": recipient,
        "MAX_UNITS": "500",
    }.items():
        monkeypatch.setenv("DEPTH_RISEX_MAINNET_BUILDER_" + field, value)
    monkeypatch.setattr(OwnerProtocol, "verify_fee", AsyncMock(return_value=500))
    method = AsyncMock(return_value=(OWNER, OWNER, DELEGATE, now + 1200))
    monkeypatch.setattr(OwnerProtocol, "verify_imported_mainnet_delegate", method)

    async with test_engine.begin() as conn:
        await conn.run_sync(
            lambda db: metadata.create_all(db, tables=[sessions, bindings])
        )
    try:
        url = "/api/v1/config/api-keys"
        payload = {
            "name": "test RISE wallet",
            "exchange": "risex",
            "api_key": OWNER,
            "api_secret": CREDENTIAL,
            "api_password": "manual_api_wallet_no_builder_fee",
        }
        profile = await authenticated_client.get("/api/v1/config/native-wallets")
        assert profile.status_code == 200, profile.text
        assert {p["network"] for p in profile.json()["profiles"]} == {"mainnet"}
        denied = await authenticated_client.post(
            url, json={**payload, "exchange": "risex_testnet"}
        )
        assert denied.status_code == 403, denied.text
        assert (await authenticated_client.post(url, json=payload)).status_code == 409
        for units in (1, 99):
            bad = await authenticated_client.post(
                url,
                json={
                    **payload,
                    "api_password": "manual_api_wallet_verified_builder_fee",
                    "native_builder_fee_units": units,
                },
            )
            assert bad.status_code == 409, bad.text
        result = await authenticated_client.post(
            url,
            json={
                **payload,
                "api_password": "manual_api_wallet_verified_builder_fee",
                "native_builder_fee_units": 100,
            },
        )
        assert result.status_code == 201, result.text
        data = result.json()["data"]
        assert data["exchange"] == "risex" and data["isActive"] is False
        assert CREDENTIAL not in result.text
        assert method.await_count == 1
        key = await db_session.get(models.ApiKey, data["id"])
        assert decrypt_data(key.encrypted_api_key).startswith("native-wallet-pointer:")
        assert CREDENTIAL not in key.encrypted_api_secret
        link = await WalletStore(db_session).linked_worker(
            pro_user.id, key.id, network_for("risex"), now
        )
        assert decrypt_data(link["sealed_key"]) == CREDENTIAL
        assert link["fee_units"] == 100 and link["builder"] == recipient
        assert not await WalletStore(db_session).linked_worker(
            pro_user.id, key.id, network_for("risex_testnet"), now
        )
        assert not await WalletStore(db_session).linked_worker(
            pro_user.id + 999, key.id, network_for("risex"), now
        )
        assert await db_session.scalar(select(bindings.c.network)) == "mainnet"
        blocked = await authenticated_client.patch(
            url + f"/{key.id}/status", json={"is_active": True}
        )
        assert blocked.status_code == 409, blocked.text
    finally:
        await db_session.rollback()
        async with test_engine.begin() as conn:
            await conn.run_sync(
                lambda db: metadata.drop_all(db, tables=[bindings, sessions])
            )


def test_missing_mainnet_geomi_has_explicit_error(monkeypatch):
    from fastapi import HTTPException

    monkeypatch.setenv("DEPTH_NATIVE_WALLET_ONBOARDING", "both")
    monkeypatch.delenv("DECIBEL_GEOMI_MAINNET_API_KEY", raising=False)
    monkeypatch.setenv("DECIBEL_GEOMI_TESTNET_API_KEY", "not-the-mainnet-key")
    with pytest.raises(HTTPException) as blocked:
        native_wallets.active("decibel", "mainnet")
    assert blocked.value.status_code == 503
    assert "Mainnet Geomi" in blocked.value.detail
    assert native_wallets.active("decibel", "testnet").chain_id == 2


@pytest.mark.asyncio
async def test_hub_routes_mainnet_only_to_locked_owned_worker(monkeypatch):
    import bot_runner

    for key, value in CONFIG.items():
        monkeypatch.setenv(key, value)
    wallet = SimpleNamespace(id=1, exchange="risex", status="valid", is_active=True)
    user = SimpleNamespace(plan="pro")
    monkeypatch.setattr(
        bot_runner, "_plan_allows_live_trading", lambda plan: plan == "pro"
    )
    db = SimpleNamespace(get=AsyncMock(return_value=None))
    monkeypatch.setattr(bot_runner, "_managed_runtime_scope", None)
    assert await bot_runner._key_execution_route(None, user, wallet, db, None) is None
    monkeypatch.setattr(bot_runner, "_managed_runtime_scope", object())
    assert (
        await bot_runner._key_execution_route(None, user, wallet, db, None)
        == "native-mainnet"
    )
    db.get.return_value = SimpleNamespace(worker="different-worker")
    assert await bot_runner._key_execution_route(None, user, wallet, db, None) is None
    db.get.return_value = None
    user.plan = "free"
    assert await bot_runner._key_execution_route(None, user, wallet, db, None) is None


@pytest.mark.asyncio
async def test_decibel_mainnet_uses_exact_aptos_chain_and_move_permissions():
    from bot_module.exchanges.native.catalog import aptos_address
    from bot_module.exchanges.native.decibel_deployments import decibel_package
    from bot_module.exchanges.native.decibel_onchain import read_scoped_grant

    net = network_for("decibel")
    owner, account, delegate = map(aptos_address, ("0x11", "0x22", "0x33"))
    now = 11_000
    ledger = {
        "chain_id": 1,
        "ledger_version": "100",
        "ledger_timestamp": str(now * 1_000_000),
    }
    permission = {
        "key": {"__variant__": "TradePerpsAllMarkets"},
        "value": {
            "__variant__": "UnlimitedUntilVia",
            "authorized_by": owner,
            "expiration_time_s": "11999",
        },
    }

    async def call(method, path, body):
        if path == "":
            return ledger
        assert path.endswith("?ledger_version=100")
        if method == "GET":
            assert account in path
            return {"data": {"owner": owner}}
        assert body["function"].startswith(decibel_package(net))
        assert body["arguments"] == [account]
        if body["function"].endswith("::view_is_subaccount_active"):
            return [True]
        return [
            {
                "__variant__": "SortedVectorMap",
                "entries": [
                    {
                        "key": delegate,
                        "value": {
                            "__variant__": "V1",
                            "perms": {
                                "__variant__": "SortedVectorMap",
                                "entries": [permission],
                            },
                        },
                    }
                ],
            }
        ]

    args = {"account": account, "owner": owner, "delegate": delegate, "now": now}
    assert await read_scoped_grant(call, net, **args) == 11_999
    # Reject a testnet fullnode and an unrelated spot grant.
    ledger["chain_id"] = 2
    with pytest.raises(NativeVenueError, match="chain mismatch"):
        await read_scoped_grant(call, net, **args)
    ledger["chain_id"] = 1
    permission["key"]["__variant__"] = "TradeSpotAllMarkets"
    with pytest.raises(NativeVenueError, match="perp delegation"):
        await read_scoped_grant(call, net, **args)


@pytest.mark.parametrize("network_name", ["testnet", "mainnet"])
@pytest.mark.asyncio
async def test_signed_wallet_worker_projection_retries_same_key(
    monkeypatch, db_session, authenticated_client_factory, pro_user, network_name
):
    """Exercise actual HTTP endpoint on a normal mainnet Hub with testnet opt-in."""
    from api.security import encrypt_data
    from tests.conftest import test_engine

    monkeypatch.setenv("DEPTH_NATIVE_WALLET_ONBOARDING", "both")
    monkeypatch.setenv("ACTIVE_TRADING_ENVIRONMENT", "mainnet")
    monkeypatch.setenv("HUB_NATIVE_TESTNET_TRADING", "true")
    monkeypatch.setenv("HUB_TRADING_WORKER", "hub")
    monkeypatch.setenv("HUB_TRADING_AUTOSCALE", "false")
    monkeypatch.delenv("DEPTH_NATIVE_TESTNET_RUNTIME", raising=False)
    for name in ("verify_delegation", "verify_fee"):
        monkeypatch.setattr(OwnerProtocol, name, AsyncMock())
    pro_user.role = "admin"
    await db_session.commit()
    net = network_for("risex" if network_name == "mainnet" else "risex_testnet")
    recipient = "0x" + "9" * 40
    for field, value in {
        "ID": "146",
        "SLUG": "fixture",
        "RECIPIENT": recipient,
        "MAX_UNITS": "500",
    }.items():
        monkeypatch.setenv("DEPTH_RISEX_MAINNET_BUILDER_" + field, value)
    now = int(time.time())
    async with test_engine.begin() as conn:
        await conn.run_sync(
            lambda db: metadata.create_all(db, tables=[sessions, bindings])
        )
    try:
        saved = await WalletStore(db_session).store_binding(
            pro_user.id,
            {
                "id": "b" * 32,
                "venue": net.venue,
                "network": net.name,
                "chain_id": net.chain_id,
                "owner": OWNER,
                "account": OWNER,
                "delegate": DELEGATE,
                "sealed_key": encrypt_data(CREDENTIAL),
                "builder": recipient if network_name == "mainnet" else None,
                "fee_units": 100 if network_name == "mainnet" else 0,
                "expires_at": now + 1200,
            },
        )
        assert saved
        await db_session.commit()
        client = await authenticated_client_factory(pro_user)
        async with client:
            url = (
                f"/api/v1/config/native-wallets/{saved['id']}/prepare-{net.name}-worker"
            )
            scope = {"venue": net.venue, "network": net.name}
            first = await client.post(url, json=scope)
            assert first.status_code == 201, first.text
            result = first.json()
            assert result["is_active"] is False
            second = await client.post(url, json=scope)
            assert second.status_code == 201 and second.json() == result, second.text
            assert OwnerProtocol.verify_delegation.await_count == 1
            key = await db_session.get(models.ApiKey, result["api_key_id"])
            assert key.status == "valid" and key.is_active is False
            assert await db_session.scalar(select(bindings.c.runtime_key_id)) == key.id
            wrong = await client.post(url, json={**scope, "venue": "decibel"})
            assert wrong.status_code != 201
    finally:
        await db_session.rollback()
        async with test_engine.begin() as conn:
            await conn.run_sync(
                lambda db: metadata.drop_all(db, tables=[bindings, sessions])
            )


@pytest_asyncio.fixture
async def wallet_tables(db_session):
    from tests.conftest import test_engine

    async with test_engine.begin() as conn:
        await conn.run_sync(
            lambda db: metadata.create_all(db, tables=[sessions, bindings])
        )
    try:
        yield
    finally:
        await db_session.rollback()
        async with test_engine.begin() as conn:
            await conn.run_sync(
                lambda db: metadata.drop_all(db, tables=[bindings, sessions])
            )


@pytest.mark.asyncio
async def test_pending_decibel_fee_inventory_respects_enabled_profiles_and_admin(
    monkeypatch, db_session, authenticated_client_factory, pro_user, wallet_tables
):
    monkeypatch.setenv("DEPTH_NATIVE_WALLET_ONBOARDING", "both")
    now = int(time.time())
    pending = [
        {
            "id": "a" * 32,
            "venue": "decibel",
            "network": "mainnet",
            "owner": "0x11",
            "account": "0x22",
            "fee_units": 500,
            "expires_at": now + 1000,
            "challenge_expiry": now - 10,
        },
        {
            "id": "b" * 32,
            "venue": "decibel",
            "network": "testnet",
            "owner": "0x33",
            "account": "0x44",
            "fee_units": 500,
            "expires_at": now + 1000,
            "challenge_expiry": now - 10,
        },
    ]
    monkeypatch.setattr(WalletStore, "list", AsyncMock(return_value=[]))
    read = AsyncMock(return_value=pending)
    monkeypatch.setattr(WalletStore, "recoverable_decibel_fees", read)
    pro_user.role = "user"
    await db_session.commit()
    client = await authenticated_client_factory(pro_user)
    async with client:
        first = await client.get("/api/v1/config/native-wallets")
        assert first.status_code == 200, first.text
        assert first.json()["pending_decibel_fee"] == pending[:1]
        assert read.await_args.args[0] == pro_user.id
        pro_user.role = "admin"
        await db_session.commit()
        second = await client.get("/api/v1/config/native-wallets")
        assert second.status_code == 200, second.text
        assert second.json()["pending_decibel_fee"] == pending
        monkeypatch.setenv("DEPTH_NATIVE_WALLET_ONBOARDING", "mainnet")
        third = await client.get("/api/v1/config/native-wallets")
        assert third.json()["pending_decibel_fee"] == pending[:1]
