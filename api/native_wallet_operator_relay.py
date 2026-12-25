"""Explicit signed testnet approval, durable one-shot relay, and read recovery."""

from __future__ import annotations

import asyncio
import os
from decimal import Decimal
import re
from uuid import uuid4

import aiohttp

from bot_module.exchanges.native.catalog import NativeVenueError, amount_string
from bot_module.exchanges.native.protection import checked_rise_budget
from bot_module.exchanges.native.risex_operator import (
    OPERATOR,
    MAX_USD,
    MAX_TTL,
    PROOF_AGE,
    FINALITY_TTL_MARGIN,
    FINALITY_MAX_AGE,
    RISK_TESTNET,
    RiseOperatorConsent,
)
from bot_module.exchanges.native.signing import evm_address
from bot_module.exchanges.native.runtime import native_testnet_hub_enabled

from .native_wallet_operator import OperatorPreview, operator_limits


SIGN_WINDOW = 120
BLOCK_HASH = re.compile(r"0x[0-9a-f]{64}")


def relay_enabled(env=os.environ):
    mode = env.get("DEPTH_NATIVE_WALLET_ONBOARDING", "").strip().lower()
    active = env.get("ACTIVE_TRADING_ENVIRONMENT", "").strip().lower()
    return (
        env.get("DEPTH_RISEX_OPERATORHUB_RELAY") == "explicit-testnet"
        and mode in {"testnet", "both"}
        and (
            (mode == "testnet" and active == "testnet")
            or (active in {"testnet", "mainnet"} and native_testnet_hub_enabled(env))
        )
    )


