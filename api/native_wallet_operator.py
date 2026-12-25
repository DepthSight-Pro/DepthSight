"""Read-only owner-bound RISEx testnet allowance preview for Settings."""

from __future__ import annotations

import os
import time
from decimal import Decimal
from functools import partial
from urllib.parse import urlsplit

import aiohttp

from bot_module.exchanges.native.catalog import (
    NativeVenueError,
    amount_string,
    network_for,
)
from bot_module.exchanges.native.execution import RequestScope
from bot_module.exchanges.native.public import NativePublicMarket
from bot_module.exchanges.native.runtime import native_testnet_hub_enabled
from bot_module.exchanges.native.wallet_protocol import RISEX_STATUS_ONLY
from bot_module.exchanges.native.risex_operator import (
    MAX_TTL,
    MAX_USD,
    HUB_MAX_TTL,
    HUB_MAX_USD,
    MIN_TTL,
    OPERATOR,
    RISK_TESTNET,
    RPC_URL,
    RiseOperatorReader,
    owner_lockdown_transaction,
    prepare_owner_consent,
)

_RPC_READS = frozenset(
    {
        "eth_chainId",
        "eth_getBlockByNumber",
        "eth_getStorageAt",
        "eth_getCode",
        "eth_call",
    }
)


async def _read_operator_rpc(session, method, params, *, url=RPC_URL):
    if method not in _RPC_READS:
        raise NativeVenueError("OperatorHub proof transport is read-only")
    try:
        async with session.post(
            url,
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
            timeout=aiohttp.ClientTimeout(total=10),
            allow_redirects=False,
        ) as response:
            if response.status != 200:
                raise NativeVenueError("RISEx allowance RPC is unavailable")
            result = await response.json()
    except (aiohttp.ClientError, TimeoutError):
        # Provider URLs can include API keys. Do not retain transport exceptions.
        raise NativeVenueError("RISEx allowance RPC is unavailable") from None
    if (
        result.get("id") != 1
        or result.get("jsonrpc") != "2.0"
        or result.get("error")
        or result.get("result") is None
    ):
        raise NativeVenueError("RISEx could not independently verify the allowance")
    return result["result"]


def risex_operator_reader(session, *, clock=time.time):
    return RiseOperatorReader(
        partial(_read_operator_rpc, session),
        NativePublicMarket("risex_testnet", session=session),
        clock=clock,
    )


def risex_mainnet_operator_reader(session, *, clock=time.time, env=os.environ):
    """Read an owner-issued allowance. Never generate/relay a Mainnet permit."""
    url = env.get("DEPTH_RISEX_MAINNET_OPERATOR_RPC_URL", "").strip()
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.username
        or parts.password
    ):
        raise NativeVenueError("RISEx Mainnet OperatorHub HTTPS RPC is not configured")
    pin = (
        env.get("DEPTH_RISEX_MAINNET_OPERATOR_AUTH", ""),
        env.get("DEPTH_RISEX_MAINNET_OPERATOR_ADDRESS", ""),
        env.get("DEPTH_RISEX_MAINNET_OPERATOR_IMPLEMENTATION", ""),
        env.get("DEPTH_RISEX_MAINNET_OPERATOR_IMPLEMENTATION_SHA256", ""),
        env.get("DEPTH_RISEX_MAINNET_OPERATOR_CODE_SHA256", ""),
    )
    return RiseOperatorReader(
        partial(_read_operator_rpc, session, url=url),
        NativePublicMarket("risex", session=session),
        clock=clock,
        mainnet_pin=pin,
    )


async def mainnet_operator_status(
    repository, session, uid, binding_id, *, clock=time.time
):
    """Inspect only the caller's confirmed Mainnet binding; never send a permit."""
    network = network_for("risex")
    record = await repository.verified_row(uid, binding_id, network, int(clock()))
    if not record:
        raise NativeVenueError("Active RISEx Mainnet wallet binding not found")
    reader = risex_mainnet_operator_reader(session, clock=clock)
    scope = RequestScope(
        network, record["account"], record["delegate"], False, record["owner"]
    )
    result = await reader.read_latest(scope)
    now = int(clock())
    active = result.expires_at > now
    if not active:
        readiness = "absent_or_expired"
    elif result.remaining_usd <= 0:
        readiness = "spent"
    elif result.expires_at < now + 300:
        readiness = "expires_soon"
    else:
        try:
            proof = await reader.read_existing(scope)
        except (
            NativeVenueError,
            ValueError,
            KeyError,
            TypeError,
            aiohttp.ClientError,
            TimeoutError,
        ):
            readiness = "pending_finality_or_unverified"
        else:
            result = proof
            readiness = (
                "ready" if proof.expires_at >= int(clock()) + 300 else "expires_soon"
            )
    return {
        "owner": result.owner,
        "operator": result.operator,
        "chain_id": network.chain_id,
        "expires_at": result.expires_at,
        "remaining_notional_usd": amount_string(result.remaining_usd)
        if active
        else "0",
        "readiness": readiness,
        "ready": readiness == "ready",
        "active": active,
        "live_trading": False,
    }


