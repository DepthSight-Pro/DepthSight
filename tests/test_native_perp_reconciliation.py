# ruff: noqa: E402 -- optional dependency checks precede provider imports.
from decimal import Decimal
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock


from tests.optional_dependencies import require_optional_package

require_optional_package("aptos_sdk", allow_module_level=True)
require_optional_package("decibel", allow_module_level=True)

from aptos_sdk.account import Account
from bot_module.exchanges.native.accounts import NativeAccounts
from bot_module.exchanges.native.catalog import (
    NativeVenueError,
    network_for,
    parse_decibel_catalog,
)
from bot_module.exchanges.native.decibel_fills import receipt_order_fills
from bot_module.exchanges.native.decibel_gateway import DecibelGateway
from bot_module.exchanges.native.execution import IndeterminateOrder, RequestScope
from bot_module.exchanges.native.feeds import RestCandleCursor
from bot_module.exchanges.native.public import NativePublicMarket


class NativeExecutionReconciliationTests(IsolatedAsyncioTestCase):
    async def test_orderless_rest_fills_resolved_using_scoped_committed_events(self):
        net = network_for("decibel_testnet")
        m = parse_decibel_catalog(
            [
                {
                    "asset_type": "perp",
                    "market_addr": "0x44",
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
        signer = Account.generate()
        public = NativePublicMarket("decibel_testnet")
        accounts = NativeAccounts(public, account="0xa1", owner_wallet="0xa2")
        accounts.trade_history = AsyncMock(
            return_value=[
                {"order": None, "id": None, "chainLocator": "100", "side": "buy"},
                {"order": None, "id": None, "chainLocator": "101", "side": "buy"},
            ]
        )
        public.catalog = AsyncMock(
            return_value=type("Catalog", (), {"resolve": lambda self, v: m})()
        )
        rest = AsyncMock()
        rest.chain_id.return_value = 2
        gateway = DecibelGateway(
            accounts=accounts,
            scope=RequestScope(
                net,
                accounts.account,
                str(signer.address()),
                True,
                accounts.owner_wallet,
            ),
            journal=AsyncMock(),
            delegate_key=signer.private_key.hex(),
            rest_client=rest,
        )

        def fixture(a, oid, size, px, fid):
            return {
                "type": gateway.package + "::perp_positions::TradeEvent",
                "data": {
                    "__variant__": "V2",
                    "account": a,
                    "market": {"inner": "0x44"},
                    "order_id": {"vec": [{"order_id": str(oid)}]},
                    "source": {"__variant__": "OrderFill"},
                    "action": {"__variant__": "OpenLong"},
                    "fill_id": fid,
                    "size": str(size),
                    "price": str(px),
                },
            }

        def tx(ver):
            unrelated = fixture(
                "0x99", 77, 1, 1, "other"
            )  # same order ID, wrong parent
            if ver == 100:
                return {
                    "type": "user_transaction",
                    "success": True,
                    "version": "100",
                    "events": [
                        unrelated,
                        fixture("0xa1", 89, 100, 180000000, "stray"),
                        fixture("0xa1", 77, 10000, 200000000, "a"),
                    ],
                }
            return {
                "type": "user_transaction",
                "success": True,
                "version": "101",
                "events": [fixture("0xa1", 77, 20000, 215000000, "b")],
            }

        rest.transaction_by_version.side_effect = tx
        self.assertEqual(
            Decimal(
                await gateway.verified_execution_average("ETHUSDT", "77", "0.3", "BUY")
            ),
            Decimal("210"),
        )
        with self.assertRaises(IndeterminateOrder):
            await gateway.verified_execution_average("ETHUSDT", "77", "0.4", "BUY")
        with self.assertRaises(NativeVenueError):
            receipt_order_fills(
                {"type": "user_transaction", "success": False},
                network=net,
                account=accounts.account,
                market=m,
                order_id="77",
            )

    async def test_chart_cursor_never_conjures_an_empty_bucket(self):
        def row(t):
            return [
                t,
                Decimal(10),
                Decimal(11),
                Decimal(9),
                Decimal(10),
                Decimal("1.2"),
            ]

        cur = RestCandleCursor(60000, settle_ms=1000)
        r = cur.update([row(120000), row(180000)], now_ms=200000)
        self.assertEqual(
            [(a["k"]["t"], a["k"]["x"]) for a in r], [(120000, True), (180000, False)]
        )
        r = cur.update([row(120000), row(180000)], now_ms=200001)
        self.assertEqual(r, [])
        r = cur.update([row(120000), row(180000), row(240000)], now_ms=241001)
        self.assertEqual(
            [(a["k"]["t"], a["k"]["x"]) for a in r], [(180000, True), (240000, False)]
        )
        with self.assertRaisesRegex(NativeVenueError, "missing a closed candle"):
            cur.update([row(300000)], now_ms=400000)
