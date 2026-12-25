"""Pinned Decibel ledger proof helpers; no signing, orders or reward credit."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import re

from .catalog import (
    NativeVenueError,
    amount_string,
    aptos_address,
    integer,
    network_for,
)
from .decibel_deployments import decibel_package
from .decibel_fills import receipt_order_fills
from .execution import IndeterminateOrder

TESTNET = network_for("decibel_testnet")
MAINNET = network_for("decibel")
PROVEN_DECIBEL_NETWORKS = frozenset({TESTNET, MAINNET})
_MAX_U64 = 2**64 - 1
_MAX_U128 = 2**128 - 1
_TERMINAL = {
    "FILLED": "FILLED",
    "CANCELLED": "CANCELED",
    "CANCELED": "CANCELED",
    "REJECTED": "REJECTED",
}


def _variant(value):
    if not isinstance(value, dict) or not isinstance(value.get("__variant__"), str):
        raise NativeVenueError("Unknown Decibel Move variant")
    return value["__variant__"]


def _option(value):
    value = value.get("vec") if isinstance(value, dict) else value
    if not isinstance(value, list) or len(value) > 1:
        raise NativeVenueError("Invalid Decibel Move Option")
    return value


def _address(value):
    return aptos_address(value["inner"] if isinstance(value, dict) else value)


def _array_from_map(value):
    if _variant(value) != "SortedVectorMap" or not isinstance(
        value.get("entries"), list
    ):
        raise NativeVenueError("Unknown Decibel permission map")
    return value["entries"]


def prove_testnet_grant(
    ledger,
    active,
    owner_resource,
    grants,
    *,
    account,
    owner,
    delegate,
    now,
    expected_expiry=None,
    network=TESTNET,
):
    """The live indexed /delegations may report only spot. Use the pinned Move view."""
    timestamp = integer(ledger["ledger_timestamp"], 1, _MAX_U64) // 1_000_000
    owner, account, delegate = map(aptos_address, (owner, account, delegate))
    if (
        network not in PROVEN_DECIBEL_NETWORKS
        or integer(ledger["chain_id"], 0, 255) != network.chain_id
        or not now - 30 <= timestamp <= now + 3
        or len({owner, account, delegate}) != 3
        or active != [True]
        or aptos_address(owner_resource["data"]["owner"]) != owner
        or not isinstance(grants, list)
        or len(grants) != 1
    ):
        raise NativeVenueError("Decibel ledger, subaccount or owner proof failed")
    rows = [
        item["value"]
        for item in _array_from_map(grants[0])
        if aptos_address(item["key"]) == delegate
    ]
    if len(rows) != 1 or _variant(rows[0]) != "V1":
        raise NativeVenueError("No unambiguous Decibel delegate")
    selected = [
        item["value"]
        for item in _array_from_map(rows[0]["perms"])
        if item["key"] == {"__variant__": "TradePerpsAllMarkets"}
    ]
    # Do not accept the wallet's unrelated spot/vault grants, open-ended
    # grants, or grants issued by a third party, including other delegates.
    if (
        len(selected) != 1
        or _variant(selected[0]) != "UnlimitedUntilVia"
        or aptos_address(selected[0]["authorized_by"]) != owner
    ):
        raise NativeVenueError("No owner-issued, time-bounded Decibel perp delegation")
    ends = integer(selected[0]["expiration_time_s"], 1, _MAX_U64)
    if ends <= now or (expected_expiry is not None and ends != expected_expiry):
        raise NativeVenueError(
            "Decibel perpetual delegation expiry does not match its verified binding"
        )
    return ends


async def read_testnet_grant(
    call, network, *, account, owner, delegate, now, expected_expiry=None
):
    """Retain the isolated Testnet entry point for existing callers."""
    if network != TESTNET:
        raise NativeVenueError(
            "On-chain Decibel testnet verifier is not available on this network"
        )
    return await read_scoped_grant(
        call,
        network,
        account=account,
        owner=owner,
        delegate=delegate,
        now=now,
        expected_expiry=expected_expiry,
    )


async def read_scoped_grant(
    call, network, *, account, owner, delegate, now, expected_expiry=None
):
    """Pin owner, active account and permission reads to one known ledger version."""
    import asyncio

    if network not in PROVEN_DECIBEL_NETWORKS:
        raise NativeVenueError("Unknown Decibel ledger")
    package, account = decibel_package(network), aptos_address(account)
    ledger = await call("GET", "", None)
    if integer(ledger["chain_id"], 0, 255) != network.chain_id:
        raise NativeVenueError("Aptos RPC chain mismatch")
    version = integer(ledger["ledger_version"], 1, _MAX_U64)
    pin = "?ledger_version=" + str(version)

    def view(function):
        return call(
            "POST",
            "/view" + pin,
            {
                "function": f"{package}::dex_accounts::{function}",
                "type_arguments": [],
                "arguments": [account],
            },
        )

    active, obj, grants = await asyncio.gather(
        view("view_is_subaccount_active"),
        call(
            "GET",
            "/accounts/" + account + "/resource/0x1::object::ObjectCore" + pin,
            None,
        ),
        view("view_delegated_permissions"),
    )
    return prove_testnet_grant(
        ledger,
        active,
        obj,
        grants,
        account=account,
        owner=owner,
        delegate=delegate,
        now=now,
        expected_expiry=expected_expiry,
        network=network,
    )


@dataclass(frozen=True)
class ScopedIOCAck:
    chain_id: int
    chain_version: int
    book_parent: str
    account: str
    market: str
    delegate: str
    order_id: str
    client: str
    quantity: Decimal
    limit: Decimal
    buy: bool
    reduce_only: bool


def _matching_order_events(tx, package, *, account, market, client, oid=None):
    for ev in tx["events"]:
        if ev.get("type") != package + "::market_types::OrderEvent":
            continue
        row = ev["data"]
        if (
            _address(row["user"]) != account
            or _address(row["market"]) != market
            or _option(row["client_order_id"]) != ([] if client is None else [client])
        ):
            continue
        raw = row["order_id"]
        ref = str(
            integer(raw["order_id"] if isinstance(raw, dict) else raw, 1, _MAX_U128)
        )
        if oid is None or ref == oid:
            yield row, ref


def prove_indexed_book_order(tx, row, market, account, *, network=TESTNET):
    """The indexer's parent identifies the book order. Move user identifies its owner."""
    account = aptos_address(account)
    version = integer(row["transaction_version"], 1, _MAX_U64)
    if tx.get("success") is not True or integer(tx["version"], 1, _MAX_U64) != version:
        raise NativeVenueError("Decibel order ledger version was not verified")
    status = str(row.get("status", "")).upper()
    if status == "CANCELED":
        status = "CANCELLED"
    allowed = (
        {"ACKNOWLEDGED", "OPEN"} if status in {"ACKNOWLEDGED", "OPEN"} else {status}
    )
    order_id = str(integer(row["order_id"], 1, _MAX_U128))
    parent = _address(row["parent"])
    events = _matching_order_events(
        tx,
        decibel_package(network),
        account=account,
        market=market.native_id,
        client=row.get("client_order_id"),
        oid=order_id,
    )
    matches = [
        ev
        for ev, _ in events
        if _address(ev["parent"]) == parent
        and _variant(ev["status"]) in allowed
        and ev["is_bid"] is row["is_buy"]
    ]
    if not matches:
        raise NativeVenueError(
            "Decibel order receipt does not match the verified subaccount and order"
        )
    if status == "CANCELLED":
        # The indexer reports zero remaining after cancel, even with zero fills.
        canceled = {
            integer(ev["size_delta"], 0, integer(ev["orig_size"], 1, _MAX_U64))
            for ev in matches
        }
        if len(canceled) != 1:
            raise NativeVenueError("Ambiguous Decibel canceled quantity")
        return Decimal(canceled.pop()).scaleb(-market.sz_decimals)
    return None


