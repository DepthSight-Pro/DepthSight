"""Read-only native exposure and managed close evidence."""

from dataclasses import dataclass
from decimal import Decimal

from .catalog import NativeVenueError, decimal


TERMINAL = frozenset({"FILLED", "CANCELED", "EXPIRED", "REJECTED"})


def native_resting_tp_terms(ack, *, symbol, client_id, side, price, quantity):
    """Prove that the ack carries the intended native tick and lot values."""
    if (
        not isinstance(ack, dict)
        or not ack.get("orderId")
        or ack.get("symbol") != symbol
        or ack.get("clientOrderId") != client_id
        or ack.get("side") != side
        or ack.get("type") != "LIMIT"
        or ack.get("reduceOnly") is not True
        or ack.get("quoteAsset") != "USDC"
        or ack.get("status") not in {"NEW", "PARTIALLY_FILLED", "FILLED"}
        or decimal(ack.get("origQty")) != quantity
        or decimal(ack.get("price")) != price
        or quantity <= 0
        or price <= 0
    ):
        raise NativeVenueError(
            "Native limit TP terms did not match the exchange acknowledgement"
        )
    return {"native_orig_quantity": str(quantity), "native_limit_price": str(price)}


def matching_order(event, symbol, ref, side, *, reduce_only):
    if not event:
        return None
    row = event["o"]
    if (
        row["s"] != symbol
        or str(row["i"]) != str(ref)
        or row["S"] != side
        or row["R"] is not reduce_only
    ):
        raise NativeVenueError("Native order does not match the managed exposure")
    return row


@dataclass(frozen=True)
class NativeCloseProof:
    reference: str
    reason: str
    quantity: Decimal
    price: Decimal
    fee: Decimal
    asset: str | None
    client_ref: str | None = None


async def inspect_exposure(evidence, expected_scope, symbol):
    """Distinguish an exact scoped read from unknown/read-model transition."""
    if not expected_scope or await evidence.account_scope() != expected_scope:
        raise NativeVenueError("Native account scope changed during reconciliation")
    first = await evidence.obligations()
    second = await evidence.obligations()
    if first != second:
        raise NativeVenueError("Native account snapshots disagree")
    positions, orders = second
    return positions.get(symbol), {
        key: row for key, row in orders.items() if key[0] == symbol
    }


async def prove_close(executor, *, symbol, long, residual, candidates):
    """Reconstruct one exactly linked terminal close; never infer it from absence."""
    from bot_module.trading_ownership import confirmed_exit_fill

    pending_proofs = []
    closing_side = "SELL" if long else "BUY"
    for ref, reason, previous in candidates:
        row = matching_order(
            await executor.fetch_order_event(symbol, ref),
            symbol,
            ref,
            closing_side,
            reduce_only=True,
        )
        if not row or row["X"] not in TERMINAL:
            continue
        cumulative = decimal(row["z"])
        applied = decimal(previous["quantity"]) if previous else Decimal(0)
        if cumulative - applied != residual or residual <= 0:
            continue
        fills = await executor.managed_exit_trades(symbol, ref)
        _, _, new_value, _, new_fee, asset = confirmed_exit_fill(
            previous, cumulative, closing_side, fills
        )
        pending_proofs.append(
            NativeCloseProof(
                ref,
                reason,
                residual,
                new_value / residual,
                new_fee,
                asset,
                str(row["c"]) if row.get("c") is not None else None,
            )
        )
    if len(pending_proofs) == 1:
        return pending_proofs[0]
    return None


def native_signal_price(event, venue, sandbox):
    """Pick the same venue/network event price, never a symbol-wide fallback."""
    expected = f"{venue}_testnet" if sandbox else venue
    if (
        venue not in {"risex", "decibel"}
        or event.get("exchange_id") != expected
        or event.get("type") not in {"CANDLE_CLOSE", "TICK"}
    ):
        return None
    try:
        price = decimal(event.get("price"))
    except (TypeError, ValueError, ArithmeticError):
        return None
    return price if price > 0 else None
