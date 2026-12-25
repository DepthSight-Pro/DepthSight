import base64
import json
from types import SimpleNamespace
from decimal import Decimal
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock

from eth_account import Account
from eth_account.messages import encode_typed_data
from tests.optional_dependencies import require_optional_package

from bot_module.exchanges.native.accounts import NativeAccounts
from bot_module.exchanges.native.catalog import (
    NativeVenueError,
    parse_decibel_catalog,
    parse_risex_catalog,
)
from bot_module.exchanges.native.decibel_gateway import DecibelGateway, perp_bcs_payload
from bot_module.exchanges.native.execution import IndeterminateOrder, RequestScope
from bot_module.exchanges.native.order_evidence import (
    NativeOrderEvidence,
    decibel_order,
)
from bot_module.exchanges.native.protection import (
    ProtectiveIntent,
    RiseOperatorBudget,
    decibel_place_protection,
    rise_cancel_protection,
    rise_place_protection,
)
from bot_module.exchanges.native.public import NativePublicMarket
from bot_module.exchanges.native.risex_gateway import RiseXGateway


RISE_COND = "550e8400-e29b-41d4-a716-446655440000"


class ProtectiveOrders(IsolatedAsyncioTestCase):
    def setup_rise(self):
        public = NativePublicMarket("risex_testnet")
        owner, signer = "0x" + "ac" * 20, Account.create()
        accounts = NativeAccounts(public, account=owner, owner_wallet=owner)
        catalog = parse_risex_catalog(
            {
                "markets": [
                    {
                        "market_id": "71",
                        "active": True,
                        "config": {
                            "name": "BTC/USDC",
                            "step_price": "0.1",
                            "step_size": "0.001",
                            "min_order_size": "0.002",
                            "unlocked": True,
                        },
                    }
                ]
            }
        )
        domain = {
            "name": "RISEx",
            "version": "1",
            "chain_id": public.network.chain_id,
            "verifying_contract": "0x" + "a1" * 20,
        }
        cond = {
            "order_id": RISE_COND,
            "account": owner,
            "market_id": "71",
            "side": "SELL",
            "size": "0.011",
            "stop_type": "STOP_LOSS",
            "order_type": "MARKET",
            "stop_price": "89.9",
            "limit_price": "",
            "stop_price_option": "MARK_PRICE",
            "reduce_only": True,
            "status": "TPSL_ORDER_STATUS_ACCEPTED",
            "filled_size": "0",
        }

        def wire(path, params=None):
            return {
                "/v1/auth/eip712-domain": domain,
                "/v1/system/config": {
                    "addresses": {
                        "auth": "0x" + "a1" * 20,
                        "router": "0x" + "a2" * 20,
                        "operator_hub": "0x" + "a3" * 20,
                    }
                },
                f"/v1/nonce-state/{owner}": {
                    "nonce_anchor": "0",
                    "current_bitmap_index": 0,
                },
                "/v1/auth/session-key-status": {"status": 1},
                "/v1/orders/tpsl": {
                    "orders": [cond],
                    "total": "1",
                    "page": 1,
                    "limit": 100,
                },
            }[path]

        public.get = AsyncMock(side_effect=wire)
        public.get_mark_price_exact = AsyncMock(return_value=Decimal("100"))
        public.catalog = AsyncMock(return_value=catalog)
        accounts.positions = AsyncMock(
            return_value=[
                {
                    "symbol": "BTCUSDT",
                    "positionAmt": "0.02",
                    "positionSide": "BOTH",
                    "entryPrice": "101",
                }
            ]
        )
        gateway = RiseXGateway(
            accounts=accounts,
            scope=RequestScope(public.network, owner, signer.address, True),
            delegate_key=signer.key,
            journal=AsyncMock(),
            post_once=AsyncMock(),
            clock=lambda: 1780000000,
            verify_operator_budget=AsyncMock(
                return_value=RiseOperatorBudget(
                    public.network,
                    owner,
                    "0x" + "a3" * 20,
                    Decimal("500"),
                    1780000000,
                    1780000360,
                )
            ),
        )
        intent = ProtectiveIntent(
            catalog.resolve("BTCUSDT"),
            "stop-app-id",
            False,
            Decimal("0.011"),
            Decimal("89.9"),
            True,
        )
        return public, accounts, gateway, intent, cond, domain, signer, owner

    def decode_signature(self, payload):
        # OpenAPI byte field: a gateway hex string cannot decode to 65 bytes.
        signature = base64.b64decode(payload["signature"], validate=True)
        self.assertEqual(len(signature), 65)
        return signature

    async def test_rise_independent_armed_and_canceled_reads(self):
        _, accounts, gate, intent, cond, domain, signer, owner = self.setup_rise()

        async def send(path, payload):
            if path == "/v1/orders/tpsl":
                typed, _ = rise_place_protection(
                    gate.scope.network,
                    domain,
                    owner=owner,
                    signer=signer.address,
                    intent=intent,
                    deadline=payload["deadline"],
                )
                self.assertEqual(
                    Account.recover_message(
                        encode_typed_data(full_message=typed),
                        signature=self.decode_signature(payload),
                    ),
                    signer.address,
                )
                self.assertEqual(payload["limit_price"], "0")
                self.assertEqual(typed["message"]["limitPrice"], "0")
                self.assertEqual(typed["message"]["tif"], 3)
                self.assertEqual(payload["tif"], "IOC")
                self.assertEqual(payload["size"], "0.011")
                self.assertEqual(payload["stop_price"], "89.9")
                return {"order_id": RISE_COND, "order": cond, "status": cond["status"]}
            self.assertEqual(path, "/v1/orders/tpsl/cancel")
            typed, _ = rise_cancel_protection(
                gate.scope.network,
                domain,
                owner=owner,
                signer=signer.address,
                oid=RISE_COND,
                deadline=payload["deadline"],
            )
            self.assertEqual(
                Account.recover_message(
                    encode_typed_data(full_message=typed),
                    signature=self.decode_signature(payload),
                ),
                signer.address,
            )
            cond["status"] = "TPSL_ORDER_STATUS_CANCELLED"
            return {"success": True, "order_id": RISE_COND}

        gate._post_once.side_effect = send
        ack = await gate.place(intent)
        self.assertEqual(
            (ack["status"], ack["algoId"], ack["clientOrderId"]),
            ("NEW", RISE_COND, "stop-app-id"),
        )
        terminal = await gate.cancel(ack)
        self.assertEqual(terminal["status"], "CANCELED")
        self.assertEqual(gate.journal.reserve_once.await_count, 2)

    async def test_rise_accepted_stop_waits_for_own_uuid_without_resubmitting(self):
        _, accounts, gate, intent, cond, _, _, _ = self.setup_rise()
        order = {
            "orderId": RISE_COND,
            "status": "NEW",
            "symbol": "BTCUSDT",
            "marketId": "71",
            "side": "SELL",
            "reduceOnly": True,
            "isAlgo": True,
            "type": "STOP_MARKET",
            "triggerPrice": "89.9",
            "origQty": "0.011",
            "executedQty": "0",
            "triggerBasis": "MARK_PRICE",
            "conditionArmed": True,
        }
        accounts.conditional_orders = AsyncMock(
            side_effect=[
                [{**order, "orderId": "another"}],
                [order],
            ]
        )
        gate._post_once.return_value = {
            "order_id": RISE_COND,
            "status": "TPSL_ORDER_STATUS_ACCEPTED",
        }
        assert (await gate.place(intent))["algoId"] == RISE_COND
        gate._post_once.assert_awaited_once()
        self.assertEqual(accounts.conditional_orders.await_count, 2)

    async def test_rise_http_400_still_is_indeterminate_and_is_not_retried(self):
        public, accounts, gate, intent, _, _, _, _ = self.setup_rise()
        response = Mock(status=400)
        context = Mock()
        context.__aenter__ = AsyncMock(return_value=response)
        context.__aexit__ = AsyncMock(return_value=False)
        post = Mock(return_value=context)
        public._http = Mock(return_value=Mock(post=post))
        gate._post_once = gate._post_http
        with self.assertRaisesRegex(IndeterminateOrder, "HTTP 400"):
            await gate.place(intent)
        post.assert_called_once()
        gate.journal.record_confirmation.assert_not_awaited()
        gate.journal.reserve_once.assert_awaited_once()

    async def test_unverified_rise_or_wrong_side_never_looks_like_protection(self):
        _, accounts, gate, intent, cond, _, _, _ = self.setup_rise()
        from dataclasses import replace

        with self.assertRaisesRegex(NativeVenueError, "can only reduce"):
            await gate.place(replace(intent, buy=True))
        gate._post_once.assert_not_awaited()
        cond["status"] = "TPSL_ORDER_STATUS_TRIGGERED"
        gate._post_once.return_value = {
            "order_id": RISE_COND,
            "status": "TPSL_ORDER_STATUS_ACCEPTED",
        }
        with self.assertRaises(IndeterminateOrder):
            await gate.place(intent)
        gate.journal.record_confirmation.assert_not_awaited()

    async def test_rise_operator_budget_is_independent_and_required(self):
        _, _, gate, intent, _, _, _, _ = self.setup_rise()
        gate._verify_operator_budget = None
        with self.assertRaisesRegex(NativeVenueError, "PermitSingle"):
            await gate.place(intent)
        gate.journal.reserve_once.assert_not_awaited()
        gate._post_once.assert_not_awaited()

    async def test_decibel_protection_move_units_and_exact_chain_version(self):
        from unittest.mock import call

        require_optional_package("aptos_sdk")
        require_optional_package("decibel")
        from aptos_sdk.account import Account as AptosAccount
        from aptos_sdk.bcs import Deserializer
        from aptos_sdk.transactions import RawTransaction

        public = NativePublicMarket("decibel_testnet")
        accounts = NativeAccounts(public, account="0x31", owner_wallet="0x30")
        m = parse_decibel_catalog(
            [
                {
                    "asset_type": "perp",
                    "market_addr": "0x55",
                    "market_name": "APT/USD",
                    "mode": "Open",
                    "px_decimals": 6,
                    "sz_decimals": 5,
                    "tick_size": 1000,
                    "lot_size": 100,
                    "min_size": 100,
                }
            ]
        ).resolve("APTUSDT")
        intent = ProtectiveIntent(
            m, "app-id", False, Decimal("1.111"), Decimal("8.975"), True
        )
        package = "0xaa"
        raw = decibel_place_protection(package, accounts.account, intent)
        bcs = perp_bcs_payload(raw, package).value.args
        self.assertEqual(Deserializer(bcs[2]).sequence(Deserializer.u64), [])
        self.assertEqual(Deserializer(bcs[5]).sequence(Deserializer.u64), [8975000])
        self.assertEqual(Deserializer(bcs[7]).sequence(Deserializer.u64), [111100])
        self.assertEqual(Deserializer(bcs[9]).sequence(Deserializer.u64), [])
        delegate = AptosAccount.generate()
        journal = AsyncMock()
        gate = DecibelGateway(
            accounts=accounts,
            scope=RequestScope(
                public.network,
                accounts.account,
                str(delegate.address()),
                True,
                accounts.owner_wallet,
            ),
            delegate_key=delegate.private_key.hex(),
            journal=journal,
            rest_client=AsyncMock(),
            clock=lambda: 1780000000,
        )
        gate._authorize = AsyncMock()
        wire_payload = decibel_place_protection(gate.package, accounts.account, intent)
        rest = gate._rest
        rest.base_url = "https://fixture.invalid/v1"
        rest.info.return_value = {
            "chain_id": public.network.chain_id,
            "ledger_version": "987",
            "ledger_timestamp": str(1780000000 * 1_000_000),
        }
        rest.view.return_value = json.dumps(["199477900"])
        rest.client.get.return_value = SimpleNamespace(
            status_code=200,
            json=lambda: {"gas_estimate": 100},
        )

        async def draft(sender, compiled):
            self.assertEqual(sender.address(), delegate.address())
            return RawTransaction(
                delegate.address(),
                7,
                compiled,
                2_000_000,
                100,
                1780000090,
                public.network.chain_id,
            )

        async def simulate(tx, sender, estimate_gas_usage):
            self.assertEqual(tx.sender, delegate.address())
            self.assertEqual(tx.sequence_number, 7)
            return [
                {
                    "type": "user_transaction",
                    "sender": str(delegate.address()),
                    "sequence_number": "7",
                    "success": True,
                    "gas_used": "5221",
                    "gas_unit_price": "100",
                    "payload": {"type": "entry_function_payload", **wire_payload},
                }
            ]

        rest.create_bcs_transaction.side_effect = draft
        rest.simulate_transaction.side_effect = simulate
        gate._submit_transaction_once = AsyncMock(
            return_value={"version": "987", "hash": "0x" + "ef" * 32}
        )
        accounts.public.get_mark_price_exact = AsyncMock(return_value=Decimal("9.5"))
        accounts.positions = AsyncMock(
            return_value=[
                {
                    "symbol": "APTUSDT",
                    "positionAmt": "1.111",
                    "positionSide": "BOTH",
                    "entryPrice": "9.2",
                }
            ]
        )
        row = {
            "is_buy": False,
            "is_tpsl": True,
            "asset_type": "perp",
            "order_id": "741",
            "sl_order_id": "741",
            "sl_trigger_price": "8.975",
            "sl_limit_price": None,
            "orig_size": "1.111",
            "remaining_size": "1.111",
            "is_reduce_only": True,
            "unix_ms": 1780000000000,
            "transaction_version": 987,
        }
        live = decibel_order(m, row, is_open=True)

        async def snapshot(symbol, *, version=None):
            self.assertEqual(symbol, m.symbol)
            self.assertIn(version, {986, 987, None})
            return [] if version == 986 else [live]

        accounts.decibel_protection_snapshot = AsyncMock(side_effect=snapshot)
        accounts.verify_binding = AsyncMock(
            side_effect=AssertionError("unexpected network read")
        )
        confirmed = await gate.place(intent)
        self.assertEqual(rest.simulate_transaction.await_count, 2)
        self.assertEqual(gate._submit_transaction_once.await_args.args, (wire_payload,))
        self.assertEqual(
            gate._submit_transaction_once.await_args.kwargs[
                "signed"
            ].transaction.max_gas_amount,
            50_000,
        )
        self.assertEqual(
            (confirmed["algoId"], confirmed["chainVersion"], confirmed["type"]),
            ("741", 987, "STOP_MARKET"),
        )
        accounts.decibel_protection_snapshot.assert_has_awaits(
            [call(m.symbol, version=986), call(m.symbol, version=987)], any_order=True
        )
        self.assertEqual(
            accounts.decibel_protection_snapshot.await_args, call(m.symbol)
        )

        # A stop that was already present before the transaction proves nothing.
        accounts.decibel_protection_snapshot.side_effect = None
        accounts.decibel_protection_snapshot.return_value = [live]
        with self.assertRaisesRegex(IndeterminateOrder, "unique on-chain"):
            await gate.place(intent)
        journal.record_confirmation.assert_awaited_once()
        accounts.verify_binding.assert_not_awaited()

    async def test_ownership_does_not_invent_original_quantity_for_trigger(self):
        _, accounts, _, _, _, _, _, _ = self.setup_rise()
        executor = Mock(accounts=accounts)
        accounts.open_orders = AsyncMock(return_value=[])
        executor.get_open_algo_orders = AsyncMock(
            return_value=[
                {
                    "symbol": "BTCUSDT",
                    "type": "STOP_MARKET",
                    "orderId": RISE_COND,
                    "price": "0",
                    "triggerPrice": "80",
                    "side": "SELL",
                    "reduceOnly": True,
                    "origQty": None,
                    "executedQty": "0",
                    "isAlgo": True,
                }
            ]
        )
        evidence = NativeOrderEvidence(executor)
        with self.assertRaisesRegex(NativeVenueError, "exact total"):
            await evidence.obligations()
        self.assertFalse(await evidence.is_flat())

    async def test_risex_restart_never_infers_cumulative_size_from_resting_steps(self):
        _, accounts, _, _, _, _, _, _ = self.setup_rise()
        ref = "0x" + "ee" * 24
        rest = {
            "symbol": "BTCUSDT",
            "orderId": ref,
            "price": "97.5",
            "side": "SELL",
            "reduceOnly": True,
            "remainingQty": "0.008",
            "isAlgo": False,
        }
        accounts.open_orders = AsyncMock(return_value=[rest])
        accounts.order = AsyncMock(
            return_value={
                **rest,
                "origQty": "0.010",
                "executedQty": "0.002",
                "status": "PARTIALLY_FILLED",
                "type": "LIMIT",
            }
        )
        evidence = NativeOrderEvidence(
            Mock(accounts=accounts, get_open_algo_orders=AsyncMock(return_value=[]))
        )
        _, orders = await evidence.obligations()
        self.assertEqual(orders[("BTCUSDT", False, ref)][4], Decimal("0.010"))
        self.assertEqual(orders[("BTCUSDT", False, ref)][7], Decimal("0.002"))
        accounts.order.return_value["executedQty"] = "0.003"
        with self.assertRaisesRegex(NativeVenueError, "do not agree"):
            await evidence.obligations()
