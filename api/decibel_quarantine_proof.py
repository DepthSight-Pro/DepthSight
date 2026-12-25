"""Read-only proof for legacy Decibel requests without a transaction reference."""

import re

from bot_module.exchanges.native.catalog import NativeVenueError, aptos_address, integer
from bot_module.exchanges.native.decibel_deployments import decibel_package
from bot_module.exchanges.native.decibel_gateway import DECIBEL_TX_EXPIRATION_SECONDS


# The tokenless startup fence means the former Hub worker is gone. Even a
# transaction it signed just before that fence must expire on the chain before
# absence from committed history can establish it cannot execute in the future.
FENCED_WRITE_AGE_SECONDS = DECIBEL_TX_EXPIRATION_SECONDS + 90
HISTORY_LIMIT = 32
MAX_U64 = 2**64 - 1


class PendingDecibelProtection(NativeVenueError):
    """A matching successful transaction exists; don't guess which order it created."""


async def delegate_sequence(rpc, address, version):
    row = await rpc("GET", f"/accounts/{address}?ledger_version={version}", None)
    return integer(row["sequence_number"], 0, MAX_U64)


def _check_committed_request(payload, *, account, package, ptp_refs, has_stop):
    if not isinstance(payload, dict) or payload.get("type") != "entry_function_payload":
        raise NativeVenueError("Cannot verify an ambiguous Decibel delegate payload")
    function = payload.get("function")
    if not isinstance(function, str) or len(function.split("::")) != 3:
        raise NativeVenueError("Cannot verify the Decibel delegate entry point")
    address, module, name = function.split("::")
    if module != "dex_accounts_entry" or name not in {
        "place_order_to_subaccount",
        "place_tp_sl_order_for_position",
    }:
        return  # Other direct entry points are not these app-native placements.
    if aptos_address(address) != package:
        raise NativeVenueError(
            "Ambiguous alternate Decibel order package in signer history"
        )
    args = payload.get("arguments")
    expected = 15 if name == "place_order_to_subaccount" else 10
    if (
        not isinstance(args, list)
        or len(args) != expected
        or payload.get("type_arguments") != []
    ):
        raise NativeVenueError("Malformed committed Decibel order arguments")
    if aptos_address(args[0]) != account:
        return
    aptos_address(
        args[1]
    )  # Market identity must be well formed even with all-market blocking.
    if name == "place_tp_sl_order_for_position":
        if has_stop:
            # Decibel does not include our durable app-side SL ID in this
            # entry point. Any candidate could be this request; don't retire it.
            raise PendingDecibelProtection(
                "A candidate Decibel TP/SL transaction committed"
            )
        return
    client = args[7]
    if isinstance(client, dict):
        client = client.get("vec")  # REST Move Option representation.
    if (
        not isinstance(client, list)
        or len(client) > 1
        or any(not isinstance(cid, str) for cid in client)
    ):
        raise NativeVenueError("Malformed Decibel client order reference")
    if ptp_refs.intersection(client):
        raise PendingDecibelProtection(
            "A matching Decibel take-profit transaction committed"
        )


async def prove_no_committed_decibel_protection(
    rpc, network, binding, *, version, plan
):
    if (network.venue, network.name) != ("decibel", "testnet"):
        raise NativeVenueError(
            "Legacy protection proof is restricted to Decibel Testnet"
        )
    account, delegate = (
        aptos_address(binding["account"]),
        aptos_address(binding["delegate"]),
    )
    if delegate in {account, aptos_address(binding["owner"])}:
        raise NativeVenueError("Decibel recovery needs a separate verified API signer")
    package = aptos_address(decibel_package(network))
    next_seq = await delegate_sequence(rpc, delegate, version)
    start = max(0, next_seq - HISTORY_LIMIT)
    rows = (
        await rpc(
            "GET",
            f"/accounts/{delegate}/transactions?start={start}&limit={next_seq - start}",
            None,
        )
        if next_seq
        else []
    )
    if not isinstance(rows, list) or len(rows) != next_seq - start:
        raise NativeVenueError("Decibel delegate history is incomplete")
    cutoff = int(plan["earliest_reservation_utc"] * 1_000_000) - 5_000_000
    prev_version = prev_time = 0
    first_time = None
    for seq, transaction in enumerate(rows, start):
        if (
            not isinstance(transaction, dict)
            or transaction.get("type") != "user_transaction"
            or aptos_address(transaction.get("sender")) != delegate
            or integer(transaction["sequence_number"], 0, MAX_U64) != seq
            or not re.fullmatch(r"0x[0-9a-fA-F]{64}", str(transaction.get("hash", "")))
            or type(transaction.get("success")) is not bool
        ):
            raise NativeVenueError(
                "Decibel delegate history does not match its account/sequence"
            )
        committed = integer(transaction["version"], 1, MAX_U64)
        timestamp = integer(transaction["timestamp"], 1, MAX_U64)
        if not prev_version < committed <= version or timestamp < prev_time:
            raise NativeVenueError(
                "Decibel delegate history is not bounded by the verified ledger"
            )
        if first_time is None:
            first_time = timestamp
        prev_version, prev_time = committed, timestamp
        if timestamp >= cutoff and transaction["success"]:
            _check_committed_request(
                transaction.get("payload"),
                account=account,
                package=package,
                ptp_refs=plan["ptp_refs"],
                has_stop=plan["has_stop"],
            )
    if start and first_time >= cutoff:
        raise NativeVenueError(
            "Relevant Decibel signer history extends past bounded proof"
        )
    # Our worker always uses sequence-number transactions, never orderless
    # submissions. Preserve historical uncertainty rather than invent rejection.
    return {
        "source": "aptos_sequence_no_successful_matching_protection",
        "ledger_version": version,
        "delegate_sequence": next_seq,
        "checked_from_sequence": start,
        "checked_requests_since_utc": cutoff / 1_000_000,
    }
