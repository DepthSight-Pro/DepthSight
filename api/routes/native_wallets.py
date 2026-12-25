"""Owner-signed native perpetual credentials, separated from legacy CEX key routes."""

import os
import asyncio
import re
import time
from typing import Literal
from uuid import uuid4

import aiohttp
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    field_validator,
    model_validator,
)
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import get_current_user
from ..database import AsyncSessionLocal, get_db
from ..models import ApiKey
from ..native_manual_canary import ManualCanaryReadiness, canary_readiness_enabled
from ..security import decrypt_data, encrypt_data, hash_data
from ..native_wallet_service import WalletService
from ..native_wallet_operator import (
    OperatorPreview,
    mainnet_operator_status,
    operator_preview_enabled,
    preview_limits,
)
from ..native_wallet_operator_relay import OperatorRelay, relay_enabled
from ..native_wallet_operator_store import OperatorAuditStore
from ..native_wallet_store import (
    WalletStore,
    resolve_native_binding,
    can_recover_decibel_fee,
)
from bot_module.exchanges.native.catalog import (
    NETWORKS,
    NativeVenueError,
    aptos_address,
    network_for,
)
from bot_module.exchanges.native.accounts import NativeAccounts, _payload
from bot_module.exchanges.factory import create_exchange_executor
from bot_module.exchanges.native.public import NativePublicMarket, decibel_api_token
from bot_module.exchanges.native.signing import evm_address
from bot_module.exchanges.native.onboarding import delegation_seconds
from bot_module.exchanges.native.wallet_protocol import (
    OwnerProtocol,
    configured_builder,
    checked_builder_binding,
)
from bot_module.exchanges.native.runtime import (
    native_testnet_runtime_enabled,
    native_testnet_hub_enabled,
)
from bot_module.exchanges.native.risex_operator import RISK_TESTNET, HUB_MAX_TTL

native_wallet_router = APIRouter(
    prefix="/api/v1/config/native-wallets", tags=["Native Perp Wallets"]
)


def enabled(network):
    mode = os.getenv("DEPTH_NATIVE_WALLET_ONBOARDING", "off").lower()
    return mode == "both" or (mode == network and mode in {"mainnet", "testnet"})


def admin_testnet(network, user):
    if network == "testnet" and getattr(user, "role", None) != "admin":
        raise HTTPException(403, "Testnet mode is only available to administrators")


def active(venue, name):
    if not enabled(name):
        raise HTTPException(
            404, "Native wallet onboarding not enabled for this network"
        )
    network = NETWORKS[(venue, name)]
    if venue == "decibel" and name == "mainnet" and not decibel_api_token(network):
        raise HTTPException(503, "Decibel Mainnet Geomi API key is not configured")
    return network


class Scope(BaseModel):
    venue: Literal["risex", "decibel"]
    network: Literal["mainnet", "testnet"]


class Begin(Scope):
    owner: str = Field(min_length=3, max_length=66)
    account: str | None = Field(default=None, max_length=66)
    fee_units: StrictInt = Field(ge=0, le=65535)
    expiry_days: StrictInt | None = None

    @field_validator("expiry_days")
    @classmethod
    def validate_expiry(cls, value):
        delegation_seconds(value)
        return value


class Confirm(Scope):
    action: Literal["delegate", "fee"]
    signature: str | None = Field(default=None, max_length=132)
    tx_hash: str | None = Field(default=None, max_length=66)


@native_wallet_router.get("")
async def wallets(db: AsyncSession = Depends(get_db), user=Depends(get_current_user)):
    profiles = []
    for network in NETWORKS.values():
        if enabled(network.name) and (
            network.name == "mainnet" or getattr(user, "role", None) == "admin"
        ):
            policy = configured_builder(network)
            profiles.append(
                {
                    "venue": network.venue,
                    "network": network.name,
                    "chain_id": network.chain_id,
                    "builder": policy.recipient if policy else None,
                    "builder_id": policy.builder_id
                    if policy and network.venue == "risex"
                    else None,
                    "builder_slug": policy.slug
                    if policy and network.venue == "risex"
                    else None,
                    "max_fee_units": policy.max_units if policy else 0,
                    "operator_hub_preview": {
                        **preview_limits(),
                        "relay_available": relay_enabled(),
                    }
                    if network == RISK_TESTNET
                    and (operator_preview_enabled() or relay_enabled())
                    else None,
                }
            )
    store = WalletStore(db)
    now = int(time.time())
    scopes = {(p["venue"], p["network"]) for p in profiles}
    return {
        "profiles": profiles,
        "bindings": [
            binding
            for binding in await store.list(user.id, now)
            if (binding["venue"], binding["network"]) in scopes
        ]
        if profiles
        else [],
        "linked_bindings": [
            binding
            for binding in await store.linked_inventory(user.id)
            if (binding["venue"], binding["network"]) in scopes
        ]
        if profiles
        else [],
        "pending_decibel_fee": [
            pending
            for pending in await store.recoverable_decibel_fees(user.id, now)
            if ("decibel", pending["network"]) in scopes
        ]
        if any(venue == "decibel" for venue, _ in scopes)
        else [],
    }


