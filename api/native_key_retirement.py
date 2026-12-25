"""Retire disabled native account claims without an expired signing delegate."""

import asyncio

import aiohttp
from sqlalchemy import select

from api import models
from api.native_wallet_store import bindings
from api.security import decrypt_data
from bot_module.exchanges.native.accounts import NativeAccounts
from bot_module.exchanges.native.catalog import (
    NativeVenueError,
    decimal,
    integer,
    network_for,
)
from bot_module.exchanges.native.ownership_bridge import account_scope
from bot_module.exchanges.native.public import NativePublicMarket

NATIVE_KEY_EXCHANGES = frozenset(
    {"risex", "risex_testnet", "decibel", "decibel_testnet"}
)


class RetirementBlocked(Exception):
    """A safe-to-display reason why the account claim cannot be released."""

    def __init__(self, message, status_code=409):
        self.status_code = status_code
        super().__init__(message)


async def _check_local_obligations(db, owner):
    checkpoint = owner.checkpoint
    if checkpoint is not None and (
        not isinstance(checkpoint, dict) or checkpoint.get("active_positions") != {}
    ):
        raise RetirementBlocked(
            "Resolve the saved trading positions before removing the old key."
        )
    pending = await db.scalar(
        select(models.TradingOrderWrite.api_key_id)
        .where(
            models.TradingOrderWrite.api_key_id == owner.api_key_id,
            models.TradingOrderWrite.user_id == owner.user_id,
            models.TradingOrderWrite.resolved_at.is_(None),
        )
        .limit(1)
    )
    hedge_close = await db.scalar(
        select(models.TradingHedgeClose.request_id)
        .where(
            models.TradingHedgeClose.target_key_id == owner.api_key_id,
            models.TradingHedgeClose.user_id == owner.user_id,
            models.TradingHedgeClose.acknowledged_at.is_(None),
        )
        .limit(1)
    )
    if pending is not None or hedge_close is not None:
        raise RetirementBlocked(
            "Reconcile outstanding exchange requests before removing the old key."
        )


async def _risex_flat(exchange, account, owner, delegate):
    # The public read API does not use the expired delegate and never sends a
    # cancel/write. Include all markets and both types of working orders.
    async with (
        asyncio.timeout(10),
        aiohttp.ClientSession(trust_env=False) as session,
    ):
        public = NativePublicMarket(exchange, session=session)
        reads = NativeAccounts(public, account=account, owner_wallet=owner)
        status = await public.get(
            "/v1/auth/session-key-status",
            {"account": reads.account, "signer": delegate},
        )
        if not isinstance(status, dict):
            raise NativeVenueError("Malformed RISEx signer status")
        status = integer(status.get("data", status)["status"], 0, 3)
        if status == 1:
            raise RetirementBlocked(
                "The old RISEx delegate is still authorized. Wait for the worker to drain, or revoke the old delegate on RISEx after clearing the account."
            )
        for _ in range(2):
            if (
                any(decimal(row["positionAmt"]) for row in await reads.positions())
                or await reads.open_orders()
                or await reads.conditional_orders()
            ):
                return False
    return True


async def retire_claim(db, key, owner):
    """With owner AND disabled key locked, fence before removing the projection."""
    if key.is_active or owner.requested_worker or owner.worker != "hub":
        raise RetirementBlocked("Deactivate this managed key before removing it.")
    network = network_for(key.exchange)
    scope = owner.account_scope
    if owner.state not in {
        "assigned",
        "starting",
        "active",
        "quarantined",
        "recovery_needed",
        "drained",
        "drained_flat",
        "inactive",
    }:
        raise RetirementBlocked(
            "The account requires managed recovery before removing this key."
        )
    await _check_local_obligations(db, owner)
    if owner.state != "inactive" and network.venue != "risex":
        raise RetirementBlocked("Wait for the worker to confirm this account is flat.")
    if not scope or not scope.startswith(f"{network.venue}:{network.name}:"):
        raise RetirementBlocked("Cannot match the old key to its trading account.")
    if network.venue == "risex" and owner.state != "inactive":
        # No expiry filter: the binding's immutable account, not its signer,
        # is the identity of the scoped read. Refuse a missing/changed pointer.
        row = (
            (
                await db.execute(
                    select(
                        bindings.c.id,
                        bindings.c.owner,
                        bindings.c.account,
                        bindings.c.delegate,
                    ).where(
                        bindings.c.runtime_key_id == key.id,
                        bindings.c.user_id == key.user_id,
                        bindings.c.venue == network.venue,
                        bindings.c.network == network.name,
                        bindings.c.chain_id == network.chain_id,
                    )
                )
            )
            .mappings()
            .first()
        )
        if (
            not row
            or decrypt_data(key.encrypted_api_key)
            != "native-wallet-pointer:" + row["id"]
            or account_scope(network, row["account"]) != scope
        ):
            raise RetirementBlocked(
                "Cannot match the old RISEx key to its trading account."
            )
        try:
            flat = await _risex_flat(
                key.exchange, row["account"], row["owner"], row["delegate"]
            )
        except (
            NativeVenueError,
            aiohttp.ClientError,
            OSError,
            TimeoutError,
            KeyError,
            ValueError,
            TypeError,
            ArithmeticError,
        ):
            raise RetirementBlocked(
                "RISEx could not confirm positions and orders. The old key was not removed.",
                503,
            ) from None
        if not flat:
            raise RetirementBlocked(
                "Close positions and cancel working orders on RISEx before removing the old key."
            )
    elif owner.token:
        raise RetirementBlocked("The previous worker is still holding this account.")

    # reserve() also locks this row. With no unresolved writes there can be
    # no pending wire call; subsequent reserve calls will fail the fence.
    # Keep the owner row and resolved journal/old checkpoint for audit.
    owner.generation += 1
    owner.state = "inactive"
    owner.token = None
    owner.account_scope = None
    from bot_module.trading_ownership import now

    owner.updated_at = now()


async def release_deleted_claim(db, user_id, network, account):
    """Repair legacy inactive tombstones that kept the account_scope unique."""
    owner = await db.scalar(
        select(models.TradingAccountOwner)
        .where(
            models.TradingAccountOwner.account_scope == account_scope(network, account),
            models.TradingAccountOwner.user_id == user_id,
        )
        .with_for_update()
    )
    if owner is None:
        return
    old_key = await db.scalar(
        select(models.ApiKey.id).where(models.ApiKey.id == owner.api_key_id)
    )
    if (
        old_key is not None
        or owner.state != "inactive"
        or owner.token
        or owner.requested_worker
        or owner.worker != "hub"
    ):
        raise RetirementBlocked(
            "Deactivate and remove the previous API key before connecting a new one."
        )
    await _check_local_obligations(db, owner)
    owner.account_scope = None
