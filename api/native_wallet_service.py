"""Authenticated native wallet onboarding state machine, with injectable chain I/O."""

from __future__ import annotations

import time
from uuid import uuid4

from bot_module.exchanges.native.catalog import NativeVenueError, integer
from bot_module.exchanges.native.wallet_protocol import (
    checked_builder_binding,
    checked_builder_selection,
    generate_delegate,
    scope,
)
from bot_module.exchanges.native.onboarding import delegation_seconds

from .native_wallet_store import can_recover_decibel_fee

SESSION_SECONDS = 240
DELEGATION_SECONDS = 86_000  # Legacy clients which omit expiry_days.


class WalletService:
    def __init__(self, store, protocol, *, user_id, encrypt, decrypt, now=time.time):
        self.store, self.protocol, self.user_id = store, protocol, user_id
        self._encrypt, self._decrypt, self._now = encrypt, decrypt, now

    def response(self, record, action):
        return {
            "id": record["id"],
            "action": action,
            "owner": record["owner"],
            "account": record["account"],
            "delegate": record["delegate"],
            "chain_id": record["chain_id"],
            "builder": record["builder"],
            "fee_units": record["fee_units"],
            "kind": record["envelope"]["kind"],
            "payload": record["envelope"]["value"],
            "deadline": record["challenge_expiry"],
            "delegation_expires_at": record["expires_at"],
        }

    async def _reuse_mainnet_fee(self, record):
        if self.protocol.network.name != "mainnet":
            return False
        try:
            checked_builder_binding(self.protocol.network, self.protocol.policy, record)
            await self.protocol.verify_fee(record)
        except NativeVenueError:
            return False
        return True

    async def begin(self, owner, account, units, expiry_days=None):
        lifetime = (
            DELEGATION_SECONDS
            if expiry_days is None
            else delegation_seconds(expiry_days)
        )
        now = int(self._now())
        expires_at = integer(now + lifetime, now + 1, 2**31 - 1)
        network, policy = self.protocol.network, self.protocol.policy
        owner, account = scope(network, owner, account)
        units = checked_builder_selection(network, policy, units)
        delegate, secret = generate_delegate(network)
        if delegate == owner:
            raise NativeVenueError("Unexpected delegate identity")
        sealed = self._encrypt(secret)
        if not sealed or sealed == secret:
            raise NativeVenueError("Secure delegate key storage is unavailable")
        record = {
            "id": uuid4().hex,
            "venue": network.venue,
            "network": network.name,
            "chain_id": network.chain_id,
            "owner": owner,
            "account": account,
            "delegate": delegate,
            "sealed_key": sealed,
            "builder": policy.recipient if units else None,
            "fee_units": units,
            "challenge_started": now,
            "challenge_expiry": now + SESSION_SECONDS,
            "expires_at": expires_at,
        }
        record["envelope"] = await self.protocol.delegation(record, now)
        if not await self.store.new_session(self.user_id, record, now):
            raise NativeVenueError(
                "Too many pending approvals; try again after they expire"
            )
        return self.response(record, "delegate")

    async def import_testnet_delegate(self, account, secret, fee_units=0):
        network = self.protocol.network
        if network.name != "testnet":
            raise NativeVenueError("Trading key import is limited to testnet")
        return await self._import_delegate(
            secret,
            await self.protocol.verify_imported_delegate(
                account, secret, int(self._now())
            ),
            fee_units=fee_units,
        )

    async def import_mainnet_delegate(self, account, secret, fee_units=0):
        if self.protocol.network.name != "mainnet":
            raise NativeVenueError("Expected a Mainnet API wallet")
        checked_builder_selection(
            self.protocol.network, self.protocol.policy, fee_units
        )
        return await self._import_delegate(
            secret,
            await self.protocol.verify_imported_mainnet_delegate(
                account, secret, int(self._now())
            ),
            fee_units=fee_units,
        )

    async def _import_delegate(self, secret, verified, *, fee_units=0):
        network, policy = self.protocol.network, self.protocol.policy
        owner, account, delegate, expires_at = verified
        units = checked_builder_selection(network, policy, fee_units)
        builder = policy.recipient if units else None
        if units:
            # An API delegate is not an owner signature. Reuse only a prior,
            # live owner approval to the configured project recipient.
            if len({owner, delegate}) != 2 or account == delegate:
                raise NativeVenueError(
                    "The owner cannot be imported as a trading delegate"
                )
            if network.venue == "decibel":
                await self.protocol.verify_builder_identity()
            await self.protocol.verify_fee(
                {
                    "owner": owner,
                    "account": account,
                    "builder": builder,
                    "fee_units": units,
                }
            )
        sealed = self._encrypt(secret)
        if not sealed or sealed == secret:
            raise NativeVenueError("Secure delegate key storage is unavailable")
        saved = await self.store.store_binding(
            self.user_id,
            {
                "id": uuid4().hex,
                "venue": network.venue,
                "network": network.name,
                "chain_id": network.chain_id,
                "owner": owner,
                "account": account,
                "delegate": delegate,
                "sealed_key": sealed,
                "builder": builder,
                "fee_units": units,
                "expires_at": expires_at,
            },
        )
        if not saved:
            raise NativeVenueError(
                "Wallet is already linked. If it is yours, deactivate and remove the previous API key before importing its replacement."
            )
        return saved

    async def begin_fee_update(self, binding_id, units):
        """Only an unlinked verified wallet can prepare a fee-only update."""
        now = int(self._now())
        network, policy = self.protocol.network, self.protocol.policy
        if not policy:
            raise NativeVenueError("Builder is not configured")
        units = checked_builder_selection(network, policy, units)
        row = await self.store.verified_row(
            self.user_id,
            binding_id,
            network,
            now,
            lock=True,
        )
        if not row or row["runtime_key_id"] is not None:
            raise NativeVenueError(
                "Remove the stopped worker key before changing its builder fee"
            )
        if row["builder"] not in (None, policy.recipient):
            raise NativeVenueError(
                "Builder configuration changed; reconnect this wallet"
            )
        await self.protocol.verify_delegation(row, now)
        if network.venue == "decibel":
            await self.protocol.verify_builder_identity()
        record = {
            "id": uuid4().hex,
            "venue": row["venue"],
            "network": row["network"],
            "chain_id": row["chain_id"],
            "owner": row["owner"],
            "account": row["account"],
            "delegate": row["delegate"],
            "sealed_key": row["sealed_key"],
            "expires_at": row["expires_at"],
            "builder": policy.recipient,
            "fee_units": units,
            "fee_update_binding_id": binding_id,
            "fee_update_previous_units": row["fee_units"],
            "fee_update_previous_builder": row["builder"],
            "challenge_started": now,
            "challenge_expiry": now + SESSION_SECONDS,
        }
        reuse = await self._reuse_mainnet_fee(record)
        if not reuse:
            record["envelope"] = await self.protocol.fee(record, now)
        if not await self.store.new_session(self.user_id, record, now, phase="fee"):
            raise NativeVenueError(
                "Too many pending approvals; try again after they expire"
            )
        if reuse:
            result = await self.store.verify_and_store(self.user_id, record, now, "fee")
            if not result:
                raise NativeVenueError("Wallet approval was already processed")
            return {"action": "connected", "binding": result}
        return self.response(record, "fee")

    async def confirm(self, sid, phase, *, signature=None, tx_hash=None):
        now = int(self._now())
        if phase not in {"delegate", "fee"}:
            raise NativeVenueError("Unsupported approval")
        row = await self.store.session(self.user_id, sid)
        if not row:
            raise NativeVenueError("Wallet approval expired or unavailable")
        record, network = row["record"], self.protocol.network
        expired = row["expires_at"] <= now
        recover_expired = (
            expired
            and network.venue == "decibel"
            and phase == "fee"
            and bool(tx_hash)
            and not signature
            and can_recover_decibel_fee(row, now)
        )
        if expired and not recover_expired:
            raise NativeVenueError("Wallet approval expired or unavailable")
        if (record["venue"], record["network"], record["chain_id"]) != (
            network.venue,
            network.name,
            network.chain_id,
        ):
            raise NativeVenueError("Wallet approval was prepared for another network")
        if record.get("fee_update_binding_id") is not None:
            existing = await self.store.verified_row(
                self.user_id,
                record["fee_update_binding_id"],
                network,
                now,
                lock=True,
            )
            if (
                phase != "fee"
                or not existing
                or existing["runtime_key_id"] is not None
                or existing["delegate"] != record["delegate"]
                or existing["sealed_key"] != record["sealed_key"]
                or existing["fee_units"] != record["fee_update_previous_units"]
                or existing["builder"] != record["fee_update_previous_builder"]
            ):
                raise NativeVenueError(
                    "Wallet binding changed before fee consent; reconnect it"
                )
        if network.name == "mainnet":
            checked_builder_binding(network, self.protocol.policy, record)
        relay, pending = phase + "_verify", row["state"] == phase + "_verify"
        if row["state"] != phase and not pending:
            raise NativeVenueError("Wallet approval is already used or out of sequence")

        if network.venue == "risex" and not pending:
            if tx_hash or not signature:
                raise NativeVenueError("RISEx requires the connected wallet signature")
            # Pure recovery check first, so bogus input cannot consume an approval.
            path, body = self.protocol.signed_rise_payload(
                record, phase, signature, now=now, decrypt=self._decrypt
            )
            if not await self.store.proceed(self.user_id, sid, phase, relay, now):
                raise NativeVenueError("Approval is already being processed")
            # Commit the one-shot relay claim before making a non-idempotent call.
            await self.store.db.commit()
            await self.protocol.send_rise(path, body)
            current = relay
        elif network.venue == "decibel":
            if signature or not tx_hash:
                raise NativeVenueError(
                    "Decibel requires the finalized owner transaction hash"
                )
            if recover_expired:
                # Verification only; this receipt must already have committed
                # inside the *original* challenge window. Current delegation
                # and exact fee approval are still checked below.
                await self.protocol.confirm_aptos_tx(
                    record,
                    phase,
                    tx_hash,
                    now,
                    require_original_window=True,
                )
            else:
                await self.protocol.confirm_aptos_tx(record, phase, tx_hash, now)
            current = phase
        else:
            # Resume status verification only. Never blindly submit the signed permit again.
            current = relay

        await self.protocol.verify_delegation(record, now)
        if (
            phase == "delegate"
            and record["builder"]
            and not await self._reuse_mainnet_fee(record)
        ):
            if network.venue == "decibel" and record["fee_units"]:
                await self.protocol.verify_builder_identity()
            record = {
                **record,
                "challenge_started": now,
                "challenge_expiry": now + SESSION_SECONDS,
            }
            record["envelope"] = await self.protocol.fee(record, now)
            if not await self.store.proceed(
                self.user_id, sid, current, "fee", now, record=record
            ):
                raise NativeVenueError("Wallet approval was already processed")
            return self.response(record, "fee")
        if phase == "fee":
            await self.protocol.verify_fee(record, exact=True)
            if record.get("fee_update_binding_id") and record["fee_units"] == 0:
                # Revoked locally and on-chain; retain status-only RISEx
                # usability and never emit a positive worker fee.
                record = {**record, "builder": None}
        if recover_expired:
            result = await self.store.verify_and_store_expired_decibel_fee(
                self.user_id,
                record,
                now,
            )
        else:
            result = await self.store.verify_and_store(
                self.user_id, record, now, current
            )
        if not result:
            raise NativeVenueError("Wallet is already linked or this approval was used")
        return {"action": "connected", "binding": result}
