"""Internal one-shot supervised testnet IOC pair; not a bot or public endpoint."""

from __future__ import annotations

from decimal import Decimal
import re
from typing import Protocol

from .adapter import NativePerpAdapter
from .catalog import NativeVenueError, decimal, integer, positive
from .execution import IndeterminateOrder
from .hedge_contract import compare_terminal_fills, shared_lot
from .manual_canary import ManualCanaryPlan, _EXPECTED_NETWORKS, _verify_environment
from .order_evidence import NativeOrderEvidence


class ManualExecutionJournal(Protocol):
    """Trusted durable coordinator, not a browser argument.

    claim compares the exact stored, operator-approved plan and expiry, consumes
    one-time approval atomically, and fences both accounts from other canaries.
    Every transition is a durable compare-and-set for that same attempt and both
    fences. False/non-True or any error denies further wire calls. A consumed
    attempt can never be resumed for writes; SENDING means reconcile only.
    """

    async def claim(
        self, plan_id: str, plan: ManualCanaryPlan, deadline_ms: int
    ) -> bool: ...

    async def transition(self, plan_id: str, expected: str, state: str) -> bool: ...


async def execute_supervised_testnet_pair(
    plan_id: str,
    plan: ManualCanaryPlan,
    executors,
    journal: ManualExecutionJournal,
    *,
    deadline_ms: int,
    clock_ms,
    env,
    verify_before_write=None,
):
    """Run an already approved bounded testnet pair using existing fenced owners.

    No activation, signing-key setup, retries, compensation or cleanup.
    This function is internal until a persistent coordinator supplies genuine
    one-shot approval and exclusive isolated account admission. An IOC receipt
    is not a guarantee of flat positions or of subsequent safe deactivation.
    """
    _verify_environment(env)
    if env.get("DEPTH_NATIVE_MANUAL_CANARY_EXECUTION") != "supervised-testnet-only":
        raise NativeVenueError("Supervised native testnet execution is disabled")

    from bot_module.trading_ownership import OwnedExecutor

    if (
        not isinstance(plan_id, str)
        or not re.fullmatch(r"[0-9a-f]{32}", plan_id)
        or not isinstance(plan, ManualCanaryPlan)
        or len(plan.legs) != 2
        or len(executors) != 2
        or len(plan.reference_notionals_usdc) != 2
    ):
        raise NativeVenueError("Exact approved native canary plan required")

    a, b = plan.legs
    if (
        {leg.mark.network for leg in (a, b)} != _EXPECTED_NETWORKS
        or a.mark.market.base != b.mark.market.base
        or type(a.buy) is not bool
        or type(b.buy) is not bool
        or a.buy == b.buy
        or not all(
            isinstance(leg.client_id, str)
            and re.fullmatch(r"[0-9a-f]{32}", leg.client_id)
            for leg in (a, b)
        )
        or len({a.client_id, b.client_id, plan_id}) != 3
        or positive(a.quantity) != positive(b.quantity)
        or a.quantity % shared_lot(a.mark.market.lot, b.mark.market.lot)
    ):
        raise NativeVenueError(
            "Native canary plan does not have two exact isolated peers"
        )
    for leg, notional, executor in zip(
        plan.legs, plan.reference_notionals_usdc, executors
    ):
        market = leg.mark.market
        planned = positive(notional)
        if (
            market.quote != "USDC"
            or not market.active
            or market.size_lots(leg.quantity) * market.lot != leg.quantity
            or market.price_ticks(positive(leg.bound), buy=leg.buy) * market.tick
            != leg.bound
            or planned != leg.quantity * max(positive(leg.mark.price), leg.bound)
            or planned > 100
        ):
            raise NativeVenueError(
                "Invalid native canary order bounds or reference notional"
            )
        if (
            type(executor) is not OwnedExecutor
            or type(executor.executor) is not NativePerpAdapter
            or type(executor.evidence) is not NativeOrderEvidence
            or executor.evidence.executor is not executor.executor
            or executor.evidence.network != leg.mark.network
            or executor.owner.account_scope != leg.owner_scope
        ):
            raise NativeVenueError(
                "Native canary requires the actual scoped managed executor"
            )
    if executors[0].owner.key_id == executors[1].owner.key_id:
        raise NativeVenueError("Native canary must not share a key across venues")

    checked = integer(plan.checked_at_ms, 1, 2**53 - 1)
    deadline = integer(deadline_ms, checked + 1, min(checked + 60_000, 2**53 - 1))

    def check_time():
        observed = integer(clock_ms(), 1, 2**53 - 1)
        if not checked <= observed < deadline:
            raise NativeVenueError("Supervised native canary expired")
        return observed

    async def change(expected, state):
        check_time()
        if await journal.transition(plan_id, expected, state) is not True:
            raise NativeVenueError(
                "Native canary journal fence or state no longer matches"
            )

    async def review(index, *, filled_first=False):
        leg, executor = plan.legs[index], executors[index]
        evidence = executor.evidence
        if await evidence.account_scope() != leg.owner_scope:
            raise NativeVenueError("Native canary account ownership changed")
        positions, orders = await evidence.obligations()
        if (
            not isinstance(positions, dict)
            or not isinstance(orders, dict)
            or orders
            or (positions and not filled_first)
        ):
            raise NativeVenueError(
                "The isolated canary account has unexpected obligations"
            )
        if filled_first:
            key = leg.mark.market.symbol
            if set(positions) != {key} or decimal(positions[key][0]) != (
                leg.quantity if leg.buy else -leg.quantity
            ):
                raise NativeVenueError(
                    "First leg position does not agree with its full terminal fill"
                )
        else:
            if await executor.entry_available(leg.client_id) is not True:
                raise NativeVenueError(
                    "Native canary owner fence or durable client ID not available"
                )

    async def send(index, expected, sending):
        leg, executor = plan.legs[index], executors[index]
        market = leg.mark.market
        await review(index)
        if verify_before_write is not None:
            await verify_before_write(index, leg)
        await change(expected, sending)
        # Read exact current catalog and mark immediately before the reserved
        # write. Do not reprice, resize, switch market, or trade a stale cap.
        public = executor.evidence.accounts.public
        if (await public.catalog()).resolve(market.symbol) != market:
            raise NativeVenueError("The native canary market changed")
        started = check_time()
        mark = positive(await public.get_mark_price_exact(market.symbol))
        if (
            check_time() - started > 3000
            or (leg.buy and leg.bound < mark or not leg.buy and leg.bound > mark)
            or abs(leg.bound - mark) > mark * Decimal(".01")
            or leg.quantity * max(mark, leg.bound)
            > plan.reference_notionals_usdc[index]
        ):
            raise NativeVenueError(
                "A current mark no longer fits the approved native IOC bounds"
            )
        await executor.place_order(
            market.symbol,
            "BUY" if leg.buy else "SELL",
            "LIMIT",
            timeInForce="IOC",
            quantity=leg.quantity,
            price=leg.bound,
            newClientOrderId=leg.client_id,
            reduceOnly=False,
        )
        row = await executor.evidence.terminal_hedge_order(market.symbol, leg.client_id)
        if (
            not row
            or row.get("marketId") != market.native_id
            or decimal(row.get("price")) != leg.bound
        ):
            raise IndeterminateOrder(
                "Native canary terminal receipt does not match the approved market and bound"
            )
        return row

    # Allow a human to read the immutable 60-second plan; each handoff
    # still independently requires a sub-3-second quote immediately before
    # its single bounded write.
    check_time()
    if await journal.claim(plan_id, plan, deadline) is not True:
        raise NativeVenueError(
            "Native canary plan not durably approved or already consumed"
        )
    # Both accounts must still be flat before any write.
    await review(1)
    first = await send(0, "CLAIMED", "FIRST_SENDING")
    leg = plan.legs[0]
    if (
        first.get("clientOrderId") != leg.client_id
        or first.get("symbol") != leg.mark.market.symbol
        or first.get("side") != ("BUY" if leg.buy else "SELL")
        or first.get("quoteAsset") != "USDC"
        or first.get("reduceOnly") is not False
        or not first.get("orderId")
        or decimal(first.get("origQty")) != leg.quantity
    ):
        raise IndeterminateOrder(
            "First canary terminal identity is uncertain; second denied"
        )
    amount = decimal(first.get("executedQty"))
    status = first.get("status")
    if status in {"CANCELED", "EXPIRED", "REJECTED"} and 0 <= amount < leg.quantity:
        await change("FIRST_SENDING", "FIRST_STOPPED")
        raise IndeterminateOrder(
            "First canary leg is not exactly filled; second denied"
        )
    if status != "FILLED" or amount != leg.quantity:
        raise IndeterminateOrder(
            "First canary fill evidence is uncertain; second denied"
        )
    avg = positive(first.get("avgPrice"))
    if (leg.buy and avg > leg.bound) or (not leg.buy and avg < leg.bound):
        raise IndeterminateOrder(
            "First canary fill violates the approved price; second denied"
        )
    await review(0, filled_first=True)
    await change("FIRST_SENDING", "FIRST_PROVEN")
    second = await send(1, "FIRST_PROVEN", "SECOND_SENDING")
    outcome = compare_terminal_fills(plan.legs, (first, second))
    await change("SECOND_SENDING", outcome.state)
    return outcome