def protection_view_rows(
    account, market, position, version, fixed_sl, fixed_tp, full_sl, full_tp
):
    account = aptos_address(account)
    if (
        type(position["is_long"]) is not bool
        or market.sz_decimals is None
        or market.px_decimals is None
    ):
        raise NativeVenueError("Invalid Decibel position direction or precision")
    if not isinstance(fixed_sl, list) or not isinstance(fixed_tp, list):
        raise NativeVenueError("Malformed Decibel fixed-size protection")
    position_size = integer(position["size"], 1, _MAX_U64)
    for stop, fixed, full in ((True, fixed_sl, full_sl), (False, fixed_tp, full_tp)):
        for row in [*fixed, *_option(full)]:
            if _variant(row) != "V1" or _address(row["account"]) != account:
                raise NativeVenueError(
                    "Decibel protection is outside the verified subaccount"
                )
            order_id = str(integer(row["order_id"]["order_id"], 1, _MAX_U128))
            sizes, prices = _option(row["size"]), _option(row["limit_price"])
            size = integer(sizes[0], 1, _MAX_U64) if sizes else position_size
            price = integer(prices[0], 1, _MAX_U64) if prices else 0
            trigger = integer(row["trigger_price"], 1, _MAX_U64)
            yield {
                "symbol": market.symbol,
                "marketId": market.native_id,
                "orderId": order_id,
                "algoId": order_id,
                "clientOrderId": None,
                "isAlgo": True,
                "status": "NEW",
                "side": "SELL" if position["is_long"] else "BUY",
                "reduceOnly": True,
                "type": ("STOP" if stop else "TAKE_PROFIT")
                + ("" if price else "_MARKET"),
                "price": amount_string(Decimal(price).scaleb(-market.px_decimals)),
                "triggerPrice": amount_string(
                    Decimal(trigger).scaleb(-market.px_decimals)
                ),
                "origQty": amount_string(Decimal(size).scaleb(-market.sz_decimals)),
                "executedQty": "0",
                "chainVersion": version,
                "quoteAsset": market.quote,
            }


