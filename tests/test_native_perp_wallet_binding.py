"""Local wallet binding tests; all venue and wallet actions are simulated."""

from contextlib import asynccontextmanager
from cryptography.fernet import Fernet
from eth_account import Account
from eth_account.messages import encode_typed_data
from sqlalchemy import create_engine, insert
from sqlalchemy.orm import Session
from unittest import IsolatedAsyncioTestCase
import subprocess

import pytest

from api.native_wallet_service import WalletService
from tests.optional_dependencies import require_optional_package
from api.native_wallet_store import WalletStore, metadata, resolve_native_binding
from bot_module.exchanges.native.catalog import (
    NativeVenueError,
    aptos_address,
    network_for,
)
from bot_module.exchanges.native.wallet_protocol import BuilderPolicy, OwnerProtocol
from bot_module.exchanges.native import wallet_protocol


NOW = 1780000000
EVM_AUTH, EVM_ROUTER, EVM_RECIPIENT = ["0x" + v * 40 for v in "abc"]


def test_isolated_decibel_wallet_sdk_receives_only_scope(monkeypatch):
    decibel = network_for("decibel_testnet")
    monkeypatch.setenv("DEPTH_NATIVE_WALLET_SDK_PYTHON", "/opt/native/bin/python")
    seen = []

    def run(args, **options):
        seen.append(args)
        assert options == {
            "env": {},
            "capture_output": True,
            "check": True,
            "timeout": 8,
        }
        if args[-2] == "config":
            return subprocess.CompletedProcess(
                args, 0, b'{"chain_id":2,"fullnode_url":"https://testnet.example/v1"}'
            )
        return subprocess.CompletedProcess(
            args, 0, b'{"address":"0x123","private_key":"synthetic-delegate"}'
        )

    monkeypatch.setattr(wallet_protocol.subprocess, "run", run)
    wallet_protocol._decibel_config.cache_clear()
    try:
        assert wallet_protocol._decibel_config(decibel).chain_id == decibel.chain_id
        assert wallet_protocol.generate_delegate(decibel) == (
            aptos_address("0x123"),
            "synthetic-delegate",
        )
        assert [args[-2:] for args in seen] == [
            ["config", "testnet"],
            ["delegate", "testnet"],
        ]
    finally:
        wallet_protocol._decibel_config.cache_clear()

    def fail(args, **options):
        raise subprocess.CalledProcessError(1, args, stderr=b"private-output")

    monkeypatch.setattr(wallet_protocol.subprocess, "run", fail)
    with pytest.raises(
        NativeVenueError, match="Decibel wallet SDK is unavailable"
    ) as error:
        wallet_protocol.generate_delegate(decibel)
    assert "private-output" not in str(error.value)


def test_decibel_import_sdk_passes_secret_only_via_stdin(monkeypatch):
    secret = "ed25519-priv-0x" + "23" * 32

    def run(args, **options):
        assert args[-2:] == ["delegate-address", "testnet"]
        assert secret not in " ".join(args)
        assert options["env"] == {}
        assert options["input"] == secret.encode("ascii")
        return subprocess.CompletedProcess(args, 0, b'{"address":"0x123"}')

    monkeypatch.setattr(wallet_protocol.subprocess, "run", run)
    assert wallet_protocol._run_wallet_sdk(
        "/opt/native/bin/python", "delegate-address", "testnet", secret=secret
    ) == {"address": "0x123"}


class RiseMarket:
    def __init__(self, nt, owner):
        self.net, self.owner, self.active, self.cap = nt, owner, False, 0

    async def get(self, path, params=None):
        if path == "/v1/auth/eip712-domain":
            return {
                "name": "RiseXAuthorization",
                "version": "1",
                "chain_id": str(self.net.chain_id),
                "verifying_contract": EVM_AUTH,
            }
        if path == "/v1/system/config":
            return {"addresses": {"auth": EVM_AUTH, "router": EVM_ROUTER}}
        if path == f"/v1/nonce-state/{self.owner}":
            return {"nonce_anchor": "123", "current_bitmap_index": 7}
        if path == "/v1/auth/session-key-status":
            return {"status": 1 if self.active else 0}
        if path == "/v1/builders/depthsight":
            return {
                "builder": {
                    "builder_id": 9,
                    "is_active": True,
                    "fee_recipient": EVM_RECIPIENT,
                },
                "has_approval": bool(self.cap),
                "user_max_fee_bps": self.cap,
            }
        raise AssertionError(path)


