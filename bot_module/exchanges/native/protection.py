"""Documented native reduce-only TP/SL payloads (no entry-trigger orders)."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID

from .catalog import (
    Market,
    Network,
    NativeVenueError,
    amount_string,
    aptos_address,
    decimal,
    integer,
    positive,
)
from .onboarding import _rise_common
from .signing import evm_address

_STOP_STATUS = {
    "TPSL_ORDER_STATUS_ACCEPTED": "NEW",
    "TPSL_ORDER_STATUS_TRIGGERED": "TRIGGERED",
    "TPSL_ORDER_STATUS_SUCCESS": "FILLED",
    "TPSL_ORDER_STATUS_CANCELLED": "CANCELED",
    "TPSL_ORDER_STATUS_PENDING": "PENDING",
}


@dataclass(frozen=True)
class ProtectiveIntent:
    market: Market
    durable_id: str
    buy: bool
    quantity: Decimal
    trigger: Decimal
    stop: bool
    replace_order_id: str | None = None


@dataclass(frozen=True)
class RiseOperatorBudget:
    """Read independently from getAllowance(account, configured OperatorHub)."""

    network: Network
    owner: str
    operator: str
    remaining_usd: Decimal
    observed_at: int
    expires_at: int
    block_hash: str | None = None


def checked_rise_budget(proof, network, *, owner, operator, notional, now):
    if (
        not isinstance(proof, RiseOperatorBudget)
        or proof.network != network
        or evm_address(proof.owner) != evm_address(owner)
        or evm_address(proof.operator) != evm_address(operator)
        or not now - 20 <= proof.observed_at <= now
        or proof.expires_at < now + 300
        or decimal(proof.remaining_usd) < positive(notional)
    ):
        raise NativeVenueError(
            "RISEx OperatorHub allowance does not prove enough time and budget for protection"
        )


def validate_protection(intent, positions, mark):
    from .order_evidence import check_protective_position

    if (
        type(intent.buy) is not bool
        or type(intent.stop) is not bool
        or not intent.durable_id
    ):
        raise NativeVenueError("Missing scoped protective-order parameters")
    if not intent.market.active:
        raise NativeVenueError("This market is not open to a new protective order")
    qty = intent.market.size_lots(intent.quantity) * intent.market.lot
    tick = (
        intent.market.price_ticks(intent.trigger, buy=intent.buy) * intent.market.tick
    )
    if qty != intent.quantity or tick != intent.trigger:
        raise NativeVenueError(
            "Protective trigger and quantity must already be in native increments"
        )
    check_protective_position(
        positions, symbol=intent.market.symbol, buy=intent.buy, amount=qty
    )
    price = positive(mark)
    is_up = intent.buy == intent.stop
    if tick <= price if is_up else tick >= price:
        raise NativeVenueError("Protective trigger already crossed the current mark")


def rise_prepare_tpsl(network, name, *, domain, fields, msg):
    def fmt(args):
        return [{"name": k, "type": t} for k, t in args]

    return {
        "primaryType": name,
        "domain": _rise_common(network, domain),
        "message": msg,
        "types": {
            "EIP712Domain": fmt(
                [
                    ("name", "string"),
                    ("version", "string"),
                    ("chainId", "uint256"),
                    ("verifyingContract", "address"),
                ]
            ),
            name: fmt(fields),
        },
    }


def rise_place_protection(network, domain, *, owner, signer, intent, deadline):
    if network.venue != "risex":
        raise NativeVenueError("Wrong conditional venue")
    numeric_id = integer(intent.market.native_id, 1, 32767)
    owner, signer = evm_address(owner), evm_address(signer)
    if owner == signer:
        raise NativeVenueError("Primary wallet keys are not for unattended protection")
    size, trigger = amount_string(intent.quantity), amount_string(intent.trigger)
    # RISEx requires decimal zero for a MARKET execution leg; sign the same string.
    market_limit_price = "0"
    deadline = integer(deadline, 1, 2**32 - 1)
    typed = rise_prepare_tpsl(
        network,
        "PlaceTpslOrder",
        domain=domain,
        fields=(
            ("account", "address"),
            ("marketId", "uint64"),
            ("side", "uint8"),
            ("size", "string"),
            ("stopType", "uint8"),
            ("stopPrice", "string"),
            ("limitPrice", "string"),
            ("orderType", "uint8"),
            ("stopPriceOption", "uint8"),
            ("tif", "uint8"),
            ("deadline", "uint32"),
            ("sizePercentBps", "uint32"),
        ),
        msg={
            "account": owner,
            "marketId": numeric_id,
            "side": 0 if intent.buy else 1,
            "size": size,
            "stopType": 1 if intent.stop else 0,
            "stopPrice": trigger,
            "limitPrice": market_limit_price,
            "orderType": 0,
            "stopPriceOption": 1,
            "tif": 3,
            "deadline": deadline,
            "sizePercentBps": 0,
        },
    )
    return typed, {
        "account": owner,
        "signer": signer,
        "market_id": str(numeric_id),
        "side": "BUY" if intent.buy else "SELL",
        "size": size,
        "stop_type": "STOP_LOSS" if intent.stop else "TAKE_PROFIT",
        "stop_price": trigger,
        "limit_price": market_limit_price,
        "order_type": "MARKET",
        "stop_price_option": "MARK_PRICE",
        "tif": "IOC",
        "deadline": deadline,
        "size_percent_bps": 0,
    }


def rise_order_uuid(value):
    try:
        if not isinstance(value, str) or str(UUID(value)) != value.lower():
            raise ValueError()
        return value.lower()
    except (TypeError, ValueError) as exc:
        raise NativeVenueError("Not a canonical RISEx TP/SL order ID") from exc


def rise_cancel_protection(network, domain, *, owner, signer, oid, deadline):
    oid, owner, signer = rise_order_uuid(oid), evm_address(owner), evm_address(signer)
    deadline = integer(deadline, 1, 2**32 - 1)
    if owner == signer:
        raise NativeVenueError("Primary wallet keys are not for unattended protection")
    return rise_prepare_tpsl(
        network,
        "CancelTpslOrder",
        domain=domain,
        fields=(
            ("account", "address"),
            ("orderId", "string"),
            ("deadline", "uint32"),
        ),
        msg={"account": owner, "orderId": oid, "deadline": deadline},
    ), {"order_id": oid, "account": owner, "signer": signer, "deadline": deadline}


def risex_condition(market, row):
    status = _STOP_STATUS.get(row["status"])
    if not status or row["side"] not in {"BUY", "SELL"}:
        raise NativeVenueError("RISEx reports an unknown conditional order state")
    by_enum = {
        "STOP_LOSS": "STOP",
        "TAKE_PROFIT": "TAKE_PROFIT",
        "STOP": "STOP",
        "TAKE": "TAKE",
        "TRAILING_STOP": "TRAILING_STOP",
    }
    kind = by_enum.get(row["stop_type"])
    if (
        not kind
        or row["order_type"] not in {"LIMIT", "MARKET"}
        or type(row.get("reduce_only")) is not bool
    ):
        raise NativeVenueError("RISEx conditional order direction or type is unproven")
    size_pct = integer(row.get("size_percent_bps", 0), 0, 10000)
    qty = positive(row["size"]) if row.get("size") not in (None, "", "0") else None
    filled = decimal(row.get("filled_size") or 0)
    if filled < 0 or (qty is not None and filled > qty):
        raise NativeVenueError("RISEx TP/SL cumulative fill size is invalid")
    return {
        "symbol": market.symbol,
        "marketId": market.native_id,
        "orderId": rise_order_uuid(row["order_id"]),
        "clientOrderId": None,
        "isAlgo": True,
        "status": status,
        "side": row["side"],
        "reduceOnly": row["reduce_only"],
        "type": kind + ("_MARKET" if row["order_type"] == "MARKET" else ""),
        "conditionType": row["stop_type"],
        "price": amount_string(row.get("limit_price") or 0),
        "triggerPrice": amount_string(row.get("stop_price") or 0),
        "origQty": amount_string(qty) if qty is not None and not size_pct else None,
        "executedQty": amount_string(filled),
        "executionOrderId": row.get("triggered_order_id") or None,
        "conditionArmed": status == "NEW",
        "triggerBasis": row["stop_price_option"],
        "quoteAsset": market.quote,
    }


def decibel_place_protection(package, account, intent, *, builder=None, fee_units=0):
    market = intent.market
    if market.px_decimals is None or market.sz_decimals is None:
        raise NativeVenueError("Missing Decibel Move precision metadata")
    price = integer(intent.trigger.scaleb(market.px_decimals), 1, 2**64 - 1)
    amount = integer(intent.quantity.scaleb(market.sz_decimals), 1, 2**64 - 1)
    args = (
        [[], [], []] + [[str(price)], [], [str(amount)]]
        if intent.stop
        else [[str(price)], [], [str(amount)]] + [[], [], []]
    )
    units = integer(fee_units, 0, 1000)
    if units and not builder:
        raise NativeVenueError("A builder fee requires a Decibel builder subaccount")
    return {
        "function": f"{aptos_address(package)}::dex_accounts_entry::place_tp_sl_order_for_position",
        "type_arguments": [],
        "arguments": [
            aptos_address(account),
            aptos_address(market.native_id),
            *args,
            [aptos_address(builder)] if units else [],
            [str(units)] if units else [],
        ],
    }


def check_ack(report, intent):
    if (
        report["symbol"] != intent.market.symbol
        or report.get("isAlgo") is not True
        or report["status"] != "NEW"
        or report["type"] != ("STOP_MARKET" if intent.stop else "TAKE_PROFIT_MARKET")
        or report["side"] != ("BUY" if intent.buy else "SELL")
        or report["reduceOnly"] is not True
        or decimal(report["triggerPrice"]) != intent.trigger
        or decimal(report["origQty"]) != intent.quantity
    ):
        from .execution import IndeterminateOrder

        raise IndeterminateOrder(
            "Acknowledgement does not independently establish requested live protection"
        )