@native_wallet_router.get("/{wallet_id}/delegate-gas")
async def delegate_gas(
    wallet_id: str,
    venue: Literal["decibel"] = Query(...),
    network: Literal["mainnet", "testnet"] = Query(...),
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
):
    """Read APT for an owned generated pending delegate or linked key, even expired."""
    admin_testnet(network, user)
    net = active(venue, network)
    if not re.fullmatch(r"[0-9a-f]{32}", wallet_id):
        raise HTTPException(404, "Unknown native wallet")
    store, now = WalletStore(db), int(time.time())
    row = await store.linked_inventory_row(user.id, wallet_id, net)
    if row is None:
        # The final signed binding can be verified even if a worker projection
        # failed or has not yet been prepared. Only its public address fields
        # are retained for this read.
        verified = await store.verified_row(user.id, wallet_id, net, now)
        if verified:
            row = {name: verified[name] for name in ("owner", "account", "delegate")}
    if row is None:
        pending = await store.session(user.id, wallet_id)
        record = pending["record"] if pending else None
        try:
            valid = (
                isinstance(record, dict)
                and record["id"] == wallet_id
                and (record["venue"], record["network"], record["chain_id"])
                == (net.venue, net.name, net.chain_id)
                and record.get("fee_update_binding_id") is None
                and pending["state"] in ("delegate", "fee")
                and record["expires_at"] > now
                and (
                    pending["expires_at"] > now or can_recover_decibel_fee(pending, now)
                )
            )
        except (KeyError, TypeError, ValueError):
            valid = False
        if not valid:
            raise HTTPException(404, "Unknown native wallet")
        row = record
    try:
        delegate = aptos_address(row["delegate"])
        if delegate in {aptos_address(row["owner"]), aptos_address(row["account"])}:
            raise NativeVenueError("Expected a distinct delegated wallet")
    except (NativeVenueError, KeyError, TypeError):
        raise HTTPException(409, "Invalid native delegate scope") from None
    response = {
        "venue": venue,
        "network": network,
        "chain_id": net.chain_id,
        "delegate": delegate,
        "balance_octas": None,
        "balance_apt": None,
        "status": "unavailable",
        "required_reserve_octas": None,
        "gas_unit_price_octas": None,
        "reserve_order_budget": None,
        "reserve_status": "unavailable",
    }
    try:
        async with aiohttp.ClientSession(trust_env=False) as io:
            protocol = OwnerProtocol(net, io, policy=None)
            octas = await protocol.delegate_apt_balance(delegate)
            try:
                price, count, required = await protocol.delegate_gas_baseline()
                response.update(
                    required_reserve_octas=str(required),
                    gas_unit_price_octas=str(price),
                    reserve_order_budget=count,
                    reserve_status="sufficient"
                    if octas >= required
                    else "insufficient",
                )
            except (
                NativeVenueError,
                KeyError,
                ValueError,
                TypeError,
                aiohttp.ClientError,
                TimeoutError,
            ):
                pass  # A valid balance is still a valid balance if the gas estimate is unavailable.
        whole, fraction = divmod(octas, 100_000_000)
        return {
            **response,
            "status": "confirmed",
            "balance_octas": str(octas),
            "balance_apt": f"{whole}.{fraction:08d}",
        }
    except (
        NativeVenueError,
        KeyError,
        ValueError,
        TypeError,
        aiohttp.ClientError,
        TimeoutError,
    ):
        # Unknown, stale, malformed and transport failures are not zero funds.
        return response


@native_wallet_router.get("/decibel-subaccounts")
async def decibel_subaccounts(
    network: Literal["mainnet", "testnet"] = Query(...),
    owner: str = Query(..., min_length=3, max_length=66),
    user=Depends(get_current_user),
):
    """Read-only lookup of active Decibel trading subaccounts owned by the connected Aptos wallet."""
    admin_testnet(network, user)
    net = active("decibel", network)
    try:
        normalized_owner = aptos_address(owner)
    except NativeVenueError as exc:
        raise HTTPException(422, str(exc)) from None
    try:
        async with aiohttp.ClientSession(trust_env=False) as io:
            public = NativePublicMarket(
                "decibel", sandbox=net.name == "testnet", session=io
            )
            rows = await public.get(
                "/api/v1/subaccounts",
                {"owner": normalized_owner, "limit": "50", "offset": "0"},
            )
            if not isinstance(rows, list):
                raise NativeVenueError("Malformed Decibel subaccounts response")
            out = []
            seen: set[str] = set()
            for row in rows:
                if not isinstance(row, dict):
                    continue
                try:
                    sub = aptos_address(row["subaccount_address"])
                    primary = aptos_address(row["primary_account_address"])
                except (KeyError, NativeVenueError):
                    continue
                if (
                    primary != normalized_owner
                    or sub == normalized_owner
                    or sub in seen
                ):
                    continue
                if row.get("is_active") is False:
                    continue
                seen.add(sub)
                out.append(
                    {
                        "subaccount_address": sub,
                        "is_active": True,
                    }
                )
            return {"owner": normalized_owner, "network": net.name, "subaccounts": out}
    except NativeVenueError as exc:
        raise HTTPException(409, str(exc)) from None
    except (ValueError, KeyError, TypeError, aiohttp.ClientError, TimeoutError):
        raise HTTPException(
            503, "Unable to load Decibel subaccounts right now"
        ) from None