class OperatorRelay(OperatorPreview):
    def __init__(self, repository, session, *, uid, audit, **kwargs):
        super().__init__(repository, session, uid=uid, **kwargs)
        self.audit = audit

    @staticmethod
    def _intent(row):
        fields = row["intent"]
        return RiseOperatorConsent(
            row["owner"],
            int(fields["budget_wad"]),
            row["expires_at"],
            fields["anchor"],
            fields["bitmap"],
            Decimal(fields.get("max_usd", str(MAX_USD))),
            fields.get("max_ttl", MAX_TTL),
        )

    @staticmethod
    def _same_bound(row, scope):
        return bool(
            row
            and row["owner"] == evm_address(scope.account)
            and row["delegate"] == evm_address(scope.delegate)
        )

    async def create_challenge(self, binding_id, **kwargs):
        scope = await self._scope(binding_id)
        result = await self.prepare(binding_id, **kwargs)
        finalized = await self.reader.read(scope)
        if int(self.clock()) - finalized.observed_at + FINALITY_TTL_MARGIN >= result[
            "expires_at"
        ] - int(self.clock()):
            raise NativeVenueError(
                "Choose a longer allowance: recent RISEx finality lag leaves too little usability time"
            )
        typed = result["typed_data"]
        msg = typed["message"]
        now = int(self.clock())
        rid = uuid4().hex
        sign_by = min(now + SIGN_WINDOW, result["expires_at"] - 300)
        if sign_by <= now:
            raise NativeVenueError("OperatorHub consent already expired")
        max_usd, max_ttl = operator_limits()
        if not await self.audit.record(
            self.uid,
            binding_id,
            {
                "id": rid,
                "owner": result["owner"],
                "delegate": evm_address(scope.delegate),
                "state": "prepared",
                "created_at": now,
                "sign_by": sign_by,
                "expires_at": result["expires_at"],
                "intent": {
                    "budget_wad": msg["budget"],
                    "anchor": msg["nonceAnchor"],
                    "bitmap": msg["nonceBitmap"],
                    "domain": typed["domain"],
                    "max_usd": str(max_usd),
                    "max_ttl": max_ttl,
                },
            },
            now,
        ):
            raise NativeVenueError(
                "Existing allowance request pending or too many recent preparations"
            )
        return {
            **result,
            "approval_id": rid,
            "sign_by": sign_by,
            "preview_only": False,
            "mode": "signed-testnet-relay",
        }

    async def _relay_once(self, payload):
        # Fixed testnet origin and one official POST path. No automatic retry,
        # redirect, arbitrary URI, auth token, or access to a signing key.
        async with self._session.post(
            RISK_TESTNET.rest_url + "/v1/auth/approve-single",
            json=payload,
            timeout=aiohttp.ClientTimeout(total=12),
            allow_redirects=False,
        ) as response:
            if not 200 <= response.status < 300:
                raise NativeVenueError(
                    "RISEx relay outcome is not independently established"
                )
            # Response schema doesn't promise a transaction ID. Its body is
            # not accepted as proof, nor copied into audit or API responses.

    async def submit(self, binding_id, rid, signature):
        scope = await self._scope(binding_id)
        now = int(self.clock())
        row = await self.audit.get(self.uid, binding_id, rid)
        if (
            not self._same_bound(row, scope)
            or row["state"] != "prepared"
            or now >= row["sign_by"]
        ):
            raise NativeVenueError(
                "OperatorHub approval already submitted, expired or unavailable; check status"
            )
        intent = self._intent(row)
        max_usd, max_ttl = operator_limits()
        record = await self._record(binding_id)
        if (
            intent.usd > max_usd
            or intent.expires_at > now + max_ttl
            or (record["expires_at"] > 0 and intent.expires_at > record["expires_at"])
        ):
            raise NativeVenueError(
                "Prepared allowance exceeds the current Testnet or API grant limit"
            )
        typed_domain = row["intent"]["domain"]
        payload = intent.relay_payload(typed_domain, signature, now=now)
        previous = await self.reader.read_latest(scope)
        if previous.expires_at > int(self.clock()):
            raise NativeVenueError(
                "Existing OperatorHub allowance must expire or be separately revoked"
            )
        if not await self.audit.claim(
            self.uid, binding_id, row, int(self.clock()), previous.observed_at
        ):
            raise NativeVenueError(
                "OperatorHub approval already claimed; check its status, do not re-sign"
            )
        try:
            await self._relay_once(payload)
        except (NativeVenueError, aiohttp.ClientError, TimeoutError):
            # A POST can be accepted before a response is lost. Recover by
            # reading the committed chain only, never by retrying the POST.
            pass
        return await self.approval_status(binding_id, rid)

    async def approval_status(self, binding_id, rid):
        scope = await self._scope(binding_id)
        row = await self.audit.get(self.uid, binding_id, rid)
        if not self._same_bound(row, scope):
            raise NativeVenueError(
                "OperatorHub approval not available for this testnet binding"
            )
        now = int(self.clock())
        state = row["state"]
        proof = None
        if row["expires_at"] <= now:
            state = "expired"
        elif state == "prepared" and row["sign_by"] <= now:
            state = "expired"
        elif state in {"pending", "verified"}:
            try:
                finalized, latest = await asyncio.gather(
                    self.reader.read(scope), self.reader.read_latest(scope)
                )
            except (ValueError, KeyError, TypeError, aiohttp.ClientError, TimeoutError):
                finalized, latest = None, None
            if (
                finalized
                and latest
                and self._matches(row, finalized, now, exact=state == "pending")
                and self._fresh_agreement(row, finalized, latest, now)
            ):
                proof = latest
                if state == "pending":
                    if await self.audit.mark_verified(
                        self.uid, binding_id, row, now, finalized.block_hash
                    ):
                        state = "verified"
                    else:
                        observed = await self.audit.get(self.uid, binding_id, rid)
                        state = (
                            "verified"
                            if observed and observed["state"] == "verified"
                            else "pending"
                        )
            elif state == "verified":
                if (
                    finalized
                    and latest
                    and finalized.remaining_usd == 0
                    and latest.remaining_usd == 0
                    and finalized.expires_at <= now
                    and latest.expires_at <= now
                    and isinstance(finalized.block_hash, str)
                    and BLOCK_HASH.fullmatch(finalized.block_hash)
                    and finalized.block_hash != row["proof_block"]
                    and finalized.observed_at >= row["verified_at"]
                    and finalized.network == RISK_TESTNET
                    and finalized.owner == row["owner"]
                    and finalized.operator == OPERATOR
                    and await self.audit.mark_revoked(self.uid, binding_id, row, now)
                ):
                    state = "revoked"
                else:
                    state = "not_current" if finalized and latest else "not_readable"
        return {
            "approval_id": rid,
            "state": state,
            "observed_remaining_usd": amount_string(proof.remaining_usd)
            if state == "verified" and proof
            else None,
            "expires_at": row["expires_at"],
            "live_trading": False,
        }

    @classmethod
    def _matches(cls, row, proof, now, *, exact):
        intent = cls._intent(row)
        return (
            proof.network == RISK_TESTNET
            and proof.owner == row["owner"]
            and proof.operator == OPERATOR
            and isinstance(proof.block_hash, str)
            and BLOCK_HASH.fullmatch(proof.block_hash) is not None
            and isinstance(row["min_observed_at"], int)
            and max(now - FINALITY_MAX_AGE, row["min_observed_at"])
            <= proof.observed_at
            <= now
            and proof.expires_at == intent.expires_at
            and intent.expires_at > now
            and (
                (proof.remaining_usd == intent.usd)
                if exact
                else (0 < proof.remaining_usd <= intent.usd)
            )
        )

    @staticmethod
    def _fresh_agreement(row, finalized, latest, now):
        return (
            latest.network == RISK_TESTNET
            and latest.owner == row["owner"]
            and latest.operator == OPERATOR
            and isinstance(latest.block_hash, str)
            and BLOCK_HASH.fullmatch(latest.block_hash) is not None
            and max(now - PROOF_AGE, finalized.observed_at) <= latest.observed_at <= now
            and latest.expires_at == finalized.expires_at
            and 0 < latest.remaining_usd <= finalized.remaining_usd
        )

    async def current_for_canary(self, binding_id, notional):
        """Require both a claimed owner-signed approval and new pinned read."""
        scope = await self._scope(binding_id)
        now = int(self.clock())
        row = await self.audit.latest_current(self.uid, binding_id, now)
        if not self._same_bound(row, scope) or row["state"] != "verified":
            raise NativeVenueError(
                "No verified owner-signed OperatorHub allowance for this canary"
            )
        finalized, latest = await asyncio.gather(
            self.reader.read(scope), self.reader.read_latest(scope)
        )
        now = int(self.clock())
        if not self._matches(
            row, finalized, now, exact=False
        ) or not self._fresh_agreement(row, finalized, latest, now):
            raise NativeVenueError(
                "OperatorHub on-chain grant was changed, revoked or cannot be verified"
            )
        checked_rise_budget(
            latest,
            RISK_TESTNET,
            owner=scope.account,
            operator=OPERATOR,
            notional=notional,
            now=now,
        )
        return latest

    async def status_with_audit(self, binding_id):
        result = await self.status(binding_id)
        row = await self.audit.latest_current(self.uid, binding_id, int(self.clock()))
        if row and row["owner"] == result["owner"]:
            result["approval"] = await self.approval_status(binding_id, row["id"])
        return result
