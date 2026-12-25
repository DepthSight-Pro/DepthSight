"""Recovery of already committed Decibel fee consent; venue boundary simulated.

Observed Aptos Testnet receipt shape: fee subaccount is a Move Object
{"inner": address}, unlike the preceding delegate transaction's address.
All identifiers below are synthetic; no private wallet or network access.
"""

from copy import deepcopy
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api.native_wallet_service import WalletService
from api.native_wallet_store import WalletStore, bindings, metadata
from bot_module.exchanges.native.catalog import (
    network_for,
    aptos_address,
    NativeVenueError,
)
from bot_module.exchanges.native.wallet_protocol import OwnerProtocol, BuilderPolicy

NOW = 1780001000
START = NOW - 500
DEADLINE = START + 240
EXPIRES = NOW + 3600
OWNER, ACCOUNT, DELEGATE, BUILDER, BUILDER_OWNER = map(
    aptos_address, ["0x11", "0x22", "0x33", "0x44", "0x55"]
)
HASH = "0x" + "ab" * 32
SID = "a" * 32


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(metadata.create_all)
        await conn.execute(insert(metadata.tables["users"]), [{"id": 1}, {"id": 2}])
    async with async_sessionmaker(engine, expire_on_commit=False)() as conn:
        yield conn
    await engine.dispose()


async def setup(db, *, mode="testnet", expires=EXPIRES):
    network = network_for("decibel_testnet" if mode == "testnet" else "decibel")
    policy = BuilderPolicy(BUILDER, 1000, owner=BUILDER_OWNER)
    state = SimpleNamespace(cap=500, active=True, calls=[], receipt=None)

    class Venue:
        async def get(self, path, params):
            assert path == "/api/v1/subaccounts"
            sub = BUILDER if params["owner"] == BUILDER_OWNER else ACCOUNT
            return [
                {
                    "subaccount_address": sub,
                    "primary_account_address": params["owner"],
                    "is_active": True,
                }
            ]

    public = Venue()
    public.network = network

    async def rpc(method, path, data):
        state.calls.append(path)
        if path == "":
            return {
                "chain_id": network.chain_id,
                "ledger_version": "100",
                "ledger_timestamp": str(NOW * 1000000),
            }
        if path == "/transactions/by_hash/" + HASH:
            return deepcopy(state.receipt)
        if path.startswith("/transactions/by_hash/"):
            raise NativeVenueError("No such committed receipt")
        if "/resource/0x1::object::ObjectCore" in path:
            return {
                "data": {
                    "owner": BUILDER_OWNER if f"/accounts/{BUILDER}/" in path else OWNER
                }
            }
        fn = data["function"]
        if fn.endswith("::view_is_subaccount_active"):
            return [True]
        if fn.endswith("::view_delegated_permissions"):
            entries = (
                [
                    {
                        "key": DELEGATE,
                        "value": {
                            "__variant__": "V1",
                            "perms": {
                                "__variant__": "SortedVectorMap",
                                "entries": [
                                    {
                                        "key": {"__variant__": "TradePerpsAllMarkets"},
                                        "value": {
                                            "__variant__": "UnlimitedUntilVia",
                                            "authorized_by": OWNER,
                                            "expiration_time_s": str(expires),
                                        },
                                    }
                                ],
                            },
                        },
                    }
                ]
                if state.active
                else []
            )
            return [{"__variant__": "SortedVectorMap", "entries": entries}]
        if fn.endswith("::get_approved_max_fee"):
            assert data["arguments"] == [ACCOUNT, BUILDER]
            return [{"vec": [str(state.cap)] if state.cap else []}]
        raise AssertionError(path)

    protocol = OwnerProtocol(network, None, policy=policy, public=public, aptos_rpc=rpc)
    record = {
        "id": SID,
        "venue": "decibel",
        "network": mode,
        "chain_id": network.chain_id,
        "owner": OWNER,
        "account": ACCOUNT,
        "delegate": DELEGATE,
        "sealed_key": "synthetic-vault-value",
        "builder": BUILDER,
        "fee_units": 500,
        "challenge_started": START,
        "challenge_expiry": DEADLINE,
        "expires_at": expires,
    }
    record["envelope"] = await protocol.fee(record, START)
    value = record["envelope"]["value"]
    state.receipt = {
        "type": "user_transaction",
        "success": True,
        "hash": HASH,
        "sender": OWNER,
        "timestamp": str((START + 20) * 1000000),
        "payload": {
            "type": "entry_function_payload",
            "function": value["function"],
            "type_arguments": [],
            "arguments": [{"inner": ACCOUNT}, BUILDER, "500"],
        },
    }
    store = WalletStore(db)
    assert await store.new_session(1, record, START, phase="fee")
    await db.commit()
    service = WalletService(
        store,
        protocol,
        user_id=1,
        encrypt=lambda v: "sealed:" + v,
        decrypt=lambda v: v,
        now=lambda: NOW,
    )
    return service, store, record, state