@native_wallet_router.get("/builder-status")
async def builder_status(
    venue: Literal["risex", "decibel"] = Query(...),
    network: Literal["mainnet", "testnet"] = Query(...),
    owner: str | None = Query(default=None, min_length=3, max_length=66),
    account: str | None = Query(default=None, min_length=3, max_length=66),
    user=Depends(get_current_user),
):
    """Check an existing owner approval; no API/owner private key is needed."""
    admin_testnet(network, user)
    net = active(venue, network)
    try:
        policy = configured_builder(net)
        if not policy:
            return {
                "venue": venue,
                "network": network,
                "owner": None,
                "account": None,
                "configured": False,
                "approved": False,
                "approved_fee_units": 0,
                "usable_fee_units": 0,
                "max_fee_units": 0,
                "recipient": None,
            }
        async with aiohttp.ClientSession(trust_env=False) as io:
            proto = OwnerProtocol(net, io, policy=policy)
            normalized_owner, normalized_account = await proto.discover_fee_scope(
                owner, account
            )
            approved, allowed = await proto.approved_fee_cap(
                normalized_owner, normalized_account
            )
            return {
                "venue": venue,
                "network": network,
                "owner": normalized_owner,
                "account": normalized_account,
                "configured": True,
                "approved": approved,
                "approved_fee_units": allowed,
                "usable_fee_units": min(allowed, policy.max_units) if approved else 0,
                "max_fee_units": policy.max_units,
                "recipient": policy.recipient,
            }
    except NativeVenueError as exc:
        raise HTTPException(409, str(exc)) from None
    except (ValueError, KeyError, TypeError, aiohttp.ClientError, TimeoutError):
        raise HTTPException(
            503, "Unable to verify current builder fee status"
        ) from None


@native_wallet_router.get("/builder-admin-status")
async def builder_admin_status(
    venue: Literal["risex", "decibel"] = Query(...),
    network: Literal["mainnet", "testnet"] = Query(...),
    user=Depends(get_current_user),
):
    """Admin-only independent read verification of the configured project recipient."""
    if getattr(user, "role", None) != "admin":
        raise HTTPException(403, "Administrator access required")
    net = active(venue, network)
    try:
        policy = configured_builder(net)
        response = {
            "venue": venue,
            "network": network,
            "chain_id": net.chain_id,
            "configured": bool(policy),
            "verified": False,
            "recipient": policy.recipient if policy else None,
            "builder_id": policy.builder_id if policy and venue == "risex" else None,
            "slug": policy.slug if policy and venue == "risex" else None,
            "max_fee_units": policy.max_units if policy else 0,
            "owner": None,
            "account": None,
        }
        if not policy:
            return response
        async with aiohttp.ClientSession(trust_env=False) as io:
            protocol = OwnerProtocol(net, io, policy=policy)
            owner, account = await protocol.verify_builder_identity()
            return {**response, "verified": True, "owner": owner, "account": account}
    except NativeVenueError as exc:
        raise HTTPException(409, str(exc)) from None
    except (ValueError, KeyError, TypeError, aiohttp.ClientError, TimeoutError):
        raise HTTPException(
            503, "Unable to verify the configured builder recipient"
        ) from None


@native_wallet_router.get("/builder-admin-lookup")
async def builder_admin_lookup(
    venue: Literal["risex", "decibel"] = Query(...),
    network: Literal["mainnet", "testnet"] = Query(...),
    owner: str | None = Query(default=None, min_length=3, max_length=66),
    account: str | None = Query(default=None, min_length=3, max_length=66),
    slug: str | None = Query(default=None, min_length=3, max_length=32),
    user=Depends(get_current_user),
):
    """Read existing recipient identity before separately configuring a project."""
    from bot_module.exchanges.native.risex_builder_registration import (
        registered_builder,
    )

    if getattr(user, "role", None) != "admin":
        raise HTTPException(403, "Administrator access required")
    net = active(venue, network)
    try:
        async with aiohttp.ClientSession(trust_env=False) as io:
            if venue == "risex":
                if (
                    not owner
                    or not slug
                    or account is not None
                    or not re.fullmatch(r"[a-z0-9_-]{3,32}", slug)
                ):
                    raise NativeVenueError(
                        "Select a RISEx recipient wallet and existing builder slug"
                    )
                normalized = evm_address(owner)
                public = NativePublicMarket(
                    "risex", sandbox=net.name == "testnet", session=io
                )
                row = await public.get(f"/v1/builders/{slug}", {"account": normalized})
                result = registered_builder(
                    net, account=normalized, slug=slug, builder_response=row
                )
                return {
                    **result,
                    "recipient": result["fee_recipient"],
                    "venue": venue,
                    "verified": True,
                    "owner": normalized,
                    "account": normalized,
                }
            if slug is not None or not account:
                raise NativeVenueError("Select an existing Decibel trading subaccount")
            protocol = OwnerProtocol(net, io, policy=None)
            actual_owner, recipient = await protocol.discover_fee_scope(owner, account)
            return {
                "venue": venue,
                "network": network,
                "chain_id": net.chain_id,
                "verified": True,
                "owner": actual_owner,
                "account": recipient,
                "recipient": recipient,
                "builder_id": None,
                "slug": None,
            }
    except NativeVenueError as exc:
        raise HTTPException(409, str(exc)) from None
    except (ValueError, KeyError, TypeError, aiohttp.ClientError, TimeoutError):
        raise HTTPException(
            503, "Existing builder identity could not be verified"
        ) from None


