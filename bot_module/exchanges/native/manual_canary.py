"""Read-only preflight for a future, operator-supervised native testnet canary.

No signer, order writer, permissions grant, reward credit, or launch route is
introduced here. Use only with server-owned NativeOrderEvidence readers for
explicitly isolated testnet accounts; never expose this directly to clients.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from decimal import Decimal
import re

from .catalog import NativeVenueError, integer, network_for, positive
from .hedge_contract import HedgeLeg, preflight_pair, reconcile_native_testnet_pair

_MAX_REFERENCE_NOTIONAL_USDC = Decimal("100")
_GATE = {
    "ACTIVE_TRADING_ENVIRONMENT": "testnet",
    "DEPTH_NATIVE_TESTNET_RUNTIME": "verified-binding-only",
    "HUB_TRADING_OWNERSHIP": "native-testnet",
    "DEPTH_NATIVE_MANUAL_CANARY": "read-only-preflight",
}
_EXPECTED_NETWORKS = {network_for("risex_testnet"), network_for("decibel_testnet")}


def _verify_environment(env):
    if any(env.get(name) != value for name, value in _GATE.items()) or env.get(
        "DEPTH_NATIVE_BUILDER_FEE_CREDIT_ENABLED", ""
    ) not in ("", "0", "false"):
        raise NativeVenueError(
            "Manual canary requires an explicit isolated testnet preflight with rewards off"
        )


@dataclass(frozen=True)
class ManualCanaryPlan:
    """A snapshot for human review, not a credential or authorization.

    The cap bounds reference notional (max of the current mark and IOC limit).
    It is not a claim about proceeds on favorable sell execution.
    """

    legs: tuple[HedgeLeg, HedgeLeg]
    reference_notionals_usdc: tuple[Decimal, Decimal]
    checked_at_ms: int


async def prepare_manual_canary(
    marks,
    readers,
    *,
    expected_scopes,
    durable_ids,
    buy_first,
    target_size,
    slippage_bps,
    max_reference_notional_usdc,
    clock_ms,
    env,
):
    """Inspect a flat starting checkpoint and build two bounded testnet IOC intents.

    Callers supply durable IDs already assigned to this planned attempt and
    expected scopes from trusted owner inventory, not from browser JSON.
    A plan does not check order-specific spending budgets, journal restart
    state, venue funding, or operator staffing; those are separate gates.
    """
    _verify_environment(env)
    if (
        len(marks) != 2
        or len(readers) != 2
        or len(expected_scopes) != 2
        or {mark.network for mark in marks} != _EXPECTED_NETWORKS
        or any(reader.network != mark.network for mark, reader in zip(marks, readers))
    ):
        raise NativeVenueError(
            "Manual canary requires the pinned RISEx and Decibel testnet readers"
        )
    if (
        len(durable_ids) != 2
        or not all(
            isinstance(ref, str) and re.fullmatch(r"[0-9a-f]{32}", ref)
            for ref in durable_ids
        )
        or durable_ids[0] == durable_ids[1]
    ):
        raise NativeVenueError(
            "Manual canary requires two distinct preassigned 32-hex durable IDs"
        )
    for mark, scope in zip(marks, expected_scopes):
        prefix = f"{mark.network.venue}:testnet:"
        if not isinstance(scope, str) or not re.fullmatch(
            prefix + r"[0-9a-f]{48}", scope
        ):
            raise NativeVenueError(
                "Manual canary requires an inventoried native ownership scope"
            )
    cap = positive(max_reference_notional_usdc)
    if cap > _MAX_REFERENCE_NOTIONAL_USDC:
        raise NativeVenueError(
            "Manual canary reference cap cannot exceed 100 USDC per leg"
        )
    size = positive(target_size)

    async def inspect(reader, scope):
        if await reader.account_scope() != scope:
            raise NativeVenueError(
                "Manual canary reader is outside the inventoried owner scope"
            )
        positions, orders = await reader.obligations()
        # Use account-wide position AND order evidence, including protection.
        # Missing evidence (None, lists, etc.) does not count as a flat account.
        if (
            not isinstance(positions, dict)
            or not isinstance(orders, dict)
            or positions
            or orders
        ):
            raise NativeVenueError(
                "Manual canary requires flat accounts and no outstanding orders"
            )

    await asyncio.gather(
        *(inspect(reader, scope) for reader, scope in zip(readers, expected_scopes))
    )
    now = integer(clock_ms(), 1, 2**53 - 1)
    legs = preflight_pair(
        *marks,
        now_ms=now,
        buy_a=buy_first,
        target_size=size,
        slippage_bps=slippage_bps,
        scopes=expected_scopes,
        durable_ids=durable_ids,
    )
    if any(leg.quantity != size for leg in legs):
        raise NativeVenueError(
            "Manual canary size must already align with the common lot"
        )
    refs = tuple(leg.quantity * max(leg.mark.price, leg.bound) for leg in legs)
    if any(notional > cap for notional in refs):
        raise NativeVenueError(
            "Manual canary exceeds the operator's reference-notional cap"
        )
    return ManualCanaryPlan(legs, refs, now)


async def inspect_manual_canary_outcome(plan: ManualCanaryPlan, readers, *, env):
    """Read the exact original IOC outcomes, never submit, retry, or flatten.

    Reuse only the original handoff and durable IDs. Terminal fills do not
    prove that accounts are currently flat; an operator must independently
    re-check obligations before deactivation, cleanup or a new attempt.
    """
    _verify_environment(env)
    if (
        not isinstance(plan, ManualCanaryPlan)
        or {leg.mark.network for leg in plan.legs} != _EXPECTED_NETWORKS
    ):
        raise NativeVenueError(
            "Manual canary outcome requires the original isolated testnet plan"
        )
    return await reconcile_native_testnet_pair(plan.legs, readers)
