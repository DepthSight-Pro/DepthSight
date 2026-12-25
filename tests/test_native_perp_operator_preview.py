from contextlib import asynccontextmanager
from decimal import Decimal
import importlib.util
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from api.native_wallet_operator import OperatorPreview, operator_preview_enabled
from bot_module.exchanges.native.catalog import NativeVenueError
from bot_module.exchanges.native.protection import RiseOperatorBudget
from bot_module.exchanges.native import risex_operator as op


NOW = 1780000000
WALLET = "0x" + "24" * 20
DELEGATE = "0x" + "35" * 20
BINDING = "87" * 16
DOMAIN = {
    "name": "RISEx",
    "version": "1",
    "chain_id": "11155931",
    "verifying_contract": "0x6DA86F486b5E6536358F5b122dBe184522CA0eE3",
}
PREVIEW = {
    "DEPTH_RISEX_OPERATORHUB_PREVIEW": "testnet-read-only",
    "DEPTH_NATIVE_WALLET_ONBOARDING": "testnet",
}
LOCAL_DB = {
    "POSTGRES_USER": "offline",
    "POSTGRES_PASSWORD": "offline",
    "POSTGRES_HOST": "localhost",
    "POSTGRES_DB": "offline",
    "DB_DIRECT_DATABASE_URL": "",
}


class TestOperatorAllowancePreview(IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = Mock(
            verified_row=AsyncMock(
                return_value={
                    "account": WALLET,
                    "owner": WALLET,
                    "delegate": DELEGATE,
                    "expires_at": NOW + 86400,
                }
            )
        )
        self.session = Mock()
        self.offchain = RiseOperatorBudget(
            op.RISK_TESTNET, WALLET, op.OPERATOR, Decimal("0"), NOW - 1, 0
        )
        self.public = Mock(
            get=AsyncMock(
                side_effect=lambda path: (
                    DOMAIN
                    if path == "/v1/auth/eip712-domain"
                    else {"nonce_anchor": "5", "current_bitmap_index": 6}
                )
            )
        )
        self.reader = Mock(
            read_latest=AsyncMock(side_effect=lambda *_: self.offchain),
            read_existing=AsyncMock(side_effect=lambda *_: self.offchain),
            _public=self.public,
        )
        self.service = OperatorPreview(
            self.store, self.session, uid=12, reader=self.reader, clock=lambda: NOW
        )

    async def test_backend_preview_has_only_unsigned_data_and_rejects_wrong_user_and_hidden_action(
        self,
    ):
        self.assertFalse(operator_preview_enabled({}))
        self.assertFalse(
            operator_preview_enabled({"DEPTH_RISEX_OPERATORHUB_PREVIEW": "mainnet"})
        )
        draft = await self.service.prepare(
            BINDING, notional_usd="250.25", ttl_seconds=900, explicit=True
        )
        self.store.verified_row.assert_awaited_once_with(
            12, BINDING, op.RISK_TESTNET, NOW
        )
        self.assertTrue(draft["preview_only"])
        self.assertFalse(draft["live_trading"])
        self.assertEqual(
            draft["typed_data"]["message"]["budget"], "250250000000000000000"
        )
        self.assertEqual(draft["expires_at"], NOW + 900)
        self.assertNotIn("signature", draft)
        self.assertNotIn("tx_hash", draft)
        self.session.post.assert_not_called()
        with self.assertRaisesRegex(NativeVenueError, "read-only"):
            await self.service._rpc("eth_sendRawTransaction", [])
        with self.assertRaisesRegex(NativeVenueError, "separately"):
            await self.service.prepare(
                BINDING, notional_usd="250", ttl_seconds=900, explicit=False
            )
        self.store.verified_row.return_value = None
        self.reader.read_latest.reset_mock()
        with self.assertRaisesRegex(NativeVenueError, "binding not found"):
            await self.service.status("11" * 16)
        self.reader.read_latest.assert_not_awaited()

    async def test_rpc_is_pinned_read_only_with_no_redirect_or_write(self):
        @asynccontextmanager
        async def wire(*args, **kwargs):
            self.assertEqual(args, (op.RPC_URL,))
            self.assertEqual(kwargs["json"]["method"], "eth_chainId")
            self.assertIs(kwargs["allow_redirects"], False)
            yield SimpleNamespace(
                status=200,
                json=AsyncMock(
                    return_value={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "result": hex(op.RISK_TESTNET.chain_id),
                    }
                ),
            )

        self.session.post.side_effect = wire
        self.assertEqual(
            await self.service._rpc("eth_chainId", []), hex(op.RISK_TESTNET.chain_id)
        )
        self.session.post.assert_called_once()

    async def test_actual_settings_endpoint_off_by_default_and_uses_authenticated_binding(
        self,
    ):
        async def user():
            return SimpleNamespace(id=12, role="admin")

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
            "api.routes._operator_preview_test_router", module_path
        )
        route = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, stubs), patch.dict(os.environ, LOCAL_DB):
            spec.loader.exec_module(route)
        app = FastAPI()
        app.include_router(route.native_wallet_router)
        app.dependency_overrides[route.get_db] = lambda: Mock()
        api = f"/api/v1/config/native-wallets/{BINDING}/operator-hub"
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://offline.local"
        ) as client:
            with (
                patch.dict(os.environ, dict.fromkeys(PREVIEW, "off")),
                patch.object(route, "OperatorPreview") as fn,
            ):
                self.assertEqual((await client.get(api)).status_code, 404)
                fn.assert_not_called()
            with (
                patch.dict(os.environ, PREVIEW),
                patch.object(route, "OperatorPreview", return_value=self.service) as fn,
            ):
                reply = await client.post(
                    api + "/preview",
                    json={
                        "notional_usd": "250.25",
                        "ttl_seconds": 900,
                        "explicit": True,
                    },
                )
                self.assertEqual(reply.status_code, 200, reply.text)
                self.assertTrue(reply.json()["preview_only"])
                self.assertEqual(fn.call_args.kwargs["uid"], 12)
                self.offchain = RiseOperatorBudget(
                    op.RISK_TESTNET,
                    WALLET,
                    op.OPERATOR,
                    Decimal("205"),
                    NOW - 1,
                    NOW + 900,
                )
                proof = await client.get(api)
                self.assertEqual(proof.status_code, 200)
                self.assertEqual(proof.json()["remaining_notional_usd"], "205")
                self.assertEqual(proof.json()["revocation_preview"]["from"], WALLET)
                invalid = await client.post(
                    api + "/preview",
                    json={
                        "notional_usd": "250",
                        "ttl_seconds": 3601,
                        "explicit": "true",
                    },
                )
                self.assertEqual(invalid.status_code, 422)
                self.assertEqual(
                    (await client.post(api + "/submit", json={})).status_code, 404
                )
