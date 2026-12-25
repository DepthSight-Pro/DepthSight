"""Test authenticated RISEx testnet approval without live RPC, wallets or relay."""

from contextlib import asynccontextmanager
from decimal import Decimal
import importlib.util
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from eth_account import Account
from eth_account.messages import encode_typed_data
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api.native_wallet_operator_relay import OperatorRelay, relay_enabled
from api.native_wallet_operator_store import OperatorAuditStore, operator_approvals
from api.native_wallet_store import bindings, metadata
from bot_module.exchanges.native.catalog import NativeVenueError
from bot_module.exchanges.native.protection import RiseOperatorBudget
from bot_module.exchanges.native.risex_operator import AUTH, OPERATOR, RISK_TESTNET


NOW = 1780000000
ID = "f1" * 16
FIX_ENV = {
    "POSTGRES_USER": "offline",
    "POSTGRES_DB": "offline",
    "POSTGRES_PASSWORD": "offline",
    "POSTGRES_HOST": "localhost",
    "DB_DIRECT_DATABASE_URL": "",
}
ENABLE = {
    "ACTIVE_TRADING_ENVIRONMENT": "testnet",
    "DEPTH_NATIVE_WALLET_ONBOARDING": "testnet",
    "DEPTH_RISEX_OPERATORHUB_RELAY": "explicit-testnet",
}
DOMAIN = {
    "name": "RISEx",
    "version": "1",
    "chain_id": "11155931",
    "verifying_contract": "0x6DA86F486b5E6536358F5b122dBe184522CA0eE3",
}
NO_GRANT = "0x" + "b1" * 32
GRANT = "0x" + "b2" * 32
REVOKE = "0x" + "b3" * 32


class RelayTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.addAsyncCleanup(self.engine.dispose)
        async with self.engine.begin() as cn:
            await cn.run_sync(metadata.create_all)
        self.db = async_sessionmaker(self.engine, expire_on_commit=False)()
        self.addAsyncCleanup(self.db.close)
        self.owner = Account.create()
        self.w = self.owner.address.lower()
        self.delegate = Account.create().address.lower()
        await self.db.execute(insert(metadata.tables["users"]).values(id=10))
        await self.db.execute(
            insert(bindings).values(
                id=ID,
                user_id=10,
                venue="risex",
                network="testnet",
                chain_id=11155931,
                owner=self.w,
                account=self.w,
                delegate=self.delegate,
                expires_at=NOW + 10000,
                sealed_key="fake encrypted fixture",
                fee_units=0,
            )
        )
        await self.db.commit()
        self.audit = OperatorAuditStore(self.db)
        from api.native_wallet_store import WalletStore

        self.repo = WalletStore(self.db)
        self.now = NOW
        self.lose_response = False
        self.proof = self.budget("0", 0, NOW - 1, NO_GRANT)
        self.latest_proof = None
        self.calls = 0
        self.session = Mock(post=Mock(side_effect=self.wire))
        pub = Mock(
            get=AsyncMock(
                side_effect=lambda path: (
                    DOMAIN
                    if path == "/v1/auth/eip712-domain"
                    else {"nonce_anchor": "0", "current_bitmap_index": 2}
                )
            )
        )
        self.reader = Mock(
            read=AsyncMock(side_effect=lambda *_: self.proof),
            read_latest=AsyncMock(
                side_effect=lambda *_: self.latest_proof or self.proof
            ),
            _public=pub,
        )
        self.service = OperatorRelay(
            self.repo,
            self.session,
            uid=10,
            audit=self.audit,
            reader=self.reader,
            clock=lambda: self.now,
        )

    def budget(self, usd, expiry, seen, block):
        return RiseOperatorBudget(
            RISK_TESTNET, self.w, OPERATOR, Decimal(usd), seen, expiry, block
        )

    @asynccontextmanager
    async def wire(self, url, **kwargs):
        self.calls += 1
        rows = (await self.db.execute(select(operator_approvals))).mappings().all()
        self.assertEqual(rows[-1]["state"], "pending")
        self.assertNotIn("signature", str(rows[-1]["intent"]))
        self.assertEqual(url, "https://api.testnet.rise.trade/v1/auth/approve-single")
        self.assertFalse(kwargs["allow_redirects"])
        self.assertEqual(kwargs["json"]["operator"], OPERATOR)
        self.assertEqual(kwargs["json"]["account"], self.w)
        if self.lose_response:
            raise TimeoutError("relay may have committed")
        # No transaction ID or proof from the relayer.
        yield SimpleNamespace(status=204)

    async def challenge(self):
        return await self.service.create_challenge(
            ID, notional_usd="250.25", ttl_seconds=900, explicit=True
        )

    def signature(self, result, account=None):
        typed = result["typed_data"]
        return (
            "0x"
            + bytes(
                (account or self.owner)
                .sign_message(encode_typed_data(full_message=typed))
                .signature
            ).hex()
        )

    async def test_one_shot_owner_signature_pending_recovery_and_revocation(self):
        result = await self.challenge()
        self.assertEqual(
            result["typed_data"]["domain"],
            {
                "name": "RISEx",
                "version": "1",
                "chainId": 11155931,
                "verifyingContract": AUTH,
            },
        )
        rid = result["approval_id"]
        with self.assertRaisesRegex(NativeVenueError, "owner must sign"):
            await self.service.submit(ID, rid, self.signature(result, Account.create()))
        self.assertEqual(self.calls, 0)
        self.lose_response = True
        response = await self.service.submit(ID, rid, self.signature(result))
        self.assertEqual(response["state"], "pending")
        with self.assertRaisesRegex(NativeVenueError, "already submitted"):
            await self.service.submit(ID, rid, self.signature(result))
        with self.assertRaisesRegex(NativeVenueError, "No verified"):
            await self.service.current_for_canary(ID, "20")
        self.proof = self.budget("250.24", result["expires_at"], NOW, GRANT)
        self.assertEqual(
            (await self.service.approval_status(ID, rid))["state"], "pending"
        )
        self.proof = self.budget("250.25", result["expires_at"], NOW, GRANT)
        verified = await self.service.approval_status(ID, rid)
        self.assertEqual(verified["state"], "verified")
        saved = await self.audit.get(10, ID, rid)
        self.assertEqual(saved["proof_block"], GRANT)
        self.assertEqual(self.calls, 1)
        self.proof = self.budget("100", result["expires_at"], NOW, GRANT)
        self.assertEqual(
            (await self.service.current_for_canary(ID, "85")).remaining_usd,
            Decimal("100"),
        )
        with self.assertRaisesRegex(NativeVenueError, "enough time and budget"):
            await self.service.current_for_canary(ID, "101")
        self.proof = self.budget("0", 0, NOW, REVOKE)
        self.assertEqual(
            (await self.service.approval_status(ID, rid))["state"], "revoked"
        )
        self.assertEqual(self.calls, 1)
        self.assertIsNone(await self.audit.latest_current(10, ID, NOW))

    async def test_l2_finality_does_not_fake_confirmation_or_accept_a_revoked_latest_grant(
        self,
    ):
        self.proof = self.budget("0", 0, NOW - 1099, NO_GRANT)
        self.latest_proof = self.budget("0", 0, NOW - 1, NO_GRANT)
        with self.assertRaisesRegex(NativeVenueError, "longer allowance"):
            await self.challenge()
        result = await self.service.create_challenge(
            ID, notional_usd="200", ttl_seconds=2700, explicit=True
        )
        rid = result["approval_id"]
        self.assertEqual(
            (await self.service.submit(ID, rid, self.signature(result)))["state"],
            "pending",
        )
        self.latest_proof = self.budget("200", result["expires_at"], NOW, GRANT)
        self.assertEqual(
            (await self.service.approval_status(ID, rid))["state"], "pending"
        )
        self.now = NOW + 1099
        self.proof = self.budget("200", result["expires_at"], NOW, GRANT)
        self.latest_proof = self.budget("100", result["expires_at"], self.now, GRANT)
        self.assertEqual(
            (await self.service.approval_status(ID, rid))["state"], "verified"
        )
        self.assertEqual(
            (await self.service.current_for_canary(ID, "40")).remaining_usd,
            Decimal("100"),
        )
        self.latest_proof = self.budget("0", 0, self.now, REVOKE)
        with self.assertRaisesRegex(NativeVenueError, "revoked"):
            await self.service.current_for_canary(ID, "40")
        self.assertEqual(
            (await self.service.approval_status(ID, rid))["state"], "not_current"
        )
        self.assertEqual(self.calls, 1)

    async def test_superseded_stale_and_different_tenant_denied(self):
        first = await self.challenge()
        later = await self.challenge()
        with self.assertRaisesRegex(NativeVenueError, "unavailable"):
            await self.service.submit(ID, first["approval_id"], self.signature(first))
        other = OperatorRelay(
            self.repo,
            self.session,
            uid=11,
            audit=self.audit,
            reader=self.reader,
            clock=lambda: self.now,
        )
        with self.assertRaisesRegex(NativeVenueError, "binding not found"):
            await other.approval_status(ID, later["approval_id"])
        self.now += 121
        with self.assertRaisesRegex(NativeVenueError, "expired"):
            await self.service.submit(ID, later["approval_id"], self.signature(later))
        self.assertEqual(self.calls, 0)

    async def test_actual_http_routes_require_explicit_mode_and_never_self_promote_to_trading(
        self,
    ):
        for patch_env in (
            {},
            {**ENABLE, "ACTIVE_TRADING_ENVIRONMENT": "mainnet"},
            {**ENABLE, "DEPTH_NATIVE_WALLET_ONBOARDING": "both"},
        ):
            self.assertFalse(relay_enabled(patch_env))

        async def user():
            return SimpleNamespace(id=10, role="admin")

        stubs = {
            "api.auth": SimpleNamespace(get_current_user=user),
            "api.security": SimpleNamespace(
                decrypt_data=Mock(), encrypt_data=Mock(), hash_data=Mock()
            ),
        }
        module_path = (
            Path(__file__).resolve().parents[1] / "api/routes/native_wallets.py"
        )
        spec = importlib.util.spec_from_file_location(
            "api.routes._operator_relay_test_router", module_path
        )
        router = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, stubs), patch.dict(os.environ, FIX_ENV):
            spec.loader.exec_module(router)
        app = FastAPI()
        app.include_router(router.native_wallet_router)
        app.dependency_overrides[router.get_db] = lambda: self.db
        body = {"notional_usd": "250.25", "ttl_seconds": 900, "explicit": True}
        base = f"/api/v1/config/native-wallets/{ID}/operator-hub"
        patcher = patch.object(router, "OperatorRelay", return_value=self.service)
        patcher.start()
        self.addCleanup(patcher.stop)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://offline.local"
        ) as client:
            with patch.dict(
                os.environ,
                {
                    "DEPTH_NATIVE_WALLET_ONBOARDING": "testnet",
                    "DEPTH_RISEX_OPERATORHUB_RELAY": "off",
                },
            ):
                self.assertEqual(
                    (await client.post(base + "/challenge", json=body)).status_code, 404
                )
            with patch.dict(os.environ, ENABLE):
                reply = await client.post(base + "/challenge", json=body)
                self.assertEqual(reply.status_code, 201, reply.text)
                result = reply.json()
                rid = result["approval_id"]
                self.assertFalse(result["preview_only"])
                payload = {"signature": self.signature(result)}
                reply = await client.post(
                    base + "/approvals/" + rid + "/submit", json=payload
                )
                self.assertEqual(reply.status_code, 202, reply.text)
                self.assertFalse(reply.json()["live_trading"])
                self.assertEqual(reply.json()["state"], "pending")
                second = await client.post(
                    base + "/approvals/" + rid + "/submit", json=payload
                )
                self.assertEqual(second.status_code, 409)
                self.assertEqual(self.calls, 1)
                self.assertEqual(
                    (await client.get(base + "/approvals/" + rid)).status_code, 200
                )

    async def test_mainnet_hosted_hub_explicit_owner_limits_and_readback_survive_policy_change(
        self,
    ):
        env = {
            **ENABLE,
            "ACTIVE_TRADING_ENVIRONMENT": "mainnet",
            "DEPTH_NATIVE_WALLET_ONBOARDING": "both",
            "HUB_NATIVE_TESTNET_TRADING": "true",
            "HUB_TRADING_AUTOSCALE": "false",
            "HUB_TRADING_WORKER": "hub",
        }
        with patch.dict(os.environ, env):
            # Short existing key: longer choice cannot silently truncate.
            with self.assertRaisesRegex(
                NativeVenueError, "exceeds the owner API grant"
            ):
                await self.service.create_challenge(
                    ID, notional_usd="15000", ttl_seconds=30 * 86400, explicit=True
                )
            remaining = await self.service.create_challenge(
                ID, notional_usd="15000", until_binding_expiry=True, explicit=True
            )
            self.assertEqual(remaining["expires_at"], NOW + 10000)
            self.assertEqual(
                remaining["typed_data"]["message"]["budget"], str(15000 * 10**18)
            )
            self.assertEqual(self.calls, 0)
            # Extend only the fixture API grant to test the allowed choices.
            await self.db.execute(
                update(bindings)
                .where(bindings.c.id == ID)
                .values(expires_at=NOW + 366 * 86400)
            )
            await self.db.commit()
            for days in (30, 90, 365):
                result = await self.service.create_challenge(
                    ID, notional_usd="100000", ttl_seconds=days * 86400, explicit=True
                )
                self.assertEqual(result["expires_at"], NOW + days * 86400)
            rid = result["approval_id"]
            with self.assertRaises(NativeVenueError):
                await self.service.create_challenge(
                    ID, notional_usd="100001", ttl_seconds=30 * 86400, explicit=True
                )
            with self.assertRaisesRegex(NativeVenueError, "owner must sign"):
                await self.service.submit(
                    ID, rid, self.signature(result, Account.create())
                )
            with patch.dict(
                os.environ, {"DEPTH_RISEX_OPERATORHUB_MAX_NOTIONAL_USD": "1000"}
            ):
                with self.assertRaisesRegex(NativeVenueError, "current Testnet"):
                    await self.service.submit(ID, rid, self.signature(result))
            self.assertEqual(self.calls, 0)
            self.assertEqual(
                (await self.service.submit(ID, rid, self.signature(result)))["state"],
                "pending",
            )
            self.assertEqual(self.calls, 1)
            self.proof = self.budget("100000", result["expires_at"], NOW, GRANT)
            with patch.dict(
                os.environ,
                {
                    "DEPTH_RISEX_OPERATORHUB_MAX_NOTIONAL_USD": "1000",
                    "DEPTH_RISEX_OPERATORHUB_MAX_TTL_SECONDS": "3600",
                },
            ):
                # Already-relayed immutable proof remains readable after policy change.
                self.assertEqual(
                    (await self.service.approval_status(ID, rid))["state"], "verified"
                )
            self.assertEqual(self.calls, 1)

    async def test_claim_rechecks_current_finite_delegate_under_binding_lock(self):
        result = await self.challenge()
        rid = result["approval_id"]

        async def shortened(*_):
            await self.db.execute(
                update(bindings).where(bindings.c.id == ID).values(expires_at=NOW + 800)
            )
            await self.db.commit()
            return self.proof

        self.reader.read_latest.side_effect = shortened
        with self.assertRaisesRegex(NativeVenueError, "already claimed"):
            await self.service.submit(ID, rid, self.signature(result))
        self.assertEqual(self.calls, 0)
        self.assertEqual((await self.audit.get(10, ID, rid))["state"], "prepared")
