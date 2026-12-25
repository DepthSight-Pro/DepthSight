"""Owner approval and manual delegated onboarding, with only venue I/O simulated."""

import time

import pytest
import pytest_asyncio

from tests.optional_dependencies import require_optional_package
from eth_account import Account
from eth_account.messages import encode_typed_data
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api.native_wallet_service import WalletService
from api.native_wallet_store import WalletStore, bindings, metadata
from bot_module.exchanges.native.catalog import (
    NETWORKS,
    NativeVenueError,
    aptos_address,
)
from bot_module.exchanges.native.wallet_protocol import (
    BuilderPolicy,
    OwnerProtocol,
    configured_builder,
)
from bot_module.exchanges.native.signing import evm_address


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(metadata.create_all)
        await conn.execute(insert(metadata.tables["users"]), [{"id": 1}, {"id": 2}])
        await conn.execute(insert(metadata.tables["api_keys"]), [{"id": 10}])
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as conn:
        yield conn
    await engine.dispose()


class RiseBoundary:
    def __init__(self, network, owner, policy):
        self.network, self.owner, self.policy = network, owner, policy
        self.cap = 120
        self.active = True
        self.builder = policy.recipient
        self.auth = "0x" + "11" * 20
        self.router = "0x" + "22" * 20
        self.calls = []

    async def get(self, path, params=None):
        self.calls.append((path, params))
        if path == "/v1/auth/session-key-status":
            assert params["account"] == self.owner
            return {"status": 1 if self.active else 2}
        if path == "/v1/builders/" + self.policy.slug:
            return {
                "builder": {
                    "is_active": True,
                    "builder_id": self.policy.builder_id,
                    "fee_recipient": self.builder,
                },
                "has_approval": self.cap > 0,
                "user_max_fee_bps": self.cap,
            }
        if path == "/v1/auth/eip712-domain":
            return {
                "name": "Test fixture",
                "version": "1",
                "chainId": self.network.chain_id,
                "verifyingContract": self.auth,
            }
        if path == "/v1/system/config":
            return {"addresses": {"auth": self.auth, "router": self.router}}
        if path == f"/v1/nonce-state/{self.owner}":
            return {"current_bitmap_index": 1, "nonce_anchor": 2}
        raise AssertionError(path)


def rise_fixture(name, db):
    owner, delegate = Account.create(), Account.create()
    network = NETWORKS["risex", name]
    policy = BuilderPolicy("0x" + "ab" * 20, 100, 7, "depth-fixture")
    boundary = RiseBoundary(network, evm_address(owner.address), policy)
    protocol = OwnerProtocol(network, None, policy=policy, public=boundary)
    service = WalletService(
        WalletStore(db),
        protocol,
        user_id=1,
        encrypt=lambda value: "sealed:" + value,
        decrypt=lambda value: value[7:],
    )
    return owner, delegate, service, boundary


@pytest.mark.parametrize("network", ["testnet", "mainnet"])
@pytest.mark.asyncio
async def test_risex_manual_positive_selection_reuses_verified_owner_approval(
    db, network
):
    owner, delegate, service, boundary = rise_fixture(network, db)
    import_key = (
        service.import_testnet_delegate
        if network == "testnet"
        else service.import_mainnet_delegate
    )
    selected = 100 if network == "mainnet" else 60
    if network == "mainnet":
        with pytest.raises(
            NativeVenueError, match="Mainnet builder fee must be at least"
        ):
            await import_key(
                evm_address(owner.address), "0x" + bytes(delegate.key).hex(), 99
            )
        assert not (await db.execute(select(bindings))).all()
    saved = await import_key(
        evm_address(owner.address), "0x" + bytes(delegate.key).hex(), selected
    )
    assert (
        saved["fee_units"] == selected and saved["builder"] == boundary.policy.recipient
    )
    assert saved["network"] == network and "sealed_key" not in saved
    row = await service.store.verified_row(
        1, saved["id"], service.protocol.network, int(time.time())
    )
    assert row is not None
    assert (
        row["expires_at"] == 0
        if network == "testnet"
        else row["expires_at"] > time.time()
    )
    assert await service.protocol.verify_fee(row) == 120
    boundary.cap = selected - 1
    with pytest.raises(NativeVenueError):
        await service.protocol.verify_fee(row)


@pytest.mark.parametrize(
    "mode",
    [
        "no_approval",
        "below_selected",
        "builder_mismatch",
        "invalid_delegate",
        "owner_secret",
        "above_config",
    ],
)
@pytest.mark.asyncio
async def test_manual_positive_denies_unverified_selection_without_storing(db, mode):
    owner, delegate, service, boundary = rise_fixture("testnet", db)
    selected, signer = 60, delegate
    if mode == "no_approval":
        boundary.cap = 0
    elif mode == "below_selected":
        boundary.cap = 59
    elif mode == "builder_mismatch":
        boundary.builder = "0x" + "cc" * 20
    elif mode == "invalid_delegate":
        boundary.active = False
    elif mode == "owner_secret":
        signer = owner
    else:
        selected = 101
    with pytest.raises(NativeVenueError):
        await service.import_testnet_delegate(
            evm_address(owner.address), "0x" + bytes(signer.key).hex(), selected
        )
    assert not (await db.execute(select(bindings))).all()


