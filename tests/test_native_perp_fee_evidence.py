# ruff: noqa: E402 -- optional dependency checks precede provider imports.
from dataclasses import replace
from decimal import Decimal
from unittest import TestCase

from bot_module.exchanges.native.catalog import NativeVenueError, network_for
from tests.optional_dependencies import require_optional_package

require_optional_package("hub_private", allow_module_level=True)

from hub_private.native_fee_evidence import FeePayment, FeePolicy, Fill, credit_basis


class NativeFeeProofTests(TestCase):
    def setUp(self):
        self.net = network_for("decibel")
        tx = "0x" + "a8" * 32
        self.p = FeePolicy(self.net, "0x11", "0x12", "0x13", "0x14", True)
        self.fill = Fill(
            self.net,
            1,
            True,
            "0x11",
            tx,
            4,
            "fill-123",
            "0x15",
            "0x28",
            "BUY",
            Decimal("2.3"),
        )
        self.fee = FeePayment(
            self.net,
            1,
            True,
            "0x12",
            tx,
            5,
            4,
            "fill-123",
            "0x15",
            "0x13",
            "0x14",
            Decimal("0.0143"),
        )

    def test_positive_basis_has_stable_namespaced_trade_and_payment_ids(self):
        basis = credit_basis(self.p, self.fill, self.fee)
        self.assertEqual(basis.amount, Decimal("0.0143"))
        self.assertEqual(basis, credit_basis(self.p, self.fill, self.fee))
        other_fill = replace(self.fill, execution_index=8, native_fill_id="second")
        other_fee = replace(
            self.fee, execution_index=8, native_fill_id="second", fee_index=9
        )
        other = credit_basis(self.p, other_fill, other_fee)
        self.assertNotEqual(basis.scoped_trade_id, other.scoped_trade_id)
        self.assertNotEqual(basis.scoped_payment_id, other.scoped_payment_id)

    def test_rejects_unfinalized_test_excess_wrong_or_unattributed_fee(self):
        cases = [
            (replace(self.p, enabled=False), self.fill, self.fee),
            (
                replace(self.p, network=network_for("decibel_testnet")),
                self.fill,
                self.fee,
            ),
            (self.p, replace(self.fill, finalized=False), self.fee),
            (self.p, self.fill, replace(self.fee, amount=Decimal("0"))),
            (self.p, self.fill, replace(self.fee, recipient="0x20")),
            (self.p, self.fill, replace(self.fee, payer="0x20")),
            (self.p, self.fill, replace(self.fee, asset="0x20")),
            (self.p, self.fill, replace(self.fee, execution_index=6)),
            (self.p, self.fill, replace(self.fee, native_fill_id="")),
        ]
        for policy, fill, payment in cases:
            with self.subTest(payment=payment), self.assertRaises(NativeVenueError):
                credit_basis(policy, fill, payment)