class BuilderRegisterBegin(Scope):
    model_config = ConfigDict(extra="forbid")
    venue: Literal["risex"]
    owner: str = Field(min_length=42, max_length=42)
    slug: str = Field(min_length=3, max_length=32)
    name: str = Field(min_length=1, max_length=50)


class BuilderRegisterConfirm(Scope):
    model_config = ConfigDict(extra="forbid")
    venue: Literal["risex"]
    signature: str = Field(pattern=r"^0x[0-9a-fA-F]{128}([0-9a-fA-F]{2})?$")


def _admin_builder(user, network):
    if getattr(user, "role", None) != "admin":
        raise HTTPException(403, "Administrator access required")
    return active("risex", network)


@native_wallet_router.post("/builder-register/begin", status_code=201)
async def builder_register_begin(
    data: BuilderRegisterBegin,
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
):
    """Prepare a one-shot owner-wallet registration; never retain an owner key."""
    from bot_module.exchanges.native.risex_builder_registration import (
        registration_challenge,
    )

    net = _admin_builder(user, data.network)
    now = int(time.time())
    try:
        async with aiohttp.ClientSession(trust_env=False) as io:
            public = NativePublicMarket(
                "risex", sandbox=net.name == "testnet", session=io
            )
            domain, config, nonce = map(
                _payload,
                await asyncio.gather(
                    public.get("/v1/auth/eip712-domain"),
                    public.get("/v1/system/config"),
                    public.get("/v1/auth/nonce"),
                ),
            )
            challenge = registration_challenge(
                net,
                domain=domain,
                authorization=config.get("addresses", config)["auth"],
                account=data.owner,
                slug=data.slug,
                name=data.name,
                nonce=nonce["nonce"],
                now=now,
            )
        record = {
            "id": uuid4().hex,
            "challenge_expiry": challenge["expires_at"],
            "builder_registration": challenge,
        }
        if not await WalletStore(db).new_session(
            user.id, record, now, phase="builder_register"
        ):
            raise NativeVenueError(
                "A registration is already pending or too many approvals are active"
            )
        await db.commit()
        return {
            "id": record["id"],
            "kind": challenge["kind"],
            "payload": challenge["value"],
            "deadline": challenge["expires_at"],
            "owner": challenge["owner"],
            "recipient": challenge["owner"],
            "slug": challenge["slug"],
            "name": challenge["name"],
            "network": net.name,
            "chain_id": net.chain_id,
        }
    except NativeVenueError as exc:
        await db.rollback()
        raise HTTPException(409, str(exc)) from None
    except (ValueError, KeyError, TypeError, aiohttp.ClientError, TimeoutError):
        await db.rollback()
        raise HTTPException(
            503, "RISEx registration challenge is unavailable"
        ) from None


@native_wallet_router.post("/builder-register/{sid}/confirm")
async def builder_register_confirm(
    sid: str,
    data: BuilderRegisterConfirm,
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
):
    """Relay at most once, then independently verify the active builder record."""
    from bot_module.exchanges.native.risex_builder_registration import (
        registered_builder,
        registration_request,
        registration_result,
    )

    net = _admin_builder(user, data.network)
    if not re.fullmatch(r"[0-9a-f]{32}", sid):
        raise HTTPException(404, "Unknown builder registration")
    store = WalletStore(db)
    now = int(time.time())
    row = await store.session(user.id, sid)
    if not row or row["expires_at"] <= now:
        raise HTTPException(
            409, "Builder registration challenge expired or unavailable"
        )
    record = row["record"]
    challenge = record.get("builder_registration")
    if not challenge or (challenge.get("network"), challenge.get("chain_id")) != (
        net.name,
        net.chain_id,
    ):
        raise HTTPException(
            409, "Builder registration belongs to a different action or network"
        )
    try:
        path, body = registration_request(net, challenge, data.signature, now=now)
        async with aiohttp.ClientSession(trust_env=False) as io:
            public = NativePublicMarket(
                "risex", sandbox=net.name == "testnet", session=io
            )
            if row["state"] == "builder_register":
                if not await store.proceed(
                    user.id, sid, "builder_register", "builder_register_verify", now
                ):
                    raise NativeVenueError("Registration already being processed")
                # Durable claim is committed before sending. Never automatically
                # resend a registration whose response is ambiguous.
                await db.commit()
                async with io.post(
                    net.rest_url + path,
                    json=body,
                    allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=12),
                ) as resp:
                    if not 200 <= resp.status < 300:
                        raise NativeVenueError(
                            "Check the venue registration result before trying again"
                        )
                    ack = await resp.json()
                record = {**record, "registration_ack": ack}
                if not await store.proceed(
                    user.id,
                    sid,
                    "builder_register_verify",
                    "builder_register_verify",
                    now,
                    record=record,
                ):
                    raise NativeVenueError(
                        "Registration acknowledgement can no longer be saved"
                    )
                await db.commit()
            elif row["state"] not in ("builder_register_verify", "builder_registered"):
                raise NativeVenueError(
                    "Registration approval was already used or out of sequence"
                )
            observed = await public.get(
                f"/v1/builders/{challenge['slug']}",
                {"account": challenge["owner"]},
            )
            if "registration_ack" in record:
                result = registration_result(
                    net, challenge, record["registration_ack"], observed
                )
                receipt_verified = True
            else:
                # Lost ACK: an exact currently active builder can still be
                # configured, but must not be represented as a proven new tx.
                result = registered_builder(
                    net,
                    account=challenge["owner"],
                    slug=challenge["slug"],
                    builder_response=observed,
                )
                receipt_verified = False
            if row["state"] != "builder_registered":
                if not await store.proceed(
                    user.id, sid, "builder_register_verify", "builder_registered", now
                ):
                    raise NativeVenueError("Registration proof already processed")
                await db.commit()
            return {
                **result,
                "recipient": result["fee_recipient"],
                "receipt_verified": receipt_verified,
                "configured": False,
            }
    except NativeVenueError as exc:
        await db.rollback()
        raise HTTPException(409, str(exc)) from None
    except (ValueError, KeyError, TypeError, aiohttp.ClientError, TimeoutError):
        await db.rollback()
        raise HTTPException(
            503,
            "Registration confirmation unavailable; retry verification only, not a new registration",
        ) from None