def operator_preview_enabled(env=os.environ):
    return env.get(
        "DEPTH_RISEX_OPERATORHUB_PREVIEW"
    ) == "testnet-read-only" or native_testnet_hub_enabled(env)


def operator_limits(env=os.environ):
    """Testnet-only caps; isolated canary retains its original conservative limits."""
    hub = native_testnet_hub_enabled(env)
    default_usd = HUB_MAX_USD if hub else MAX_USD
    default_ttl = HUB_MAX_TTL if hub else MAX_TTL
    try:
        cap = Decimal(
            env.get("DEPTH_RISEX_OPERATORHUB_MAX_NOTIONAL_USD", str(default_usd))
        )
        ttl = int(env.get("DEPTH_RISEX_OPERATORHUB_MAX_TTL_SECONDS", str(default_ttl)))
        if (
            not cap.is_finite()
            or not 0 < cap <= HUB_MAX_USD
            or cap != cap.to_integral_value()
            or not MIN_TTL <= ttl <= HUB_MAX_TTL
        ):
            raise ValueError
    except Exception:
        raise NativeVenueError(
            "Invalid configured RISEx Testnet allowance limits"
        ) from None
    return cap, ttl


class OperatorPreview:
    def __init__(self, repository, session, *, uid, reader=None, clock=time.time):
        self.store, self.uid, self.clock, self._session = (
            repository,
            uid,
            clock,
            session,
        )
        self.reader = reader or risex_operator_reader(session, clock=clock)

    async def _rpc(self, method, params):
        return await _read_operator_rpc(self._session, method, params)

    async def _record(self, binding_id):
        record = await self.store.verified_row(
            self.uid, binding_id, RISK_TESTNET, int(self.clock())
        )
        if not record:
            raise NativeVenueError("Active RISEx testnet wallet binding not found")
        return record

    async def _scope(self, binding_id):
        record = await self._record(binding_id)
        return RequestScope(
            RISK_TESTNET, record["account"], record["delegate"], False, record["owner"]
        )

    async def status(self, binding_id):
        scope = await self._scope(binding_id)
        result = await self.reader.read_latest(scope)
        now = int(self.clock())
        active = result.expires_at > now
        ready = False
        if not active:
            readiness = "absent_or_expired"
        elif result.remaining_usd <= 0:
            readiness = "spent"
        elif result.expires_at < now + 300:
            readiness = "expires_soon"
        else:
            try:
                proof = await self.reader.read_existing(scope)
                ready = (
                    proof.expires_at >= int(self.clock()) + 300
                    and proof.remaining_usd > 0
                )
            except (
                NativeVenueError,
                ValueError,
                KeyError,
                TypeError,
                aiohttp.ClientError,
                TimeoutError,
            ):
                readiness = "pending_finality_or_unverified"
            else:
                readiness = "ready" if ready else "expires_soon"
        return {
            "owner": result.owner,
            "operator": OPERATOR,
            "chain_id": RISK_TESTNET.chain_id,
            "observed_at": result.observed_at,
            "observation": "latest_not_finalized",
            "expires_at": result.expires_at,
            "remaining_notional_usd": amount_string(result.remaining_usd)
            if active
            else "0",
            "active": active,
            "ready": ready,
            "readiness": readiness,
            "live_trading": False,
            "revocation_preview": owner_lockdown_transaction(scope) if active else None,
        }

    async def prepare(
        self,
        binding_id,
        *,
        notional_usd,
        ttl_seconds=None,
        explicit,
        until_binding_expiry=False,
    ):
        record = await self._record(binding_id)
        scope = RequestScope(
            RISK_TESTNET, record["account"], record["delegate"], False, record["owner"]
        )
        expires = record["expires_at"]
        max_usd, max_ttl = operator_limits()
        intent, typed = await prepare_owner_consent(
            self.reader,
            scope,
            requested_usd=notional_usd,
            ttl_seconds=ttl_seconds,
            explicit=explicit,
            clock=self.clock,
            max_usd=max_usd,
            max_ttl=max_ttl,
            binding_expiry=None if expires == RISEX_STATUS_ONLY else expires,
            until_binding_expiry=until_binding_expiry,
        )
        # JSON numbers are unsafe for EIP-712 uint96 WAD amounts in a browser.
        # No reusable signature or delayed write is accepted by this service.
        typed["message"]["budget"] = str(intent.budget_wad)
        return {
            "owner": intent.owner,
            "operator": OPERATOR,
            "chain_id": RISK_TESTNET.chain_id,
            "notional_usd": amount_string(intent.usd),
            "expires_at": intent.expires_at,
            "typed_data": typed,
            "signature_required": True,
            "preview_only": True,
            "live_trading": False,
        }


def preview_limits():
    max_usd, max_ttl = operator_limits()
    return {
        "operator": OPERATOR,
        "max_notional_usd": amount_string(max_usd),
        "min_ttl_seconds": MIN_TTL,
        "max_ttl_seconds": max_ttl,
    }
