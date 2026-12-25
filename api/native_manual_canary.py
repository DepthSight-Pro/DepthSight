"""Authenticated inventory and read-only two-leg testnet handoff; no signing."""

from __future__ import annotations

import asyncio
import os
import time
from uuid import uuid4

from sqlalchemy import select

from bot_module.exchanges.native.accounts import NativeAccounts
from bot_module.exchanges.native.adapter import NativePerpAdapter
from bot_module.exchanges.native.catalog import (
    NativeVenueError,
    amount_string,
    network_for,
)
from bot_module.exchanges.native.hedge_contract import VerifiedMark
from bot_module.exchanges.native.manual_canary import prepare_manual_canary
from bot_module.exchanges.native.order_evidence import NativeOrderEvidence
from bot_module.exchanges.native.ownership_bridge import account_scope
from bot_module.exchanges.native.public import NativePublicMarket
from bot_module.exchanges.native.wallet_protocol import OwnerProtocol

from .models import ApiKey, TradingAccountOwner, TradingOrderWrite
from .native_wallet_operator_relay import OperatorRelay, relay_enabled
from .native_wallet_operator_store import OperatorAuditStore
from .native_wallet_store import WalletStore, bindings, usable_binding


def canary_readiness_enabled(env=os.environ):
    return (
        relay_enabled(env)
        and env.get("DEPTH_NATIVE_MANUAL_CANARY") == "read-only-preflight"
        and env.get("HUB_TRADING_OWNERSHIP") == "native-testnet"
        and env.get("HUB_TRADING_AUTOSCALE", "false") == "false"
        and env.get("DEPTH_NATIVE_TESTNET_RUNTIME") == "verified-binding-only"
        and env.get("DEPTH_NATIVE_BUILDER_FEE_CREDIT_ENABLED", "") in ("", "0", "false")
    )


