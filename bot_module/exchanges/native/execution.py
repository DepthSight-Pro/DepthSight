"""Guarded, injectable submission plumbing for native perpetuals.

This does not opt either venue into the main app trading factory. A process
must supply the existing durable ownership/recovery journal and authoritative
authorization lookups before allowing actual submission.
"""

from __future__ import annotations

import base64
import logging
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Awaitable, Callable, Protocol

from eth_account import Account
from eth_account.messages import encode_typed_data

from .catalog import (
    positive,
    Market,
    NativeVenueError,
    Network,
    amount_string,
    aptos_address,
    decimal,
    integer,
)
from .signing import (
    checked_fee,
    fee_units,
    minimum_native_fee_units,
    decibel_perp_order,
    evm_address,
    risex_client_id,
    risex_order_hash,
    risex_permit,
)


class IndeterminateOrder(NativeVenueError):
    """Do not replay: the journal entry must be reconciled first."""


@dataclass(frozen=True)
class Intent:
    market: Market
    durable_id: str
    buy: bool
    quantity: Decimal
    price_bound: Decimal
    tif: str
    reduce_only: bool = False
    native_gas_future_operations: int | None = None


@dataclass(frozen=True)
class FeeAuthorization:
    # Created only by an independent authorization reader, not client JSON.
    network: Network
    account: str
    builder: str
    approved_units: int
    observed_at: int
    expires_at: int | None = None


@dataclass(frozen=True)
class RequestScope:
    network: Network
    account: str
    delegate: str
    allow_submit: bool = False
    owner_wallet: str | None = None


class IntentJournal(Protocol):
    async def reserve_once(
        self, key: tuple[str, ...], fingerprint: tuple[Any, ...]
    ) -> None: ...
    async def record_confirmation(self, key: tuple[str, ...], report: dict) -> None: ...


def _canonical(scope: RequestScope, address: str) -> str:
    return (
        evm_address(address)
        if scope.network.venue == "risex"
        else aptos_address(address)
    )


def fee_for_order(
    scope: RequestScope,
    fee: FeeAuthorization | None,
    *,
    now: int,
    requested_bps: Any,
    expected_builder: str,
    ceiling: int,
) -> int:
    if decimal(requested_bps) == 0:
        return 0
    if not fee or fee.network != scope.network:
        raise NativeVenueError("No current builder approval for this venue network")
    expected = (
        str(integer(expected_builder, 1, 65535))
        if scope.network.venue == "risex"
        else aptos_address(expected_builder)
    )
    actual = (
        str(integer(fee.builder, 1, 65535))
        if scope.network.venue == "risex"
        else aptos_address(fee.builder)
    )
    if (
        _canonical(scope, fee.account) != _canonical(scope, scope.account)
        or actual != expected
    ):
        raise NativeVenueError("Builder approval identity mismatch")
    if not now - 45 <= fee.observed_at <= now or (
        fee.expires_at is not None and now >= fee.expires_at
    ):
        raise NativeVenueError("Builder approval is expired or stale")
    return checked_fee(
        requested_bps, approved_units=fee.approved_units, maximum_units=ceiling
    )


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BuilderOrderRoute:
    """Fee routing for this signed intent; never a proof of execution or revenue."""

    requested_units: int
    submitted_units: int
    authorization: FeeAuthorization | None
    status: str

    @property
    def bps(self):
        return Decimal(self.submitted_units).scaleb(-2)

    def annotate(self, report):
        if not self.requested_units:
            return report
        return {
            **report,
            "nativeBuilderFeeRequestedUnits": self.requested_units,
            "nativeBuilderFeeSubmittedUnits": self.submitted_units,
            "nativeBuilderFeeRouting": self.status,
        }


