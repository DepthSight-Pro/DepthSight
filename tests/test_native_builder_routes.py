"""Actual FastAPI owner/admin routes and JWT authentication; only DB and venue boundaries mocked."""

from types import SimpleNamespace

import httpx
import pytest
from eth_account import Account
from eth_account.messages import encode_typed_data
from fastapi import FastAPI

from api import auth, security
from api.database import get_db
from api.routes import native_wallets as routes
from bot_module.exchanges.native.catalog import NETWORKS
from bot_module.exchanges.native.signing import evm_address
from tests.test_native_builder_onboarding import db as db


@pytest.fixture
def wallet_app(monkeypatch, db):
    async def user_lookup(_db, username):
        return {
            "admin": SimpleNamespace(id=1, role="admin", is_active=True),
            "regular": SimpleNamespace(id=2, role="user", is_active=True),
        }.get(username)

    monkeypatch.setattr(auth.crud, "get_user_by_username", user_lookup, raising=False)
    monkeypatch.setenv("DEPTH_NATIVE_WALLET_ONBOARDING", "both")

    async def db_dependency():
        yield db

    app = FastAPI()
    app.include_router(routes.native_wallet_router)
    app.dependency_overrides[get_db] = db_dependency
    return app


def headers(username):
    return {
        "Authorization": "Bearer " + security.create_access_token({"sub": username})
    }


@pytest.mark.asyncio
async def test_admin_and_testnet_auth_and_strict_requests(wallet_app):
    path = "/api/v1/config/native-wallets"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=wallet_app), base_url="http://offline.test"
    ) as client:
        assert (
            await client.get(
                path + "/builder-admin-status",
                params={"venue": "risex", "network": "testnet"},
            )
        ).status_code == 401
        assert (
            await client.get(
                path + "/builder-admin-status",
                params={"venue": "risex", "network": "mainnet"},
                headers=headers("regular"),
            )
        ).status_code == 403
        assert (
            await client.get(
                path + "/builder-admin-lookup",
                params={"venue": "risex", "network": "mainnet"},
                headers=headers("regular"),
            )
        ).status_code == 403
        assert (
            await client.get(
                path + "/builder-status",
                params={"venue": "risex", "network": "testnet"},
                headers=headers("regular"),
            )
        ).status_code == 403
        fee = {"venue": "risex", "network": "testnet", "fee_units": 50}
        assert (
            await client.post(
                path + "/" + "a" * 32 + "/fee-begin",
                json=fee,
                headers=headers("regular"),
            )
        ).status_code == 403
        for value in (True, "50", -1, 65536):
            assert (
                await client.post(
                    path + "/" + "a" * 32 + "/fee-begin",
                    json={**fee, "fee_units": value},
                    headers=headers("admin"),
                )
            ).status_code == 422
        assert (
            await client.post(
                path + "/" + "a" * 32 + "/fee-begin",
                json={**fee, "recipient": "0x00"},
                headers=headers("admin"),
            )
        ).status_code == 422
        registration = {
            "venue": "risex",
            "network": "testnet",
            "owner": "0x" + "12" * 20,
            "slug": "depth-fixture",
            "name": "Depth",
        }
        assert (
            await client.post(
                path + "/builder-register/begin",
                json=registration,
                headers=headers("regular"),
            )
        ).status_code == 403
        assert (
            await client.post(
                path + "/builder-register/begin",
                json={**registration, "fee_recipient": "0x00"},
                headers=headers("admin"),
            )
        ).status_code == 422


@pytest.mark.parametrize("network", ["mainnet", "testnet"])
@pytest.mark.asyncio
async def test_risex_registration_only_owner_signature_one_shot_and_verified_lookup(
    wallet_app, monkeypatch, network
):
    owner = Account.create()
    address = evm_address(owner.address)
    net = NETWORKS["risex", network]
    posts = []
    reads = []
    recipient = address
    slug = "depth-fixture"
    name = "Depth fixture"
    ack = {
        "builder_id": 7,
        "slug": slug,
        "name": name,
        "tx_hash": "0x" + "12" * 32,
        "block_number": "123",
    }

    class Public:
        def __init__(self, venue, sandbox, session):
            assert venue == "risex" and sandbox == (network == "testnet")

        async def get(self, path, params=None):
            reads.append(path)
            if path == "/v1/auth/eip712-domain":
                return {
                    "data": {
                        "name": "RISEx",
                        "version": "1",
                        "chainId": net.chain_id,
                        "verifyingContract": "0x" + "11" * 20,
                    }
                }
            if path == "/v1/system/config":
                return {"data": {"addresses": {"auth": "0x" + "11" * 20}}}
            if path == "/v1/auth/nonce":
                return {"data": {"nonce": "12" * 32}}
            if path == "/v1/builders/" + slug:
                return {
                    "data": {
                        "builder": {
                            "is_active": True,
                            "builder_id": 7,
                            "slug": slug,
                            "name": name,
                            "fee_recipient": recipient,
                        }
                    }
                }
            raise AssertionError(path)

    class Session:
        def __init__(self, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        def post(self, url, **kw):
            assert url == net.rest_url + "/v1/builders"
            assert kw["json"]["account"] == address and kw["allow_redirects"] is False
            posts.append(kw["json"])
            self.status = 200
            return self

        async def json(self):
            return {"data": ack}

    monkeypatch.setattr(routes, "NativePublicMarket", Public)
    monkeypatch.setattr(routes.aiohttp, "ClientSession", Session)
    base = "/api/v1/config/native-wallets"
    data = {
        "venue": "risex",
        "network": network,
        "owner": address,
        "slug": slug,
        "name": name,
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=wallet_app), base_url="http://offline.test"
    ) as client:
        start = await client.post(
            base + "/builder-register/begin", json=data, headers=headers("admin")
        )
        assert start.status_code == 201, start.text
        challenge = start.json()
        confirm = base + "/builder-register/" + challenge["id"] + "/confirm"
        typed = encode_typed_data(full_message=challenge["payload"])
        bad = "0x" + bytes(Account.create().sign_message(typed).signature).hex()
        params = {"venue": "risex", "network": network, "signature": bad}
        assert (
            await client.post(confirm, json=params, headers=headers("admin"))
        ).status_code == 409
        assert posts == []
        good = "0x" + bytes(owner.sign_message(typed).signature).hex()
        params["signature"] = good
        assert (
            await client.post(
                confirm,
                json={
                    **params,
                    "network": "mainnet" if network == "testnet" else "testnet",
                },
                headers=headers("admin"),
            )
        ).status_code == 409
        result = await client.post(confirm, json=params, headers=headers("admin"))
        assert result.status_code == 200, result.text
        assert (
            result.json()["recipient"] == address
            and result.json()["receipt_verified"] is True
        )
        assert len(posts) == 1
        replay = await client.post(confirm, json=params, headers=headers("admin"))
        assert replay.status_code == 200 and len(posts) == 1
        lookup = await client.get(
            base + "/builder-admin-lookup",
            params={
                "venue": "risex",
                "network": network,
                "owner": address,
                "slug": slug,
            },
            headers=headers("admin"),
        )
        assert lookup.status_code == 200 and lookup.json()["builder_id"] == 7
        assert len(posts) == 1
