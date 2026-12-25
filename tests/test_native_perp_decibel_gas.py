# ruff: noqa: E402 -- optional dependency checks precede provider imports.
"""Actual SDK BCS gas preflight and exact submit rejection boundary (offline)."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from tests.optional_dependencies import require_optional_package

require_optional_package("aptos_sdk", allow_module_level=True)
require_optional_package("decibel", allow_module_level=True)

from aptos_sdk.account import Account
from aptos_sdk.async_client import ApiError
from aptos_sdk.transactions import RawTransaction

from bot_module.exchanges.native.accounts import NativeAccounts
from bot_module.exchanges.native.catalog import aptos_address, network_for
from bot_module.exchanges.native.decibel_gateway import (
    DecibelGateway,
    _GAS_REJECTION_MESSAGE,
)
from bot_module.exchanges.native.decibel_gas import DECIBEL_GAS_FLOOR
from bot_module.exchanges.native.execution import IndeterminateOrder, RequestScope
from bot_module.exchanges.native.ownership_bridge import (
    NativeWriteNotSent,
    NativeWriteRejected,
)
from bot_module.exchanges.native.public import NativePublicMarket

NOW = 1_798_120_000
EXACT = {
    "message": _GAS_REJECTION_MESSAGE,
    "error_code": "vm_error",
    "vm_error_code": 5,
}


def fixture(balance=199477900):
    net = network_for("decibel_testnet")
    key = Account.generate()
    delegate = aptos_address(str(key.address()))
    accounts = NativeAccounts(
        NativePublicMarket("decibel_testnet"), account="0x11", owner_wallet="0x22"
    )
    rest = AsyncMock()
    rest.base_url = "https://fixture.invalid/v1"
    rest.info.return_value = {
        "chain_id": net.chain_id,
        "ledger_version": "1004011442",
        "ledger_timestamp": str(NOW * 1000000),
    }
    rest.view.return_value = json.dumps([str(balance)])
    rest.client.get.return_value = SimpleNamespace(
        status_code=200, json=lambda: {"gas_estimate": 100}
    )
    journal = AsyncMock()
    gateway = DecibelGateway(
        accounts=accounts,
        scope=RequestScope(
            net, accounts.account, delegate, True, accounts.owner_wallet
        ),
        delegate_key=str(key.private_key),
        journal=journal,
        rest_client=rest,
        clock=lambda: NOW,
    )
    payload = {
        "function": gateway.package
        + "::dex_accounts_entry::cancel_order_to_subaccount",
        "type_arguments": [],
        "arguments": [accounts.account, "123", aptos_address("0x44")],
    }

    async def raw(sender, compiled):
        assert str(sender.address()) == str(key.address())
        return RawTransaction(
            key.address(), 7, compiled, 2_000_000, 100, NOW + 90, net.chain_id
        )

    rest.create_bcs_transaction.side_effect = raw

    async def simulate(tx, sender, estimate_gas_usage):
        assert str(tx.sender) == str(key.address()) and tx.sequence_number == 7
        return [
            {
                "type": "user_transaction",
                "sender": delegate,
                "sequence_number": "7",
                "success": True,
                "gas_used": "5221",
                "gas_unit_price": "100",
                "payload": {"type": "entry_function_payload", **payload},
            }
        ]

    rest.simulate_transaction.side_effect = simulate

    async def send(signed):
        assert signed.transaction.max_gas_amount == DECIBEL_GAS_FLOOR
        assert signed.transaction.gas_unit_price == 100
        return signed.hash()

    rest.submit_bcs_transaction.side_effect = send

    async def committed(h):
        return {
            "success": True,
            "type": "user_transaction",
            "hash": h,
            "sender": delegate,
        }

    rest.transaction_by_hash.side_effect = committed
    return gateway, rest, journal, payload


@pytest.mark.asyncio
async def test_known_actual_balance_after_first_entry_can_sign_reduction_at_simulated_cap():
    # Actual observed receipt burned 5,221 gas units at 100 octas. The old
    # signed max2m * 100 required 2 APT, so funds 1.994779 couldn't submit TP/SL.
    gate, rest, journal, payload = fixture()
    signed = await gate._prepare_gas_submission(payload)
    assert signed.transaction.max_gas_amount == 50_000
    assert rest.simulate_transaction.await_count == 2
    assert (
        rest.simulate_transaction.await_args_list[0].kwargs["estimate_gas_usage"]
        is True
    )
    assert (
        rest.simulate_transaction.await_args_list[1].kwargs["estimate_gas_usage"]
        is False
    )
    rest.submit_bcs_transaction.assert_not_awaited()
    journal.reserve_once.assert_not_awaited()
    await gate._submit_transaction_once(payload, signed=signed)
    assert rest.submit_bcs_transaction.await_count == 1
    rest.view.assert_awaited()


@pytest.mark.asyncio
async def test_new_risk_keeps_actual_plan_reserve_but_reduction_does_not():
    gate, rest, journal, payload = fixture(balance=10_000_000)
    with pytest.raises(NativeWriteNotSent, match="gas reserve insufficient"):
        await gate._prepare_gas_submission(payload, future_operations=18)
    rest.submit_bcs_transaction.assert_not_awaited()
    signed = await gate._prepare_gas_submission(payload)
    assert signed.transaction.max_gas_amount == 50_000


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,body,stage,exact",
    [
        (400, EXACT, "submit", True),
        (400, {**EXACT, "vm_error_code": 6}, "submit", False),
        (400, {**EXACT, "message": EXACT["message"] + " unknown"}, "submit", False),
        (502, EXACT, "submit", False),
        (400, EXACT, "wait", False),
        (400, EXACT, "receipt", False),
    ],
)
async def test_only_exact_actual_submit_gas_validation_is_definite_rejection(
    status, body, stage, exact
):
    gate, rest, journal, payload = fixture()
    signed = await gate._prepare_gas_submission(payload)
    error = ApiError(json.dumps(body), status)
    method = {
        "submit": rest.submit_bcs_transaction,
        "wait": rest.wait_for_transaction,
        "receipt": rest.transaction_by_hash,
    }[stage]
    method.side_effect = error
    with pytest.raises(NativeWriteRejected if exact else IndeterminateOrder):
        await gate._submit_transaction_once(payload, signed=signed)
    assert rest.submit_bcs_transaction.await_count == 1


@pytest.mark.asyncio
async def test_mismatched_simulated_payload_and_stale_balance_fail_unsent():
    gate, rest, journal, payload = fixture()
    original = rest.simulate_transaction.side_effect

    async def wrong(*args, **kw):
        rows = await original(*args, **kw)
        rows[0]["payload"] = {
            **rows[0]["payload"],
            "arguments": [payload["arguments"][0], "999", payload["arguments"][2]],
        }
        return rows

    rest.simulate_transaction.side_effect = wrong
    with pytest.raises(NativeWriteNotSent, match="payload differs"):
        await gate._prepare_gas_submission(payload)
    rest.submit_bcs_transaction.assert_not_awaited()
    rest.info.return_value["ledger_timestamp"] = str((NOW - 31) * 1000000)
    with pytest.raises(NativeWriteNotSent, match="stale"):
        await gate._prepare_gas_submission(payload)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes,message",
    [
        (
            {"success": False, "vm_status": "Move abort in market module"},
            "rejected the exact draft: Move abort in market module",
        ),
        ({"type": "pending_transaction"}, "unexpected transaction type"),
        ({"type": None}, "unexpected transaction type"),
        ({"sender": "0x77"}, "sender differs"),
        ({"sequence_number": "8"}, "sequence differs"),
        ({"success": False}, "VM status unavailable"),
    ],
)
async def test_simulation_diagnostics_keep_exact_draft_denials(changes, message):
    gate, rest, journal, payload = fixture()
    simulate = rest.simulate_transaction.side_effect

    async def failed(*a, **kw):
        rows = await simulate(*a, **kw)
        rows[0].update(changes)
        return rows

    rest.simulate_transaction.side_effect = failed
    with pytest.raises(NativeWriteNotSent) as exc:
        await gate._prepare_gas_submission(payload, future_operations=18)
    assert "Gas estimate stage" in str(exc.value)
    assert message in str(exc.value)
    rest.submit_bcs_transaction.assert_not_awaited()
    journal.reserve_once.assert_not_awaited()


@pytest.mark.asyncio
async def test_exact_final_simulation_failure_diagnostic_distinct_from_estimate():
    gate, rest, journal, payload = fixture()
    simulate = rest.simulate_transaction.side_effect

    async def failed(*a, **kw):
        rows = await simulate(*a, **kw)
        if not kw["estimate_gas_usage"]:
            rows[0].update(success=False, vm_status="OUT_OF_GAS")
        return rows

    rest.simulate_transaction.side_effect = failed
    with pytest.raises(NativeWriteNotSent, match="Exact gas cap stage:.*OUT_OF_GAS"):
        await gate._prepare_gas_submission(payload)
    rest.submit_bcs_transaction.assert_not_awaited()
    journal.reserve_once.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("fee_units", [0, 500])
async def test_actual_aptos_bcs_simulation_schema_omits_outer_type(fee_units):
    from bot_module.exchanges.native.catalog import parse_decibel_catalog
    from bot_module.exchanges.native.signing import decibel_perp_order

    gate, rest, journal, payload = fixture()
    market = parse_decibel_catalog(
        [
            {
                "asset_type": "perp",
                "market_addr": "0x44",
                "market_name": "BTC/USD",
                "px_decimals": 6,
                "sz_decimals": 5,
                "tick_size": 10000,
                "lot_size": 1,
                "min_size": 1,
                "mode": "Open",
            }
        ]
    ).resolve("BTCUSDT")
    payload.clear()
    payload.update(
        decibel_perp_order(
            gate.scope.network,
            package=gate.package,
            market=market,
            subaccount=gate.scope.account,
            price="48633",
            amount=".00342",
            buy=True,
            tif=2,
            reduce_only=False,
            client_order_id="x-entry-fixture",
            builder="0x55" if fee_units else None,
            fee_bps="5" if fee_units else "0",
            approved_fee_units=fee_units,
        )
    )
    simulate = rest.simulate_transaction.side_effect

    async def absent_type(*a, **kw):
        rows = await simulate(*a, **kw)
        del rows[0]["type"]
        return rows

    rest.simulate_transaction.side_effect = absent_type
    signed = await gate._prepare_gas_submission(payload, future_operations=18)
    assert signed.transaction.max_gas_amount == 50_000
    assert rest.simulate_transaction.await_count == 2
    rest.submit_bcs_transaction.assert_not_awaited()
    journal.reserve_once.assert_not_awaited()
