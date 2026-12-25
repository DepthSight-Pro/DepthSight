import asyncio
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase

from bot_module.exchanges.native.catalog import NativeVenueError, network_for
from bot_module.exchanges.native.ownership_bridge import (
    OwnershipJournalBridge,
    account_scope,
    leased_native_write,
)


class NativeOwnershipBridgeTests(IsolatedAsyncioTestCase):
    async def test_reuses_one_exact_ownership_reservation_without_cross_task_leak(self):
        n = network_for("risex_testnet")
        wallet = "0x" + "ac" * 20
        journal = OwnershipJournalBridge(n, wallet)
        key = ("risex", "testnet", str(n.chain_id), wallet, "stable-22")
        intent = SimpleNamespace(
            operation="place", symbol="XRPUSDT", order_ref=None, client_ref="stable-22"
        )
        with self.assertRaises(NativeVenueError):
            await journal.reserve_once(key, ())
        with leased_native_write(account_scope(n, wallet), intent):
            with self.assertRaises(NativeVenueError):
                await asyncio.create_task(journal.reserve_once(key, ()))
            with self.assertRaises(NativeVenueError):
                await journal.reserve_once((*key[:-1], "different-order"), ())
            await journal.reserve_once(key, ())
            with self.assertRaises(NativeVenueError):
                await journal.reserve_once(key, ())
            await journal.record_confirmation(key, {"symbol": "XRPUSDT"})
            with self.assertRaises(NativeVenueError):
                await journal.record_confirmation(key, {"symbol": "BTCUSDT"})
        with self.assertRaises(NativeVenueError):
            await journal.record_confirmation(key, {"symbol": "XRPUSDT"})