class AptosMarket:
    def __init__(self, network, owner, sub):
        self.network, self.owner, self.sub = network, owner, sub
        self.delegations = []

    async def get(self, path, params):
        if path == "/api/v1/subaccounts":
            if params["owner"] == getattr(self, "recipient_owner", None):
                return [
                    {
                        "subaccount_address": self.recipient,
                        "primary_account_address": self.recipient_owner,
                        "is_active": True,
                    }
                ]
            if params["owner"] != self.owner:
                return []
            return [
                {
                    "subaccount_address": self.sub,
                    "primary_account_address": self.owner,
                    "is_active": True,
                }
            ]
        if path == "/api/v1/delegations":
            self.assert_scope(params)
            return self.delegations
        raise AssertionError(path)

    def assert_scope(self, params):
        if params["subaccount"] != self.sub:
            raise AssertionError("Wrong subaccount")


class LocalAsyncSession:
    """Exercise real SQL statements/transactions without extra DB drivers."""

    def __init__(self, engine):
        self.session = Session(engine)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        self.session.close()

    async def execute(self, stmt):
        return self.session.execute(stmt)

    async def commit(self):
        self.session.commit()

    async def rollback(self):
        self.session.rollback()


class WalletBindingTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        with self.engine.begin() as conn:
            metadata.create_all(conn)
            conn.execute(insert(metadata.tables["users"]), [{"id": 1}, {"id": 2}])
        self.cipher = Fernet(Fernet.generate_key())

    async def asyncTearDown(self):
        self.engine.dispose()

    def sessions(self):
        return LocalAsyncSession(self.engine)

    @asynccontextmanager
    async def svc(self, protocol, uid=1, now=NOW):
        async with self.sessions() as db:
            try:
                yield WalletService(
                    WalletStore(db),
                    protocol,
                    user_id=uid,
                    now=lambda: now,
                    encrypt=lambda v: self.cipher.encrypt(v.encode()).decode(),
                    decrypt=lambda v: self.cipher.decrypt(v.encode()).decode(),
                )
                await db.commit()
            except BaseException:
                await db.rollback()
                raise

    @staticmethod
    def sign(key, d):
        return (
            "0x"
            + bytes(key.sign_message(encode_typed_data(full_message=d)).signature).hex()
        )

    async def test_rise_relay_once_atomic_scope_and_expiry(self):
        owner, wrong = Account.create(), Account.create()
        net = network_for("risex_testnet")
        m = RiseMarket(net, owner.address.lower())
        proto = OwnerProtocol(
            net,
            None,
            policy=BuilderPolicy(EVM_RECIPIENT, 100, 9, "depthsight"),
            public=m,
        )
        calls = []

        async def relay(path, payload):
            calls.append((path, payload))
            if path == "/v1/auth/register-signer":
                # Emulate remote accepted + network disconnect before reply.
                m.active = True
                raise NativeVenueError("Indeterminate acknowledgement")
            m.cap = payload["max_fee_bps"]

        proto.send_rise = relay
        async with self.svc(proto) as svc:
            initial = await svc.begin(owner.address, None, 37)
            db_sess = await svc.store.session(1, initial["id"])
            self.assertNotIn("sealed_key", initial)
            self.assertNotIn(
                self.cipher.decrypt(db_sess["record"]["sealed_key"].encode()).decode(),
                str(initial),
            )
            self.assertEqual(initial["chain_id"], net.chain_id)
        async with self.svc(proto, uid=2) as svc:
            with self.assertRaises(NativeVenueError):
                await svc.confirm(
                    initial["id"],
                    "delegate",
                    signature=self.sign(owner, initial["payload"]),
                )
        async with self.svc(proto) as svc:
            with self.assertRaises(NativeVenueError):
                await svc.confirm(
                    initial["id"],
                    "delegate",
                    signature=self.sign(wrong, initial["payload"]),
                )
            self.assertEqual([], calls)
        with self.assertRaisesRegex(NativeVenueError, "Indeterminate"):
            async with self.svc(proto) as svc:
                await svc.confirm(
                    initial["id"],
                    "delegate",
                    signature=self.sign(owner, initial["payload"]),
                )
        async with self.svc(proto) as svc:
            fee = await svc.confirm(initial["id"], "delegate")
            self.assertEqual(fee["action"], "fee")
            self.assertEqual(len(calls), 1)
        async with self.svc(proto) as svc:
            result = await svc.confirm(
                initial["id"], "fee", signature=self.sign(owner, fee["payload"])
            )
            self.assertEqual(result["binding"]["fee_units"], 37)
            self.assertNotIn("sealed_key", result["binding"])
            self.assertEqual(calls[1][0], "/v1/orders/builder-fee/approve")
            self.assertEqual(calls[1][1]["permit"]["signer"], owner.address.lower())
            bid = result["binding"]["id"]
        async with self.svc(proto) as svc:
            with self.assertRaises(NativeVenueError):
                await svc.confirm(
                    initial["id"], "fee", signature=self.sign(owner, fee["payload"])
                )
            self.assertEqual(len(calls), 2)
        async with self.sessions() as db:
            binding = await resolve_native_binding(
                db, user_id=1, binding_id=bid, exchange="risex_testnet", now=NOW
            )
            self.assertEqual(binding.account, owner.address.lower())
            self.assertIsNone(binding.place_protected)
            for user, exchange, now in [
                (1, "risex", NOW),
                (2, "risex_testnet", NOW),
                (1, "risex_testnet", NOW + 86401),
            ]:
                self.assertIsNone(
                    await resolve_native_binding(
                        db, user_id=user, binding_id=bid, exchange=exchange, now=now
                    )
                )
            self.assertFalse(await WalletStore(db).remove(2, bid))

    async def test_mainnet_risex_embedded_import_minimum_cap_and_reuse(self):
        owner, delegate = Account.create(), Account.create()
        net = network_for("risex")
        market = RiseMarket(net, owner.address.lower())
        market.active = True
        policy = BuilderPolicy(EVM_RECIPIENT, 500, 9, "depthsight")
        proto = OwnerProtocol(net, None, policy=policy, public=market)
        secret = "0x" + delegate.key.hex()
        async with self.svc(proto) as service:
            for units in (0, 99):
                with self.assertRaisesRegex(NativeVenueError, "at least 0.01"):
                    await service.import_mainnet_delegate(owner.address, secret, units)
                with self.assertRaisesRegex(NativeVenueError, "at least 0.01"):
                    await service.begin(owner.address, None, units)
            with self.assertRaisesRegex(NativeVenueError, "does not cover"):
                await service.import_mainnet_delegate(owner.address, secret, 100)
            market.cap = 99
            with self.assertRaisesRegex(NativeVenueError, "does not cover"):
                await service.import_mainnet_delegate(owner.address, secret, 100)
            market.cap = 500
            row = await service.import_mainnet_delegate(owner.address, secret, 100)
            self.assertEqual((row["fee_units"], row["builder"]), (100, EVM_RECIPIENT))
            with self.assertRaisesRegex(NativeVenueError, "at least 0.01"):
                await service.begin_fee_update(row["id"], 0)
            result = await service.begin_fee_update(row["id"], 300)
            self.assertEqual(result["action"], "connected")
            self.assertEqual(result["binding"]["fee_units"], 300)
            self.assertEqual(market.cap, 500)
            self.assertEqual(result["binding"]["id"], row["id"])
            # Reuse did not need a signer secret, new owner signature, or venue write.
            self.assertNotIn("sealed_key", result["binding"])

    async def test_mainnet_wallet_signer_reuses_prior_builder_cap(self):
        owner = Account.create()
        net = network_for("risex")
        market = RiseMarket(net, owner.address.lower())
        market.cap = 500
        protocol = OwnerProtocol(
            net,
            None,
            policy=BuilderPolicy(EVM_RECIPIENT, 500, 9, "depthsight"),
            public=market,
        )
        calls = []

        async def relay(path, payload):
            calls.append(path)
            market.active = True

        protocol.send_rise = relay
        async with self.svc(protocol) as service:
            initial = await service.begin(owner.address, None, 100)
            result = await service.confirm(
                initial["id"],
                "delegate",
                signature=self.sign(owner, initial["payload"]),
            )
            self.assertEqual(result["action"], "connected")
            self.assertEqual(result["binding"]["fee_units"], 100)
            self.assertEqual(calls, ["/v1/auth/register-signer"])
            self.assertEqual(market.cap, 500)

    async def test_manual_risex_import_requires_live_grant_and_seals_only_delegate(
        self,
    ):
        owner, delegate = Account.create(), Account.create()
        net = network_for("risex_testnet")
        market = RiseMarket(net, owner.address.lower())
        protocol = OwnerProtocol(net, None, policy=None, public=market)
        secret = "0x" + delegate.key.hex()
        async with self.svc(protocol) as service:
            with self.assertRaisesRegex(
                NativeVenueError, "delegation is not confirmed"
            ):
                await service.import_testnet_delegate(owner.address, secret)
            self.assertEqual(await service.store.list(1, NOW), [])
            market.active = True
            with self.assertRaisesRegex(NativeVenueError, "owner key"):
                await service.import_testnet_delegate(
                    owner.address, "0x" + owner.key.hex()
                )
            row = await service.import_testnet_delegate(owner.address, secret)
            self.assertEqual(row["delegate"], delegate.address.lower())
            self.assertEqual(row["fee_units"], 0)
            self.assertEqual(row["expires_at"], 0)
            self.assertNotIn("sealed_key", row)
            stored = await service.store.verified_row(1, row["id"], net, NOW)
            self.assertEqual(
                self.cipher.decrypt(stored["sealed_key"].encode()).decode(), secret
            )
        async with self.svc(protocol, now=NOW + 3 * 86400) as service:
            self.assertEqual(
                await service.store.list(1, NOW + 3 * 86400),
                [{**row, "runtime_key_id": None}],
            )
        async with self.svc(protocol, uid=2) as service:
            with self.assertRaises(NativeVenueError):
                await service.import_testnet_delegate(owner.address, secret)
            self.assertEqual(await service.store.list(2, NOW), [])

    async def test_decibel_validates_package_scope_timestamp_and_live_fee(self):
        import pytest

        pytest.importorskip(
            "aptos_sdk",
            reason="Decibel delegate creation requires the optional Aptos SDK",
        )
        owner, sub, recipient = map(aptos_address, ("0x81", "0x82", "0x83"))
        network = network_for("decibel_testnet")
        m = AptosMarket(network, owner, sub)
        m.recipient, m.recipient_owner = recipient, aptos_address("0x84")
        state = {"chain": 2, "tx": {}, "fee": 50, "delegate": None, "end": None}
        txid = "0x" + "a2" * 32

        async def rpc(method, path, data):
            if path == "":
                return {
                    "chain_id": state["chain"],
                    "ledger_version": "88",
                    "ledger_timestamp": str(NOW * 10**6),
                }
            if path.startswith("/accounts/"):
                if (
                    path
                    == "/accounts/" + recipient + "/resource/0x1::object::ObjectCore"
                ):
                    return {"data": {"owner": m.recipient_owner}}
                self.assertEqual(
                    path,
                    "/accounts/"
                    + sub
                    + "/resource/0x1::object::ObjectCore?ledger_version=88",
                )
                return {"data": {"owner": owner}}
            if path == "/view?ledger_version=88":
                self.assertEqual(data["arguments"], [sub])
                if data["function"].endswith("::view_is_subaccount_active"):
                    return [True]
                self.assertTrue(
                    data["function"].endswith("::view_delegated_permissions")
                )
                po = {
                    "key": {"__variant__": "TradePerpsAllMarkets"},
                    "value": {
                        "__variant__": "UnlimitedUntilVia",
                        "authorized_by": owner,
                        "expiration_time_s": str(state["end"]),
                    },
                }
                return [
                    {
                        "__variant__": "SortedVectorMap",
                        "entries": [
                            {
                                "key": state["delegate"],
                                "value": {
                                    "__variant__": "V1",
                                    "perms": {
                                        "__variant__": "SortedVectorMap",
                                        "entries": [po],
                                    },
                                },
                            }
                        ],
                    }
                ]
            if path == "/transactions/by_hash/" + txid:
                return state["tx"]
            if path == "/view":
                self.assertEqual(data["arguments"], [sub, recipient])
                return [{"vec": [str(state["fee"])]}]
            raise AssertionError(path)

        proto = OwnerProtocol(
            network,
            None,
            policy=BuilderPolicy(recipient, 1000),
            public=m,
            aptos_rpc=rpc,
        )
        async with self.svc(proto) as svc:
            first = await svc.begin(owner, sub, 50)
            self.assertTrue(
                first["payload"]["function"].endswith(
                    "::delegate_perp_trading_to_for_subaccount"
                )
            )
            row = await svc.store.session(1, first["id"])
            r = row["record"]
            state["delegate"], state["end"] = r["delegate"], r["expires_at"]
            # The live REST endpoint omitted perp even when this same on-chain
            # delegate had both perp and spot. It is not the source of truth.
            m.delegations = [
                {
                    "delegated_account": r["delegate"],
                    "expiration_time_s": r["expires_at"],
                    "permission_type": "TradeSpotAllMarkets",
                }
            ]

        def payload(step, **overrides):
            return {
                "type": "user_transaction",
                "success": True,
                "sender": owner,
                "hash": txid,
                "timestamp": str(NOW * 10**6),
                "payload": {"type": "entry_function_payload", **step["payload"]},
                **overrides,
            }

        async with self.svc(proto) as svc:
            for tampered in (
                payload(first, sender="0xff"),
                payload(first, success=False),
                payload(first, timestamp="12"),
                {
                    **payload(first),
                    "payload": {
                        **payload(first)["payload"],
                        "function": "0xab::wrong::delegate",
                    },
                },
            ):
                state["tx"] = tampered
                with self.assertRaises(NativeVenueError):
                    await svc.confirm(first["id"], "delegate", tx_hash=txid)
            state["tx"] = payload(first)
            state["chain"] = 1
            with self.assertRaises(NativeVenueError):
                await svc.confirm(first["id"], "delegate", tx_hash=txid)
            state["chain"] = 2
            fee = await svc.confirm(first["id"], "delegate", tx_hash=txid)
            self.assertTrue(
                fee["payload"]["function"].endswith(
                    "::approve_max_builder_fee_for_subaccount"
                )
            )
            state["tx"] = payload(fee)
            state["fee"] = 60
            with self.assertRaisesRegex(NativeVenueError, "signed selection"):
                await svc.confirm(fee["id"], "fee", tx_hash=txid)
            state["fee"] = 50
            result = await svc.confirm(fee["id"], "fee", tx_hash=txid)
            self.assertEqual(result["binding"]["fee_units"], 50)
        async with self.svc(proto) as svc:
            self.assertEqual(len(await svc.store.list(1, NOW)), 1)

    async def test_no_policy_rejects_nonzero_fee_and_immutable_network(self):
        owner = Account.create()
        net = network_for("risex_testnet")
        proto = OwnerProtocol(
            net, None, policy=None, public=RiseMarket(net, owner.address.lower())
        )
        async with self.svc(proto) as svc:
            with self.assertRaises(NativeVenueError):
                await svc.begin(owner.address, None, 1)
            step = await svc.begin(owner.address, None, 0)
        other = network_for("risex")
        with self.assertRaisesRegex(NativeVenueError, "another network"):
            async with self.svc(
                OwnerProtocol(
                    other,
                    None,
                    policy=None,
                    public=RiseMarket(other, owner.address.lower()),
                )
            ) as svc:
                await svc.confirm(
                    step["id"], "delegate", signature=self.sign(owner, step["payload"])
                )
        with self.assertRaisesRegex(NativeVenueError, "expired"):
            async with self.svc(proto, now=NOW + 241) as svc:
                await svc.confirm(
                    step["id"], "delegate", signature=self.sign(owner, step["payload"])
                )


