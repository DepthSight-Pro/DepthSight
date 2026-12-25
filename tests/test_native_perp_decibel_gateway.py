# ruff: noqa: E402 -- optional dependency checks precede provider imports.
from decimal import Decimal
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock


from tests.optional_dependencies import require_optional_package

require_optional_package("aptos_sdk", allow_module_level=True)
require_optional_package("decibel", allow_module_level=True)

from aptos_sdk.account import Account

from aptos_sdk.bcs import Deserializer

from bot_module.exchanges.native.catalog import (
    NativeVenueError,
    network_for,
    parse_decibel_catalog,
)
from bot_module.exchanges.native.accounts import NativeAccounts
from bot_module.exchanges.native.decibel_gateway import DecibelGateway, perp_bcs_payload
from bot_module.exchanges.native.execution import Intent, RequestScope
from bot_module.exchanges.native.public import NativePublicMarket
from bot_module.exchanges.native.signing import decibel_perp_order


class NativeAptosBcSTests(TestCase):
    def test_perp_order_uses_u64_options_and_u128_cancel(self):
        net = network_for("decibel_testnet")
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
        raw = decibel_perp_order(
            net,
            package="0x19",
            market=m,
            subaccount="0x23",
            price=Decimal("2000"),
            amount=Decimal("1.1"),
            buy=True,
            tif=2,
            reduce_only=True,
            client_order_id="fixture",
            builder="0xa3",
            fee_bps="1.23",
            approved_fee_units=123,
        )
        encoded = perp_bcs_payload(raw, "0x19").value
        self.assertEqual(Deserializer(encoded.args[2]).u64(), 2_000_000_000)
        self.assertEqual(Deserializer(encoded.args[3]).u64(), 110_000)
        self.assertEqual(
            Deserializer(encoded.args[-1]).sequence(Deserializer.u64), [123]
        )
        cancel = {
            "function": raw["function"].replace("place_order", "cancel_order"),
            "type_arguments": [],
            "arguments": ["0x23", str(2**80), "0xa2"],
        }
        self.assertEqual(
            Deserializer(perp_bcs_payload(cancel, "0x19").value.args[1]).u128(), 2**80
        )
        denied = {**raw, "function": raw["function"].replace("place_order", "withdraw")}
        with self.assertRaises(NativeVenueError):
            perp_bcs_payload(denied, "0x19")


class NativeDecibelGatewayMockTests(IsolatedAsyncioTestCase):
    async def test_testnet_gateway_with_spot_only_grant_never_signs_or_submits(self):
        import json

        net = network_for("decibel_testnet")
        signer = Account.generate()
        signer_addr = str(signer.address())
        public = NativePublicMarket("decibel_testnet")
        accounts = NativeAccounts(public, account="0xa1", owner_wallet="0xa2")
        public.get = AsyncMock(
            return_value=[
                {
                    "subaccount_address": "0xa1",
                    "primary_account_address": "0xa2",
                    "is_active": True,
                }
            ]
        )
        rest = AsyncMock()
        rest.chain_id.return_value = 2
        rest.info.return_value = {
            "chain_id": 2,
            "ledger_version": "111",
            "ledger_timestamp": "2000000000",
        }
        rest.account_resource.return_value = {"data": {"owner": "0xa2"}}

        async def reads(f, types, args, ledger_version):
            if f.endswith("::view_is_subaccount_active"):
                return b"[true]"
            return json.dumps(
                [
                    {
                        "__variant__": "SortedVectorMap",
                        "entries": [
                            {
                                "key": signer_addr,
                                "value": {
                                    "__variant__": "V1",
                                    "perms": {
                                        "__variant__": "SortedVectorMap",
                                        "entries": [
                                            {
                                                "key": {
                                                    "__variant__": "TradeSpotAllMarkets"
                                                },
                                                "value": {
                                                    "__variant__": "UnlimitedUntilVia",
                                                    "authorized_by": "0xa2",
                                                    "expiration_time_s": "2300",
                                                },
                                            }
                                        ],
                                    },
                                },
                            }
                        ],
                    }
                ]
            ).encode()

        rest.view.side_effect = reads
        journal = AsyncMock()
        gate = DecibelGateway(
            accounts=accounts,
            scope=RequestScope(
                net, accounts.account, signer_addr, True, accounts.owner_wallet
            ),
            delegate_key=str(signer.private_key),
            journal=journal,
            rest_client=rest,
            clock=lambda: 2000,
        )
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
        with self.assertRaisesRegex(
            NativeVenueError, "time-bounded Decibel perp delegation"
        ):
            await gate.place(
                Intent(m, "fixture", True, Decimal("1.01"), Decimal("2000"), "IOC")
            )
        rest.create_bcs_signed_transaction.assert_not_awaited()
        rest.submit_bcs_transaction.assert_not_awaited()
        journal.reserve_once.assert_not_awaited()