class FeeUpdate(Scope):
    model_config = ConfigDict(extra="forbid")
    fee_units: StrictInt = Field(ge=0, le=65535)


@native_wallet_router.post("/{binding_id}/fee-begin", status_code=201)
async def begin_fee_update(
    binding_id: str,
    data: FeeUpdate,
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
):
    admin_testnet(data.network, user)
    if not re.fullmatch(r"[0-9a-f]{32}", binding_id):
        raise HTTPException(404, "Unknown wallet binding")
    return await _run(
        db,
        user.id,
        data,
        lambda service: service.begin_fee_update(binding_id, data.fee_units),
    )


@native_wallet_router.post("/begin", status_code=201)
async def begin(
    data: Begin, db: AsyncSession = Depends(get_db), user=Depends(get_current_user)
):
    admin_testnet(data.network, user)
    return await _run(
        db,
        user.id,
        data,
        lambda svc: svc.begin(
            data.owner, data.account, data.fee_units, data.expiry_days
        ),
    )


@native_wallet_router.post("/{sid}/confirm")
async def confirm(
    sid: str,
    data: Confirm,
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
):
    admin_testnet(data.network, user)
    if not re.fullmatch(r"[0-9a-f]{32}", sid):
        raise HTTPException(404, "Unknown approval")
    return await _run(
        db,
        user.id,
        data,
        lambda svc: svc.confirm(
            sid, data.action, signature=data.signature, tx_hash=data.tx_hash
        ),
    )


@native_wallet_router.post("/{binding_id}/prepare-testnet-worker", status_code=201)
async def prepare_testnet_worker(
    binding_id: str,
    data: Scope,
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
):
    """Create inactive controller metadata, never activate a bot or place an order."""
    if (
        not re.fullmatch(r"[0-9a-f]{32}", binding_id)
        or data.network != "testnet"
        or not (native_testnet_runtime_enabled() or native_testnet_hub_enabled())
        or getattr(user, "role", None) != "admin"
    ):
        raise HTTPException(404, "Native testnet worker inventory not enabled")
    network = active(data.venue, data.network)
    repository = WalletStore(db)
    now = int(time.time())
    row = await repository.verified_row(user.id, binding_id, network, now, lock=True)
    if not row:
        raise HTTPException(409, "Wallet binding is unavailable")
    if row["runtime_key_id"] is not None:
        return await _linked_worker_projection(db, user.id, row)
    try:
        async with aiohttp.ClientSession(trust_env=False) as io:
            protocol = OwnerProtocol(network, io, policy=configured_builder(network))
            await protocol.verify_delegation(row, int(time.time()))
            if row["fee_units"]:
                await protocol.verify_fee(row)
        projection = await _create_worker_projection(
            db, repository, user.id, row, f"{data.venue} testnet signing wallet"
        )
        projection.status = "valid"
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(409, "Wallet worker already prepared") from None
    except NativeVenueError as exc:
        await db.rollback()
        raise HTTPException(409, str(exc)) from None
    except (KeyError, ValueError, TypeError, aiohttp.ClientError, TimeoutError):
        await db.rollback()
        raise HTTPException(
            503, "Could not independently verify this Testnet wallet"
        ) from None
    return {
        "api_key_id": projection.id,
        "exchange": projection.exchange,
        "is_active": False,
    }