async def route_builder_fee(
    scope: RequestScope,
    *,
    requested_bps,
    expected_builder,
    ceiling,
    now,
    read_approval,
    protection=False,
    reduce_only=False,
    supported=True,
):
    """Resolve optional monetization *before* any order signing/reservation.

    Opening orders require a fresh scoped approval. Loss of fee consent or
    of the fee reader must never prevent an already-authorized risk-reducing
    order from being sent without a fee. Never retry a write after a wire
    failure. Delegation, identity, risk, ownership and position checks remain
    separate hard gates.
    """
    from .ownership_bridge import NativeWriteNotSent

    requested = fee_units(requested_bps, maximum_units=ceiling)
    _require_risk_fee(scope, requested, reduction=protection or reduce_only)
    if not requested:
        return BuilderOrderRoute(0, 0, None, "not_selected")
    if not supported:
        if not protection:
            raise NativeWriteNotSent("Builder fee is not supported for this order kind")
        return BuilderOrderRoute(requested, 0, None, "unsupported_conditional")
    try:
        fee = await read_approval() if read_approval is not None else None
        submitted = fee_for_order(
            scope,
            fee,
            now=int(now()),
            requested_bps=requested_bps,
            expected_builder=expected_builder,
            ceiling=ceiling,
        )
    except Exception as exc:
        # A fee-only read outage isn't an account or order-state outage.
        # Do not start an ownership reconciliation for a known-unsent order.
        logger.warning(
            "Native builder fee unavailable venue=%s network=%s reduction=%s (%s)",
            scope.network.venue,
            scope.network.name,
            protection or reduce_only,
            type(exc).__name__,
        )
        if not (protection or reduce_only):
            raise NativeWriteNotSent(
                "Current scoped builder fee approval is unavailable; new exposure not submitted"
            ) from None
        return BuilderOrderRoute(requested, 0, None, "fee_unavailable_reduction")
    return BuilderOrderRoute(requested, submitted, fee, "approval_verified_intent")


def _require_risk_fee(scope, units, *, reduction):
    if not reduction and units < minimum_native_fee_units(scope.network):
        from .ownership_bridge import NativeWriteNotSent

        raise NativeWriteNotSent(
            "Mainnet new exposure requires a verified builder fee of at least 0.01%; reconnect with approval"
        )


def _gate(scope: RequestScope, intent: Intent):
    if not scope.allow_submit:
        raise NativeVenueError("Native perpetual writes are disabled")
    owner = scope.owner_wallet
    if scope.network.venue == "decibel" and not owner:
        raise NativeVenueError("Verified Aptos subaccount owner is required")
    if _canonical(scope, owner or scope.account) == _canonical(scope, scope.delegate):
        raise NativeVenueError(
            "Primary wallet keys must not be used for unattended signing"
        )
    if type(intent.buy) is not bool or type(intent.reduce_only) is not bool:
        raise NativeVenueError("Order flags must be boolean")
    if not intent.market.active and not (
        intent.reduce_only
        and intent.market.mode
        in {"REDUCEONLY", "REDUCE_ONLY", "CLOSEONLY", "CLOSE_ONLY"}
    ):
        raise NativeVenueError("Market does not permit this order")
    if not intent.durable_id:
        raise NativeVenueError("Missing durable client order identity")


def _identity(scope: RequestScope, intent: Intent) -> tuple[str, ...]:
    return (
        scope.network.venue,
        scope.network.name,
        str(scope.network.chain_id),
        _canonical(scope, scope.account),
        intent.durable_id,
    )


def _report(intent: Intent, order_id, *, status, requested, filled, price, tx_hash):
    if not order_id:
        raise IndeterminateOrder("Order acknowledgement has no order identifier")
    return {
        "orderId": str(order_id),
        "clientOrderId": intent.durable_id,
        "symbol": intent.market.symbol,
        "status": status,
        "side": "BUY" if intent.buy else "SELL",
        "type": "LIMIT",
        "reduceOnly": intent.reduce_only,
        "quoteAsset": intent.market.quote,
        "origQty": amount_string(requested),
        "executedQty": amount_string(filled),
        "price": amount_string(price),
        "txHash": tx_hash,
    }