@pytest.mark.parametrize("network_name", ["testnet", "mainnet"])
@pytest.mark.parametrize("fee_units", [0, 500])
@pytest.mark.asyncio
async def test_decibel_committed_fee_receipt_object_argument_and_original_window(
    network_name, fee_units
):
    """Real Decibel ABI Object<Subaccount> on committed Aptos JSON, no signature replay."""
    from bot_module.exchanges.native.decibel_deployments import decibel_package

    net = network_for("decibel_testnet" if network_name == "testnet" else "decibel")
    owner, sub, recipient = map(aptos_address, ["0x11", "0x22", "0x33"])
    tx_hash = "0x" + "ab" * 32
    function = f"{decibel_package(net)}::dex_accounts_entry::" + (
        "approve_max_builder_fee_for_subaccount"
        if fee_units
        else "revoke_max_builder_fee_for_subaccount"
    )
    expected = [sub, recipient] + ([str(fee_units)] if fee_units else [])
    record = {
        "owner": owner,
        "account": sub,
        "builder": recipient,
        "fee_units": fee_units,
        "challenge_started": 1000,
        "challenge_expiry": 1240,
        "envelope": {"value": {"function": function, "arguments": expected}},
    }
    tx = {
        "type": "user_transaction",
        "success": True,
        "hash": tx_hash,
        "sender": "0x11",
        "timestamp": str(1100 * 1000000),
        "payload": {
            "type": "entry_function_payload",
            "function": function,
            "type_arguments": [],
            "arguments": [{"inner": "0x22"}, "0x33"]
            + ([str(fee_units)] if fee_units else []),
        },
    }

    async def rpc(method, path, data):
        if path == "":
            return {"chain_id": net.chain_id}
        assert method == "GET" and path.endswith(tx_hash)
        return tx

    protocol = OwnerProtocol(net, None, policy=None, public=object(), aptos_rpc=rpc)
    await protocol.confirm_aptos_tx(
        record, "fee", tx_hash, 1800, require_original_window=True
    )
    for invalid in (
        {"id": "0x22"},
        {"inner": "0x22", "extra": False},
        {"inner": "0x99"},
    ):
        tx["payload"]["arguments"][0] = invalid
        with pytest.raises(NativeVenueError):
            await protocol.confirm_aptos_tx(
                record, "fee", tx_hash, 1800, require_original_window=True
            )
    tx["payload"]["arguments"][0] = {"inner": "0x22"}
    tx["payload"]["arguments"][1] = {"inner": "0x33"}
    with pytest.raises(NativeVenueError):
        await protocol.confirm_aptos_tx(
            record, "fee", tx_hash, 1800, require_original_window=True
        )
    tx["payload"]["arguments"][1] = "0x33"
    tx["timestamp"] = str(1241 * 1000000)
    with pytest.raises(NativeVenueError):
        await protocol.confirm_aptos_tx(
            record, "fee", tx_hash, 1800, require_original_window=True
        )


