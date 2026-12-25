"""Reconcile exact scoped native entry fills before resizing protection."""

from dataclasses import dataclass
from decimal import Decimal

from .catalog import NativeVenueError, decimal, positive


RESTING = frozenset({"NEW", "PENDING", "PARTIALLY_FILLED"})
TERMINAL = frozenset({"FILLED", "CANCELED", "EXPIRED", "REJECTED"})


@dataclass(frozen=True)
class EntryChange:
    reference: str
    status: str
    cumulative: Decimal
    notional: Decimal
    delta: Decimal
    delta_price: Decimal
    client_ref: str


@dataclass(frozen=True)
class EntryReconciliation:
    size: Decimal
    average: Decimal
    changes: tuple[EntryChange, ...]


async def recover_entries(executor, *, symbol, long, size, average, orders, journal):
    """Accept only changed, exact order executions and a matching signed position.

    Missing, lagging or partial read-model data is not proof of cancellation.
    An update can account for several simultaneous fills in the same position.
    """
    size, average = positive(size), positive(average)
    side = "BUY" if long else "SELL"
    expected_sign = 1 if long else -1
    changes = []
    seen = set()
    for order in orders:
        if order.get("status") not in RESTING:
            continue
        ref = str(order.get("order_id") or "")
        if not ref or ref in seen:
            raise NativeVenueError("Native ladder has missing or conflicting order IDs")
        seen.add(ref)
        event = await executor.fetch_order_event(symbol, ref)
        if event is None:
            continue
        row = event["o"]
        status = row["X"]
        kind = order.get("kind", "LIMIT")
        if (
            row["s"] != symbol
            or str(row["i"]) != ref
            or row["S"] != side
            or row["R"] is not False
            or status not in RESTING | TERMINAL
            or row["o"]
            not in ({"MARKET", "LIMIT", "IOC"} if kind == "IOC" else {"LIMIT"})
            or positive(row["q"]) != positive(order["quantity"])
            or (
                kind == "LIMIT"
                and positive(row["p"]) != positive(order["target_price"])
            )
        ):
            raise NativeVenueError(
                "Native ladder order does not match tracked entry terms"
            )
        cumulative = decimal(row["z"])
        previous = journal.get(ref)
        prior_qty = decimal(previous["quantity"]) if previous else Decimal(0)
        prior_notional = decimal(previous["value"]) if previous else Decimal(0)
        if not 0 <= cumulative <= positive(row["q"]):
            raise NativeVenueError("Native ladder fill exceeds its order size")
        if status == "FILLED" and cumulative != positive(row["q"]):
            raise NativeVenueError(
                "Native ladder filled status disagrees with quantity"
            )
        if previous and previous["final"]:
            # A terminal order must never apply any more volume.
            if cumulative > prior_qty:
                raise NativeVenueError(
                    "Native terminal entry changed after reconciliation"
                )
            continue
        if cumulative < prior_qty:
            if status in TERMINAL:
                raise NativeVenueError(
                    "Native terminal entry is below the recorded fill"
                )
            continue  # Lagging open read, not a canceled/closed order.
        if cumulative == prior_qty and status not in TERMINAL:
            continue
        notional = cumulative * positive(row["ap"]) if cumulative else Decimal(0)
        delta = cumulative - prior_qty
        if (delta and notional <= prior_notional) or (
            not delta and notional != prior_notional
        ):
            raise NativeVenueError("Native entry cumulative fill value disagrees")
        changes.append(
            EntryChange(
                ref,
                status,
                cumulative,
                notional,
                delta,
                (notional - prior_notional) / delta if delta else Decimal(0),
                str(order.get("client_order_id") or row.get("c") or ""),
            )
        )
    if not changes:
        return None
    total = size + sum(change.delta for change in changes)
    projected_entry = (
        average * size + sum(change.delta * change.delta_price for change in changes)
    ) / total
    positions = [
        row
        for row in await executor.get_open_positions()
        if row["symbol"] == symbol and decimal(row["positionAmt"])
    ]
    if (
        len(positions) != 1
        or positions[0]["positionSide"] != "BOTH"
        or decimal(positions[0]["positionAmt"]) != total * expected_sign
    ):
        return None  # Not yet the same view; leave journal and protection unchanged.
    signed_average = positive(positions[0]["entryPrice"])
    tick = positive(await executor.get_tick_size(symbol))
    if abs(signed_average - projected_entry) > tick:
        return None  # Additional exposure/entry activity is not ours to adopt.
    return EntryReconciliation(total, signed_average, tuple(changes))