def prove_order_ack(tx, payload, market, scope):
    if scope.network not in PROVEN_DECIBEL_NETWORKS:
        raise NativeVenueError("Decibel IOC proof cannot be used for another venue")
    package = decibel_package(scope.network)
    if (
        tx.get("type") != "user_transaction"
        or tx.get("success") is not True
        or not re.fullmatch(r"0x[0-9a-fA-F]{64}", str(tx.get("hash", "")))
        or _address(tx["sender"]) != aptos_address(scope.delegate)
    ):
        raise IndeterminateOrder("Decibel transaction sender/commit is not established")
    committed = tx["payload"]
    wanted = f"{package}::dex_accounts_entry::place_order_to_subaccount"
    if (
        payload["function"] != wanted
        or payload.get("type_arguments") != []
        or committed.get("type") != "entry_function_payload"
        or committed["function"] != wanted
        or committed["type_arguments"] != []
    ):
        raise IndeterminateOrder(
            "Decibel receipt does not contain the signed scoped perpetual entry point"
        )
    actual, expected = committed["arguments"], payload["arguments"]
    if (
        len(expected) != 15
        or len(actual) != 15
        or type(expected[4]) is not bool
        or type(expected[6]) is not bool
        or expected[5] != 2
        or len(expected[7]) != 1
        or _address(expected[0]) != scope.account
        or _address(expected[1]) != market.native_id
        or any(_address(actual[i]) != _address(expected[i]) for i in (0, 1))
        or any(
            integer(actual[i], 1, _MAX_U64) != integer(expected[i], 1, _MAX_U64)
            for i in (2, 3)
        )
        or actual[4] is not expected[4]
        or integer(actual[5], 2, 2) != 2
        or actual[6] is not expected[6]
        or any(_option(actual[i]) != _option(expected[i]) for i in range(7, 13))
        or [_address(x) for x in _option(actual[13])]
        != [_address(x) for x in _option(expected[13])]
        or [integer(x, 0, 1000) for x in _option(actual[14])]
        != [integer(x, 0, 1000) for x in _option(expected[14])]
    ):
        raise IndeterminateOrder(
            "Decibel transaction properties differ from the authorized signed IOC"
        )
    c = expected[7][0]
    matches = []
    for row, oid in _matching_order_events(
        tx, package, account=scope.account, market=market.native_id, client=c
    ):
        if _variant(row["status"]) not in {"ACKNOWLEDGED", "OPEN"}:
            continue
        if (
            _variant(row["time_in_force"]) != "IOC"
            or row["is_bid"] is not expected[4]
            or integer(row["orig_size"], 1, _MAX_U64) != int(expected[3])
            or integer(row["price"], 1, _MAX_U64) != int(expected[2])
        ):
            raise IndeterminateOrder(
                "Decibel scoped acknowledgement conflicts with the signed IOC"
            )
        matches.append((_address(row["parent"]), oid))
    if len(set(matches)) != 1:
        raise IndeterminateOrder(
            "No unique independently committed Decibel acknowledgement"
        )
    parent, oid = matches[0]
    return ScopedIOCAck(
        scope.network.chain_id,
        integer(tx["version"], 1, _MAX_U64),
        parent,
        scope.account,
        market.native_id,
        aptos_address(scope.delegate),
        oid,
        c,
        Decimal(expected[3]).scaleb(-market.sz_decimals),
        Decimal(expected[2]).scaleb(-market.px_decimals),
        expected[4],
        expected[6],
    )