@pytest.mark.asyncio
async def test_zero_import_never_requests_fee_consent(db):
    owner, delegate, service, boundary = rise_fixture("testnet", db)
    boundary.cap = 0
    row = await service.import_testnet_delegate(
        evm_address(owner.address), "0x" + bytes(delegate.key).hex()
    )
    assert row["builder"] is None and row["fee_units"] == 0
    assert all(not path.startswith("/v1/builders/") for path, _ in boundary.calls)


@pytest.mark.asyncio
async def test_fee_update_revoke_are_owner_signed_one_shot_and_block_worker_link(db):
    owner, delegate, service, boundary = rise_fixture("testnet", db)
    row = await service.import_testnet_delegate(
        evm_address(owner.address), "0x" + bytes(delegate.key).hex(), 60
    )
    await db.commit()
    challenge = await service.begin_fee_update(row["id"], 80)
    await db.commit()
    assert challenge["action"] == "fee" and challenge["fee_units"] == 80
    assert not await service.store.link_worker(
        1, row["id"], 10, int(time.time()), "testnet"
    )
    await db.rollback()
    signed_wrong = Account.create().sign_message(
        encode_typed_data(full_message=challenge["payload"])
    )
    with pytest.raises(NativeVenueError):
        await service.confirm(
            challenge["id"], "fee", signature="0x" + bytes(signed_wrong.signature).hex()
        )
    await db.rollback()

    relays = []

    async def send(path, body):
        assert path == "/v1/orders/builder-fee/approve"
        assert body["permit"]["account"] == body["permit"]["signer"] == boundary.owner
        assert body["builder_id"] == boundary.policy.builder_id
        relays.append(body["max_fee_bps"])
        boundary.cap = body["max_fee_bps"]

    service.protocol.send_rise = send
    signature = (
        "0x"
        + bytes(
            owner.sign_message(
                encode_typed_data(full_message=challenge["payload"])
            ).signature
        ).hex()
    )
    result = await service.confirm(challenge["id"], "fee", signature=signature)
    await db.commit()
    assert result["binding"]["id"] == row["id"] and result["binding"]["fee_units"] == 80
    with pytest.raises(NativeVenueError):
        await service.confirm(challenge["id"], "fee", signature=signature)
    await db.rollback()
    revoke = await service.begin_fee_update(row["id"], 0)
    await db.commit()
    signature = (
        "0x"
        + bytes(
            owner.sign_message(
                encode_typed_data(full_message=revoke["payload"])
            ).signature
        ).hex()
    )
    result = await service.confirm(revoke["id"], "fee", signature=signature)
    assert result["binding"]["builder"] is None and result["binding"]["fee_units"] == 0
    assert relays == [80, 0]
    await db.commit()
    assert await service.store.link_worker(
        1, row["id"], 10, int(time.time()), "testnet"
    )
    await db.commit()
    with pytest.raises(NativeVenueError):
        await service.begin_fee_update(row["id"], 20)


@pytest.mark.asyncio
async def test_exact_signed_selection_differs_from_preapproved_lower_rate(db):
    owner, delegate, service, boundary = rise_fixture("testnet", db)
    row = await service.import_testnet_delegate(
        evm_address(owner.address), "0x" + bytes(delegate.key).hex(), 60
    )
    assert await service.protocol.verify_fee(row) == 120
    with pytest.raises(NativeVenueError):
        await service.protocol.verify_fee(row, exact=True)


