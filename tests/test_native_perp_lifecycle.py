# ruff: noqa: E402 -- optional dependency checks precede provider imports.
"""Exercise actual controller executors and wire codecs; all I/O is in memory."""

import asyncio
from contextlib import asynccontextmanager
from decimal import Decimal
import json
import os
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch


from tests.optional_dependencies import require_optional_package

require_optional_package("aptos_sdk", allow_module_level=True)
require_optional_package("decibel", allow_module_level=True)

from aptos_sdk.bcs import Deserializer
from bot_module.exchanges.native.catalog import aptos_address, NativeVenueError
from bot_module.exchanges.native.decibel_gateway import DecibelGateway
from bot_module.exchanges.native.decibel_deployments import decibel_package
from bot_module.exchanges.native.execution import IndeterminateOrder
from bot_module.exchanges.native.hedge_contract import (
    VerifiedMark,
    native_hedge_pair,
    preflight_pair,
    reconcile_native_testnet_pair,
)
from bot_module.exchanges.native.protection import RiseOperatorBudget
from bot_module.exchanges.native.public import NativePublicMarket
from bot_module.exchanges.native.risex_gateway import RiseXGateway
from bot_module.exchanges.native.runtime import prepare_native_worker
from bot_module.exchanges.native.wallet_protocol import generate_delegate
from tests.test_native_perp_decibel_live_schema import grants, opt, v


NOW = 1_780_000_000
RISE_WALLET = "0x" + "61" * 20
APTOS_WALLET, APTOS_ACCOUNT, APTOS_MARKET = map(aptos_address, ("0x30", "0x31", "0x55"))
AUTH, ROUTER, OPERATOR = ("0x" + byte * 20 for byte in ("a1", "a2", "a3"))
TEST_ENV = {
    "DEPTH_NATIVE_TESTNET_RUNTIME": "verified-binding-only",
    "ACTIVE_TRADING_ENVIRONMENT": "testnet",
    "DEPTH_NATIVE_TESTNET_MAX_SLIPPAGE_BPS": "25",
    "DEPTH_NATIVE_MANUAL_CANARY": "read-only-preflight",
    "DEPTH_NATIVE_MANUAL_CANARY_EXECUTION": "supervised-testnet-only",
}


class InMemoryOwnership:
    """DB boundary only; use OwnedExecutor and TradingOwnership.reconcile_pending."""

    def __init__(self, module, key_id, account_scope):
        self.module, self.key_id, self.account_scope = module, key_id, account_scope
        self.write_lock = asyncio.Lock()
        self.items, self.resolved = {}, set()
        self.unresolved = lambda: Mock()
        self.sessions = self._session
        self.native_read_paused = False
        self._native_exit_checks = 0
        self.hold_native_exit_check = (
            module.TradingOwnership.hold_native_exit_check.__get__(self)
        )

    def _ensure_native_writes_available(self):
        self.module.TradingOwnership._ensure_native_writes_available(self)

    def pause_native_reads(self):
        self.native_read_paused = True

    async def resume_native_reads(self, evidence, snapshot, snapshot_current):
        # Mirror the durable-store boundary: actual scoped proof and pending
        # reconciliation must succeed, and the controller snapshot must agree.
        await self.recover(evidence)
        await evidence.verify_checkpoint(snapshot)
        assert await snapshot_current() == snapshot
        self.native_read_paused = False
        return True

    async def reserve(self, write):
        if write.operation_id in self.items or (
            write.increases_exposure
            and (self._native_exit_checks or set(self.items) - self.resolved)
        ):
            raise self.module.TradingWriteBlocked(
                "already recorded or awaiting reconciliation"
            )
        self.items[write.operation_id] = SimpleNamespace(
            operation_id=write.operation_id,
            operation=write.operation,
            symbol=write.symbol,
            client_order_ref=write.client_ref,
            exchange_order_ref=write.order_ref,
            is_algo=write.algo,
        )

    async def resolve(self, ref):
        self.resolved.add(ref)

    async def release_proven_unsent(self, ref):
        assert ref in self.items and ref not in self.resolved
        del self.items[ref]

    async def recorded_place_intent(self, symbol, client_id):
        item = self.items.get("place:" + client_id)
        return bool(
            item
            and item.symbol == symbol
            and item.operation == "place"
            and not item.is_algo
            and item.client_order_ref == client_id
        )

    @asynccontextmanager
    async def _session(self):
        pending = [item for key, item in self.items.items() if key not in self.resolved]
        yield SimpleNamespace(
            scalars=AsyncMock(return_value=SimpleNamespace(all=lambda: pending))
        )

    async def recover(self, evidence):
        await self.module.TradingOwnership.reconcile_pending(self, evidence)