@native_wallet_router.post("/{binding_id}/prepare-mainnet-worker", status_code=201)
async def prepare_mainnet_worker(
    binding_id: str,
    data: Scope,
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
):
    """Expose an already signed Mainnet binding with a current fee approval."""
    if not re.fullmatch(r"[0-9a-f]{32}", binding_id) or data.network != "mainnet":
        raise HTTPException(404, "Unknown Mainnet wallet binding")
    network = active(data.venue, "mainnet")
    repository = WalletStore(db)
    row = await repository.verified_row(
        user.id, binding_id, network, int(time.time()), lock=True
    )
    if not row:
        raise HTTPException(409, "Wallet binding is unavailable")
    if row["runtime_key_id"] is not None:
        return await _linked_worker_projection(db, user.id, row)
    try:
        async with aiohttp.ClientSession(trust_env=False) as io:
            protocol = OwnerProtocol(network, io, policy=configured_builder(network))
            checked_builder_binding(network, protocol.policy, row)
            await protocol.verify_delegation(row, int(time.time()))
            await protocol.verify_fee(row)
        projection = await _create_worker_projection(
            db, repository, user.id, row, f"{data.venue} Mainnet wallet"
        )
        projection.status = "valid"
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(409, "Wallet worker already prepared") from None
    except NativeVenueError as exc:
        await db.rollback()
        raise HTTPException(409, str(exc)) from None
    except (KeyError, ValueError, TypeError, aiohttp.ClientError, TimeoutError):
        await db.rollback()
        raise HTTPException(
            503, "Could not independently verify this Mainnet wallet"
        ) from None
    return {
        "api_key_id": projection.id,
        "exchange": projection.exchange,
        "is_active": False,
    }


async def _linked_worker_projection(db, uid, row):
    """Retry a committed projection without creating another key or activating it."""
    exchange = row["venue"] + ("_testnet" if row["network"] == "testnet" else "")
    projection = await db.scalar(
        select(ApiKey).where(
            ApiKey.id == row["runtime_key_id"],
            ApiKey.user_id == uid,
            ApiKey.exchange == exchange,
        )
    )
    try:
        correct = (
            projection is not None
            and decrypt_data(projection.encrypted_api_key)
            == "native-wallet-pointer:" + row["id"]
            and decrypt_data(projection.encrypted_api_secret) == "native-binding-only"
            and projection.api_key_hash == hash_data(exchange + ":" + row["account"])
        )
    except (TypeError, ValueError, AttributeError):
        correct = False
    if not correct:
        raise HTTPException(
            409, "Wallet worker link does not match this verified binding"
        )
    return {
        "api_key_id": projection.id,
        "exchange": projection.exchange,
        "is_active": projection.is_active,
    }


async def _create_worker_projection(db, repository, uid, row, name):
    binding_id = row["id"]
    network = row["network"]
    exchange = row["venue"] + ("_testnet" if network == "testnet" else "")
    from ..native_key_retirement import RetirementBlocked, release_deleted_claim

    try:
        await release_deleted_claim(db, uid, network_for(exchange), row["account"])
    except RetirementBlocked as exc:
        raise NativeVenueError(str(exc)) from None
    marker = "native-wallet-pointer:" + binding_id
    # The opaque marker is not a venue API key, signer or owner wallet key.
    # Actual delegate secret remains only in the wallet binding vault.
    projection = ApiKey(
        user_id=uid,
        exchange=exchange,
        is_active=False,
        status="untested",
        encrypted_api_key=encrypt_data(marker),
        encrypted_api_secret=encrypt_data("native-binding-only"),
        api_key_hash=hash_data(exchange + ":" + row["account"]),
        key_prefix=row["account"][:10],
        name=name,
    )
    db.add(projection)
    await db.flush()
    now = int(time.time())
    if network == "testnet":
        linked = await repository.link_testnet_worker(
            uid, binding_id, projection.id, now
        )
    else:
        linked = await repository.link_worker(
            uid, binding_id, projection.id, now, network
        )
    if not linked:
        raise NativeVenueError("Wallet worker link changed while preparing")
    return projection


def _manual_fee_units(key):
    units = getattr(key, "native_builder_fee_units", None)
    marker = getattr(key, "api_password", "manual_api_wallet_no_builder_fee")
    if getattr(key, "builder_fee_rate", None):
        raise HTTPException(
            422, "Use exact native builder fee units, not a generic fee rate"
        )
    if marker == "manual_api_wallet_verified_builder_fee":
        if type(units) is not int or units <= 0:
            raise HTTPException(422, "Select a positive native builder fee")
        return units
    if marker != "manual_api_wallet_no_builder_fee" or units not in (None, 0):
        raise HTTPException(422, "Explicitly select a verified builder fee or no fee")
    return 0


async def import_manual_testnet_key(db, user, key):
    if user.role != "admin" or key.exchange not in {"risex_testnet", "decibel_testnet"}:
        raise HTTPException(
            403, "API wallet import is available to administrators on testnet only"
        )
    units = _manual_fee_units(key)
    data = Scope(venue=key.exchange.removesuffix("_testnet"), network="testnet")

    async def save(service):
        row = await service.import_testnet_delegate(
            key.api_key.strip(), key.api_secret.strip(), fee_units=units
        )
        projection = await _create_worker_projection(
            db, service.store, user.id, row, key.name
        )
        projection.status = "valid"
        return projection

    return await _run(db, user.id, data, save)


async def import_manual_mainnet_key(db, user, key):
    if key.exchange not in {"risex", "decibel"}:
        raise HTTPException(422, "Expected a Mainnet exchange")
    units = _manual_fee_units(key)
    data = Scope(venue=key.exchange, network="mainnet")

    async def save(service):
        row = await service.import_mainnet_delegate(
            key.api_key.strip(), key.api_secret.strip(), fee_units=units
        )
        projection = await _create_worker_projection(
            db, service.store, user.id, row, key.name
        )
        projection.status = "valid"
        return projection

    return await _run(db, user.id, data, save)


def active_key_network(key):
    network = network_for(key.exchange)
    return active(network.venue, network.name)


