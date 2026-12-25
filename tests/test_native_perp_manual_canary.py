from dataclasses import replace
from decimal import Decimal
from unittest.mock import AsyncMock, Mock

from unittest import IsolatedAsyncioTestCase

from bot_module.exchanges.native.catalog import Market, NativeVenueError, network_for
from bot_module.exchanges.native.execution import IndeterminateOrder
from bot_module.exchanges.native.hedge_contract import VerifiedMark, native_hedge_pair
from bot_module.exchanges.native.manual_canary import (
    inspect_manual_canary_outcome,
    prepare_manual_canary,
)

NOW = 1_800_000_000_000
ENV = {
    "ACTIVE_TRADING_ENVIRONMENT": "testnet",
    "DEPTH_NATIVE_TESTNET_RUNTIME": "verified-binding-only",
    "HUB_TRADING_OWNERSHIP": "native-testnet",
    "DEPTH_NATIVE_MANUAL_CANARY": "read-only-preflight",
}


def _case():
    d = Decimal
    marks, readers, scopes = [], [], []
    for venue, lot, ref in (("risex", ".002", "1"), ("decibel", ".003", "2")):
        network = network_for(venue + "_testnet")
        market = Market(
            ref, "ETH/USDC", "ETH", d(".01"), d(lot), d(lot), "OPEN", "crypto"
        )
        scope = f"{venue}:testnet:" + ref * 48
        marks.append(VerifiedMark(network, market, d("1000"), NOW - 1000))
        readers.append(
            Mock(
                spec_set=[
                    "network",
                    "account_scope",
                    "obligations",
                    "terminal_hedge_order",
                ],
                network=network,
                account_scope=AsyncMock(return_value=scope),
                obligations=AsyncMock(return_value=({}, {})),
                terminal_hedge_order=AsyncMock(),
            )
        )
        scopes.append(scope)
    return dict(
        marks=marks,
        readers=readers,
        expected_scopes=scopes,
        durable_ids=("a" * 32, "b" * 32),
        buy_first=True,
        target_size=".006",
        slippage_bps=20,
        max_reference_notional_usdc="10",
        clock_ms=lambda: NOW,
        env=dict(ENV),
    )


def callback(leg, *, quantity, status):
    return {
        "status": status,
        "clientOrderId": leg.client_id,
        "symbol": leg.mark.market.symbol,
        "marketId": leg.mark.market.native_id,
        "price": str(leg.bound),
        "side": "BUY" if leg.buy else "SELL",
        "quoteAsset": "USDC",
        "reduceOnly": False,
        "orderId": leg.client_id,
        "executedQty": quantity,
        "origQty": str(leg.quantity),
        "avgPrice": str(leg.mark.price),
    }


