from decimal import Decimal
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from eth_account import Account

from bot_module.exchanges.native.catalog import (
    NativeVenueError,
    network_for,
    parse_decibel_catalog,
    parse_risex_catalog,
)
from bot_module.exchanges.native.execution import (
    FeeAuthorization,
    IndeterminateOrder,
    Intent,
    RequestScope,
    submit_decibel_limit,
    submit_risex_limit,
)


class Journal:
    def __init__(self):
        self.ops = {}
        self.confirmed = {}

    async def reserve_once(self, key, fingerprint):
        if key in self.ops:
            raise IndeterminateOrder("A previous send has not been reconciled")
        self.ops[key] = fingerprint

    async def record_confirmation(self, key, report):
        self.confirmed[key] = report


class NativeExecuteTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.network = network_for("decibel_testnet")
        market = parse_decibel_catalog(
            [
                {
                    "asset_type": "perp",
                    "market_addr": "0x55",
                    "market_name": "APT/USD",
                    "mode": "Open",
                    "category": "crypto",
                    "px_decimals": 6,
                    "sz_decimals": 5,
                    "tick_size": 1000,
                    "lot_size": 100,
                    "min_size": 100,
                }
            ]
        ).resolve("APTUSDT")
        self.intent = Intent(
            market, "test-1", True, Decimal("1.11"), Decimal("3.41"), "IOC"
        )
        self.journal = Journal()
        self.sender = AsyncMock(
            return_value={"success": True, "orderId": "777", "transactionHash": "mock"}
        )
        self.verifier = AsyncMock(
            return_value={
                "symbol": "APTUSDT",
                "orderId": "777",
                "clientOrderId": "test-1",
                "side": "BUY",
                "status": "CANCELED",
                "executedQty": "0",
                "origQty": "1.11",
                "reduceOnly": False,
                "isAlgo": False,
            }
        )

    def args(self, scope):
        return dict(
            scope=scope,
            intent=self.intent,
            configured_builder="0x99",
            fee=None,
            requested_bps="0",
            now=1000,
            package="0xab",
            journal=self.journal,
            sign_and_send_once=self.sender,
            verify_order=self.verifier,
        )

    async def test_default_off_and_primary_wallet_blocked(self):
        for scope in (
            RequestScope(self.network, "0x31", "0x32"),
            RequestScope(self.network, "0x31", "0x30", True, owner_wallet="0x30"),
        ):
            with self.assertRaises(NativeVenueError):
                await submit_decibel_limit(**self.args(scope))
        self.sender.assert_not_awaited()

    async def test_delegated_order_ack_is_not_a_fill(self):
        scope = RequestScope(self.network, "0x31", "0x32", True, owner_wallet="0x30")
        data = await submit_decibel_limit(**self.args(scope))
        self.assertEqual(
            (data["orderId"], data["status"], data["executedQty"]),
            ("777", "CANCELED", "0"),
        )
        self.assertEqual(data["quoteAsset"], "USDC")
        self.assertEqual(len(self.journal.confirmed), 1)

    async def test_timeout_does_not_resubmit_and_awaits_reconciliation(self):
        scope = RequestScope(self.network, "0x31", "0x32", True, owner_wallet="0x30")
        self.sender.side_effect = TimeoutError()
        for _ in range(2):
            with self.assertRaises(IndeterminateOrder):
                await submit_decibel_limit(**self.args(scope))
        self.sender.assert_awaited_once()
        self.assertEqual(len(self.journal.ops), 1)
        self.assertFalse(self.journal.confirmed)

    async def test_cross_network_builder_approval_denied_without_submission(self):
        scope = RequestScope(self.network, "0x31", "0x32", True, owner_wallet="0x30")
        wrong = FeeAuthorization(network_for("decibel"), "0x31", "0x99", 100, 980)
        with self.assertRaises(NativeVenueError):
            await submit_decibel_limit(
                **{**self.args(scope), "fee": wrong, "requested_bps": "1"}
            )
        self.sender.assert_not_awaited()

    async def test_risex_price_is_bounded_and_ioc_partial_is_not_full_execution(self):
        net = network_for("risex_testnet")
        ephem = Account.create("independent signer for local fixture")
        scope = RequestScope(net, "0x" + "11" * 20, ephem.address, True)
        market = parse_risex_catalog(
            {
                "markets": [
                    {
                        "market_id": "82",
                        "active": True,
                        "config": {
                            "name": "XRP/USDC",
                            "step_price": "0.001",
                            "step_size": "0.1",
                            "min_order_size": "1",
                            "unlocked": True,
                        },
                    }
                ]
            }
        ).resolve("XRPUSDT")
        sender = AsyncMock(
            return_value={
                "data": {
                    "order_id": "fixture-id",
                    "filled_quantity": "2000000000000000000",
                    "avg_filled_price": "1234000000000000000",
                }
            }
        )
        intent = Intent(
            market, "quote-hash", True, Decimal("3.08"), Decimal("1.2349"), "IOC"
        )
        report = await submit_risex_limit(
            scope=scope,
            intent=intent,
            configured_builder_id="",
            fee=None,
            requested_bps="0",
            delegated_key=ephem.key,
            domain={
                "name": "RISEx",
                "version": "1",
                "chainId": net.chain_id,
                "verifyingContract": "0x" + "22" * 20,
            },
            router="0x" + "33" * 20,
            nonce_anchor=1,
            nonce_bit=0,
            now=10000,
            journal=self.journal,
            send_once=sender,
        )
        self.assertEqual(
            (
                report["status"],
                Decimal(report["origQty"]),
                Decimal(report["executedQty"]),
            ),
            ("EXPIRED", Decimal("3"), Decimal("2")),
        )
        endpoint, payload = sender.await_args.args
        self.assertEqual(
            (endpoint, payload["price_ticks"], payload["time_in_force"]),
            ("/v1/orders/place", 1234, 3),
        )
