"""Pure RISEx owner-wallet builder registration envelopes and readback validation.

Official RegisterBuilder typed schema:
https://developer.rise.trade/reference/orderservice_registerbuilder

This module cannot sign, send, create an owner wallet, submit a transaction,
or configure fees. The caller must use the chosen pinned network's fresh nonce
and authorization domain, a server-owned one-shot challenge, and a browser
wallet signature from the intended fee recipient. Existing or newly registered
RISEx accounts are both eligible; account activation remains venue-owned.
"""

from __future__ import annotations

import re

from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_keys.exceptions import BadSignature

from .accounts import _payload
from .catalog import NativeVenueError, integer, network_for
from .onboarding import _rise_common
from .signing import evm_address


def _network(network):
    if network not in (network_for("risex"), network_for("risex_testnet")):
        raise NativeVenueError(
            "RISEx builder registration needs a pinned venue network"
        )
    return network


def _owner(account):
    value = evm_address(account)
    if value == "0x" + "0" * 40:
        raise NativeVenueError("A nonzero RISEx recipient wallet is required")
    return value


def _slug(slug, *, existing=False):
    if (
        not isinstance(slug, str)
        or not 3 <= len(slug) <= 32
        or (
            slug.startswith("builder-")
            and not (existing and re.fullmatch(r"builder-[0-9]+", slug))
        )
        or not re.fullmatch(r"[a-z0-9]+(?:[-_][a-z0-9]+)*", slug)
    ):
        raise NativeVenueError("Invalid RISEx builder slug")
    return slug


def _name(name):
    if (
        not isinstance(name, str)
        or not 1 <= len(name) <= 50
        or name != name.strip()
        or not name.isprintable()
    ):
        raise NativeVenueError("Invalid RISEx builder display name")
    return name


def _nonce(nonce):
    if not isinstance(nonce, str) or not re.fullmatch(
        r"(?:0x)?[0-9A-Fa-f]{1,64}", nonce
    ):
        raise NativeVenueError("Invalid RISEx registration nonce")
    return nonce


def registration_challenge(
    network, *, domain, authorization, account, slug, name, nonce, now, ttl=180
):
    """Build exact RegisterBuilder EIP-712 fields for a single owner signature."""
    network = _network(network)
    owner, slug, name, nonce = _owner(account), _slug(slug), _name(name), _nonce(nonce)
    now, ttl = integer(now, 1, 2**32 - 1), integer(ttl, 1, 240)
    expires_at = integer(now + ttl, 1, 2**32 - 1)
    canonical = _rise_common(network, domain)
    auth = evm_address(authorization)
    if (
        auth == "0x" + "0" * 40
        or canonical["verifyingContract"] != auth
        or auth == owner
        or any(not isinstance(canonical[k], str) for k in ("name", "version"))
        or any(
            k in domain and integer(domain[k], 1, 2**63 - 1) != network.chain_id
            for k in ("chainId", "chain_id")
        )
        or any(
            k in domain and evm_address(domain[k]) != auth
            for k in ("verifyingContract", "verifying_contract")
        )
    ):
        raise NativeVenueError("RISEx registration domain/config mismatch")

    def fields(pairs):
        return [{"name": k, "type": t} for k, t in pairs]

    typed = {
        "domain": canonical,
        "primaryType": "RegisterBuilder",
        "types": {
            "EIP712Domain": fields(
                [
                    ("name", "string"),
                    ("version", "string"),
                    ("chainId", "uint256"),
                    ("verifyingContract", "address"),
                ]
            ),
            "RegisterBuilder": fields(
                [
                    ("account", "address"),
                    ("slug", "string"),
                    ("name", "string"),
                    ("nonce", "uint256"),
                    ("deadline", "uint32"),
                ]
            ),
        },
        "message": {
            "account": owner,
            "slug": slug,
            "name": name,
            # A decimal string avoids uint256 precision loss in browser JSON.
            "nonce": str(int(nonce, 16)),
            "deadline": expires_at,
        },
    }
    return {
        "network": network.name,
        "chain_id": network.chain_id,
        "owner": owner,
        "slug": slug,
        "name": name,
        "nonce": nonce,
        "issued_at": now,
        "expires_at": expires_at,
        "kind": "evm",
        "value": typed,
    }