class TestnetRig:
    __test__ = False  # fixture helper, not a standalone pytest test class

    def __init__(self, exchange):
        self.public = NativePublicMarket(exchange)
        self.net = self.public.network
        self.rise = self.net.venue == "risex"
        self.wallet, self.account = (
            (RISE_WALLET, RISE_WALLET) if self.rise else (APTOS_WALLET, APTOS_ACCOUNT)
        )
        self.delegate, self.secret = generate_delegate(self.net)
        self.key = 101 if self.rise else 102
        self.current = AsyncMock(return_value=True)
        self.public.get = AsyncMock(side_effect=self.read)
        self.public.get_mark_price_exact = AsyncMock(return_value=Decimal("100"))
        self.public.get_risex_testnet_execution_price = AsyncMock(
            return_value=Decimal("100")
        )
        self.rest = AsyncMock()
        self.rest.chain_id.return_value = self.net.chain_id
        self.rest.info.side_effect = lambda: {
            "chain_id": self.net.chain_id,
            "ledger_version": str(199 + 2 * len(self.rows)),
            "ledger_timestamp": str(NOW * 1_000_000),
        }
        self.rest.view.side_effect = self.aptos_gas_or_view
        self.rest.base_url = "https://aptos.fixture.invalid/v1"
        self.rest.client.get.return_value = SimpleNamespace(
            status_code=200,
            json=lambda: {"gas_estimate": 100},
        )
        self.rest.create_bcs_transaction.side_effect = self.aptos_raw
        self.rest.simulate_transaction.side_effect = self.aptos_simulate
        self.rest.account_resource.side_effect = self.aptos_resource
        self.rest.submit_bcs_transaction.side_effect = self.aptos_send
        self.rest.transaction_by_hash.side_effect = lambda h: next(
            tx for tx in self.txs.values() if tx["hash"] == h
        )
        self.rest.transaction_by_version.side_effect = lambda v: self.txs[v]
        self.rise_send = AsyncMock(side_effect=self.rise_write)
        self.rows, self.txs = [], {}
        self.position = Decimal(0)
        self.unrealized_funding = Decimal(0)
        self.partial_next = None
        self.lose_next = False
        self.budget_ok = True
        self.operator_notional = Decimal("200")

    async def build(self, ownership):
        protocol = Mock(verify_delegation=AsyncMock())
        binding = {
            "venue": self.net.venue,
            "network": "testnet",
            "chain_id": self.net.chain_id,
            "user_id": 10,
            "runtime_key_id": self.key,
            "expires_at": NOW + 7200,
            "owner": self.wallet,
            "account": self.account,
            "delegate": self.delegate,
            "fee_units": 0,
            "builder": None,
            "sealed_key": "offline fixture only",
        }

        async def budget(scope, operator):
            assert scope.account == self.account and operator == OPERATOR
            return RiseOperatorBudget(
                self.net,
                self.account,
                operator,
                self.operator_notional if self.budget_ok else Decimal(0),
                NOW,
                NOW + 1000,
            )

        self.adapter, self.evidence = await prepare_native_worker(
            binding,
            exchange=self.net.venue + "_testnet",
            user_id=10,
            key_id=self.key,
            session=None,
            decrypt=lambda _: self.secret,
            verify_current=self.current,
            clock=lambda: NOW,
            env=TEST_ENV,
            public_factory=lambda *_, **__: self.public,
            protocol_factory=lambda *_, **__: protocol,
            rise_gateway=lambda **kw: RiseXGateway(**kw, post_once=self.rise_send),
            operator_budget_reader=budget if self.rise else None,
            decibel_gateway=lambda **kw: DecibelGateway(**kw, rest_client=self.rest),
        )
        scope = await self.evidence.account_scope()
        self.owner = InMemoryOwnership(ownership, self.key, scope)
        self.executor = ownership.OwnedExecutor(self.adapter, self.owner, self.evidence)
        self.market = (await self.public.catalog()).resolve("BTC/USDC:USDC")

    async def read(self, path, params=None):
        if self.rise:
            return self.read_rise(path, params)
        if path == "/api/v1/markets":
            return [
                {
                    "asset_type": "perp",
                    "market_addr": APTOS_MARKET,
                    "market_name": "BTC/USD",
                    "mode": "Open",
                    "px_decimals": 6,
                    "sz_decimals": 5,
                    "tick_size": 10000,
                    "lot_size": 500,
                    "min_size": 500,
                }
            ]
        if path == "/api/v1/subaccounts":
            assert params["owner"] == self.wallet
            return [
                {
                    "subaccount_address": self.account,
                    "primary_account_address": self.wallet,
                    "is_active": True,
                }
            ]
        if path == "/api/v1/delegations":
            assert params["subaccount"] == self.account
            return [
                {
                    "delegated_account": self.delegate,
                    "permission_type": "TradePerpsAllMarkets",
                    "expiration_time_s": NOW + 7200,
                }
            ]
        if path == "/api/v1/orders":
            assert (
                params["account"] == self.account and params["market"] == APTOS_MARKET
            )
            for row in self.rows:
                if any(
                    row[key] == params[key]
                    for key in ("order_id", "client_order_id")
                    if key in params
                ):
                    return {"status": row["status"], "order": row}
            raise NativeVenueError("decibel market read: HTTP 404")
        if path == "/api/v1/trade_history":
            assert params["account"] == self.account and params["asset_type"] == "perp"
            return {
                "items": [
                    dict(
                        account=self.account,
                        market=APTOS_MARKET,
                        order_id=row["order_id"],
                        action=row["fixture_action"],
                        size=str(row["fixture_fill"]),
                        price="100",
                        fee_amount="0",
                        trade_id=row["transaction_version"],
                        transaction_version=row["transaction_version"],
                        transaction_unix_ms=NOW * 1000,
                    )
                    for row in self.rows
                    if row["fixture_fill"]
                ]
            }
        if path == "/api/v1/account_positions":
            assert params["account"] == self.account
            return (
                [
                    dict(
                        user=self.account,
                        market=APTOS_MARKET,
                        size=str(self.position),
                        entry_price="100",
                        user_leverage="2",
                        is_isolated=False,
                        estimated_liquidation_price="1",
                        unrealized_funding=str(self.unrealized_funding),
                    )
                ]
                if self.position
                else []
            )
        if path == "/api/v1/open_orders":
            return {"items": [], "total_count": 0}
        raise AssertionError(f"Unexpected offline Decibel call: {path}")

    def read_rise(self, path, params):
        if path == "/v1/markets":
            return {
                "markets": [
                    {
                        "market_id": "34",
                        "active": True,
                        "config": {
                            "name": "BTC/USDC",
                            "step_price": "0.1",
                            "step_size": "0.002",
                            "min_order_size": "0.002",
                            "unlocked": True,
                        },
                    }
                ]
            }
        if path == "/v1/auth/eip712-domain":
            return {
                "name": "RiseXAuthorization",
                "version": "1",
                "chain_id": self.net.chain_id,
                "verifying_contract": AUTH,
            }
        if path == "/v1/system/config":
            return {
                "addresses": {"auth": AUTH, "router": ROUTER, "operator_hub": OPERATOR}
            }
        if path == f"/v1/nonce-state/{self.account}":
            return {"nonce_anchor": "0", "current_bitmap_index": len(self.rows)}
        if path == "/v1/auth/session-key-status":
            assert params == {"account": self.account, "signer": self.delegate}
            return {"status": 1}
        if path == "/v1/orders":
            assert params["account"] == self.account and params["market_id"] == "34"
            return {
                "orders": [
                    r
                    for r in self.rows
                    if "order_ids" not in params or r["id"] == params["order_ids"]
                ],
                "has_next_page": False,
            }
        if path == "/v1/positions":
            assert params["account"] == self.account
            return {
                "positions": [
                    dict(
                        account=self.account,
                        market_id="34",
                        size=self.wad(abs(self.position)),
                        side="BUY" if self.position > 0 else "SELL",
                        avg_entry_price=self.wad(Decimal("100")),
                        leverage="2",
                        isolated_usdc_balance="0",
                        unsettled_funding=self.wad(self.unrealized_funding),
                    )
                ]
                if self.position
                else [],
                "has_next_page": False,
            }
        if path == "/v1/orders/open":
            return {"orders": [], "total_orders": "0"}
        if path == "/v1/orders/tpsl":
            return {"orders": [], "total": "0"}
        raise AssertionError(f"Unexpected offline RISEx call: {path}")

    @staticmethod
    def wad(qty):
        return str(int(qty.scaleb(18)))

    def fill(self, qty, buy, reduce):
        amount = self.partial_next if self.partial_next is not None else qty
        self.partial_next = None
        change = amount if buy else -amount
        if reduce:
            assert self.position * change < 0 and abs(change) <= abs(self.position)
        self.position += change
        return amount

    async def rise_write(self, path, payload):
        assert path == "/v1/orders/place" and payload["time_in_force"] == 3
        assert (
            payload["permit"]["account"] == self.account
            and payload["permit"]["signer"] == self.delegate
        )
        case = self.market
        qty = payload["size_steps"] * case.lot
        buy = payload["side"] == 0
        fill = self.fill(qty, buy, payload["reduce_only"])
        oid = "0x" + f"{len(self.rows) + 1:048x}"
        self.rows.append(
            dict(
                id=oid,
                sender=self.account,
                market_id=case.native_id,
                size=str(qty),
                filled_size=str(fill),
                status="ORDER_STATUS_FILLED"
                if qty == fill
                else "ORDER_STATUS_CANCELLED",
                price=str(payload["price_ticks"] * case.tick),
                avg_price="100" if fill else None,
                side="BUY" if buy else "SELL",
                client_order_id=payload["client_order_id"],
                created_at=str(NOW * 10**9),
                type="LIMIT",
                reduce_only=payload["reduce_only"],
            )
        )
        if self.lose_next:
            self.lose_next = False
            raise TimeoutError("simulated lost acknowledgment after matching")
        return {
            "order_id": oid,
            "filled_quantity": self.wad(fill),
            "avg_filled_price": self.wad(Decimal("100")),
        }

    async def aptos_view(self, function, types, args, *, ledger_version):
        assert ledger_version == 199 + 2 * len(self.rows)
        assert types == [] and args[0] == self.account
        package = decibel_package(self.net)
        if function == package + "::perp_engine::list_positions":
            assert args == [self.account]
            return json.dumps(
                [
                    [
                        {
                            "market": {"inner": APTOS_MARKET},
                            "is_long": self.position > 0,
                            "size": str(
                                int(abs(self.position).scaleb(self.market.sz_decimals))
                            ),
                        }
                    ]
                ]
                if self.position
                else [[]]
            )
        if function == package + "::position_tp_sl::get_fixed_sized_tp_sl_orders":
            assert args[:2] == [self.account, APTOS_MARKET] and type(args[2]) is bool
            return json.dumps([[]])
        if function in {
            package + "::position_tp_sl::get_sl_order",
            package + "::position_tp_sl::get_tp_order",
        }:
            assert args == [self.account, APTOS_MARKET]
            return json.dumps([opt()])
        assert args == [self.account]
        prefix = package + "::dex_accounts::"
        if function == prefix + "view_is_subaccount_active":
            return json.dumps([True])
        assert function == prefix + "view_delegated_permissions"
        return json.dumps(grants(self.delegate, self.wallet, NOW + 7200))

    async def aptos_resource(self, address, resource, *, ledger_version):
        assert ledger_version == 199 + 2 * len(self.rows)
        assert (
            aptos_address(str(address)) == self.account
            and resource == "0x1::object::ObjectCore"
        )
        return {"data": {"owner": self.wallet}}

    async def aptos_gas_or_view(self, function, types, args, *, ledger_version):
        if function == "0x1::coin::balance":
            assert types == ["0x1::aptos_coin::AptosCoin"] and args == [self.delegate]
            return json.dumps(["199477900"])
        return await self.aptos_view(
            function, types, args, ledger_version=ledger_version
        )

    async def aptos_raw(self, key, payload):
        from aptos_sdk.transactions import RawTransaction

        assert aptos_address(str(key.address())) == self.delegate
        return RawTransaction(
            key.address(),
            len(self.txs),
            payload,
            2_000_000,
            100,
            NOW + 90,
            self.net.chain_id,
        )

    @staticmethod
    def _decode_sim_arg(arg, kind):
        d = Deserializer(arg)

        def address(x):
            return aptos_address("0x" + x.fixed_bytes(32).hex())

        readers = {
            "a": address,
            "u64": lambda x: str(x.u64()),
            "u128": lambda x: str(x.u128()),
            "bool": lambda x: x.bool(),
            "u8": lambda x: x.u8(),
            "s": lambda x: x.str(),
        }
        if kind.startswith("?"):
            return {"vec": d.sequence(readers[kind[1:]])}
        return readers[kind](d)

    async def aptos_simulate(self, raw, key, *, estimate_gas_usage):
        assert aptos_address(str(key.address())) == self.delegate
        entry = raw.payload.value
        shapes = {
            "place_order_to_subaccount": [
                "a",
                "a",
                "u64",
                "u64",
                "bool",
                "u8",
                "bool",
                "?s",
            ]
            + ["?u64"] * 5
            + ["?a", "?u64"],
            "place_tp_sl_order_for_position": ["a", "a"]
            + ["?u64"] * 6
            + ["?a", "?u64"],
            "cancel_order_to_subaccount": ["a", "u128", "a"],
            "cancel_tp_sl_order_for_position": ["a", "a", "u128"],
        }
        shape = shapes[entry.function]
        assert len(entry.args) == len(shape)
        return [
            dict(
                type="user_transaction",
                success=True,
                sender=self.delegate,
                sequence_number=str(raw.sequence_number),
                gas_used="5221",
                gas_unit_price=str(raw.gas_unit_price),
                payload=dict(
                    type="entry_function_payload",
                    function=f"{entry.module}::{entry.function}",
                    type_arguments=[],
                    arguments=[
                        self._decode_sim_arg(arg, kind)
                        for arg, kind in zip(entry.args, shape)
                    ],
                ),
            )
        ]

    async def aptos_send(self, signed):
        entry = signed.transaction.payload.value
        args = entry.args
        account, market = (
            aptos_address("0x" + Deserializer(args[i]).fixed_bytes(32).hex())
            for i in (0, 1)
        )
        assert (account, market) == (self.account, APTOS_MARKET)
        buy, reduce = (Deserializer(args[index]).bool() for index in (4, 6))
        tif = Deserializer(args[5]).u8()
        assert tif == 2
        ticks, lots = (Deserializer(args[index]).u64() for index in (2, 3))
        (cid,) = Deserializer(args[7]).sequence(Deserializer.str)
        assert all(arg == b"\x00" for arg in args[8:])
        qty = Decimal(lots).scaleb(-self.market.sz_decimals)
        fill = self.fill(qty, buy, reduce)
        ack_version = 200 + 2 * len(self.rows)
        terminal_version = ack_version + 1
        order_id = str(terminal_version)
        status = "Filled" if qty == fill else "Cancelled"
        action = (
            ("CloseShort" if reduce else "OpenLong")
            if buy
            else ("CloseLong" if reduce else "OpenShort")
        )
        self.rows.append(
            dict(
                parent=self.account,
                market=APTOS_MARKET,
                is_buy=buy,
                is_tpsl=False,
                asset_type="perp",
                order_id=order_id,
                client_order_id=cid,
                price=str(Decimal(ticks).scaleb(-self.market.px_decimals)),
                orig_size=str(qty),
                remaining_size=str(qty - fill),
                is_reduce_only=reduce,
                unix_ms=NOW * 1000,
                status=status,
                transaction_version=terminal_version,
                fixture_action=action,
                fixture_fill=fill,
            )
        )
        package = decibel_package(self.net)
        tx_hash = signed.hash()
        order = dict(
            user=account,
            market=market,
            parent=account,
            client_order_id=opt(cid),
            order_id={"order_id": order_id},
            orig_size=str(lots),
            price=str(ticks),
            time_in_force=v("IOC"),
            is_bid=buy,
        )
        order_type = package + "::market_types::OrderEvent"
        committed = dict(type="user_transaction", success=True, sender=self.delegate)
        self.txs[ack_version] = dict(
            committed,
            hash=tx_hash,
            version=str(ack_version),
            payload=dict(
                type="entry_function_payload",
                function=f"{entry.module}::{entry.function}",
                type_arguments=entry.ty_args,
                arguments=[
                    account,
                    market,
                    str(ticks),
                    str(lots),
                    buy,
                    tif,
                    reduce,
                    opt(cid),
                ]
                + [opt() for _ in args[8:]],
            ),
            events=[
                dict(type=order_type, data=v("V1", **order, status=v("ACKNOWLEDGED")))
            ],
        )
        events = [
            dict(
                type=order_type,
                data=v(
                    "V1",
                    **order,
                    status=v(status.upper()),
                    remaining_size=str(
                        int((qty - fill).scaleb(self.market.sz_decimals))
                    ),
                ),
            )
        ]
        if fill:
            events.append(
                dict(
                    type=package + "::perp_positions::TradeEvent",
                    data=v(
                        "V2",
                        account=account,
                        market={"inner": market},
                        order_id=opt({"order_id": order_id}),
                        client_order_id=opt(cid),
                        fill_id=order_id,
                        action=v(action),
                        source=v("OrderFill"),
                        size=str(int(fill.scaleb(self.market.sz_decimals))),
                        price="100000000",
                    ),
                )
            )
        self.txs[terminal_version] = dict(
            committed,
            hash=f"0x{terminal_version:064x}",
            version=str(terminal_version),
            events=events,
        )
        return tx_hash