@pytest.mark.parametrize(
    "exchange", ["risex", "risex_testnet", "decibel", "decibel_testnet"]
)
@pytest.mark.parametrize("days", [30, 90, 365])
@pytest.mark.asyncio
async def test_native_generated_key_expiry_exact_signed_scope(exchange, days):
    net = network_for(exchange)
    if net.venue == "decibel":
        require_optional_package("aptos_sdk")
    records = []

    class Store:
        async def new_session(self, uid, record, now):
            records.append(record)
            return True

    if net.venue == "risex":
        owner = Account.create().address.lower()
        account = owner
        public = RiseMarket(net, owner)
    else:
        owner, account = map(aptos_address, ["0x11", "0x22"])
        public = AptosMarket(net, owner, account)
    units = 100 if net.name == "mainnet" else 0
    policy = (
        BuilderPolicy(
            EVM_RECIPIENT if net.venue == "risex" else aptos_address("0x99"),
            500,
            9,
            "depthsight",
        )
        if units
        else None
    )
    service = WalletService(
        Store(),
        OwnerProtocol(net, None, policy=policy, public=public),
        user_id=1,
        encrypt=lambda secret: "sealed:" + secret,
        decrypt=lambda value: value[7:],
        now=lambda: NOW,
    )
    step = await service.begin(owner, account, units, days)
    assert step["deadline"] == NOW + 240
    expiration = NOW + days * 86400
    assert step["delegation_expires_at"] == records[0]["expires_at"] == expiration
    assert step["delegate"] == records[0]["delegate"] and step["delegate"] != owner
    if net.venue == "risex":
        assert step["payload"]["message"]["expiration"] == expiration
        assert step["payload"]["message"]["signer"] == step["delegate"]
    else:
        assert step["payload"]["arguments"][-1] == [str(expiration)]
        assert step["payload"]["arguments"][1] == step["delegate"]
    for invalid in (True, "90", 30.0, 0, 366):
        with pytest.raises(NativeVenueError):
            await service.begin(owner, account, units, invalid)
    assert len(records) == 1
    # An old cached client which omits the new selector keeps its old
    # lifetime, rather than silently consenting to a longer grant.
    legacy = await service.begin(owner, account, units)
    assert legacy["delegation_expires_at"] == NOW + 86_000