async def verify_native_worker_key(db, user_id, key):
    network = active_key_network(key)
    now = int(time.time())
    binding = await WalletStore(db).linked_worker(user_id, key.id, network, now)
    if binding is None:
        return (
            False,
            f"Connect an authorized {network.name} API wallet to create a verified binding.",
        )
    try:
        async with aiohttp.ClientSession(trust_env=False) as io:
            # A revoked optional fee must not invalidate a live delegate;
            # runtime separately fences positive fee/new risk and permits
            # already-owned protection and exit reconciliation.
            await OwnerProtocol(network, io, policy=None).verify_delegation(
                binding, now
            )
    except NativeVenueError:
        return False, "The exchange did not confirm an active trading delegation."
    except (KeyError, ValueError, TypeError, aiohttp.ClientError, TimeoutError):
        raise HTTPException(
            503, "The exchange verification service is unavailable"
        ) from None
    return True, f"Trading delegation verified on {network.name}."


async def read_native_worker_balance(http_session, key):
    network = active_key_network(key)
    async with AsyncSessionLocal() as db:
        binding = await WalletStore(db).linked_worker(
            key.user_id, key.id, network, int(time.time())
        )
    if binding is None:
        raise NativeVenueError(
            f"No current {network.name} wallet binding for this API key"
        )
    public = NativePublicMarket(key.exchange, session=http_session)
    return await NativeAccounts(
        public, account=binding["account"], owner_wallet=binding["owner"]
    ).balance()


async def verify_testnet_worker_key(db, user_id, key):
    return await verify_native_worker_key(db, user_id, key)


async def read_testnet_worker_balance(http_session, key):
    return await read_native_worker_balance(http_session, key)


class OperatorPreviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    notional_usd: str = Field(
        pattern=r"^[0-9]{1,6}(\.[0-9]{1,2})?$", min_length=1, max_length=9
    )
    ttl_seconds: StrictInt | None = Field(default=None, ge=600, le=HUB_MAX_TTL)
    until_binding_expiry: StrictBool = False
    explicit: StrictBool

    @model_validator(mode="after")
    def exact_expiry_choice(self):
        if self.until_binding_expiry == (self.ttl_seconds is not None):
            raise ValueError("Select duration or until key expiry, not both")
        return self


class OperatorSignatureInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    signature: str = Field(
        pattern=r"^0x[0-9A-Fa-f]{130}$", min_length=132, max_length=132
    )


async def _operator_preview(db, user, binding_id, operation, *, relay=False):
    admin_testnet("testnet", user)
    uid = user.id
    if (
        not re.fullmatch(r"[0-9a-f]{32}", binding_id)
        or not enabled("testnet")
        or (relay and not relay_enabled())
        or not (operator_preview_enabled() or relay_enabled())
    ):
        raise HTTPException(404, "RISEx OperatorHub read-only preview is unavailable")
    try:
        async with aiohttp.ClientSession(trust_env=False) as io:
            store = WalletStore(db)
            action = (
                OperatorRelay(store, io, uid=uid, audit=OperatorAuditStore(db))
                if relay
                else OperatorPreview(store, io, uid=uid)
            )
            return await operation(action)
    except NativeVenueError as exc:
        await db.rollback()
        raise HTTPException(409, str(exc)) from None
    except (ValueError, KeyError, TypeError, aiohttp.ClientError, TimeoutError):
        await db.rollback()
        raise HTTPException(
            503, "Unable to verify the RISEx testnet allowance independently"
        ) from None


@native_wallet_router.get("/{binding_id}/mainnet-operator-hub")
async def mainnet_operator_hub_status(
    binding_id: str, db: AsyncSession = Depends(get_db), user=Depends(get_current_user)
):
    if not enabled("mainnet") or not re.fullmatch(r"[0-9a-f]{32}", binding_id):
        raise HTTPException(404, "RISEx Mainnet OperatorHub check is unavailable")
    try:
        async with aiohttp.ClientSession(trust_env=False) as io:
            return await mainnet_operator_status(
                WalletStore(db), io, user.id, binding_id
            )
    except NativeVenueError as exc:
        raise HTTPException(409, str(exc)) from None
    except (ValueError, KeyError, TypeError, aiohttp.ClientError, TimeoutError):
        raise HTTPException(
            503, "Unable to verify the RISEx Mainnet allowance independently"
        ) from None


@native_wallet_router.get("/{binding_id}/operator-hub")
async def operator_hub_status(
    binding_id: str, db: AsyncSession = Depends(get_db), user=Depends(get_current_user)
):
    if relay_enabled():
        return await _operator_preview(
            db,
            user,
            binding_id,
            lambda service: service.status_with_audit(binding_id),
            relay=True,
        )
    return await _operator_preview(
        db, user, binding_id, lambda service: service.status(binding_id)
    )


@native_wallet_router.post("/{binding_id}/operator-hub/preview")
async def operator_hub_prepare(
    binding_id: str,
    data: OperatorPreviewInput,
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
):
    return await _operator_preview(
        db,
        user,
        binding_id,
        lambda service: service.prepare(
            binding_id,
            notional_usd=data.notional_usd,
            ttl_seconds=data.ttl_seconds,
            until_binding_expiry=data.until_binding_expiry,
            explicit=data.explicit,
        ),
    )


