import base64
from decimal import Decimal
import unittest

from eth_account import Account
from eth_account.messages import encode_typed_data

from bot_module.exchanges.native.catalog import (
    NativeVenueError,
    network_for,
    parse_decibel_catalog,
)
from bot_module.exchanges.native.signing import (
    checked_fee,
    decibel_approve_max_fee,
    decibel_perp_order,
    risex_fee_approval_hash,
    risex_client_id,
    risex_order_hash,
    risex_permit,
)


class NativePerpSigningTests(unittest.TestCase):
    def test_rise_signed_domain_and_fee_bound(self):
        net = network_for("risex_testnet")
        signer = Account.create("isolated local fixture only")
        account = "0x" + "44" * 20
        router = "0x" + "11" * 20
        arg = dict(
            domain={
                "name": "RISEx",
                "version": "1",
                "chainId": net.chain_id,
                "verifyingContract": "0x" + "22" * 20,
            },
            router=router,
            account=account,
            nonce_anchor=1,
            nonce_bit=5,
            expiry=120,
            now=100,
        )
        typed = risex_permit(net, **arg, action_hash=risex_fee_approval_hash(11, 145))
        original = encode_typed_data(full_message=typed)
        signed = signer.sign_message(original)
        signature = base64.b64decode(base64.b64encode(bytes(signed.signature)))
        self.assertEqual(
            Account.recover_message(original, signature=signature), signer.address
        )
        changed = risex_permit(net, **arg, action_hash=risex_fee_approval_hash(11, 146))
        self.assertNotEqual(
            Account.recover_message(
                encode_typed_data(full_message=changed), signature=signature
            ),
            signer.address,
        )
        with self.assertRaises(NativeVenueError):
            risex_permit(
                network_for("risex"),
                **arg,
                action_hash=risex_fee_approval_hash(11, 145),
            )
        self.assertEqual(
            checked_fee(Decimal("1.45"), approved_units=145, maximum_units=500), 145
        )
        with self.assertRaises(NativeVenueError):
            checked_fee("1.46", approved_units=145, maximum_units=500)

    def test_rise_order_requires_durable_identity_and_actual_builder(self):
        cid = risex_client_id("testnet:account", "local-entry-7")
        self.assertEqual(cid, risex_client_id("testnet:account", "local-entry-7"))
        self.assertNotEqual(cid, risex_client_id("mainnet:account", "local-entry-7"))
        args = dict(
            market_id=4,
            size_steps=5,
            price_ticks=100,
            side=0,
            order_type=1,
            tif=3,
            post_only=False,
            reduce_only=True,
            stp_mode=2,
            builder_id=0,
            builder_fee_units=0,
            client_order_id=cid,
        )
        a = risex_order_hash(**args)
        b = risex_order_hash(**{**args, "builder_id": 35, "builder_fee_units": 200})
        self.assertNotEqual(a, b)
        with self.assertRaises(NativeVenueError):
            risex_order_hash(**{**args, "builder_fee_units": 200})

    def test_decibel_uses_exact_chain_units_and_approved_ceiling(self):
        net = network_for("decibel_testnet")
        cat = parse_decibel_catalog(
            [
                {
                    "asset_type": "perp",
                    "market_addr": "0x33",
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
        )
        market = cat.resolve("APTUSDT")
        payload = decibel_perp_order(
            net,
            package="0x11",
            market=market,
            subaccount="0x44",
            price="5.6789",
            amount="1.23456",
            buy=True,
            tif=2,
            reduce_only=False,
            client_order_id="fixture-001",
            builder="0x99",
            fee_bps="0.23",
            approved_fee_units=23,
        )
        args = payload["arguments"]
        self.assertEqual(args[2:4], ["5678000", "123400"])
        self.assertEqual(args[-1], ["23"])
        self.assertEqual(
            decibel_approve_max_fee(
                net,
                package="0x11",
                subaccount="0x44",
                builder_subaccount="0x99",
                max_bps="10",
            )["arguments"][-1],
            "1000",
        )
        with self.assertRaises(NativeVenueError):
            decibel_approve_max_fee(
                net,
                package="0x11",
                subaccount="0x44",
                builder_subaccount="0x99",
                max_bps="10.01",
            )