@pytest.mark.asyncio
@pytest.mark.parametrize("network", ["testnet", "mainnet"])
async def test_user_can_recover_existing_committed_fee_without_signing_again(
    db, network
):
    service, store, record, state = await setup(db, mode=network)
    pending = await store.recoverable_decibel_fees(1, NOW)
    assert pending == [
        {
            k: record[k]
            for k in (
                "id",
                "venue",
                "network",
                "owner",
                "account",
                "delegate",
                "fee_units",
                "expires_at",
                "challenge_expiry",
            )
        }
    ]
    assert not await store.recoverable_decibel_fees(2, NOW)
    result = await service.confirm(SID, "fee", tx_hash=HASH)
    assert result["action"] == "connected" and result["binding"]["fee_units"] == 500
    assert result["binding"]["expires_at"] == EXPIRES
    assert result["binding"]["delegate"] == DELEGATE
    assert "sealed_key" not in result["binding"]
    assert len((await db.execute(select(bindings))).all()) == 1
    assert not await store.recoverable_decibel_fees(1, NOW)
    with pytest.raises(NativeVenueError):
        await service.confirm(SID, "fee", tx_hash=HASH)
    assert state.calls.count("/transactions/by_hash/" + HASH) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    [
        "late",
        "old",
        "wrongowner",
        "wrongrecipient",
        "wrongcap",
        "notcommitted",
        "noapproval",
        "revoked",
        "wronghash",
    ],
)
async def test_recovery_does_not_accept_unproved_or_wrong_receipt(db, mode):
    service, store, record, state = await setup(db)
    tx = state.receipt
    if mode == "late":
        tx["timestamp"] = str((DEADLINE + 1) * 1000000)
    if mode == "old":
        tx["timestamp"] = str((START - 1) * 1000000)
    if mode == "wrongowner":
        tx["sender"] = BUILDER_OWNER
    if mode == "wrongrecipient":
        tx["payload"]["arguments"][1] = BUILDER_OWNER
    if mode == "wrongcap":
        tx["payload"]["arguments"][2] = "499"
    if mode == "notcommitted":
        tx["success"] = False
    if mode == "noapproval":
        state.cap = 0
    if mode == "revoked":
        state.active = False
    with pytest.raises(NativeVenueError):
        await service.confirm(
            SID, "fee", tx_hash=("0x" + "cd" * 32 if mode == "wronghash" else HASH)
        )
    assert not (await db.execute(select(bindings))).all()
    assert (await store.session(1, SID))["state"] == "fee"


@pytest.mark.asyncio
async def test_recovery_cannot_overwrite_a_more_recent_binding_or_expired_delegate(db):
    service, store, record, state = await setup(db)
    newer = {**record, "id": "b" * 32, "delegate": aptos_address("0x99")}
    assert await store.store_binding(1, newer)
    await db.commit()
    with pytest.raises(NativeVenueError):
        await service.confirm(SID, "fee", tx_hash=HASH)
    await db.rollback()
    saved = await store.verified_row(1, newer["id"], service.protocol.network, NOW)
    assert saved["delegate"] == newer["delegate"]
    assert not await store.recoverable_decibel_fees(1, EXPIRES + 1)


@pytest.mark.asyncio
async def test_new_setup_retains_bounded_pending_fee_but_never_renews_challenge(db):
    service, store, record, state = await setup(db)
    other = {
        **record,
        "id": "c" * 32,
        "challenge_started": NOW,
        "challenge_expiry": NOW + 240,
    }
    assert await store.new_session(1, other, NOW, phase="delegate")
    pending = await store.recoverable_decibel_fees(1, NOW)
    assert [r["id"] for r in pending] == [SID]
    assert pending[0]["challenge_expiry"] == DEADLINE
    assert pending[0]["expires_at"] == EXPIRES
    row = await store.session(1, SID)
    assert row["state"] == "fee" and row["expires_at"] == DEADLINE