@native_wallet_router.post("/{binding_id}/operator-hub/challenge", status_code=201)
async def operator_hub_challenge(
    binding_id: str,
    data: OperatorPreviewInput,
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
):
    return await _operator_preview(
        db,
        user,
        binding_id,
        lambda service: service.create_challenge(
            binding_id,
            notional_usd=data.notional_usd,
            ttl_seconds=data.ttl_seconds,
            until_binding_expiry=data.until_binding_expiry,
            explicit=data.explicit,
        ),
        relay=True,
    )


@native_wallet_router.post(
    "/{binding_id}/operator-hub/approvals/{approval_id}/submit", status_code=202
)
async def operator_hub_submit(
    binding_id: str,
    approval_id: str,
    data: OperatorSignatureInput,
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
):
    if not re.fullmatch(r"[0-9a-f]{32}", approval_id):
        raise HTTPException(404, "Unknown OperatorHub approval")
    return await _operator_preview(
        db,
        user,
        binding_id,
        lambda service: service.submit(binding_id, approval_id, data.signature),
        relay=True,
    )


@native_wallet_router.get("/{binding_id}/operator-hub/approvals/{approval_id}")
async def operator_hub_approval(
    binding_id: str,
    approval_id: str,
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
):
    if not re.fullmatch(r"[0-9a-f]{32}", approval_id):
        raise HTTPException(404, "Unknown OperatorHub approval")
    return await _operator_preview(
        db,
        user,
        binding_id,
        lambda service: service.approval_status(binding_id, approval_id),
        relay=True,
    )


class ManualCanaryInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    risex_binding: str = Field(pattern=r"^[0-9a-f]{32}$")
    decibel_binding: str = Field(pattern=r"^[0-9a-f]{32}$")
    symbol: str = Field(min_length=2, max_length=45)
    buy_risex: StrictBool
    quantity: str = Field(max_length=32, pattern=r"^[0-9]{1,12}(\.[0-9]{1,18})?$")
    slippage_bps: StrictInt = Field(ge=1, le=100)
    reference_cap_usdc: StrictInt = Field(ge=1, le=100)


@native_wallet_router.post("/manual-canary/preflight")
async def native_manual_canary(
    data: ManualCanaryInput,
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
):
    if not canary_readiness_enabled() or getattr(user, "role", None) != "admin":
        raise HTTPException(404, "Isolated native testnet preflight is not enabled")
    try:
        async with aiohttp.ClientSession(trust_env=False) as io:
            return await ManualCanaryReadiness(db, io, uid=user.id).inspect(
                data.risex_binding,
                data.decibel_binding,
                symbol=data.symbol,
                buy_risex=data.buy_risex,
                size=data.quantity,
                slippage=data.slippage_bps,
                cap=data.reference_cap_usdc,
            )
    except NativeVenueError as exc:
        raise HTTPException(409, str(exc)) from None
    except (ValueError, KeyError, TypeError, aiohttp.ClientError, TimeoutError):
        raise HTTPException(
            503, "Native testnet readiness could not be verified"
        ) from None


@native_wallet_router.get("/{binding_id}/balance")
async def balance(
    binding_id: str,
    data: Scope = Depends(),
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
):
    admin_testnet(data.network, user)
    network = active(data.venue, data.network)
    exchange = network.venue + ("_testnet" if network.name == "testnet" else "")
    binding = await resolve_native_binding(
        db,
        user_id=user.id,
        binding_id=binding_id,
        exchange=exchange,
        now=int(time.time()),
    )
    if not binding:
        raise HTTPException(404, "Unknown or expired wallet binding")
    try:
        async with aiohttp.ClientSession(trust_env=False) as io:
            executor = create_exchange_executor(
                exchange, binding.account, "", io, native_verified_binding=binding
            )
            return await executor.get_account_balance()
    except (NativeVenueError, KeyError, aiohttp.ClientError, TimeoutError):
        raise HTTPException(503, "Verified account balance not available") from None


@native_wallet_router.delete("/{binding_id}", status_code=204)
async def disconnect(
    binding_id: str, db: AsyncSession = Depends(get_db), user=Depends(get_current_user)
):
    if not re.fullmatch(r"[0-9a-f]{32}", binding_id) or not await WalletStore(
        db
    ).remove(user.id, binding_id):
        raise HTTPException(
            409,
            "Wallet binding is unavailable or has a worker key; stop and remove the key first",
        )
    await db.commit()
    return Response(status_code=204)


async def _run(db, uid, data, operation):
    network = active(data.venue, data.network)
    try:
        async with aiohttp.ClientSession(trust_env=False) as io:
            service = WalletService(
                WalletStore(db),
                OwnerProtocol(network, io, policy=configured_builder(network)),
                user_id=uid,
                encrypt=encrypt_data,
                decrypt=decrypt_data,
            )
            result = await operation(service)
            await db.commit()
            return result
    except NativeVenueError as exc:
        await db.rollback()
        raise HTTPException(409, str(exc)) from None
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            409, "Wallet is already linked or this approval was used"
        ) from None
    except (ValueError, KeyError, TypeError, aiohttp.ClientError, TimeoutError):
        await db.rollback()
        raise HTTPException(
            503,
            "Venue verification is unavailable; check the approval status before retrying",
        ) from None