@pytest.mark.parametrize("name", ["mainnet", "testnet"])
@pytest.mark.asyncio
async def test_decibel_builder_subaccount_scope_and_approval_exact_units(name):
    network = NETWORKS["decibel", name]
    owner, account, recipient, recipient_owner = map(
        aptos_address, ["0x11", "0x22", "0x33", "0x44"]
    )
    policy = BuilderPolicy(recipient, 100, owner=recipient_owner)

    class Public:
        async def get(self, path, params):
            assert path == "/api/v1/subaccounts"
            return (
                [
                    {
                        "subaccount_address": recipient,
                        "primary_account_address": recipient_owner,
                        "is_active": True,
                    }
                ]
                if params["owner"] == recipient_owner
                else [
                    {
                        "subaccount_address": account,
                        "primary_account_address": owner,
                        "is_active": True,
                    }
                ]
            )

    public = Public()
    public.network = network

    async def rpc(method, path, data):
        if path == "":
            return {"chain_id": network.chain_id}
        if path == f"/accounts/{account}/resource/0x1::object::ObjectCore":
            return {"data": {"owner": owner}}
        if path == f"/accounts/{recipient}/resource/0x1::object::ObjectCore":
            return {"data": {"owner": recipient_owner}}
        if path == "/view":
            assert data["arguments"] == [account, recipient]
            return [{"vec": ["140"]}]
        raise AssertionError(path)

    protocol = OwnerProtocol(network, None, policy=policy, public=public, aptos_rpc=rpc)
    assert await protocol.discover_fee_scope(account=account) == (owner, account)
    assert await protocol.verify_builder_identity() == (recipient_owner, recipient)
    with pytest.raises(NativeVenueError):
        await protocol.discover_fee_scope(owner=recipient_owner, account=account)
    record = {"owner": owner, "account": account, "builder": recipient, "fee_units": 80}
    assert await protocol.verify_fee(record) == 140
    with pytest.raises(NativeVenueError):
        await protocol.verify_fee(record, exact=True)
    record["fee_units"] = 0
    revoke = await protocol.fee(record, int(time.time()))
    assert revoke["value"]["function"].endswith(
        "::revoke_max_builder_fee_for_subaccount"
    )
    assert revoke["value"]["arguments"] == [account, recipient]


def test_decibel_configured_owner_is_network_scoped():
    mainnet = NETWORKS["decibel", "mainnet"]
    testnet = NETWORKS["decibel", "testnet"]
    env = {
        "DEPTH_DECIBEL_MAINNET_BUILDER_RECIPIENT": "0x22",
        "DEPTH_DECIBEL_MAINNET_BUILDER_OWNER": "0x11",
        "DEPTH_DECIBEL_MAINNET_BUILDER_MAX_UNITS": "100",
    }
    assert configured_builder(mainnet, env).owner == aptos_address("0x11")
    assert configured_builder(testnet, env) is None


@pytest.mark.parametrize("name", ["mainnet", "testnet"])
@pytest.mark.asyncio
async def test_decibel_actual_manual_grant_import_and_positive_cap(db, name):
    require_optional_package("aptos_sdk")
    from aptos_sdk.account import Account as AptosAccount

    network = NETWORKS["decibel", name]
    owner, account, recipient, recipient_owner = map(
        aptos_address, ["0x11", "0x22", "0x33", "0x44"]
    )
    key = AptosAccount.generate()
    delegate = aptos_address(str(key.address()))
    expires = int(time.time()) + 1800
    policy = BuilderPolicy(recipient, 100, owner=recipient_owner)

    class Venue:
        async def get(self, path, params):
            assert path == "/api/v1/subaccounts"
            expected = recipient if params["owner"] == recipient_owner else account
            return [
                {
                    "subaccount_address": expected,
                    "primary_account_address": params["owner"],
                    "is_active": True,
                }
            ]

    public = Venue()
    public.network = network

    async def rpc(method, path, data):
        if path == "":
            return {
                "chain_id": network.chain_id,
                "ledger_version": "101",
                "ledger_timestamp": str(int(time.time()) * 1000000),
            }
        if "/resource/0x1::object::ObjectCore" in path:
            return {
                "data": {
                    "owner": recipient_owner
                    if f"/accounts/{recipient}/" in path
                    else owner
                }
            }
        function = data["function"]
        if function.endswith("::view_is_subaccount_active"):
            return [True]
        if function.endswith("::view_delegated_permissions"):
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
                                    "entries": [
                                        {
                                            "key": {
                                                "__variant__": "TradePerpsAllMarkets"
                                            },
                                            "value": {
                                                "__variant__": "UnlimitedUntilVia",
                                                "authorized_by": owner,
                                                "expiration_time_s": str(expires),
                                            },
                                        }
                                    ],
                                },
                            },
                        }
                    ],
                }
            ]
        if function.endswith("::get_approved_max_fee"):
            assert data["arguments"] == [account, recipient]
            return [{"vec": ["120"]}]
        raise AssertionError(path)

    protocol = OwnerProtocol(network, None, policy=policy, public=public, aptos_rpc=rpc)
    service = WalletService(
        WalletStore(db),
        protocol,
        user_id=1,
        encrypt=lambda value: "sealed:" + value,
        decrypt=lambda value: value[7:],
    )
    import_key = (
        service.import_testnet_delegate
        if name == "testnet"
        else service.import_mainnet_delegate
    )
    selected = 100 if name == "mainnet" else 80
    if name == "mainnet":
        with pytest.raises(
            NativeVenueError, match="Mainnet builder fee must be at least"
        ):
            await import_key(account, str(key.private_key), 99)
        assert not (await db.execute(select(bindings))).all()
    row = await import_key(account, str(key.private_key), selected)
    assert (
        row["owner"] == owner
        and row["account"] == account
        and row["expires_at"] == expires
    )
    assert row["builder"] == recipient and row["fee_units"] == selected
