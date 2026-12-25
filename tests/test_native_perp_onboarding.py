from unittest import TestCase

from eth_account import Account
from eth_account.messages import encode_typed_data

from bot_module.exchanges.native.catalog import NativeVenueError, network_for
from bot_module.exchanges.native.onboarding import (
    SignerChallenge,
    decibel_trading_delegate,
    rise_signed_registration,
    rise_signer_challenge,
)


class NativeWalletOnboardingTests(TestCase):
    def test_risex_both_signatures_required_and_irreplaceable(self):
        owner = Account.create("local owner fixture")
        delegate = Account.create("local delegate fixture")
        net = network_for("risex_testnet")
        challenge = SignerChallenge(
            net,
            owner.address,
            delegate.address,
            1110,
            4,
            5,
            "DepthSight trading delegate",
        )
        typed = {
            "name": "RISEx",
            "version": "1",
            "chainId": net.chain_id,
            "verifyingContract": "0x" + "55" * 20,
        }
        ow, de = rise_signer_challenge(challenge, domain=typed, now=1000)
        sig_owner = (
            "0x"
            + bytes(
                owner.sign_message(encode_typed_data(full_message=ow)).signature
            ).hex()
        )
        sig_del = (
            "0x"
            + bytes(
                delegate.sign_message(encode_typed_data(full_message=de)).signature
            ).hex()
        )
        args = dict(
            domain=typed,
            now=1000,
            owner_signature=sig_owner,
            delegate_signature=sig_del,
        )
        register = rise_signed_registration(challenge, **args)
        self.assertEqual(register["signer"], delegate.address.lower())
        self.assertEqual(register["nonce_bitmap_index"], 5)
        with self.assertRaises(NativeVenueError):
            rise_signed_registration(
                challenge, **{**args, "delegate_signature": sig_owner}
            )
        with self.assertRaises(NativeVenueError):
            rise_signed_registration(challenge, **{**args, "now": 1110})

    def test_aptos_consent_binds_testnet_and_finite_trading_scope(self):
        net = network_for("decibel_testnet")
        args = dict(
            package="0xa9",
            owner="0xb1",
            subaccount="0xb2",
            delegate="0xb3",
            expires_at=2000,
            now=1000,
        )
        request = decibel_trading_delegate(net, **args)
        self.assertEqual(request["chainId"], 2)
        self.assertTrue(
            request["payload"]["function"].endswith(
                "::delegate_perp_trading_to_for_subaccount"
            )
        )
        self.assertEqual(request["payload"]["arguments"][-1], ["2000"])
        with self.assertRaises(NativeVenueError):
            decibel_trading_delegate(net, **{**args, "owner": args["delegate"]})
