# ruff: noqa: E402 -- optional dependency checks precede provider imports.
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal

import pytest
from bot_module.exchanges.native.catalog import NativeVenueError, network_for
from tests.optional_dependencies import require_optional_package

require_optional_package("hub_private", allow_module_level=True)

from hub_private.decibel_fee_evidence import (
    DECIBEL_MAINNET_PACKAGE,
    NATIVE_APTOS_USDC,
    proved_fee_basis,
)
from hub_private.native_fee_evidence import FeePolicy
from hub_private.native_testnet_mining_diagnostic import (
    DiagnosticLedger,
    TESTNET_PACKAGE,
    TESTNET_USDC,
    prove_decibel_testnet,
)
from tests import test_native_perp_decibel_fee_evidence as baseline


@pytest.fixture
def specimen():
    specimen = baseline.VerifiedDecibelFeeTests()
    specimen.setUp()
    for event in specimen.tx["events"]:
        event["type"] = event["type"].replace(DECIBEL_MAINNET_PACKAGE, TESTNET_PACKAGE)
        if "asset_type" in event["data"]:
            event["data"]["asset_type"]["inner"] = TESTNET_USDC
        if "size" in event["data"]:
            event["data"]["price"] = "2000000000"
    return specimen


def prove(s, **kw):
    return prove_decibel_testnet(
        s.tx,
        **{
            "chain_id": 2,
            "version": 581,
            "event_index": 1,
            "market": s.market,
            "expected_subaccount": "0xab",
            "expected_fill_id": "7",
            "expected_order_id": "10",
            "builder_recipient": "0xba",
            "scoped_builder_history": s.hist,
            **kw,
        },
    )


def test_testnet_actual_credit_and_idempotent_simulation(specimen):
    result = prove(specimen)
    assert result.fee_test_usdc == Decimal("0.003125")
    assert result.notional_test_usdc == Decimal("300")
    ledger = DiagnosticLedger()
    assert ledger.add(result)
    assert not ledger.add(prove(specimen))
    with pytest.raises(NativeVenueError):
        ledger.add(replace(result, fee_test_usdc=Decimal("1")))
    scenario = ledger.simulate(
        usd_per_test_usdc="1",
        exchange_multiplier="1",
        nft_bonus="0.5",
        other_network_points="0.0046875",
        daily_emission="100",
    )
    assert scenario["hypothetical_points"] == Decimal("0.0046875")
    assert scenario["hypothetical_depth"] == Decimal("50")
    assert scenario["unique_executions"] == 1
    assert scenario["actual_rewards"] is False and scenario["nft_issued"] is False


@pytest.mark.parametrize(
    "kw",
    [
        {"chain_id": 1},
        {"expected_order_id": "11"},
        {"expected_fill_id": "8"},
        {"builder_recipient": "0xff"},
        {"expected_subaccount": "0xff"},
        {"scoped_builder_history": []},
    ],
)
def test_exact_diagnostic_scope(specimen, kw):
    with pytest.raises(NativeVenueError):
        prove(specimen, **kw)


@pytest.mark.parametrize(
    "mutation",
    ["asset", "package", "amount", "zero", "duplicate", "aggregate", "uncommitted"],
)
def test_diagnostic_rejects_uncertain_fee(specimen, mutation):
    tx = specimen.tx
    if mutation == "asset":
        tx["events"][0]["data"]["asset_type"]["inner"] = NATIVE_APTOS_USDC
    elif mutation == "package":
        tx["events"][1]["type"] = tx["events"][1]["type"].replace(
            TESTNET_PACKAGE, DECIBEL_MAINNET_PACKAGE
        )
    elif mutation == "amount":
        tx["events"][0]["data"]["delta"] = "3124"
    elif mutation == "zero":
        tx["events"][0]["data"]["delta"] = "0"
    elif mutation == "duplicate":
        tx["events"].append(deepcopy(tx["events"][0]))
    elif mutation == "aggregate":
        specimen.hist[0]["fills"] = 2
    elif mutation == "uncommitted":
        tx["success"] = False
    with pytest.raises(NativeVenueError):
        prove(specimen)


def test_testnet_cannot_use_production_settlement(specimen):
    policy = FeePolicy(
        network_for("decibel_testnet"),
        TESTNET_PACKAGE,
        TESTNET_PACKAGE,
        "0xba",
        TESTNET_USDC,
        True,
    )
    with pytest.raises(NativeVenueError):
        proved_fee_basis(
            specimen.tx,
            policy=policy,
            chain_id=2,
            version=581,
            event_index=1,
            market=specimen.market,
            expected_subaccount="0xab",
            expected_fill_id="7",
            scoped_builder_history=specimen.hist,
        )


def test_diagnostic_uses_market_price_precision_and_rejects_conflicting_replay(
    specimen,
):
    specimen.market = replace(specimen.market, px_decimals=4)
    specimen.tx["events"][1]["data"]["price"] = "20000000"
    payment = prove(specimen)
    assert payment.notional_test_usdc == Decimal("300")
    ledger = DiagnosticLedger()
    assert ledger.add(payment)
    specimen.tx["hash"] = "0x" + "ac" * 32
    with pytest.raises(NativeVenueError, match="Conflicting"):
        ledger.add(prove(specimen))
