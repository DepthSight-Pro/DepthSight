"""Actual HTTP routes for native lifetime and delegate gas inventory."""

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
from api.native_wallet_store import WalletStore, bindings, metadata
from api.routes import native_wallets as routes
from bot_module.exchanges.native.catalog import (
    NativeVenueError,
    aptos_address,
    network_for,
)
from bot_module.exchanges.native.wallet_protocol import OwnerProtocol


@pytest.mark.asyncio
async def test_native_gas_inventory_and_strict_lifetime_api(monkeypatch):
    monkeypatch.setenv("DEPTH_NATIVE_WALLET_ONBOARDING", "both")
    monkeypatch.setenv("DECIBEL_GEOMI_MAINNET_API_KEY", "fixture-only")
    now = int(time.time())
    owner, account, delegate = map(aptos_address, ["0x11", "0x22", "0x33"])
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(metadata.create_all)
        await conn.execute(insert(metadata.tables["users"]), [{"id": 1}, {"id": 2}])
        await conn.execute(
            insert(metadata.tables["api_keys"]), [{"id": 10}, {"id": 11}]
        )
    maker = async_sessionmaker(engine, expire_on_commit=False)

    def record(bid, network, expiry, acct=account):
        net = network_for("decibel" if network == "mainnet" else "decibel_testnet")
        return {
            "id": bid,
            "venue": "decibel",
            "network": network,
            "chain_id": net.chain_id,
            "owner": owner,
            "account": acct,
            "delegate": delegate,
            "sealed_key": "encrypted-fixture",
            "builder": None,
            "fee_units": 0,
            "expires_at": expiry,
        }

    async with maker.begin() as db:
        store = WalletStore(db)
        # Expired linked keys remain inspectable but never usable.
        assert await store.store_binding(1, record("a" * 32, "testnet", now - 1))
        await db.execute(
            update(bindings).where(bindings.c.id == "a" * 32).values(runtime_key_id=10)
        )
        assert await store.store_binding(1, record("b" * 32, "mainnet", now + 7200))
        # A current unlinked verified binding can be inspected after a lost projection ACK.
        assert await store.store_binding(
            1, record("c" * 32, "testnet", now + 7200, aptos_address("0x44"))
        )
        pending = {
            **record("d" * 32, "testnet", now + 7200, aptos_address("0x55")),
            "challenge_started": now,
            "challenge_expiry": now + 240,
        }
        assert await store.new_session(1, pending, now)
        assert await store.store_binding(
            2, record("e" * 32, "mainnet", now + 7200, aptos_address("0x66"))
        )
        await db.execute(
            update(bindings).where(bindings.c.id == "e" * 32).values(runtime_key_id=11)
        )

    async def lookup(_db, username):
        return {
            "admin": SimpleNamespace(id=1, role="admin", is_active=True),
            "regular": SimpleNamespace(id=2, role="user", is_active=True),
        }.get(username)

    monkeypatch.setattr(auth.crud, "get_user_by_username", lookup, raising=False)
    gas = AsyncMock(return_value=0)
    monkeypatch.setattr(OwnerProtocol, "delegate_apt_balance", gas)
    baseline = AsyncMock(return_value=(100, 7, 35_000_000))
    monkeypatch.setattr(OwnerProtocol, "delegate_gas_baseline", baseline)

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
        h = headers("admin")
        inventory = await client.get(base, headers=h)
        assert inventory.status_code == 200, inventory.text
        state = inventory.json()
        assert {b["id"] for b in state["linked_bindings"]} == {"a" * 32}
        assert {b["id"] for b in state["bindings"]} == {"b" * 32, "c" * 32}
        assert (
            "sealed_key" not in inventory.text
            and "encrypted-fixture" not in inventory.text
        )
        for bid, network in [
            ("a" * 32, "testnet"),
            ("b" * 32, "mainnet"),
            ("c" * 32, "testnet"),
            ("d" * 32, "testnet"),
        ]:
            response = await client.get(
                base + f"/{bid}/delegate-gas",
                params={"venue": "decibel", "network": network},
                headers=h,
            )
            assert response.status_code == 200, response.text
            assert (
                response.json()["balance_octas"] == "0"
                and response.json()["balance_apt"] == "0.00000000"
            )
            assert (
                response.json()["delegate"] == delegate
                and response.json()["status"] == "confirmed"
            )
            assert response.json()["required_reserve_octas"] == "35000000"
            assert response.json()["reserve_order_budget"] == 7
            assert response.json()["gas_unit_price_octas"] == "100"
            assert response.json()["reserve_status"] == "insufficient"
        assert gas.await_count == 4
        for bid, network in [
            ("e" * 32, "mainnet"),
            ("a" * 32, "mainnet"),
            ("f" * 32, "testnet"),
        ]:
            denied = await client.get(
                base + f"/{bid}/delegate-gas",
                params={"venue": "decibel", "network": network},
                headers=h,
            )
            assert denied.status_code == 404
        assert gas.await_count == 4 and baseline.await_count == 4
        denied = await client.get(
            base + "/" + "a" * 32 + "/delegate-gas",
            params={"venue": "decibel", "network": "testnet"},
            headers=headers("regular"),
        )
        assert denied.status_code == 403
        gas.return_value = 199_477_900
        result = await client.get(
            base + "/" + "a" * 32 + "/delegate-gas",
            params={"venue": "decibel", "network": "testnet"},
            headers=h,
        )
        assert result.json()["status"] == "confirmed"
        assert result.json()["reserve_status"] == "sufficient"
        assert result.json()["balance_apt"] == "1.99477900"
        baseline.side_effect = NativeVenueError("Gas estimate unavailable")
        result = await client.get(
            base + "/" + "a" * 32 + "/delegate-gas",
            params={"venue": "decibel", "network": "testnet"},
            headers=h,
        )
        assert result.json()["status"] == "confirmed"
        assert result.json()["reserve_status"] == "unavailable"
        assert result.json()["required_reserve_octas"] is None
        gas.side_effect = NativeVenueError("RPC unavailable")
        result = await client.get(
            base + "/" + "a" * 32 + "/delegate-gas",
            params={"venue": "decibel", "network": "testnet"},
            headers=h,
        )
        assert (
            result.json()["status"] == "unavailable"
            and result.json()["balance_octas"] is None
        )
        # Explicit invalid values fail before opening a session or signing.
        begin = {
            "venue": "decibel",
            "network": "testnet",
            "owner": owner,
            "account": account,
            "fee_units": 0,
        }
        for invalid in (None, True, "90", 0, 366, 30.5):
            bad = await client.post(
                base + "/begin", json={**begin, "expiry_days": invalid}, headers=h
            )
            assert bad.status_code == 422, bad.text
        # Cached clients retain the old grant duration, while the new modal
        # always sends an allowed value explicitly.
        assert routes.Begin.model_validate(begin).expiry_days is None
        assert (
            routes.Begin.model_validate({**begin, "expiry_days": 90}).expiry_days == 90
        )
    await engine.dispose()
