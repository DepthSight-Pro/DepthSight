from decimal import Decimal
from hashlib import sha256
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from eth_account import Account
from eth_account.messages import encode_typed_data

from bot_module.exchanges.native import risex_operator as op
from bot_module.exchanges.native.catalog import NativeVenueError, network_for
from bot_module.exchanges.native.execution import RequestScope
from bot_module.exchanges.native.protection import checked_rise_budget


NOW = 1780000000
DOMAIN = {
    "name": "RISEx",
    "version": "1",
    "chain_id": "11155931",
    "verifying_contract": "0x6DA86F486b5E6536358F5b122dBe184522CA0eE3",
}
BLOCK = "0x" + "84" * 32
IMPLEMENTATION_FIXTURE = "0x6001"
OPERATOR_FIXTURE = "0x6002"


def words(amount, expiry):
    return "0x" + f"{amount:064x}{expiry:064x}"


class TestRiseOwnerBudget(IsolatedAsyncioTestCase):
    def setUp(self):
        self.owner, self.delegate = Account.create(), Account.create()
        self.scope = RequestScope(
            op.RISK_TESTNET,
            self.owner.address.lower(),
            self.delegate.address,
            False,
            self.owner.address,
        )
        self.amount, self.expiry, self.timestamp = 0, 0, NOW - 5
        self.slot = "0x" + op._address_word(op.IMPLEMENTATION)
        self.chain = hex(op.RISK_TESTNET.chain_id)
        self.auth_code, self.operator_code = IMPLEMENTATION_FIXTURE, OPERATOR_FIXTURE
        self.rpc = AsyncMock(side_effect=self.read)
        self.public = Mock(
            network=op.RISK_TESTNET, get=AsyncMock(side_effect=self.config)
        )
        for constant, script in (
            ("IMPLEMENTATION_SHA256", IMPLEMENTATION_FIXTURE),
            ("OPERATOR_SHA256", OPERATOR_FIXTURE),
        ):
            patcher = patch.object(
                op, constant, sha256(bytes.fromhex(script[2:])).hexdigest()
            )
            patcher.start()
            self.addCleanup(patcher.stop)
        self.reader = op.RiseOperatorReader(self.rpc, self.public, clock=lambda: NOW)

    async def config(self, path):
        if path == "/v1/system/config":
            return {"addresses": {"auth": op.AUTH, "operator_hub": op.OPERATOR}}
        if path == f"/v1/nonce-state/{self.scope.account}":
            return {"nonce_anchor": "4", "current_bitmap_index": 208}
        if path == "/v1/auth/eip712-domain":
            return DOMAIN
        raise AssertionError(f"Unexpected venue response during test: {path}")

    async def read(self, method, params):
        if method == "eth_chainId":
            return self.chain
        if method == "eth_getBlockByNumber":
            self.assertIn(params[0], {"finalized", "latest"})
            self.assertIs(params[1], False)
            return {"hash": BLOCK, "timestamp": hex(self.timestamp)}
        self.assertEqual(params[-1], {"blockHash": BLOCK, "requireCanonical": True})
        if method == "eth_getStorageAt":
            self.assertEqual(params[:-1], [op.AUTH, op.EIP1967])
            return self.slot
        if method == "eth_getCode":
            if params[0] == op.IMPLEMENTATION:
                return self.auth_code
            self.assertEqual(params[0], op.OPERATOR)
            return self.operator_code
        if method == "eth_call":
            self.assertEqual(
                params[0],
                {
                    "to": op.AUTH,
                    "data": "0x0af4187d"
                    + op._address_word(self.scope.account)
                    + op._address_word(op.OPERATOR),
                },
            )
            return words(self.amount, self.expiry)
        raise AssertionError(f"Unexpected non-read RPC call: {method}")

    async def make(self, **kwargs):
        return await op.prepare_owner_consent(
            self.reader,
            self.scope,
            clock=lambda: NOW,
            **{
                "requested_usd": "150.125",
                "ttl_seconds": 900,
                "explicit": True,
                **kwargs,
            },
        )

    @staticmethod
    def sign(typed, signer):
        return (
            "0x"
            + bytes(
                signer.sign_message(encode_typed_data(full_message=typed)).signature
            ).hex()
        )

    async def test_signed_approval_bounded_read_use_and_revocation(self):
        consent, typed = await self.make()
        signature = self.sign(typed, self.owner)
        payload = consent.relay_payload(DOMAIN, signature, now=NOW)
        self.assertEqual(
            (payload["budget"], payload["nonce_anchor"], payload["nonce_bitmap_index"]),
            ("150125000000000000000", "5", 0),
        )
        self.assertEqual(payload["allowance_expiry"], NOW + 900)
        self.assertEqual(typed["primaryType"], "PermitSingle")
        self.assertEqual(
            typed["domain"],
            {
                "name": "RISEx",
                "version": "1",
                "chainId": 11155931,
                "verifyingContract": op.AUTH,
            },
        )
        self.amount, self.expiry = 100 * op.WAD, payload["allowance_expiry"]

        async def take():
            return await self.reader.verified(
                self.scope,
                op.OPERATOR,
                consent=consent,
                domain=DOMAIN,
                owner_signature=signature,
            )

        proof = await take()
        checked_rise_budget(
            proof,
            op.RISK_TESTNET,
            owner=self.scope.account,
            operator=op.OPERATOR,
            notional="100",
            now=NOW,
        )
        self.assertEqual(proof.remaining_usd, Decimal(100))
        revocation = op.owner_lockdown_transaction(self.scope)
        self.assertEqual(revocation["from"], self.scope.account)
        self.assertEqual(revocation["value"], "0x0")
        self.assertEqual(
            revocation["data"],
            "0x" + op.LOCKDOWN_SELECTOR + op._address_word(op.OPERATOR),
        )
        self.amount, self.expiry = 0, 0
        with self.assertRaisesRegex(NativeVenueError, "limits"):
            await take()

    async def test_existing_owner_grant_needs_no_local_approval_and_remains_revocable(
        self,
    ):
        self.amount, self.expiry = 5000 * op.WAD, NOW + 86400
        proof = await self.reader.read_existing(self.scope)
        checked_rise_budget(
            proof,
            op.RISK_TESTNET,
            owner=self.scope.account,
            operator=op.OPERATOR,
            notional="5000",
            now=NOW,
        )

        for balance, expiry, message in (
            (0, 0, "absent, spent or expired"),
            (5000, NOW, "absent, spent or expired"),
            (5001, self.expiry, "finalized state"),
            (5000, self.expiry + 1, "finalized state"),
        ):
            with self.subTest(balance=balance, expiry=expiry):
                latest = op.RiseOperatorBudget(
                    op.RISK_TESTNET,
                    proof.owner,
                    proof.operator,
                    Decimal(balance),
                    NOW - 1,
                    expiry,
                )
                with patch.object(
                    self.reader, "read_latest", AsyncMock(return_value=latest)
                ):
                    with self.assertRaisesRegex(NativeVenueError, message):
                        await self.reader.read_existing(self.scope)

    async def test_near_future_latest_block_waits_for_its_timestamp(self):
        self.timestamp = NOW + 1
        now = NOW + 0.4

        async def advance(delay):
            nonlocal now
            now += delay

        self.reader._clock = lambda: now
        with patch.object(op.asyncio, "sleep", AsyncMock(side_effect=advance)) as sleep:
            proof = await self.reader.read_latest(self.scope)
        self.assertEqual(proof.observed_at, NOW + 1)
        self.assertAlmostEqual(sleep.await_args.args[0], 0.6, places=6)

        self.timestamp = NOW + 3
        self.reader._clock = lambda: NOW
        with self.assertRaisesRegex(NativeVenueError, "observation is stale"):
            await self.reader.read_latest(self.scope)

    async def test_denies_silent_unlimited_expired_and_delegated_approval(self):
        for unsafe in (
            {"explicit": False},
            {"requested_usd": "1000.0001"},
            {"requested_usd": "0.0000000000000000001"},
            {"ttl_seconds": op.MAX_TTL + 1},
            {"ttl_seconds": 1},
        ):
            with self.assertRaises(NativeVenueError):
                await self.make(**unsafe)
        self.expiry = NOW + 1
        with self.assertRaisesRegex(NativeVenueError, "expire or be revoked"):
            await self.make()
        self.expiry = 0
        consent, typed = await self.make()
        wrong_signer = self.sign(typed, self.delegate)
        with self.assertRaisesRegex(NativeVenueError, "owner must sign"):
            consent.relay_payload(DOMAIN, wrong_signer, now=NOW)
        with self.assertRaisesRegex(NativeVenueError, "out of time"):
            consent.relay_payload(DOMAIN, self.sign(typed, self.owner), now=NOW + 900)
        for drift in (
            {"name": "RiseXAuthorization"},
            {"name": "other"},
            {"version": "2"},
            {"chain_id": "4153"},
            {"verifying_contract": "0x" + "17" * 20},
        ):
            with self.subTest(drift=drift), self.assertRaises(NativeVenueError):
                consent.typed({**DOMAIN, **drift})

    async def test_rejects_abi_scope_stale_proof_and_proxy_or_operator_drift(self):
        for malformed in (
            words(2**96, 1),
            words(1, 2**32),
            words(0, 0) + "00",
            "0x",
            "0xff",
        ):
            with self.assertRaises(NativeVenueError):
                op.decode_allowance(malformed)
        with self.assertRaises(NativeVenueError):
            op.owner_lockdown_transaction(
                RequestScope(
                    network_for("risex"),
                    self.scope.account,
                    self.scope.delegate,
                    owner_wallet=self.scope.owner_wallet,
                )
            )
        with self.assertRaisesRegex(NativeVenueError, "address"):
            await self.reader.read(self.scope, "0x" + "00" * 20)
        for key, test_value in (
            ("timestamp", NOW - op.FINALITY_MAX_AGE - 1),
            ("chain", "0x1"),
            ("slot", "0x" + "00" * 32),
            ("auth_code", "0x6009"),
            ("operator_code", "0x6008"),
        ):
            saved = getattr(self, key)
            setattr(self, key, test_value)
            with self.assertRaises(NativeVenueError):
                await self.reader.read(self.scope)
            setattr(self, key, saved)
        consent, typed = await self.make()
        self.amount, self.expiry = consent.budget_wad + 1, consent.expires_at
        with self.assertRaisesRegex(NativeVenueError, "limits"):
            await self.reader.verified(
                self.scope,
                op.OPERATOR,
                consent=consent,
                domain=DOMAIN,
                owner_signature=self.sign(typed, self.owner),
            )
