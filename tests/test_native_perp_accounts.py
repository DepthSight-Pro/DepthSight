from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from bot_module.exchanges.native.accounts import NativeAccounts
from bot_module.exchanges.native.catalog import NativeVenueError, parse_decibel_catalog
from bot_module.exchanges.native.public import NativePublicMarket


class NativeAccountsTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.public = NativePublicMarket("decibel_testnet")
        self.read = NativeAccounts(self.public, account="0x31", owner_wallet="0x32")
        self.market_row = {
            "asset_type": "perp",
            "market_addr": "0x55",
            "market_name": "APT/USD",
            "px_decimals": 6,
            "sz_decimals": 5,
            "tick_size": 1000,
            "lot_size": 100,
            "min_size": 100,
            "mode": "Open",
        }
        self.binding_row = {
            "subaccount_address": "0x31",
            "primary_account_address": "0x32",
            "is_active": True,
        }
        self.public.catalog = AsyncMock(
            return_value=parse_decibel_catalog([self.market_row])
        )

    async def test_read_positions_is_separated_by_account_and_quote(self):
        row = {
            "market": "0x55",
            "user": "0x31",
            "size": -2.5,
            "entry_price": "3.456",
            "is_isolated": True,
            "user_leverage": 4,
            "estimated_liquidation_price": "4.32",
            "unrealized_funding": 0,
        }
        self.public.get = AsyncMock(side_effect=[[self.binding_row], [row]])
        p = (await self.read.positions())[0]
        self.assertEqual(
            (p["symbol"], p["quoteAsset"], p["positionAmt"]),
            ("APTUSDT", "USDC", "-2.5"),
        )

    async def test_wrong_owner_denies_account_reads(self):
        self.public.get = AsyncMock(
            return_value=[{**self.binding_row, "primary_account_address": "0x99"}]
        )
        with self.assertRaises(NativeVenueError):
            await self.read.positions()
        self.assertEqual(self.public.get.await_args.args[0], "/api/v1/subaccounts")

    async def test_inconsistent_partial_open_order_snapshot_denied(self):
        row = {
            "asset_type": "perp",
            "market": "0x55",
            "parent": "0x31",
            "order_id": "9223372036854775808",
            "orig_size": 10,
            "remaining_size": 2,
            "price": 3.5,
            "is_buy": False,
            "is_reduce_only": True,
            "is_tpsl": False,
            "unix_ms": 1760000000000,
        }
        self.public.get = AsyncMock(
            side_effect=[[self.binding_row], {"items": [row], "total_count": 2}]
        )
        with self.assertRaises(NativeVenueError):
            await self.read.open_orders()
        self.public.get = AsyncMock(return_value={"items": [row], "total_count": 1})
        order = (await self.read.open_orders())[0]
        self.assertEqual(
            (order["orderId"], order["executedQty"], order["side"]),
            ("9223372036854775808", "8", "SELL"),
        )

    async def test_decibel_trade_history_does_not_invent_fill_or_order_id(self):
        fill = {
            "market": "0x55",
            "account": "0x31",
            "asset_type": "perp",
            "action": "CloseShort",
            "size": "2.5",
            "price": "3.9",
            "fee_amount": "0.02",
            "transaction_version": 678,
            "transaction_unix_ms": 1760000000000,
        }
        self.public.get = AsyncMock(side_effect=[[self.binding_row], {"items": [fill]}])
        output = (await self.read.trade_history("APTUSDT"))[0]
        self.assertEqual(
            (output["id"], output["order"], output["side"], output["chainLocator"]),
            (None, None, "buy", "678"),
        )
