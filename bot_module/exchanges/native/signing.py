"""Pure signing payload construction for documented perp wallet actions.

This module never sends a transaction or reads/writes a wallet key. Session
delegation, wallet consent, sender ownership and finality are caller gates.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

from eth_abi import encode
from eth_utils import keccak

from .catalog import Market, Network, NativeVenueError, aptos_address, decimal, integer


def evm_address(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"0x[0-9a-fA-F]{40}", value):
        raise NativeVenueError("Invalid EVM address")
    return value.lower()


def fee_units(bps: Any, *, maximum_units: int) -> int:
    units = decimal(bps) * 100
    return integer(units, 0, maximum_units)


def minimum_native_fee_units(network: Network) -> int:
    """Mandatory project fee for new native Mainnet exposure, 100 ppm = 0.01%."""
    return (
        100
        if network.name == "mainnet" and network.venue in {"risex", "decibel"}
        else 0
    )


def checked_fee(bps: Any, *, approved_units: int, maximum_units: int) -> int:
    requested = fee_units(bps, maximum_units=maximum_units)
    if requested > integer(approved_units, 0, maximum_units):
        raise NativeVenueError("Builder fee exceeds the independently verified ceiling")
    return requested


def _hash(action: str, types: list[str], values: list[Any]) -> bytes:
    return keccak(encode(["bytes32", *types], [keccak(text=action), *values]))


def risex_order_hash(
    *,
    market_id: int,
    size_steps: int,
    price_ticks: int,
    side: int,
    order_type: int,
    tif: int,
    post_only: bool,
    reduce_only: bool,
    stp_mode: int,
    builder_id: int,
    builder_fee_units: int,
    client_order_id: int,
    ttl_units: int = 0,
) -> bytes:
    market_id = integer(market_id, 0, 32767)
    size_steps = integer(size_steps, 1, 2**32 - 1)
    price_ticks = integer(price_ticks, 0, 2**24 - 1)
    side, order_type, tif = (
        integer(side, 0, 1),
        integer(order_type, 0, 1),
        integer(tif, 0, 3),
    )
    stp_mode = integer(stp_mode, 0, 2)
    builder_id = integer(builder_id, 0, 2**16 - 1)
    builder_fee_units = integer(builder_fee_units, 0, 2**16 - 1)
    client_order_id = integer(client_order_id, 1, 2**64 - 1)
    ttl_units = integer(ttl_units, 0, 2**16 - 1)
    if type(post_only) is not bool or type(reduce_only) is not bool:
        raise NativeVenueError("Order flags must be booleans")
    if builder_fee_units and not builder_id:
        raise NativeVenueError("A builder fee requires an explicit builder ID")
    if (order_type == 0 and (price_ticks or tif not in {2, 3} or post_only)) or (
        order_type == 1 and not price_ticks
    ):
        raise NativeVenueError("Invalid RISEx price or time-in-force")
    if (tif == 1) != (ttl_units > 0):
        raise NativeVenueError("GTT must carry an explicit TTL")
    if post_only and tif not in {0, 1}:
        raise NativeVenueError("Post-only cannot be IOC/FOK")
    flags = (
        side
        | (int(post_only) << 1)
        | (int(reduce_only) << 2)
        | (stp_mode << 3)
        | (order_type << 5)
        | (tif << 6)
    )
    order_data = market_id << 70 | size_steps << 38 | price_ticks << 14 | flags << 6 | 2
    header = 0x01 | (0x02 if builder_id else 0) | 0x04 | (0x10 if ttl_units else 0)
    fields = ["uint8", "uint88", "uint16"]
    values = [header, order_data, builder_id]
    if builder_fee_units:
        fields.append("uint16")
        values.append(builder_fee_units)
    return _hash(
        "RISE_PERPS_PLACE_ORDER_V1",
        fields + ["uint64", "uint16"],
        values + [client_order_id, ttl_units],
    )


def risex_cancel_hash(market_id: int, resting_order_id: int) -> bytes:
    return _hash(
        "RISE_PERPS_CANCEL_ORDER_V1",
        ["uint256", "uint256"],
        [integer(market_id, 0, 32767), integer(resting_order_id, 1, 2**256 - 1)],
    )


def risex_fee_approval_hash(builder_id: int, max_units: int) -> bytes:
    return _hash(
        "RISE_APPROVE_BUILDER_FEE_V1",
        ["uint16", "uint16"],
        [integer(builder_id, 1, 2**16 - 1), integer(max_units, 0, 2**16 - 1)],
    )


def risex_permit(
    network: Network,
    *,
    domain: dict,
    router: str,
    account: str,
    action_hash: bytes,
    nonce_anchor: int,
    nonce_bit: int,
    expiry: int,
    now: int,
) -> dict:
    if (
        network.venue != "risex"
        or integer(domain.get("chainId", domain.get("chain_id")), 1, 2**63 - 1)
        != network.chain_id
    ):
        raise NativeVenueError("RISEx domain is not bound to the selected network")
    if not isinstance(action_hash, bytes) or len(action_hash) != 32:
        raise NativeVenueError("Invalid action hash")
    if not now < expiry <= now + 300:
        raise NativeVenueError("RISEx permits use a short, explicit expiry")
    fields = [
        ("account", "address"),
        ("target", "address"),
        ("hash", "bytes32"),
        ("nonceAnchor", "uint48"),
        ("nonceBitmap", "uint8"),
        ("deadline", "uint32"),
    ]
    verifying = evm_address(
        domain.get("verifyingContract", domain.get("verifying_contract"))
    )
    target = evm_address(router)
    if target == verifying or target == evm_address(account):
        raise NativeVenueError("RISEx router, authorization and account must differ")
    if not domain.get("name") or not domain.get("version"):
        raise NativeVenueError("Incomplete EIP-712 domain")
    return {
        "domain": {
            "name": domain["name"],
            "version": domain["version"],
            "chainId": network.chain_id,
            "verifyingContract": verifying,
        },
        "primaryType": "VerifyWitness",
        "types": {
            "EIP712Domain": [
                {"name": k, "type": t}
                for k, t in [
                    ("name", "string"),
                    ("version", "string"),
                    ("chainId", "uint256"),
                    ("verifyingContract", "address"),
                ]
            ],
            "VerifyWitness": [{"name": k, "type": t} for k, t in fields],
        },
        "message": {
            "account": evm_address(account),
            "target": target,
            "hash": "0x" + action_hash.hex(),
            "nonceAnchor": integer(nonce_anchor, 0, 2**48 - 1),
            "nonceBitmap": integer(nonce_bit, 0, 207),
            "deadline": integer(expiry, 1, 2**32 - 1),
        },
    }


def risex_client_id(namespace: str, durable_client_id: str) -> int:
    if not namespace or not durable_client_id:
        raise NativeVenueError("A durable client order ID is required")
    # Preserve stable identity across restarts and avoid blind retries.
    return (
        int.from_bytes(
            hashlib.blake2b(
                (namespace + "\0" + durable_client_id).encode(), digest_size=8
            ).digest(),
            "big",
        )
        or 1
    )


def _aptos_options(value):
    return [] if value is None else [str(value)]


def decibel_perp_order(
    network: Network,
    *,
    package: str,
    market: Market,
    subaccount: str,
    price: Any,
    amount: Any,
    buy: bool,
    tif: int,
    reduce_only: bool,
    client_order_id: str,
    builder: str | None = None,
    fee_bps: Any = "0",
    approved_fee_units: int = 0,
) -> dict:
    if (
        network.venue != "decibel"
        or market.px_decimals is None
        or market.sz_decimals is None
    ):
        raise NativeVenueError("Expected a Decibel perp market")
    if (
        not isinstance(client_order_id, str)
        or not 0 < len(client_order_id.encode()) <= 32
    ):
        raise NativeVenueError("Decibel requires a durable client order ID ≤32 bytes")
    if type(buy) is not bool or type(reduce_only) is not bool:
        raise NativeVenueError("Order flags must be booleans")
    price_units = integer(
        (market.price_ticks(price, buy=buy) * market.tick).scaleb(market.px_decimals),
        1,
        2**64 - 1,
    )
    qty_units = integer(
        (market.size_lots(amount) * market.lot).scaleb(market.sz_decimals), 1, 2**64 - 1
    )
    fees = checked_fee(fee_bps, approved_units=approved_fee_units, maximum_units=1000)
    if fees and not builder:
        raise NativeVenueError("A builder fee requires a Decibel builder subaccount")
    return {
        "function": f"{aptos_address(package)}::dex_accounts_entry::place_order_to_subaccount",
        "type_arguments": [],
        "arguments": [
            aptos_address(subaccount),
            aptos_address(market.native_id),
            str(price_units),
            str(qty_units),
            buy,
            integer(tif, 0, 2),
            reduce_only,
            [client_order_id],
            [],
            [],
            [],
            [],
            [],
            [aptos_address(builder)] if fees else [],
            _aptos_options(fees if fees else None),
        ],
    }


def decibel_approve_max_fee(
    network: Network,
    *,
    package: str,
    subaccount: str,
    builder_subaccount: str,
    max_bps: Any,
) -> dict:
    if network.venue != "decibel":
        raise NativeVenueError("Expected Decibel network")
    max_units = fee_units(max_bps, maximum_units=1000)
    method = (
        "approve_max_builder_fee_for_subaccount"
        if max_units
        else "revoke_max_builder_fee_for_subaccount"
    )
    args = [aptos_address(subaccount), aptos_address(builder_subaccount)]
    if max_units:
        args.append(str(max_units))
    return {
        "function": f"{aptos_address(package)}::dex_accounts_entry::{method}",
        "type_arguments": [],
        "arguments": args,
    }