class ManualCanaryTests(IsolatedAsyncioTestCase):
    async def test_preflight_is_read_only_and_cannot_open_live_launch(self):
        case = _case()
        plan = await prepare_manual_canary(**case)
        left, right = plan.legs
        self.assertIs(left.buy, True)
        self.assertIs(right.buy, False)
        self.assertEqual(
            (left.quantity, right.quantity), (Decimal(".006"), Decimal(".006"))
        )
        self.assertEqual((left.bound, right.bound), (Decimal("1002"), Decimal("998")))
        self.assertEqual(
            plan.reference_notionals_usdc, (Decimal("6.012"), Decimal("6"))
        )
        for reader in case["readers"]:
            reader.obligations.assert_awaited_once()
            reader.terminal_hedge_order.assert_not_called()
        with self.assertRaisesRegex(
            NativeVenueError,
            "^RISEx and Decibel Testnet hedge execution is disabled on this Hub$",
        ):
            native_hedge_pair(
                "risex_testnet", "decibel_testnet", size_mode="SYNC_STEP", live=True
            )

    async def test_fail_closed_without_exact_isolation_and_rewards_off(self):
        for env in (
            {},
            {**ENV, "ACTIVE_TRADING_ENVIRONMENT": "mainnet"},
            {**ENV, "DEPTH_NATIVE_BUILDER_FEE_CREDIT_ENABLED": "true"},
            {**ENV, "DEPTH_NATIVE_BUILDER_FEE_CREDIT_ENABLED": "yes"},
        ):
            with self.subTest(env=env):
                case = _case()
                with self.assertRaisesRegex(NativeVenueError, "rewards off"):
                    await prepare_manual_canary(**{**case, "env": env})
                for reader in case["readers"]:
                    reader.account_scope.assert_not_called()

    async def test_forged_endpoints_and_wrong_owner_are_refused(self):
        case = _case()
        original = case["marks"][0]
        case["marks"][0] = replace(
            original,
            network=replace(original.network, rest_url="https://example.invalid"),
        )
        with self.assertRaisesRegex(NativeVenueError, "pinned"):
            await prepare_manual_canary(**case)
        case["marks"][0] = original
        reader = case["readers"][0]
        reader.account_scope.return_value = "risex:testnet:" + "9" * 48
        with self.assertRaisesRegex(NativeVenueError, "outside"):
            await prepare_manual_canary(**case)
        reader.obligations.assert_not_called()

    async def test_nonflat_or_incomplete_accountwide_checkpoint_is_refused(self):
        for obligations in (
            ({"other-market": (Decimal("1"), Decimal("100"))}, {}),
            ({}, {("another-market", True, "9"): ("SELL", True)}),
            ({}, None),
        ):
            with self.subTest(obligations=obligations):
                case = _case()
                case["readers"][1].obligations.return_value = obligations
                with self.assertRaisesRegex(NativeVenueError, "flat accounts"):
                    await prepare_manual_canary(**case)

    async def test_no_rounding_or_unbounded_or_stale_canary(self):
        for updates, pattern in (
            ({"clock_ms": lambda: NOW + 4000}, "current marks"),
            ({"clock_ms": lambda: NOW - 1500}, "current marks"),
            ({"durable_ids": ("a" * 32, "a" * 32)}, "distinct"),
            ({"target_size": ".007"}, "common lot"),
            ({"max_reference_notional_usdc": "101"}, "exceed 100"),
            ({"max_reference_notional_usdc": "6.011"}, "reference-notional cap"),
        ):
            with self.subTest(pattern=pattern):
                with self.assertRaisesRegex(NativeVenueError, pattern):
                    await prepare_manual_canary(**{**_case(), **updates})

    async def test_terminal_proofs_do_not_hide_residual_or_retry(self):
        case = _case()
        plan = await prepare_manual_canary(**case)
        left, right = case["readers"]
        left.terminal_hedge_order.return_value = callback(
            plan.legs[0], quantity=".006", status="FILLED"
        )
        right.terminal_hedge_order.return_value = callback(
            plan.legs[1], quantity="0", status="CANCELED"
        )
        result = await inspect_manual_canary_outcome(
            plan, case["readers"], env=case["env"]
        )
        self.assertEqual(
            (result.state, result.net_base), ("UNBALANCED", Decimal(".006"))
        )
        for leg, reader in zip(plan.legs, case["readers"]):
            reader.terminal_hedge_order.assert_awaited_once_with(
                leg.mark.market.symbol, leg.client_id
            )
        right.terminal_hedge_order.return_value["marketId"] = "wrong"
        with self.assertRaisesRegex(IndeterminateOrder, "signed market"):
            await inspect_manual_canary_outcome(plan, case["readers"], env=case["env"])

    async def test_incomplete_terminal_receipt_does_not_claim_flat(self):
        case = _case()
        plan = await prepare_manual_canary(**case)
        for leg, reader in zip(plan.legs, case["readers"]):
            reader.terminal_hedge_order.return_value = callback(
                leg, quantity="0", status="CANCELED"
            )
        case["readers"][1].terminal_hedge_order.return_value["status"] = "NEW"
        with self.assertRaisesRegex(NativeVenueError, "cannot be determined"):
            await inspect_manual_canary_outcome(plan, case["readers"], env=case["env"])
