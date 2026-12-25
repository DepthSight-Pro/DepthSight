# ruff: noqa: E402 -- optional dependency checks precede provider imports.
from dataclasses import replace
from decimal import Decimal
from unittest import TestCase

from sqlalchemy import Column, MetaData, Numeric, String, Table, create_engine, select

from bot_module.exchanges.native.catalog import NativeVenueError, aptos_address
from tests.optional_dependencies import require_optional_package

require_optional_package("hub_private", allow_module_level=True)

from hub_private.native_fee_evidence import FeeBasis
from hub_private.native_fee_ledger import (
    FxAttestation,
    insert_receipt_statement,
    receipt_values,
)


class NativeReceiptLedgerTests(TestCase):
    def setUp(self):
        self.fx = FxAttestation(
            Decimal("1.000001"), "isolated deterministic FX fixture"
        )
        self.asset = aptos_address("0x15")
        self.proof = FeeBasis(
            "a" * 64,
            "b" * 64,
            "USDC",
            Decimal("0.0012"),
            "decibel",
            "mainnet",
            1,
            self.asset,
        )

    def test_proof_cannot_be_rebound_to_another_network_or_asset(self):
        args = dict(
            report_id="r1",
            exchange="decibel",
            asset=self.asset,
            fee=self.proof,
            fx=self.fx,
        )
        data = receipt_values(**args)
        self.assertEqual(data["amount_usdt_equiv"], Decimal("0.001200001200000000"))
        for updates in (
            {"exchange": "risex"},
            {"exchange": "decibel_testnet"},
            {"asset": aptos_address("0x16")},
            {"fee": replace(self.proof, network="testnet", chain_id=2)},
        ):
            with self.assertRaises(NativeVenueError):
                receipt_values(**{**args, **updates})

    def test_store_does_not_reassign_or_duplicate_fills_and_payments(self):
        md = MetaData()
        table = Table(
            "receipts",
            md,
            Column("report_id", String(36)),
            Column("payment_id", String(64), primary_key=True),
            Column("trade_id", String(64), unique=True),
            Column("venue", String(15)),
            Column("network", String(12)),
            Column("asset", String(70)),
            Column("amount_usdc", Numeric(36, 18)),
            Column("amount_usdt_equiv", Numeric(36, 18)),
            Column("fx_provenance", String(200)),
        )
        db = create_engine("sqlite:///:memory:")
        md.create_all(db)
        row = receipt_values(
            report_id="report-1",
            exchange="decibel",
            asset=self.asset,
            fee=self.proof,
            fx=self.fx,
        )
        try:
            with db.begin() as connection:
                connection.execute(insert_receipt_statement(table, **row))
                connection.execute(
                    insert_receipt_statement(table, **{**row, "report_id": "report-2"})
                )
                connection.execute(
                    insert_receipt_statement(table, **{**row, "payment_id": "x" * 64})
                )
                connection.execute(
                    insert_receipt_statement(table, **{**row, "trade_id": "q" * 64})
                )
                saved = connection.execute(select(table.c.report_id)).all()
            self.assertEqual([r.report_id for r in saved], ["report-1"])
        finally:
            db.dispose()

    def test_migration_upgrade_and_downgrade_only_on_ephemeral_database(self):
        import importlib.util
        from pathlib import Path
        from alembic.migration import MigrationContext
        from alembic.operations import Operations
        from sqlalchemy import inspect

        path = (
            Path(__file__).resolve().parents[1]
            / "alembic/versions/47b63d18ac90_native_perp_fee_receipts.py"
        )
        spec = importlib.util.spec_from_file_location(
            "native_receipts_fixture_migration", path
        )
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        db = create_engine("sqlite:///:memory:")
        md = MetaData()
        Table("hub_telemetry_reports", md, Column("id", String(36), primary_key=True))
        md.create_all(db)
        try:
            with (
                db.begin() as connection,
                Operations.context(MigrationContext.configure(connection)),
            ):
                migration.upgrade()
                self.assertIn(
                    "native_perp_fee_receipts", inspect(connection).get_table_names()
                )
                self.assertEqual(
                    inspect(connection).get_unique_constraints(
                        "native_perp_fee_receipts"
                    )[0]["column_names"],
                    ["trade_id"],
                )
                migration.downgrade()
                self.assertNotIn(
                    "native_perp_fee_receipts", inspect(connection).get_table_names()
                )
                self.assertIn(
                    "hub_telemetry_reports", inspect(connection).get_table_names()
                )
        finally:
            db.dispose()