def prove_testnet_terminal(
    ack, indexed, terminal_tx, market, network, *, additional_receipts=()
):
    if network != TESTNET:
        raise IndeterminateOrder(
            "Decibel terminal receipt crossed the pinned testnet market"
        )
    return prove_scoped_terminal(
        ack,
        indexed,
        terminal_tx,
        market,
        network,
        additional_receipts=additional_receipts,
    )


def prove_scoped_terminal(
    ack, indexed, terminal_tx, market, network, *, additional_receipts=()
):
    """Keep bound from the exact signed ACK, never the indexer's execution price."""
    if (
        network not in PROVEN_DECIBEL_NETWORKS
        or ack.chain_id != network.chain_id
        or ack.market != market.native_id
    ):
        raise IndeterminateOrder(
            "Decibel terminal receipt crossed the pinned market or network"
        )
    row = indexed["order"]
    status = _TERMINAL.get(str(row.get("status", "")).upper())
    if not status:
        raise IndeterminateOrder(
            "Decibel IOC is not terminal in its exact indexed history"
        )
    if (
        _TERMINAL.get(str(indexed["status"]).upper()) != status
        or row.get("asset_type") not in (None, "perp")
        or row["is_tpsl"] is not False
        or _address(row["parent"]) != ack.book_parent
        or _address(row["market"]) != ack.market
        or row["client_order_id"] != ack.client
        or str(row["order_id"]) != ack.order_id
        or row["is_buy"] is not ack.buy
        or row["is_reduce_only"] is not ack.reduce_only
        or Decimal(str(row["orig_size"])) != ack.quantity
    ):
        raise IndeterminateOrder(
            "Decibel indexed terminal identity does not match scoped signed order"
        )
    version = integer(row["transaction_version"], ack.chain_version, _MAX_U64)
    if (
        integer(terminal_tx["version"], 1, _MAX_U64) != version
        or terminal_tx.get("success") is not True
    ):
        raise IndeterminateOrder(
            "Decibel terminal index locator mismatches independent Aptos receipt"
        )
    left = Decimal(str(row["remaining_size"]))
    if not 0 <= left <= ack.quantity or (status == "FILLED" and left):
        raise IndeterminateOrder(
            "Decibel indexed remaining quantity cannot substantiate terminal status"
        )
    package = decibel_package(network)
    matches = [
        e
        for e, _ in _matching_order_events(
            terminal_tx,
            package,
            account=ack.account,
            market=ack.market,
            client=ack.client,
            oid=ack.order_id,
        )
        if _TERMINAL.get(_variant(e["status"])) == status
    ]
    if len(matches) != 1:
        raise IndeterminateOrder(
            "No unique scoped terminal Decibel OrderEvent on chain"
        )
    o = matches[0]
    if (
        _address(o["parent"]) != ack.book_parent
        or o["is_bid"] is not ack.buy
        or _variant(o["time_in_force"]) != "IOC"
        or Decimal(integer(o["orig_size"], 1, _MAX_U64)).scaleb(-market.sz_decimals)
        != ack.quantity
        or Decimal(integer(o["remaining_size"], 0, _MAX_U64)).scaleb(
            -market.sz_decimals
        )
        != left
    ):
        raise IndeterminateOrder(
            "Decibel committed terminal order conflicts with the indexed quantities"
        )
    fills = {}
    for tx in (terminal_tx, *additional_receipts):
        if not ack.chain_version <= integer(tx["version"], 1, _MAX_U64) <= version:
            raise IndeterminateOrder(
                "Decibel fill locator is outside this committed order lifecycle"
            )
        current = receipt_order_fills(
            tx,
            network=network,
            account=ack.account,
            market=market,
            order_id=ack.order_id,
            client_order_id=ack.client,
        )
        if set(fills) & set(current):
            raise IndeterminateOrder("Duplicate Decibel committed fill IDs")
        fills.update(current)
    executed = ack.quantity - left
    if sum((q for q, _, _ in fills.values()), Decimal(0)) != executed or any(
        side != ("BUY" if ack.buy else "SELL")
        or (price > ack.limit if ack.buy else price < ack.limit)
        for _, price, side in fills.values()
    ):
        raise IndeterminateOrder(
            "Complete committed Decibel fills do not prove the signed IOC outcome"
        )
    average = (
        sum((q * p for q, p, _ in fills.values()), Decimal(0)) / executed
        if executed
        else None
    )
    return {
        "symbol": market.symbol,
        "marketId": ack.market,
        "quoteAsset": market.quote,
        "orderId": ack.order_id,
        "clientOrderId": ack.client,
        "side": "BUY" if ack.buy else "SELL",
        "reduceOnly": ack.reduce_only,
        "isAlgo": False,
        "type": "LIMIT",
        "origQty": amount_string(ack.quantity),
        "remainingQty": amount_string(left),
        "executedQty": amount_string(executed),
        "price": amount_string(ack.limit),
        "avgPrice": amount_string(average) if average else None,
        "status": status,
        "chainVersion": version,
        "transactTime": integer(row["unix_ms"], 1, 2**53 - 1),
    }


