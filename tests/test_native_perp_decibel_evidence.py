# ruff: noqa: E402 -- optional dependency checks precede provider imports.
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

from hub_private.decibel_execution_evidence import independently_read_fill


class NativeOnchainDecibelFixtureTests(IsolatedAsyncioTestCase):
    async def test_exact_trade_event_proves_execution_but_not_builder_cashflow(self):
        n = network_for("decibel_testnet")
        m = parse_decibel_catalog(
            [
                {
                    "asset_type": "perp",
                    "market_addr": "0xa2",
                    "market_name": "ETH/USD",
                    "px_decimals": 6,
                    "sz_decimals": 5,
                    "tick_size": 1000,
                    "lot_size": 100,
                    "min_size": 100,
                    "mode": "Open",
                }
            ]
        ).resolve("ETHUSDT")
        rpc = AsyncMock()
        rpc.chain_id.return_value = n.chain_id
        rpc.transaction_by_version.return_value = {
            "type": "user_transaction",
            "hash": "0x" + "a1" * 32,
            "success": True,
            "version": "4711",
            "events": [
                {
                    "type": "0x33::perp_positions::TradeEvent",
                    "data": {
                        "account": "0xb1",
                        "market": {"inner": "0xa2"},
                        "fill_id": "9898",
                        "source": {"__variant__": "OrderFill"},
                        "action": {"__variant__": "OpenLong"},
                        "is_taker": True,
                        "size": "105000",
                        "order_id": {"vec": [{"order_id": "42"}]},
                        "builder_code": {"vec": [{"builder": "0xc1", "fees": "1250"}]},
                    },
                }
            ],
        }
        arg = dict(
            network=n,
            expected_package="0x33",
            version=4711,
            event_index=0,
            market=m,
            expected_subaccount="0xb1",
            expected_fill_id="9898",
        )
        result = await independently_read_fill(rpc, **arg)
        self.assertEqual(
            (result.execution.quantity, result.order_id, result.execution.side),
            (Decimal("1.05"), "42", "BUY"),
        )
        self.assertFalse(hasattr(result, "fee_payment"))
        with self.assertRaises(NativeVenueError):
            await independently_read_fill(
                rpc, **{**arg, "expected_subaccount": "0x999"}
            )
        with self.assertRaises(NativeVenueError):
            await independently_read_fill(rpc, **{**arg, "expected_package": "0x999"})
