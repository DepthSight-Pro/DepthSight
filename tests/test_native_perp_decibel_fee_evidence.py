# ruff: noqa: E402 -- optional dependency checks precede provider imports.
from copy import deepcopy
from decimal import Decimal
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from bot_module.exchanges.native.catalog import (
    NativeVenueError,
    network_for,
    parse_decibel_catalog,
)
from tests.optional_dependencies import require_optional_package

require_optional_package("hub_private", allow_module_level=True)

from hub_private.decibel_fee_evidence import (
    DECIBEL_MAINNET_PACKAGE as PACKAGE,
    NATIVE_APTOS_USDC as USDC,
    independently_verify_decibel_fee,
    proved_fee_basis,
)
from hub_private.native_fee_evidence import FeePolicy


def event(module, kind, fields):
    return {"type": PACKAGE + "::" + module + "::" + kind, "data": fields}


class VerifiedDecibelFeeTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.policy = FeePolicy(
            network_for("decibel"), PACKAGE, PACKAGE, "0xba", USDC, True
        )
        self.market = parse_decibel_catalog(
            [
                {
                    "market_addr": "0xda",
                    "market_name": "ETH/USD",
                    "asset_type": "perp",
                    "mode": "Open",
                    "px_decimals": 6,
                    "sz_decimals": 5,
                    "tick_size": 10000,
                    "lot_size": 50,
                    "min_size": 50,
                }
            ]
        ).resolve("ETHUSDT")
        trade = event(
            "perp_positions",
            "TradeEvent",
            {
                "__variant__": "V2",
                "account": "0xab",
                "market": {"inner": "0xda"},
                "source": {"__variant__": "OrderFill"},
                "action": {"__variant__": "OpenLong"},
                "fill_id": "7",
                "is_taker": True,
                "size": "15000",
                "order_id": {"vec": [{"order_id": "10"}]},
                "builder_code": {"vec": [{"builder": "0xba", "fees": "50"}]},
                "fee_distribution": {
                    "__variant__": "RegularTrade_V1",
                    "builder_or_referrer_fees": {
                        "vec": [
                            {"__variant__": "V1", "address": "0xba", "fees": "3125"}
                        ]
                    },
                },
            },
        )
        scoped_credit = event(
            "collateral_balance_sheet",
            "CollateralBalanceChangeEvent",
            {
                "__variant__": "V1",
                "asset_type": {"inner": USDC},
                "balance_type": {"__variant__": "Cross", "account": "0xba"},
                "delta": "3125",
                "change_type": {"__variant__": "Fee"},
            },
        )
        another = deepcopy(trade)
        a = another["data"]
        a.update(
            account="0xad",
            is_taker=False,
            fill_id="8",
            builder_code={"vec": []},
            action={"__variant__": "OpenShort"},
        )
        a["fee_distribution"]["builder_or_referrer_fees"] = {"vec": []}
        self.tx = {
            "hash": "0x" + "ad" * 32,
            "type": "user_transaction",
            "version": "581",
            "success": True,
            "timestamp": "64000000",
            "events": [scoped_credit, trade, another],
        }
        self.hist = [
            {
                "transaction_version": "581",
                "transaction_unix_ms": "64000",
                "market": "0xda",
                "fees_usd": "0.003125",
                "fills": 1,
            }
        ]

    def prove(self, tx=None, hist=None, **more):
        args = dict(
            policy=self.policy,
            chain_id=1,
            version=581,
            event_index=1,
            market=self.market,
            expected_subaccount="0xab",
            expected_fill_id="7",
            scoped_builder_history=self.hist if hist is None else hist,
        )
        return proved_fee_basis(self.tx if tx is None else tx, **{**args, **more})

    def test_verified_amount_and_replay_identity_from_actual_collateral_credit(self):
        fee = self.prove()
        self.assertEqual(fee.amount, Decimal("0.003125"))
        self.assertNotEqual(fee.scoped_trade_id, fee.scoped_payment_id)
        self.assertEqual(self.prove().scoped_payment_id, fee.scoped_payment_id)

    def test_rejects_other_assets_recipients_credits_and_duplicate_fill(self):
        for field, new in (
            ("asset_type", {"inner": "0xdc"}),
            ("balance_type", {"__variant__": "Cross", "account": "0xcd"}),
            ("delta", "-3125"),
            ("delta", "3200"),
            ("change_type", {"__variant__": "UserMovement"}),
        ):
            candidate = deepcopy(self.tx)
            candidate["events"][0]["data"][field] = new
            with self.assertRaises(NativeVenueError):
                self.prove(candidate)
        for dupe in (0, 1):
            candidate = deepcopy(self.tx)
            candidate["events"].append(deepcopy(self.tx["events"][dupe]))
            with self.assertRaises(NativeVenueError):
                self.prove(candidate)

    def test_referrer_only_or_aggregate_history_is_not_a_builder_cashflow_proof(self):
        for patch in (
            {"fills": 2},
            {"fees_usd": "0.003130"},
            {"market": "0xff"},
            {"transaction_unix_ms": 64001},
        ):
            with self.assertRaises(NativeVenueError):
                self.prove(hist=[{**self.hist[0], **patch}])
        with self.assertRaises(NativeVenueError):
            self.prove(hist=[])
        tx = deepcopy(self.tx)
        tx["events"][1]["data"]["builder_code"] = {"vec": []}
        with self.assertRaises(NativeVenueError):
            self.prove(tx)

    async def test_read_from_independent_rpc_and_builder_reader(self):
        rpc = AsyncMock()
        rpc.chain_id.return_value = 1
        rpc.transaction_by_version.return_value = self.tx
        history = AsyncMock(return_value=self.hist)
        args = dict(
            policy=self.policy,
            version=581,
            event_index=1,
            market=self.market,
            expected_subaccount="0xab",
            expected_fill_id="7",
        )
        fee = await independently_verify_decibel_fee(rpc, history, **args)
        self.assertEqual(fee.amount, Decimal("0.003125"))
        rpc.transaction_by_version.assert_awaited_once_with(581)
        history.assert_awaited_once_with(581)
        rpc.reset_mock()
        rpc.chain_id.return_value = 2
        with self.assertRaises(NativeVenueError):
            await independently_verify_decibel_fee(rpc, history, **args)
        rpc.transaction_by_version.assert_not_awaited()