def prove_in_place_stop_receipt(
    tx, payload, market, scope, order_id, quantity, trigger, *, buy
):
    """Match the committed Testnet resize and its exact scoped position event."""
    if scope.network != TESTNET:
        raise NativeVenueError("In-place Decibel protection proof requires Testnet")
    submitted = tx["payload"]
    args = submitted["arguments"]
    expected = payload["arguments"]
    order_id = integer(order_id, 1, _MAX_U128)
    if (
        tx.get("success") is not True
        or tx.get("type") != "user_transaction"
        or _address(tx.get("sender")) != _address(scope.delegate)
        or submitted.get("type") != "entry_function_payload"
        or submitted["function"] != payload["function"]
        or submitted.get("type_arguments") != []
        or len(args) != len(expected)
        or _address(args[0]) != scope.account
        or _address(args[1]) != market.native_id
        or any(
            _option(actual) != wanted
            for actual, wanted in zip(args[2:8], expected[2:8])
        )
        or [_address(value) for value in _option(args[8])]
        != [_address(value) for value in expected[8]]
        or [integer(value, 1, 1000) for value in _option(args[9])]
        != [integer(value, 1, 1000) for value in expected[9]]
    ):
        raise IndeterminateOrder(
            "Decibel resize receipt did not match the signed request"
        )

    typename = f"{decibel_package(scope.network)}::perp_positions::PositionUpdateEvent"
    matched = []
    for event in tx["events"]:
        if event.get("type") != typename:
            continue
        row = event["data"]
        if (
            _address(row["user"]) != scope.account
            or _address(row["market"]) != market.native_id
        ):
            continue
        if _variant(row) != "V1" or type(row["is_long"]) is not bool:
            raise IndeterminateOrder("Unrecognized Decibel resize event")
        for stop in row["fixed_sized_sls"]:
            if integer(stop["order_id"], 1, _MAX_U128) == order_id:
                matched.append((row, stop))
    if len(matched) != 1:
        raise IndeterminateOrder("Decibel resize lacks a unique scoped stop event")
    row, stop = matched[0]
    size = Decimal(integer(stop["size"], 1, _MAX_U64)).scaleb(-market.sz_decimals)
    price = Decimal(integer(stop["trigger_price"], 1, _MAX_U64)).scaleb(
        -market.px_decimals
    )
    full_size = Decimal(integer(row["size"], 1, _MAX_U64)).scaleb(-market.sz_decimals)
    return (
        row["is_long"] is not buy
        and size == quantity == full_size
        and price == trigger
        and not _option(stop["limit_price"])
    )
