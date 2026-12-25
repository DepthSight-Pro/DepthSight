"""Prepare owner-wallet consent envelopes without reading any private wallet key."""

from __future__ import annotations

from dataclasses import dataclass
import re

from eth_account import Account
from eth_account.messages import encode_typed_data

from .catalog import NativeVenueError, Network, aptos_address, integer
from .signing import evm_address, risex_fee_approval_hash, risex_permit


DELEGATION_EXPIRY_DAYS = (30, 90, 365)
DEFAULT_DELEGATION_EXPIRY_DAYS = 90
MAX_DELEGATION_SECONDS = max(DELEGATION_EXPIRY_DAYS) * 86_400


def delegation_seconds(days):
    if type(days) is not int or days not in DELEGATION_EXPIRY_DAYS:
        raise NativeVenueError("Select a delegation lifetime of 30, 90 or 365 days")
    return days * 86_400


@dataclass(frozen=True)
class SignerChallenge:
    network: Network
    owner: str
    delegate: str
    deadline: int
    nonce_anchor: int
    nonce_bit: int
    message: str


def _rise_common(network, domain):
    chain = integer(domain.get("chainId", domain.get("chain_id")), 1, 2**63 - 1)
    if network.venue != "risex" or network.chain_id != chain:
        raise NativeVenueError("Wrong RISEx domain for the wallet action")
    if not domain.get("name") or not domain.get("version"):
        raise NativeVenueError("Incomplete RISEx wallet signing domain")
    return {
        "name": domain["name"],
        "version": domain["version"],
        "chainId": chain,
        "verifyingContract": evm_address(
            domain.get("verifyingContract", domain.get("verifying_contract"))
        ),
    }


def rise_signer_challenge(challenge: SignerChallenge, *, domain: dict, now: int):
    owner, delegate = evm_address(challenge.owner), evm_address(challenge.delegate)
    if (
        owner == delegate
        or not now < challenge.deadline <= now + MAX_DELEGATION_SECONDS
    ):
        raise NativeVenueError(
            "Delegation requires a different signer and a limited lifetime"
        )
    if not re.fullmatch(r"[A-Za-z0-9 _:/.-]{8,120}", challenge.message):
        raise NativeVenueError("Invalid RISEx consent label")
    canonical = _rise_common(challenge.network, domain)
    args = {
        "account": owner,
        "nonceAnchor": integer(challenge.nonce_anchor, 0, 2**48 - 1),
        "nonceBitmap": integer(challenge.nonce_bit, 0, 207),
    }

    def fmt(pairs):
        return [{"name": name, "type": t} for name, t in pairs]

    domain_types = fmt(
        [
            ("name", "string"),
            ("version", "string"),
            ("chainId", "uint256"),
            ("verifyingContract", "address"),
        ]
    )
    signer_fields = [
        ("account", "address"),
        ("nonceAnchor", "uint48"),
        ("nonceBitmap", "uint8"),
    ]
    owner_fields = [
        ("account", "address"),
        ("signer", "address"),
        ("message", "string"),
        ("expiration", "uint32"),
        ("nonceAnchor", "uint48"),
        ("nonceBitmap", "uint8"),
    ]
    owner_typed = {
        "domain": canonical,
        "primaryType": "RegisterSigner",
        "types": {"EIP712Domain": domain_types, "RegisterSigner": fmt(owner_fields)},
        "message": {
            **args,
            "signer": delegate,
            "message": challenge.message,
            "expiration": integer(challenge.deadline, 1, 2**32 - 1),
        },
    }
    delegate_typed = {
        "domain": canonical,
        "primaryType": "VerifySigner",
        "types": {"EIP712Domain": domain_types, "VerifySigner": fmt(signer_fields)},
        "message": args,
    }
    return owner_typed, delegate_typed


def rise_signed_registration(
    challenge: SignerChallenge,
    *,
    domain: dict,
    now: int,
    owner_signature: str,
    delegate_signature: str,
) -> dict:
    owner_typed, delegate_typed = rise_signer_challenge(
        challenge, domain=domain, now=now
    )
    try:
        owner = Account.recover_message(
            encode_typed_data(full_message=owner_typed), signature=owner_signature
        )
        delegate = Account.recover_message(
            encode_typed_data(full_message=delegate_typed), signature=delegate_signature
        )
    except (TypeError, ValueError) as exc:
        raise NativeVenueError("Invalid RISEx wallet authorization signature") from exc
    if evm_address(owner) != evm_address(challenge.owner) or evm_address(
        delegate
    ) != evm_address(challenge.delegate):
        raise NativeVenueError("RISEx registration consent was signed by the wrong key")
    return {
        "account": evm_address(owner),
        "signer": evm_address(delegate),
        "message": challenge.message,
        "expiration": str(challenge.deadline),
        "nonce_anchor": str(challenge.nonce_anchor),
        "nonce_bitmap_index": challenge.nonce_bit,
        "account_signature": owner_signature,
        "signer_signature": delegate_signature,
    }


def rise_wallet_fee_consent(
    network: Network,
    *,
    domain: dict,
    router: str,
    owner: str,
    builder_id: int,
    max_units: int,
    nonce_anchor: int,
    nonce_bit: int,
    expires_at: int,
    now: int,
) -> dict:
    # This envelope is for owner UI consent, not for a background signer to
    # alter the cap. The venue must subsequently confirm on-chain approval.
    return risex_permit(
        network,
        domain=domain,
        router=router,
        account=owner,
        action_hash=risex_fee_approval_hash(builder_id, max_units),
        nonce_anchor=nonce_anchor,
        nonce_bit=nonce_bit,
        expiry=expires_at,
        now=now,
    )


def decibel_trading_delegate(
    network: Network,
    *,
    package: str,
    owner: str,
    subaccount: str,
    delegate: str,
    expires_at: int,
    now: int,
) -> dict:
    if network.venue != "decibel" or aptos_address(owner) == aptos_address(delegate):
        raise NativeVenueError("Expected a Decibel delegated trading key")
    if not now < expires_at <= now + MAX_DELEGATION_SECONDS:
        raise NativeVenueError("Delegation requires an explicit expiry within 365 days")
    return {
        "chainId": network.chain_id,
        "owner": aptos_address(owner),
        "payload": {
            "function": f"{aptos_address(package)}::dex_accounts_entry::delegate_perp_trading_to_for_subaccount",
            "type_arguments": [],
            "arguments": [
                aptos_address(subaccount),
                aptos_address(delegate),
                [str(expires_at)],
            ],
        },
    }
