"""Native venue readiness and fill matching for the existing two-leg hedge.

This module makes no order writes or position changes. The current AWS/Redis
hedge coordinator remains responsible for ordering, durable delivery and
account ownership. Unknown evidence never becomes a new order.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from decimal import Decimal
from math import lcm

from .catalog import Market, Network, NativeVenueError, decimal, integer, positive
from .execution import IndeterminateOrder, Intent


@dataclass(frozen=True)
class VerifiedMark:
    network: Network
    market: Market
    price: Decimal
    observed_at_ms: int


@dataclass(frozen=True)
class HedgeLeg:
    mark: VerifiedMark
    owner_scope: str
    buy: bool
    quantity: Decimal
    bound: Decimal
    client_id: str

    def order(self) -> Intent:
        return Intent(
            self.mark.market, self.client_id, self.buy, self.quantity, self.bound, "IOC"
        )


def shared_lot(left, right):
    a, b = positive(left), positive(right)
    decimals = max(0, -a.as_tuple().exponent, -b.as_tuple().exponent)
    if decimals > 30:
        raise NativeVenueError("Unsupported native lot precision")
    return Decimal(lcm(int(a.scaleb(decimals)), int(b.scaleb(decimals)))).scaleb(
        -decimals
    )


def checked_mark(mark, now):
    if not 0 <= now - mark.observed_at_ms <= 3000:
        raise NativeVenueError("Native hedge needs current marks on both venues")
    if mark.market.quote != "USDC" or not mark.market.active:
        raise NativeVenueError("Native hedge requires open USDC perpetual markets")
    return positive(mark.price)


def native_ioc_bound(market, price, *, buy, slippage_bps, testnet=False):
    cap = integer(slippage_bps, 1, 500 if testnet is True else 100)
    price = positive(price)
    if type(buy) is not bool:
        raise NativeVenueError("Native IOC requires a valid direction")
    raw = price * (1 + (Decimal(cap).scaleb(-4) if buy else -Decimal(cap).scaleb(-4)))
    bound = market.price_ticks(raw, buy=buy) * market.tick
    if bound <= 0 or (buy and bound < price) or (not buy and bound > price):
        raise NativeVenueError(
            "Tick granularity does not permit an executable bounded IOC"
        )
    return bound


def preflight_pair(
    a, b, *, now_ms, buy_a, target_size, slippage_bps, scopes, durable_ids
):
    if {a.network.venue, b.network.venue} != {
        "risex",
        "decibel",
    } or a.network.name != b.network.name:
        raise NativeVenueError("Mixed testnet/mainnet or non-native hedge pair denied")
    if a.market.base != b.market.base or type(buy_a) is not bool:
        raise NativeVenueError(
            "Hedge legs must carry opposite directions on the same economic underlying"
        )
    if (
        len(scopes) != 2
        or not all(scopes)
        or scopes[0] == scopes[1]
        or len(durable_ids) != 2
        or not all(durable_ids)
    ):
        raise NativeVenueError(
            "Hedge needs distinct active ownership scopes and durable leg identities"
        )
    # The worker fence must be tied to the exact venue and network. Caller
    # provides scopes from TradingOwnership, never directly from client JSON.
    for mark, scope in zip((a, b), scopes):
        if not scope.startswith(f"{mark.network.venue}:{mark.network.name}:"):
            raise NativeVenueError(
                "Trading owner does not match the leg venue or network"
            )
    prices = tuple(checked_mark(m, now_ms) for m in (a, b))
    step = shared_lot(a.market.lot, b.market.lot)
    size = (positive(target_size) // step) * step
    if size < max(a.market.minimum, b.market.minimum) or not size:
        raise NativeVenueError("Common lot would miss one leg's minimum")
    legs = []
    for mark, price, scope, buy, ref in zip(
        (a, b), prices, scopes, (buy_a, not buy_a), durable_ids
    ):
        bound = native_ioc_bound(mark.market, price, buy=buy, slippage_bps=slippage_bps)
        legs.append(HedgeLeg(mark, scope, buy, size, bound, ref))
    return tuple(legs)


@dataclass(frozen=True)
class HedgeMatch:
    state: str
    net_base: Decimal
    matched_size: Decimal


def compare_terminal_fills(legs, callbacks):
    if len(legs) != 2 or len(callbacks) != 2:
        raise NativeVenueError("Hedge reconciliation needs exactly two legs")
    sizes = []
    for leg, row in zip(legs, callbacks):
        if (
            not row
            or row.get("status") not in {"CANCELED", "EXPIRED", "REJECTED", "FILLED"}
            or row.get("clientOrderId") != leg.client_id
            or row.get("symbol") != leg.mark.market.symbol
            or row.get("side") != ("BUY" if leg.buy else "SELL")
            or row.get("quoteAsset") != "USDC"
            or row.get("reduceOnly") is not False
            or not row.get("orderId")
        ):
            raise NativeVenueError(
                "Hedge leg state cannot be determined; journal must finish recovery first"
            )
        amount = decimal(row["executedQty"])
        if not 0 <= amount <= leg.quantity or decimal(row["origQty"]) != leg.quantity:
            raise NativeVenueError(
                "Hedge fill quantities disagree with the bounded IOC"
            )
        if row["status"] == "FILLED" and amount != leg.quantity:
            raise NativeVenueError("Venue reported a partial full fill")
        if amount:
            average = positive(row["avgPrice"])
            if leg.buy and average > leg.bound or not leg.buy and average < leg.bound:
                raise NativeVenueError("Hedge leg price exceeds the explicit limit")
        sizes.append(amount)
    signed = sum(size if leg.buy else -size for size, leg in zip(sizes, legs))
    state = "UNBALANCED" if signed else "MATCHED" if sizes[0] > 0 else "FLAT"
    return HedgeMatch(state, signed, min(sizes))


async def reconcile_native_testnet_pair(legs, evidence):
    """Read-only restart reconciliation; never auto-retry or place a sibling.

    Use this with the two saved bounded intents and their durable client IDs.
    A known imbalance isn't proof of the venue's present position and doesn't
    authorize a close; the controller still owns recovery and risk decisions.
    """
    if (
        len(legs) != 2
        or len(evidence) != 2
        or {leg.mark.network.venue for leg in legs} != {"risex", "decibel"}
        or any(leg.mark.network.name != "testnet" for leg in legs)
        or legs[0].mark.market.base != legs[1].mark.market.base
        or legs[0].buy is legs[1].buy
        or legs[0].quantity != legs[1].quantity
    ):
        raise NativeVenueError(
            "Native reconciliation needs the isolated original testnet pair"
        )
    for leg, reader in zip(legs, evidence):
        if (
            reader.network != leg.mark.network
            or await reader.account_scope() != leg.owner_scope
        ):
            raise NativeVenueError(
                "Native reconciliation crossed the saved owner scope"
            )
    rows = await asyncio.gather(
        *(
            reader.terminal_hedge_order(leg.mark.market.symbol, leg.client_id)
            for leg, reader in zip(legs, evidence)
        )
    )
    for leg, row in zip(legs, rows):
        if (
            row.get("marketId") != leg.mark.market.native_id
            or decimal(row["price"]) != leg.bound
        ):
            raise IndeterminateOrder(
                "Native IOC history does not match the signed market and price bound"
            )
    return compare_terminal_fills(legs, rows)


def native_hedge_pair(
    exchange_a,
    exchange_b,
    *,
    size_mode,
    live,
    allow_live_testnet=False,
    allow_live_mainnet=False,
):
    """Join the existing mirror launch with explicit provider admission."""

    def venue(name):
        return str(name or "").lower().strip()

    a, b = venue(exchange_a), venue(exchange_b)
    if not {a.removesuffix("_testnet"), b.removesuffix("_testnet")} & {
        "risex",
        "decibel",
    }:
        return False
    pair = {a, b}
    mainnet = pair == {"risex", "decibel"}
    if not mainnet and pair != {"risex_testnet", "decibel_testnet"}:
        raise NativeVenueError(
            "Native hedge needs RISEx and Decibel peers on the same network"
        )
    if str(size_mode).upper() != "SYNC_STEP":
        raise NativeVenueError(
            "Native preview hedge requires SYNC_STEP with a common exact lot"
        )
    if mainnet and live and not allow_live_mainnet:
        raise NativeVenueError(
            "RISEx and Decibel Mainnet hedge execution is disabled on this Hub"
        )
    if not mainnet and live and not allow_live_testnet:
        raise NativeVenueError(
            "RISEx and Decibel Testnet hedge execution is disabled on this Hub"
        )
    return True


async def native_hedge_lot_specs(provider, symbols):
    """Use the provider's exact metadata and native mark; no CCXT fallback."""
    catalog = await provider.catalog()
    specs = {}
    for value in symbols:
        raw = (value or "").strip().upper()
        market = catalog.resolve(raw)
        if market.quote != "USDC" or not market.active:
            raise NativeVenueError("Native hedge needs actively traded USDC perpetuals")
        specs[raw] = {
            "step": str(market.lot),
            "min_qty": str(market.minimum),
            "price": str(positive(await provider.get_mark_price_exact(market.symbol))),
        }
    return specs
