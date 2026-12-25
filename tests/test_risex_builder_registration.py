"""Offline owner signature and RISEx builder-registration receipt validation."""

from eth_account import Account
from eth_account.messages import encode_typed_data
import pytest

from bot_module.exchanges.native.catalog import NativeVenueError, network_for
from bot_module.exchanges.native.risex_builder_registration import (
    registered_builder,
    registration_challenge,
    registration_request,
    registration_result,
)

NOW = 1_780_000_000
OWNER = Account.from_key(bytes([1]) * 32)
DELEGATE = Account.from_key(bytes([2]) * 32)
AUTH = "0x" + "a1" * 20
NONCE = "eb" * 32  # 256-bit nonce: must survive JS serialization losslessly.


def challenge(venue="risex_testnet", **kwargs):
    network = network_for(venue)
    fields = dict(
        domain={
            "name": "RiseXAuthorization",
            "version": "1",
            "chain_id": network.chain_id,
            "verifying_contract": AUTH,
        },
        authorization=AUTH,
        account=OWNER.address,
        slug="depthsight-fixture",
        name="DepthSight",
        nonce=NONCE,
        now=NOW,
    )
    return registration_challenge(network, **{**fields, **kwargs})


def sign(record, account=OWNER, compact=False):
    signed = account.sign_message(encode_typed_data(full_message=record["value"]))
    raw = bytes(signed.signature)
    if compact:
        # EIP-2098 yParity in the top bit of the canonical low-s field.
        vs = int.from_bytes(raw[32:64], "big") | ((raw[64] - 27) << 255)
        raw = raw[:32] + vs.to_bytes(32, "big")
    return "0x" + raw.hex()


@pytest.mark.parametrize("venue", ["risex", "risex_testnet"])
@pytest.mark.parametrize("compact", [False, True])
def test_owner_signature_exact_registerbuilder_payload(venue, compact):
    record = challenge(venue)
    typed = record["value"]
    assert typed["primaryType"] == "RegisterBuilder"
    assert typed["types"]["RegisterBuilder"] == [
        {"name": "account", "type": "address"},
        {"name": "slug", "type": "string"},
        {"name": "name", "type": "string"},
        {"name": "nonce", "type": "uint256"},
        {"name": "deadline", "type": "uint32"},
    ]
    assert typed["message"]["nonce"] == str(int(NONCE, 16))
    signature = sign(record, compact=compact)
    path, body = registration_request(
        network_for(venue), record, signature, now=NOW + 1
    )
    assert path == "/v1/builders"
    assert body == {
        "account": OWNER.address.lower(),
        "slug": "depthsight-fixture",
        "name": "DepthSight",
        "nonce": NONCE,
        "deadline": NOW + 180,
        "signature": signature,
    }


@pytest.mark.parametrize(
    "bad",
    [
        "delegate",
        "expired",
        "cross_network",
        "nonce",
        "slug",
        "name",
        "message",
        "domain",
        "signature",
    ],
)
def test_invalid_consent_never_builds_registration_request(bad):
    record = challenge()
    signature = sign(record)
    network, now = network_for("risex_testnet"), NOW + 1
    if bad == "delegate":
        signature = sign(record, DELEGATE)
    elif bad == "expired":
        now = record["expires_at"]
    elif bad == "cross_network":
        network = network_for("risex")
    elif bad in {"nonce", "slug", "name"}:
        record[bad] += "a"
    elif bad == "message":
        record["value"]["message"]["slug"] = "other"
    elif bad == "domain":
        record["value"]["domain"]["chainId"] = 4153
    elif bad == "signature":
        signature = "0x" + "00" * 65
    with pytest.raises(NativeVenueError):
        registration_request(network, record, signature, now=now)


@pytest.mark.parametrize(
    "fields",
    [
        {"slug": "builder-test"},
        {"slug": "-start"},
        {"slug": "a__b"},
        {"slug": "Upper"},
        {"slug": "ab"},
        {"name": ""},
        {"name": "Unsafe\nlabel"},
        {"nonce": "not-hex"},
        {"ttl": 301},
        {"authorization": "0x" + "b1" * 20},
    ],
)
def test_bad_registration_inputs_have_no_browser_challenge(fields):
    with pytest.raises(NativeVenueError):
        challenge(**fields)


def proof():
    record = challenge()
    ack = {
        "builder_id": 21,
        "slug": record["slug"],
        "name": record["name"],
        "tx_hash": "0x" + "12" * 32,
        "block_number": "200",
    }
    current = {
        "builder": {
            "builder_id": 21,
            "fee_recipient": record["owner"],
            "is_active": True,
            "slug": record["slug"],
            "name": record["name"],
        }
    }
    return record, ack, current


def test_registration_result_requires_active_exact_owner_readback():
    record, ack, current = proof()
    result = registration_result(network_for("risex_testnet"), record, ack, current)
    assert result == {
        "network": "testnet",
        "chain_id": 11155931,
        "fee_recipient": OWNER.address.lower(),
        "slug": record["slug"],
        "name": record["name"],
        "builder_id": 21,
        "tx_hash": ack["tx_hash"],
        "block_number": "200",
    }
    old = registered_builder(
        network_for("risex_testnet"),
        account=record["owner"],
        slug=record["slug"],
        builder_response=current,
    )
    assert old["builder_id"] == 21 and "tx_hash" not in old


@pytest.mark.parametrize(
    "bad", ["id", "recipient", "inactive", "slug", "name", "ack", "tx", "block"]
)
def test_unmatched_builder_registration_ack_or_readback_is_refused(bad):
    record, ack, current = proof()
    if bad == "id":
        current["builder"]["builder_id"] = 25
    elif bad == "recipient":
        current["builder"]["fee_recipient"] = DELEGATE.address
    elif bad == "inactive":
        current["builder"]["is_active"] = False
    elif bad in {"slug", "name"}:
        current["builder"][bad] = "other"
    elif bad == "ack":
        ack["builder_id"] = 0
    elif bad == "tx":
        ack["tx_hash"] = "0x" + "00" * 32
    elif bad == "block":
        ack["block_number"] = "0"
    with pytest.raises(NativeVenueError):
        registration_result(network_for("risex_testnet"), record, ack, current)


def test_existing_placeholder_builder_can_be_read_but_not_newly_registered():
    record, _, current = proof()
    current["builder"]["slug"] = "builder-21"
    found = registered_builder(
        network_for("risex_testnet"),
        account=record["owner"],
        slug="builder-21",
        builder_response=current,
    )
    assert found["builder_id"] == 21 and found["slug"] == "builder-21"
    with pytest.raises(NativeVenueError):
        challenge(slug="builder-21")