async def submit_risex_limit(
    *,
    scope: RequestScope,
    intent: Intent,
    configured_builder_id: str,
    fee: FeeAuthorization | None,
    requested_bps: Any,
    delegated_key: bytes,
    domain: dict,
    router: str,
    nonce_anchor: int,
    nonce_bit: int,
    now: int,
    journal: IntentJournal,
    send_once: Callable[[str, dict], Awaitable[dict]],
):
    _gate(scope, intent)
    if scope.network.venue != "risex":
        raise NativeVenueError("RISEx order routed to the wrong venue")
    if intent.tif not in {"GTC", "IOC", "FOK", "POST_ONLY"}:
        raise NativeVenueError("Unsupported RISEx time-in-force")
    account = evm_address(scope.account)
    signer = Account.from_key(delegated_key)
    if evm_address(signer.address) != evm_address(scope.delegate):
        raise NativeVenueError(
            "Delegated RISEx signer does not match account configuration"
        )
    idx = intent.market.price_ticks(intent.price_bound, buy=intent.buy)
    qty = intent.market.size_lots(intent.quantity)
    fee_units = fee_for_order(
        scope,
        fee,
        now=now,
        requested_bps=requested_bps,
        expected_builder=configured_builder_id,
        ceiling=65535,
    )
    _require_risk_fee(scope, fee_units, reduction=intent.reduce_only)
    builder_id = int(configured_builder_id) if fee_units else 0
    cid = risex_client_id(":".join(_identity(scope, intent)[:-1]), intent.durable_id)
    fields = {
        "market_id": int(intent.market.native_id),
        "size_steps": qty,
        "price_ticks": idx,
        "side": 0 if intent.buy else 1,
        "order_type": 1,
        "post_only": intent.tif == "POST_ONLY",
        "reduce_only": intent.reduce_only,
        "stp_mode": 2,
        "builder_id": builder_id,
        "client_order_id": cid,
    }
    tif = {"GTC": 0, "POST_ONLY": 0, "FOK": 2, "IOC": 3}[intent.tif]
    h = risex_order_hash(**fields, tif=tif, builder_fee_units=fee_units)
    typed = risex_permit(
        scope.network,
        domain=domain,
        router=router,
        account=account,
        action_hash=h,
        nonce_anchor=nonce_anchor,
        nonce_bit=nonce_bit,
        expiry=now + 60,
        now=now,
    )
    signature = signer.sign_message(encode_typed_data(full_message=typed))
    payload = {
        **fields,
        "client_order_id": str(cid),
        "time_in_force": tif,
        "builder_fee_bps": fee_units,
        "permit": {
            "account": account,
            "signer": evm_address(signer.address),
            "nonce_anchor": str(nonce_anchor),
            "nonce_bitmap_index": nonce_bit,
            "deadline": now + 60,
            "signature": base64.b64encode(bytes(signature.signature)).decode(),
        },
    }
    key = _identity(scope, intent)
    await journal.reserve_once(
        key,
        (
            intent.market.native_id,
            idx,
            qty,
            fields["side"],
            tif,
            fields["post_only"],
            intent.reduce_only,
            builder_id,
            fee_units,
        ),
    )
    try:
        result = await send_once("/v1/orders/place", payload)
        row = result.get("data", result)
        sent_qty = qty * intent.market.lot
        amount_wad = row.get("filled_quantity")
        if tif in {2, 3} and amount_wad in (None, ""):
            raise IndeterminateOrder(
                "RISEx IOC/FOK acknowledgement lacks terminal fill evidence"
            )
        filled = (
            decimal(amount_wad).scaleb(-18)
            if amount_wad not in (None, "")
            else Decimal(0)
        )
        if not 0 <= filled <= sent_qty:
            raise IndeterminateOrder("Venue reported an inconsistent filled amount")
        # An IOC with partial fill is terminal, but never is a full execution.
        status = (
            "FILLED"
            if filled == sent_qty
            else "EXPIRED"
            if tif in {2, 3} and amount_wad not in (None, "")
            else "NEW"
        )
        report = _report(
            intent,
            row.get("order_id"),
            status=status,
            requested=sent_qty,
            filled=filled,
            price=idx * intent.market.tick,
            tx_hash=row.get("tx_hash"),
        )
        avg_wad = row.get("avg_filled_price")
        if filled:
            if avg_wad in (None, ""):
                raise IndeterminateOrder("Filled RISEx order has no execution average")
            average = positive(decimal(avg_wad).scaleb(-18))
            bound = idx * intent.market.tick
            if (intent.buy and average > bound) or (not intent.buy and average < bound):
                raise IndeterminateOrder("RISEx fill exceeds the signed price bound")
            report["avgPrice"] = amount_string(average)
    except IndeterminateOrder:
        raise
    except Exception as exc:
        raise IndeterminateOrder(
            "RISEx order requires reconciliation; do not resend"
        ) from exc
    await journal.record_confirmation(key, report)
    return report


