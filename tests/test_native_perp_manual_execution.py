"""One-shot canary tests using only the in-memory native lifecycle rigs."""

from decimal import Decimal
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from tests import test_native_perp_lifecycle as fixtures
from bot_module.exchanges.native.catalog import NativeVenueError
from bot_module.exchanges.native.execution import IndeterminateOrder
from bot_module.exchanges.native.hedge_contract import VerifiedMark
from bot_module.exchanges.native.manual_canary import prepare_manual_canary
from bot_module.exchanges.native.manual_execution import execute_supervised_testnet_pair

NOW = fixtures.NOW


class InMemoryTestJournal:
    """Mock storage, with pre-approved exact inputs and genuine one-shot CAS."""

    def __init__(self, plan_id, plan, deadline):
        self.approved = plan_id, plan, deadline
        self.state = None
        self.history = []

    async def claim(self, plan_id, plan, deadline):
        if self.state is not None or (plan_id, plan, deadline) != self.approved:
            return False
        self.state = "CLAIMED"
        self.history.append(self.state)
        return True

    async def transition(self, plan_id, expected, state):
        if self.state != expected or plan_id != self.approved[0]:
            return False
        self.state = state
        self.history.append(state)
        return True


class ManualExecutionTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await fixtures.NativeTwoVenueOfflineLifecycle.asyncSetUp(self)
        self.rigs = self.rise, self.dec
        for rig in self.rigs:
            rig.owner.entry_available = AsyncMock(return_value=True)
        self.env = {
            "ACTIVE_TRADING_ENVIRONMENT": "testnet",
            "DEPTH_NATIVE_TESTNET_RUNTIME": "verified-binding-only",
            "HUB_TRADING_OWNERSHIP": "native-testnet",
            "DEPTH_NATIVE_MANUAL_CANARY": "read-only-preflight",
            "DEPTH_NATIVE_MANUAL_CANARY_EXECUTION": "supervised-testnet-only",
        }
        self.now = NOW * 1000
        self.id = "a" * 32
        self.deadline = self.now + 20_000
        self.plan = await prepare_manual_canary(
            tuple(
                VerifiedMark(r.net, r.market, Decimal("100"), self.now)
                for r in self.rigs
            ),
            tuple(r.evidence for r in self.rigs),
            expected_scopes=tuple(r.owner.account_scope for r in self.rigs),
            durable_ids=("b" * 32, "c" * 32),
            buy_first=True,
            target_size=".030",
            slippage_bps=25,
            max_reference_notional_usdc="5",
            clock_ms=lambda: self.now,
            env=self.env,
        )
        self.journal = InMemoryTestJournal(self.id, self.plan, self.deadline)

    async def run_canary(self):
        return await execute_supervised_testnet_pair(
            self.id,
            self.plan,
            tuple(r.executor for r in self.rigs),
            self.journal,
            deadline_ms=self.deadline,
            clock_ms=lambda: self.now,
            env=self.env,
        )

    async def test_exact_once_real_owned_executors_and_durable_transitions(self):
        async def first(path, payload):
            self.assertEqual(self.journal.state, "FIRST_SENDING")
            return await self.rise.rise_write(path, payload)

        async def second(payload):
            self.assertEqual(self.journal.state, "SECOND_SENDING")
            self.assertEqual(self.rise.position, self.plan.legs[0].quantity)
            return await self.dec.aptos_send(payload)

        self.rise.rise_send.side_effect = first
        self.dec.rest.submit_bcs_transaction.side_effect = second
        out = await self.run_canary()
        self.assertEqual((out.state, out.net_base), ("MATCHED", Decimal(0)))
        self.assertEqual(
            self.journal.history,
            ["CLAIMED", "FIRST_SENDING", "FIRST_PROVEN", "SECOND_SENDING", "MATCHED"],
        )
        with self.assertRaisesRegex(NativeVenueError, "already consumed"):
            await self.run_canary()
        self.rise.rise_send.assert_awaited_once()
        self.dec.rest.submit_bcs_transaction.assert_awaited_once()

    async def test_no_second_after_first_send_lost_ack(self):
        self.rise.lose_next = True
        with self.assertRaises(TimeoutError):
            await self.run_canary()
        self.assertEqual(self.journal.state, "FIRST_SENDING")
        self.assertEqual(len(self.rise.rows), 1)
        self.dec.rest.submit_bcs_transaction.assert_not_awaited()
        with self.assertRaisesRegex(NativeVenueError, "already consumed"):
            await self.run_canary()

    async def test_no_second_after_partial_first(self):
        self.rise.partial_next = Decimal(".018")
        with self.assertRaisesRegex(IndeterminateOrder, "second denied"):
            await self.run_canary()
        self.assertEqual(self.journal.state, "FIRST_STOPPED")
        self.dec.rest.submit_bcs_transaction.assert_not_awaited()

    async def test_second_fence_checked_independently_and_no_flatten(self):
        self.dec.owner.entry_available.side_effect = (True, False)
        with self.assertRaisesRegex(NativeVenueError, "owner fence"):
            await self.run_canary()
        self.assertEqual(self.journal.state, "FIRST_PROVEN")
        self.assertEqual(self.rise.position, Decimal(".030"))
        self.dec.rest.submit_bcs_transaction.assert_not_awaited()
        self.rise.rise_send.assert_awaited_once()

    async def test_absent_environment_gate_or_expired_claim_writes_nothing(self):
        self.env.pop("DEPTH_NATIVE_MANUAL_CANARY_EXECUTION")
        with self.assertRaisesRegex(NativeVenueError, "disabled"):
            await self.run_canary()
        self.env["DEPTH_NATIVE_MANUAL_CANARY_EXECUTION"] = "supervised-testnet-only"
        self.now = self.deadline
        with self.assertRaisesRegex(NativeVenueError, "expired"):
            await self.run_canary()
        self.assertIsNone(self.journal.state)
        self.rise.rise_send.assert_not_awaited()
        self.dec.rest.submit_bcs_transaction.assert_not_awaited()

    async def test_slow_fresh_mark_fails_closed_after_human_review(self):
        self.now += 4000  # human may review the plan for up to its deadline

        async def old_after_network_delay(_):
            self.now += 3001
            return Decimal("100")

        self.rise.public.get_mark_price_exact.side_effect = old_after_network_delay
        with self.assertRaisesRegex(NativeVenueError, "current mark"):
            await self.run_canary()
        self.assertEqual(self.journal.state, "FIRST_SENDING")
        self.rise.rise_send.assert_not_awaited()
        self.dec.rest.submit_bcs_transaction.assert_not_awaited()

    async def test_failed_first_sending_cas_cannot_reach_a_signer(self):
        self.journal.transition = AsyncMock(return_value=False)
        with self.assertRaisesRegex(NativeVenueError, "journal fence"):
            await self.run_canary()
        self.assertEqual(self.journal.state, "CLAIMED")
        self.rise.rise_send.assert_not_awaited()
        self.dec.rest.submit_bcs_transaction.assert_not_awaited()

    async def test_fresh_second_mark_outside_bound_cannot_reach_second_signer(self):
        self.dec.public.get_mark_price_exact.return_value = Decimal("98")
        with self.assertRaisesRegex(NativeVenueError, "current mark"):
            await self.run_canary()
        self.assertEqual(self.journal.state, "SECOND_SENDING")
        self.rise.rise_send.assert_awaited_once()
        self.dec.rest.submit_bcs_transaction.assert_not_awaited()