class ManualCanaryReadiness:
    def __init__(
        self,
        db,
        session,
        *,
        uid,
        env=os.environ,
        clock=time.time,
        public_factory=NativePublicMarket,
        protocol_factory=OwnerProtocol,
        operator=None,
    ):
        self.db, self.session, self.uid, self.env, self.clock = (
            db,
            session,
            uid,
            env,
            clock,
        )
        self.public_factory, self.protocol_factory = public_factory, protocol_factory
        self.operator = operator or OperatorRelay(
            WalletStore(db), session, uid=uid, audit=OperatorAuditStore(db), clock=clock
        )

    async def _inventory(self, binding_id, venue):
        name = venue + "_testnet"
        network = network_for(name)
        now = int(self.clock())
        # Deliberately exclude the encrypted delegate key, API key secret,
        # and worker token; read only current worker identity and fence.
        c = bindings.c
        owner = TradingAccountOwner
        stmt = (
            select(
                c.id,
                c.account,
                c.owner,
                c.delegate,
                c.expires_at,
                c.runtime_key_id,
                owner.worker,
                owner.generation,
                owner.account_scope,
                owner.state,
                owner.requested_worker,
            )
            .join(ApiKey, ApiKey.id == c.runtime_key_id)
            .join(owner, owner.api_key_id == ApiKey.id)
            .where(
                c.id == binding_id,
                c.user_id == self.uid,
                c.venue == venue,
                c.network == "testnet",
                c.chain_id == network.chain_id,
                usable_binding(now + 300),
                ApiKey.user_id == self.uid,
                ApiKey.exchange == name,
                owner.user_id == self.uid,
                owner.state == "active",
                owner.requested_worker.is_(None),
                owner.token.is_not(None),
            )
        )
        row = (await self.db.execute(stmt)).mappings().first()
        try:
            allowed = {
                int(x) for x in self.env["HUB_TRADING_NATIVE_TESTNET_KEYS"].split(",")
            }
        except (KeyError, ValueError):
            raise NativeVenueError(
                "Manual canary worker allowlist is not configured"
            ) from None
        if (
            not row
            or row["runtime_key_id"] not in allowed
            or row["account_scope"] != account_scope(network, row["account"])
        ):
            raise NativeVenueError(
                "Manual canary needs both verified, inventoried owner fences"
            )
        if await self.db.scalar(
            select(TradingOrderWrite.operation_id)
            .where(
                TradingOrderWrite.api_key_id == row["runtime_key_id"],
                TradingOrderWrite.user_id == self.uid,
                TradingOrderWrite.resolved_at.is_(None),
            )
            .limit(1)
        ):
            raise NativeVenueError(
                "Manual canary needs reconciliation of unresolved orders first"
            )
        return dict(row)

    async def _venue(self, binding_id, venue, symbol, row):
        public = self.public_factory(venue + "_testnet", session=self.session)
        network = network_for(venue + "_testnet")
        if public.network != network:
            raise NativeVenueError("Unexpected manual canary venue endpoints")
        accounts = NativeAccounts(
            public, account=row["account"], owner_wallet=row["owner"]
        )
        protocol = self.protocol_factory(
            network, self.session, policy=None, public=public
        )

        async def verify():
            await protocol.verify_delegation(row, int(self.clock()))

        evidence = NativeOrderEvidence(NativePerpAdapter(accounts), verifier=verify)
        market = (await public.catalog()).resolve(symbol)
        price = await public.get_mark_price_exact(market.symbol)
        observation = VerifiedMark(network, market, price, int(self.clock() * 1000))
        return (row, evidence, observation)

    async def inspect(
        self, risex_binding, decibel_binding, *, symbol, buy_risex, size, slippage, cap
    ):
        if not canary_readiness_enabled(self.env) or risex_binding == decibel_binding:
            raise NativeVenueError("Isolated manual testnet preflight is not enabled")
        pairs = ((risex_binding, "risex"), (decibel_binding, "decibel"))
        # AsyncSession is never used concurrently across the two legs.
        before = [await self._inventory(bid, venue) for bid, venue in pairs]
        rows, readers, marks = zip(
            *await asyncio.gather(
                *(
                    self._venue(bid, venue, symbol, row)
                    for (bid, venue), row in zip(pairs, before)
                )
            )
        )
        plan = await prepare_manual_canary(
            marks,
            readers,
            expected_scopes=tuple(row["account_scope"] for row in rows),
            durable_ids=(uuid4().hex, uuid4().hex),
            buy_first=buy_risex,
            target_size=size,
            slippage_bps=slippage,
            max_reference_notional_usdc=cap,
            clock_ms=lambda: int(self.clock() * 1000),
            env=self.env,
        )
        # Reserve enough remaining notional for entry and one protective
        # attempt. This is a readiness check, not a JWT scope or a live budget guarantee.
        allowance = await self.operator.current_for_canary(
            risex_binding, plan.reference_notionals_usdc[0] * 2
        )
        after = [await self._inventory(bid, venue) for bid, venue in pairs]
        if before != after or int(self.clock() * 1000) - plan.checked_at_ms > 3000:
            raise NativeVenueError(
                "Manual canary state changed during preflight; read it again"
            )
        return {
            "status": "preflight_only",
            "live_trading": False,
            "orders_submitted": False,
            "rewards_enabled": False,
            "operator_expires_at": allowance.expires_at,
            "checked_at_ms": plan.checked_at_ms,
            "legs": [
                {
                    "venue": leg.mark.network.venue,
                    "network": "testnet",
                    "symbol": leg.mark.market.pair,
                    "worker": row["worker"],
                    "generation": row["generation"],
                    "preview_client_id": leg.client_id,
                    "side": "BUY" if leg.buy else "SELL",
                    "tif": "IOC",
                    "quantity": amount_string(leg.quantity),
                    "limit_price": amount_string(leg.bound),
                    "reference_notional_usdc": amount_string(notional),
                }
                for leg, notional, row in zip(
                    plan.legs, plan.reference_notionals_usdc, rows
                )
            ],
            "manual_checks": [
                "verify available test collateral on both venues",
                "re-read final marks and ownership immediately before human-approved writes",
                "persist both exact IDs and fence generations in the ownership journal before any write",
                "verify scope-specific reduce-only protection and on-call operator",
            ],
        }