@pytest.mark.parametrize("exchange", ["decibel", "decibel_testnet"])
@pytest.mark.asyncio
async def test_decibel_delegate_gas_reads_fresh_pinned_u64_balance(
    exchange, monkeypatch
):
    net = network_for(exchange)
    monkeypatch.setattr(wallet_protocol.time, "time", lambda: NOW)
    ledger = {
        "chain_id": net.chain_id,
        "ledger_version": "200",
        "ledger_timestamp": str(NOW * 1000000),
    }
    view = ["0"]
    calls = []
    delegate = aptos_address("0x33")

    async def rpc(method, path, data):
        calls.append((method, path, data))
        if path == "":
            return ledger
        assert method == "POST" and path == "/view?ledger_version=200"
        assert data == {
            "function": "0x1::coin::balance",
            "type_arguments": ["0x1::aptos_coin::AptosCoin"],
            "arguments": [delegate],
        }
        return view

    protocol = OwnerProtocol(net, None, policy=None, public=object(), aptos_rpc=rpc)
    assert await protocol.delegate_apt_balance(delegate) == 0
    view[:] = ["100000001"]
    assert await protocol.delegate_apt_balance(delegate) == 100000001
    for invalid in ([], [True], ["-1"], ["18446744073709551616"], ["0", "0"]):
        view[:] = invalid
        with pytest.raises(NativeVenueError):
            await protocol.delegate_apt_balance(delegate)
    ledger["chain_id"] = 2 if net.chain_id == 1 else 1
    with pytest.raises(NativeVenueError, match="chain mismatch"):
        await protocol.delegate_apt_balance(delegate)
    ledger["chain_id"] = net.chain_id
    ledger["ledger_timestamp"] = str((NOW - 31) * 1000000)
    with pytest.raises(NativeVenueError, match="not current"):
        await protocol.delegate_apt_balance(delegate)