class NativeTwoVenueOfflineLifecycle(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        with patch.dict(
            os.environ,
            dict.fromkeys(
                ("POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_HOST", "POSTGRES_DB"),
                "offline_fixture",
            ),
        ):
            from bot_module import trading_ownership
        self.mod = trading_ownership
        self.rise, self.dec = TestnetRig("risex_testnet"), TestnetRig("decibel_testnet")
        for rig in (self.rise, self.dec):
            await rig.build(self.mod)
            self.addAsyncCleanup(rig.adapter.close)
        self.legs = preflight_pair(
            *(
                VerifiedMark(r.net, r.market, Decimal("100"), NOW * 1000)
                for r in (self.rise, self.dec)
            ),
            now_ms=NOW * 1000,
            buy_a=True,
            target_size="0.039",
            slippage_bps=25,
            scopes=(self.rise.owner.account_scope, self.dec.owner.account_scope),
            durable_ids=("hedge-a", "hedge-b"),
        )

    async def open_leg(self, rig, leg):
        return await rig.executor.place_order(
            leg.mark.market.symbol,
            "BUY" if leg.buy else "SELL",
            "MARKET",
            quantity=leg.quantity,
            newClientOrderId=leg.client_id,
            **{"maxExecutionPrice" if leg.buy else "minExecutionPrice": leg.bound},
        )

    async def reconcile(self):
        return await reconcile_native_testnet_pair(
            self.legs, (self.rise.evidence, self.dec.evidence)
        )

    async def test_both_legs_funding_read_and_scoped_reduce_to_flat(self):
        for rig, leg in zip((self.rise, self.dec), self.legs):
            result = await self.open_leg(rig, leg)
            self.assertEqual(result["status"], "FILLED")
            self.assertIn("place:" + leg.client_id, rig.owner.resolved)
        self.assertEqual((await self.reconcile()).state, "MATCHED")
        self.rise.unrealized_funding, self.dec.unrealized_funding = (
            Decimal("-0.023"),
            Decimal("0.022"),
        )
        for rig, leg in zip((self.rise, self.dec), self.legs):
            (position,) = await rig.executor.get_open_positions()
            self.assertEqual(
                Decimal(position["unrealizedFunding"]), rig.unrealized_funding
            )
            # Nonzero positions with no saved protection must never look restart-safe.
            with self.assertRaises(self.mod.TradingWriteBlocked):
                await rig.evidence.verify_checkpoint({})
            with self.assertRaises(TimeoutError):
                await rig.executor.place_order(
                    "BTCUSDT",
                    "BUY" if leg.buy else "SELL",
                    "MARKET",
                    closePosition=True,
                    newClientOrderId="wrong-close",
                )
            sent_before = len(rig.rows)
            result = await rig.executor.place_order(
                "BTCUSDT",
                "SELL" if leg.buy else "BUY",
                "MARKET",
                closePosition=True,
                newClientOrderId="reduce-close",
            )
            self.assertIs(result["reduceOnly"], True)
            self.assertEqual(result["status"], "FILLED")
            self.assertEqual(len(rig.rows), sent_before + 1)
            await rig.evidence.verify_checkpoint({})
        self.assertEqual((self.rise.position, self.dec.position), (0, 0))

    async def test_missing_budget_and_missing_terminal_evidence_never_request_a_write(
        self,
    ):
        from bot_module.controller import TradingController

        self.rise.budget_ok = False
        # The exchange no longer requires an OperatorHub allowance for an
        # unprotected normal order. The actual controller's protected-entry
        # preflight must block before any request is constructed instead.
        self.assertFalse(
            await TradingController._check_risex_entry_stop(
                self.rise.executor,
                "BTCUSDT",
                Decimal("0.030"),
                Decimal("100"),
                Decimal("98"),
                no_stop=False,
            )
        )
        self.rise.rise_send.assert_not_awaited()
        with self.assertRaises(IndeterminateOrder):
            await self.reconcile()
        self.dec.rest.submit_bcs_transaction.assert_not_awaited()

    async def test_lost_ack_partial_sibling_recovers_exact_imbalance_without_resend(
        self,
    ):
        self.rise.lose_next = True
        self.dec.partial_next = Decimal("0.010")
        with self.assertRaises(TimeoutError):
            await self.open_leg(self.rise, self.legs[0])
        self.assertNotIn("place:hedge-a", self.rise.owner.resolved)
        with self.assertRaises(self.mod.TradingWriteBlocked):
            await self.open_leg(self.rise, self.legs[0])
        second = await self.open_leg(self.dec, self.legs[1])
        self.assertEqual(
            (second["status"], Decimal(second["executedQty"])),
            ("CANCELED", Decimal("0.010")),
        )
        await self.rise.owner.recover(self.rise.evidence)
        self.assertIn("place:hedge-a", self.rise.owner.resolved)
        proof = await self.reconcile()
        self.assertEqual(
            (proof.state, proof.net_base, proof.matched_size),
            ("UNBALANCED", Decimal("0.020"), Decimal("0.010")),
        )
        self.rise.rise_send.assert_awaited_once()
        self.dec.rest.submit_bcs_transaction.assert_awaited_once()
        self.dec.current.return_value = False
        with self.assertRaisesRegex(NativeVenueError, "revoked"):
            await self.reconcile()

    async def test_app_hedge_launch_gate_requires_explicit_network_admission(self):
        with self.assertRaisesRegex(
            NativeVenueError, "Testnet hedge execution is disabled"
        ):
            native_hedge_pair(
                "risex_testnet", "decibel_testnet", size_mode="SYNC_STEP", live=True
            )
        self.assertTrue(
            native_hedge_pair(
                "risex_testnet",
                "decibel_testnet",
                size_mode="SYNC_STEP",
                live=True,
                allow_live_testnet=True,
            )
        )
        with self.assertRaisesRegex(
            NativeVenueError, "Mainnet hedge execution is disabled"
        ):
            native_hedge_pair(
                "risex",
                "decibel",
                size_mode="SYNC_STEP",
                live=True,
                allow_live_testnet=True,
            )
        with self.assertRaisesRegex(NativeVenueError, "same network"):
            native_hedge_pair(
                "risex_testnet",
                "decibel",
                size_mode="SYNC_STEP",
                live=True,
                allow_live_testnet=True,
                allow_live_mainnet=True,
            )
        self.rise.rise_send.assert_not_awaited()
        self.dec.rest.submit_bcs_transaction.assert_not_awaited()
