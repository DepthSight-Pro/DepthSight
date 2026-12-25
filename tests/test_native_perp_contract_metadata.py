# ruff: noqa: E402 -- optional dependency checks precede provider imports.
from pathlib import Path
import json
from unittest import TestCase

from bot_module.exchanges.native.catalog import network_for
from bot_module.exchanges.native.decibel_deployments import decibel_package
from bot_module.exchanges.native.catalog import NativeVenueError
from tests.optional_dependencies import require_optional_package

require_optional_package("hub_private", allow_module_level=True)

from hub_private.risex_fee_observation import COLLECTED, FEE_MANAGER, decode_log

FIXTURES = Path(__file__).parent / "fixtures/native_perp_abi"


class NativeContractMetadataTests(TestCase):
    def test_testnet_package_and_move_abi_updated_independently_of_python_release(self):
        record = json.loads(
            (FIXTURES / "testnet-official-sdk-entrypoints.json").read_text()
        )
        package = decibel_package(network_for("decibel_testnet"))
        self.assertEqual(record["package"], package)
        rows = {row["name"]: row for row in record["abis"].values()}
        self.assertEqual(
            rows["place_order_to_subaccount"]["params"][-1], "0x1::option::Option<u64>"
        )
        self.assertEqual(
            rows["delegate_perp_trading_to_for_subaccount"]["params"][-1],
            "0x1::option::Option<u64>",
        )
        self.assertEqual(
            rows["approve_max_builder_fee_for_subaccount"]["params"][-1], "u64"
        )
        self.assertEqual(rows["cancel_tp_sl_order_for_position"]["params"][-1], "u128")

    def test_mainnet_fee_schemas_contain_real_collateral_not_only_rate(self):
        rows = json.loads((FIXTURES / "mainnet-fee_distribution.json").read_text())[
            "structs"
        ]
        fee = next(x for x in rows if x["name"] == "FeeWithDestination")
        self.assertEqual(
            {x["name"]: x["type"] for x in fee["variants"][0]["fields"]},
            {"address": "address", "fees": "u64"},
        )
        rows = json.loads(
            (FIXTURES / "mainnet-collateral_balance_sheet.json").read_text()
        )["structs"]
        fee = next(x for x in rows if x["name"] == "CollateralBalanceChangeEvent")
        self.assertIn("delta", {x["name"] for x in fee["variants"][0]["fields"]})
        rows = json.loads((FIXTURES / "mainnet-perp_positions.json").read_text())[
            "structs"
        ]
        fill = next(x for x in rows if x["name"] == "TradeEvent")
        self.assertTrue(
            all(
                "fee_distribution" in {f["name"] for f in v["fields"]}
                for v in fill["variants"]
            )
        )

    def test_risex_event_observation_has_no_trader_fee_credit(self):
        event = {
            "address": FEE_MANAGER,
            "topics": [COLLECTED, "0x" + f"{45:064x}", "0x" + "0" * 24 + "a0" * 20],
            "data": "0x" + f"{12345:064x}",
            "logIndex": "0x11",
            "transactionHash": "0x" + "ab" * 32,
            "blockHash": "0x" + "cd" * 32,
            "removed": False,
        }
        observation = decode_log(event, chain_id=4153, finalized_receipt=True)
        self.assertEqual(
            (observation.builder_id, observation.raw_amount, observation.log_index),
            (45, 12345, 17),
        )
        self.assertFalse(hasattr(observation, "payer"))
        for modified, chain in [
            (event, 11155931),
            ({**event, "removed": True}, 4153),
            ({**event, "address": "0x" + "ab" * 20}, 4153),
        ]:
            with self.assertRaises(NativeVenueError):
                decode_log(modified, chain_id=chain, finalized_receipt=True)

    def test_native_wallet_alembic_revisions_upgrade_and_rollback_ephemeral_database(
        self,
    ):
        import importlib.util
        import sqlalchemy as sa
        from alembic.migration import MigrationContext
        from alembic.operations import Operations

        versions = Path(__file__).resolve().parents[1] / "alembic" / "versions"

        def module_for(path):
            spec = importlib.util.spec_from_file_location(path.stem, path)
            m = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(m)
            return m

        first = module_for(versions / "74f0d26de01c_native_wallet_consent.py")
        link = module_for(versions / "51ef0fe01c28_native_testnet_key_link.py")
        self.assertEqual(link.down_revision, first.revision)
        engine = sa.create_engine("sqlite:///:memory:")
        with engine.begin() as conn:
            conn.exec_driver_sql("CREATE TABLE users (id INTEGER PRIMARY KEY)")
            conn.exec_driver_sql("CREATE TABLE api_keys (id INTEGER PRIMARY KEY)")
            op = Operations(MigrationContext.configure(conn))
            first.op = op
            link.op = op
            first.upgrade()
            link.upgrade()
            info = sa.inspect(conn)
            self.assertIn(
                "runtime_key_id",
                {c["name"] for c in info.get_columns("native_wallet_bindings")},
            )
            self.assertIn(
                "uq_native_wallet_runtime_key",
                {
                    c["name"]
                    for c in info.get_unique_constraints("native_wallet_bindings")
                },
            )
            link.downgrade()
            self.assertNotIn(
                "runtime_key_id",
                {
                    c["name"]
                    for c in sa.inspect(conn).get_columns("native_wallet_bindings")
                },
            )
            first.downgrade()
            self.assertNotIn(
                "native_wallet_sessions", sa.inspect(conn).get_table_names()
            )
        engine.dispose()