def registration_request(network, challenge, signature, *, now):
    """Recover the intended owner, then return the exact documented POST body.

    The caller must consume its durable one-shot challenge before sending. An
    ambiguous transport outcome is resolved with a readback, never a resend.
    """
    try:
        network = _network(network)
        now = integer(now, 1, 2**32 - 1)
        if (
            challenge["network"] != network.name
            or challenge["chain_id"] != network.chain_id
            or not challenge["issued_at"] <= now < challenge["expires_at"]
            or challenge["kind"] != "evm"
        ):
            raise NativeVenueError(
                "RISEx registration challenge expired or crossed network"
            )
        domain = challenge["value"]["domain"]
        expected = registration_challenge(
            network,
            domain=domain,
            authorization=domain["verifyingContract"],
            account=challenge["owner"],
            slug=challenge["slug"],
            name=challenge["name"],
            nonce=challenge["nonce"],
            now=challenge["issued_at"],
            ttl=challenge["expires_at"] - challenge["issued_at"],
        )
        if challenge != expected:
            raise NativeVenueError(
                "RISEx registration challenge was not an exact owner consent"
            )
        if not isinstance(signature, str) or not re.fullmatch(
            r"0x[0-9a-fA-F]{128}(?:[0-9a-fA-F]{2})?", signature
        ):
            raise NativeVenueError("Expected a hexadecimal RISEx owner signature")
        packed = bytes.fromhex(signature[2:])
        if len(packed) == 64:  # EIP-2098 compact r + yParityAndS.
            vs = int.from_bytes(packed[32:], "big")
            packed = (
                packed[:32]
                + (vs & ((1 << 255) - 1)).to_bytes(32, "big")
                + bytes([27 + (vs >> 255)])
            )
        recovered = Account.recover_message(
            encode_typed_data(full_message=expected["value"]),
            signature=packed,
        )
        if evm_address(recovered) != expected["owner"]:
            raise NativeVenueError(
                "RISEx builder registration requires the recipient's own wallet signature"
            )
    except NativeVenueError:
        raise
    except (TypeError, ValueError, KeyError, AttributeError, BadSignature) as exc:
        raise NativeVenueError("Invalid RISEx builder registration consent") from exc
    return "/v1/builders", {
        "account": expected["owner"],
        "slug": expected["slug"],
        "name": expected["name"],
        "nonce": expected["nonce"],
        "deadline": expected["expires_at"],
        "signature": signature,
    }


def registered_builder(network, *, account, slug, builder_response):
    """Validate a current scoped active builder lookup, not a claim of payment.

    The caller fetched exactly GET /v1/builders/{slug} from this network.
    """
    network, owner, slug = (
        _network(network),
        _owner(account),
        _slug(slug, existing=True),
    )
    try:
        row = _payload(builder_response)["builder"]
        if (
            row["is_active"] is not True
            or evm_address(row["fee_recipient"]) != owner
            or ("slug" in row and row["slug"] != slug)
        ):
            raise NativeVenueError(
                "RISEx builder does not belong to the selected recipient"
            )
        result = {
            "network": network.name,
            "chain_id": network.chain_id,
            "fee_recipient": owner,
            "slug": slug,
            "builder_id": integer(row["builder_id"], 1, 65535),
        }
        if "name" in row:
            result["name"] = _name(row["name"])
        return result
    except NativeVenueError:
        raise
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise NativeVenueError("Malformed RISEx builder lookup") from exc


def registration_result(network, challenge, acknowledgement, builder_response):
    """Combine exact registration ACK and independent active-builder read."""
    network = _network(network)
    if (
        challenge.get("network") != network.name
        or challenge.get("chain_id") != network.chain_id
    ):
        raise NativeVenueError("RISEx registration receipt network mismatch")
    try:
        ack = _payload(acknowledgement)
        builder = registered_builder(
            network,
            account=challenge["owner"],
            slug=challenge["slug"],
            builder_response=builder_response,
        )
        if (
            integer(ack["builder_id"], 1, 65535) != builder["builder_id"]
            or ack["slug"] != builder["slug"]
            or ack["name"] != challenge["name"]
            or ("name" in builder and builder["name"] != ack["name"])
            or not re.fullmatch(r"0x[0-9a-fA-F]{64}", str(ack["tx_hash"]))
            or str(ack["tx_hash"]).lower() == "0x" + "0" * 64
        ):
            raise NativeVenueError(
                "RISEx registration acknowledgement/readback mismatch"
            )
        block = integer(ack["block_number"], 1, 2**64 - 1)
        return {
            **builder,
            "name": ack["name"],
            "tx_hash": ack["tx_hash"].lower(),
            "block_number": str(block),
        }
    except NativeVenueError:
        raise
    except (TypeError, ValueError, KeyError, AttributeError) as exc:
        raise NativeVenueError(
            "Malformed RISEx builder registration acknowledgement"
        ) from exc