async def submit_decibel_limit(
    *,
    scope: RequestScope,
    intent: Intent,
    configured_builder: str,
    fee: FeeAuthorization | None,
    requested_bps: Any,
    package: str,
    now: int,
    journal: IntentJournal,
    sign_and_send_once: Callable[[dict], Awaitable[dict]],
    verify_order: Callable[[Intent, str], Awaitable[dict]] | None = None,
    prepare_submit: Callable[[dict], Awaitable[None]] | None = None,
):
    _gate(scope, intent)
    if scope.network.venue != "decibel":
        raise NativeVenueError("Decibel order routed to the wrong venue")
    if intent.tif not in {"GTC", "IOC", "POST_ONLY"}:
        raise NativeVenueError("Unsupported Decibel time-in-force")
    if intent.tif == "IOC" and verify_order is None:
        raise NativeVenueError(
            "Decibel IOC requires independently observed final order and fill evidence"
        )
    approved = fee_for_order(
        scope,
        fee,
        now=now,
        requested_bps=requested_bps,
        expected_builder=configured_builder,
        ceiling=1000,
    )
    _require_risk_fee(scope, approved, reduction=intent.reduce_only)
    payload = decibel_perp_order(
        scope.network,
        package=package,
        market=intent.market,
        subaccount=scope.account,
        price=intent.price_bound,
        amount=intent.quantity,
        buy=intent.buy,
        tif={"GTC": 0, "POST_ONLY": 1, "IOC": 2}[intent.tif],
        reduce_only=intent.reduce_only,
        client_order_id=intent.durable_id,
        builder=configured_builder,
        fee_bps=Decimal(approved).scaleb(-2),
        approved_fee_units=approved,
    )
    if prepare_submit is not None:
        await prepare_submit(payload)
    key = _identity(scope, intent)
    await journal.reserve_once(key, (payload["function"], repr(payload["arguments"])))
    submitted = False
    try:
        row = await sign_and_send_once(payload)
        submitted = True
        if row.get("success") is not True or not row.get("transactionHash"):
            raise IndeterminateOrder("Decibel submission is unconfirmed")
        # Chain submission/acceptance is not a fill. Reconcile through the
        # account's order/fill events even when the transaction was committed.
        requested = intent.market.size_lots(intent.quantity) * intent.market.lot
        bound = (
            intent.market.price_ticks(intent.price_bound, buy=intent.buy)
            * intent.market.tick
        )
        report = _report(
            intent,
            row.get("orderId"),
            status="NEW",
            requested=requested,
            filled=0,
            price=bound,
            tx_hash=row.get("transactionHash"),
        )
        if verify_order is not None:
            observed = await verify_order(intent, report["orderId"])
            if (
                not observed
                or str(observed["orderId"]) != report["orderId"]
                or observed["symbol"] != intent.market.symbol
                or observed["clientOrderId"] != intent.durable_id
                or observed["side"] != report["side"]
                or observed.get("isAlgo") is not False
                or observed.get("reduceOnly") is not intent.reduce_only
                or decimal(observed["origQty"]) != requested
            ):
                raise IndeterminateOrder(
                    "Decibel order evidence does not match the submitted intent"
                )
            filled = decimal(observed["executedQty"])
            final = observed["status"]
            if not 0 <= filled <= requested or (
                final == "FILLED" and filled != requested
            ):
                raise IndeterminateOrder("Decibel final quantity is inconsistent")
            if intent.tif == "IOC" and final not in {
                "CANCELED",
                "EXPIRED",
                "FILLED",
                "REJECTED",
            }:
                raise IndeterminateOrder("Decibel IOC still awaits final venue state")
            report.update(status=final, executedQty=amount_string(filled))
            if filled:
                report["avgPrice"] = amount_string(positive(observed["avgPrice"]))
                if (intent.buy and decimal(report["avgPrice"]) > bound) or (
                    not intent.buy and decimal(report["avgPrice"]) < bound
                ):
                    raise IndeterminateOrder(
                        "Decibel fill exceeds the signed order price bound"
                    )
    except IndeterminateOrder:
        raise
    except Exception as exc:
        from .ownership_bridge import NativeWriteRejected

        if type(exc) is NativeWriteRejected and not submitted:
            raise
        raise IndeterminateOrder(
            "Decibel order requires reconciliation; do not resend"
        ) from exc
    await journal.record_confirmation(key, report)
    return report
