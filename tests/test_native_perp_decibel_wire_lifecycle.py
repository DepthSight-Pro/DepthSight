# ruff: noqa: E402 -- optional dependency checks precede provider imports.
"""Decibel wire fixture: actual BCS gateway, pinned RPC proofs and ownership."""

from decimal import Decimal as D
from unittest.mock import AsyncMock
import json

import pytest
import pytest_asyncio

from tests.optional_dependencies import require_optional_package

require_optional_package("aptos_sdk", allow_module_level=True)
require_optional_package("decibel", allow_module_level=True)

from aptos_sdk.bcs import Deserializer
from bot_module.exchanges.native.catalog import aptos_address
from bot_module.exchanges.native.decibel_deployments import decibel_package
from tests.test_native_perp_decibel_live_schema import grants, opt, v
from tests.test_native_perp_lifecycle import (
    NOW,
    APTOS_MARKET,
    TestnetRig as _TestnetRig,
)
from tests.test_native_perp_risex_wire_lifecycle import SYMBOL


class RestingDecibelRig(_TestnetRig):
    def __init__(self, *, same_stop_id=True):
        super().__init__("decibel_testnet")
        self.ledger = 199
        self.protection = {}
        self.snapshots = {199: {}}
        self.same_stop_id = same_stop_id
        self.average = D(0)
        self.fills = []
        self.mutations = []
        self.read_failure = None
        self.rest.info.side_effect = lambda: {
            "chain_id": self.net.chain_id,
            "ledger_version": str(self.ledger),
            "ledger_timestamp": str(NOW * 1_000_000),
        }

    async def build(self, ownership):
        await super().build(ownership)
        self.owner.quarantine = AsyncMock()
        self.owner.save_checkpoint = AsyncMock()
        self.owner.native_read_paused = False
        self.owner.is_quarantined = AsyncMock(return_value=False)
        self.owner.reconcile_pending = self.owner.recover

    async def read(self, path, params=None):
        if path == "/api/v1/trade_history":
            assert params["account"] == self.account and params["asset_type"] == "perp"
            return {"items": list(reversed(self.fills))}
        if path == "/api/v1/open_orders":
            assert params["account"] == self.account
            opened = [dict(r) for r in self.rows if r["status"] == "Open"]
            return {"items": opened, "total_count": len(opened)}
        if path == "/api/v1/account_positions" and self.read_failure:
            raise self.read_failure
        value = await super().read(path, params)
        if path == "/api/v1/account_positions":
            for p in value:
                p["entry_price"] = str(self.average)
        return value

    async def aptos_view(self, function, types, args, *, ledger_version):
        assert types == [] and args[0] == self.account
        if function.endswith("::view_is_subaccount_active"):
            assert ledger_version == self.ledger and args == [self.account]
            return json.dumps([True])
        if function.endswith("::view_delegated_permissions"):
            assert ledger_version == self.ledger and args == [self.account]
            return json.dumps(grants(self.delegate, self.wallet, NOW + 7200))
        if function.endswith("::list_positions"):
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
        assert args[1] == APTOS_MARKET and ledger_version in self.snapshots
        stops = self.snapshots[ledger_version]
        if function.endswith("::get_fixed_sized_tp_sl_orders"):
            return json.dumps(
                [[r for r in stops.values() if r["fixture_stop"] is not args[2]]]
            )
        assert function.endswith(("::get_sl_order", "::get_tp_order"))
        return json.dumps([opt()])

    async def aptos_resource(self, address, resource, *, ledger_version):
        assert ledger_version == self.ledger
        assert (
            aptos_address(str(address)) == self.account
            and resource == "0x1::object::ObjectCore"
        )
        return {"data": {"owner": self.wallet}}

    def commit(self, events, payload=None):
        self.ledger += 1
        tx = dict(
            type="user_transaction",
            success=True,
            sender=self.delegate,
            hash=f"0x{self.ledger:064x}",
            version=str(self.ledger),
            events=events,
        )
        if payload is not None:
            tx["payload"] = payload
        self.txs[self.ledger] = tx
        self.snapshots[self.ledger] = {k: dict(r) for k, r in self.protection.items()}
        return tx

    @staticmethod
    def _address(arg):
        return aptos_address("0x" + Deserializer(arg).fixed_bytes(32).hex())

    def order_event(self, row, status, **kw):
        return dict(
            type=decibel_package(self.net) + "::market_types::OrderEvent",
            data=v(
                "V1",
                user=self.account,
                market=APTOS_MARKET,
                parent=self.account,
                client_order_id=opt(row["client_order_id"]),
                order_id={"order_id": row["order_id"]},
                orig_size=str(int(D(row["orig_size"]).scaleb(self.market.sz_decimals))),
                price=str(int(D(row["price"]).scaleb(self.market.px_decimals))),
                time_in_force=v(row["fixture_tif"]),
                is_bid=row["is_buy"],
                status=v(status),
                **kw,
            ),
        )

    def match(self, oid, amount, price):
        row = next(r for r in self.rows if r["order_id"] == oid)
        amount, price = D(str(amount)), D(str(price))
        assert 0 <= amount <= D(row["remaining_size"])
        change = amount if row["is_buy"] else -amount
        if row["is_reduce_only"]:
            assert (
                not change
                or self.position * change < 0
                and amount <= abs(self.position)
            )
        elif amount:
            assert not self.position or self.position * change > 0
            self.average = (self.average * abs(self.position) + amount * price) / (
                abs(self.position) + amount
            )
        self.position += change
        if not self.position:
            self.average = D(0)
        remaining = D(row["remaining_size"]) - amount
        row["remaining_size"] = str(remaining)
        status = (
            "FILLED"
            if remaining == 0
            else "CANCELLED"
            if row["fixture_tif"] == "IOC"
            else "OPEN"
        )
        row["status"] = {"FILLED": "Filled", "CANCELLED": "Cancelled", "OPEN": "Open"}[
            status
        ]
        version = self.ledger + 1
        row["transaction_version"] = version
        events = [
            self.order_event(
                row,
                status,
                remaining_size=str(int(remaining.scaleb(self.market.sz_decimals))),
                size_delta=str(int(remaining.scaleb(self.market.sz_decimals))),
            )
        ]
        if amount:
            action = (
                ("CloseShort" if row["is_reduce_only"] else "OpenLong")
                if row["is_buy"]
                else ("CloseLong" if row["is_reduce_only"] else "OpenShort")
            )
            events.append(
                dict(
                    type=decibel_package(self.net) + "::perp_positions::TradeEvent",
                    data=v(
                        "V2",
                        account=self.account,
                        market={"inner": APTOS_MARKET},
                        order_id=opt({"order_id": oid}),
                        client_order_id=opt(row["client_order_id"]),
                        fill_id=str(version),
                        action=v(action),
                        source=v("OrderFill"),
                        size=str(int(amount.scaleb(self.market.sz_decimals))),
                        price=str(int(price.scaleb(self.market.px_decimals))),
                    ),
                )
            )
            self.fills.append(
                dict(
                    account=self.account,
                    market=APTOS_MARKET,
                    order_id=oid,
                    action=action,
                    size=str(amount),
                    price=str(price),
                    fee_amount="0.001" if row["is_reduce_only"] else "0",
                    trade_id=str(version),
                    transaction_version=version,
                    transaction_unix_ms=NOW * 1000 + version,
                )
            )
        self.commit(events)

    async def aptos_send(self, signed):
        entry, args = (
            signed.transaction.payload.value,
            signed.transaction.payload.value.args,
        )
        assert signed.transaction.max_gas_amount == 50_000
        self.mutations.append(entry.function)
        assert self._address(args[0]) == self.account
        version = self.ledger + 1
        if entry.function == "place_order_to_subaccount":
            assert self._address(args[1]) == APTOS_MARKET and len(args) == 15
            buy, reduce = (Deserializer(args[i]).bool() for i in (4, 6))
            tif = Deserializer(args[5]).u8()
            assert tif in {0, 2}
            ticks, lots = (Deserializer(args[i]).u64() for i in (2, 3))
            (cid,) = Deserializer(args[7]).sequence(Deserializer.str)
            assert all(arg == b"\x00" for arg in args[8:])
            qty = D(lots).scaleb(-self.market.sz_decimals)
            oid = str(version)
            row = dict(
                parent=self.account,
                market=APTOS_MARKET,
                is_buy=buy,
                is_tpsl=False,
                asset_type="perp",
                order_id=oid,
                client_order_id=cid,
                price=str(D(ticks).scaleb(-self.market.px_decimals)),
                orig_size=str(qty),
                remaining_size=str(qty),
                is_reduce_only=reduce,
                unix_ms=NOW * 1000,
                status="Open",
                transaction_version=version,
                fixture_tif="IOC" if tif else "GTC",
                order_type="IOC" if tif else "GTC",
            )
            self.rows.append(row)
            event = self.order_event(row, "ACKNOWLEDGED")
            # The GTC acknowledgement uses the on-chain fields at the top
            # level; the IOC proof additionally validates its Move variant.
            payload = dict(
                type="entry_function_payload",
                function=f"{entry.module}::{entry.function}",
                type_arguments=entry.ty_args,
                arguments=[
                    self.account,
                    APTOS_MARKET,
                    str(ticks),
                    str(lots),
                    buy,
                    tif,
                    reduce,
                    opt(cid),
                ]
                + [opt() for _ in args[8:]],
            )
            tx = self.commit([event], payload)
            if tif:
                amount = qty if self.partial_next is None else self.partial_next
                self.partial_next = None
                self.match(oid, amount, await self.public.get_mark_price_exact(SYMBOL))
        elif entry.function == "place_tp_sl_order_for_position":
            assert self._address(args[1]) == APTOS_MARKET
            options = [Deserializer(a).sequence(Deserializer.u64) for a in args[2:8]]
            stop = bool(options[3])
            price, _, amount = options[3:6] if stop else options[:3]
            assert len(price) == len(amount) == 1 and all(
                a == b"\x00" for a in args[8:]
            )
            existing = next(
                (k for k, r in self.protection.items() if r["fixture_stop"] == stop),
                None,
            )
            oid = existing if self.same_stop_id and existing and stop else str(version)
            self.protection[oid] = v(
                "V1",
                account=self.account,
                order_id={"order_id": oid},
                size=opt(str(amount[0])),
                limit_price=opt(),
                trigger_price=str(price[0]),
                fixture_stop=stop,
            )
            event = dict(
                type=decibel_package(self.net)
                + "::perp_positions::PositionUpdateEvent",
                data=v(
                    "V1",
                    user=self.account,
                    market={"inner": APTOS_MARKET},
                    is_long=self.position > 0,
                    size=str(int(abs(self.position).scaleb(self.market.sz_decimals))),
                    fixed_sized_sls=[
                        dict(
                            order_id=oid,
                            size=str(amount[0]),
                            trigger_price=str(price[0]),
                            limit_price=opt(),
                        )
                    ],
                ),
            )
            payload = dict(
                type="entry_function_payload",
                function=f"{entry.module}::{entry.function}",
                type_arguments=[],
                arguments=[self.account, APTOS_MARKET]
                + [opt(*[str(n) for n in vals]) for vals in options]
                + [opt(), opt()],
            )
            tx = self.commit([event], payload)
        elif entry.function == "cancel_tp_sl_order_for_position":
            assert self._address(args[1]) == APTOS_MARKET
            del self.protection[str(Deserializer(args[2]).u128())]
            tx = self.commit([])
        else:
            assert entry.function == "cancel_order_to_subaccount"
            assert self._address(args[2]) == APTOS_MARKET
            oid = str(Deserializer(args[1]).u128())
            row = next(r for r in self.rows if r["order_id"] == oid)
            assert row["status"] == "Open"
            row.update(status="Cancelled", transaction_version=version)
            tx = self.commit(
                [
                    self.order_event(
                        row,
                        "CANCELLED",
                        size_delta=str(
                            int(
                                D(row["remaining_size"]).scaleb(self.market.sz_decimals)
                            )
                        ),
                    )
                ]
            )
        tx["hash"] = signed.hash()
        if self.lose_next:
            self.lose_next = False
            raise TimeoutError("simulated lost Aptos SDK acknowledgement")
        return tx["hash"]

    async def entry(self, side, qty=".02", cid="entry"):
        return await self.executor.place_order(
            SYMBOL,
            side,
            "MARKET",
            quantity=qty,
            newClientOrderId=cid,
            **{
                "maxExecutionPrice" if side == "BUY" else "minExecutionPrice": "100.2"
                if side == "BUY"
                else "99.8"
            },
        )

    async def limit(self, side, qty, price, cid, *, reduce=False):
        return await self.executor.place_order(
            SYMBOL,
            side,
            "LIMIT",
            quantity=qty,
            price=price,
            timeInForce="GTC",
            newClientOrderId=cid,
            reduceOnly=reduce,
        )

    async def stop(self, side, qty, price, cid):
        return await self.executor.place_order(
            SYMBOL,
            side,
            "STOP_MARKET",
            quantity=qty,
            stopPrice=price,
            reduceOnly=True,
            newClientOrderId=cid,
            workingType="MARK_PRICE",
        )


@pytest_asyncio.fixture(params=[True, False], ids=["in-place-stop", "new-stop-id"])
async def decibel(request):
    from bot_module import trading_ownership

    venue = RestingDecibelRig(same_stop_id=request.param)
    await venue.build(trading_ownership)
    try:
        yield venue
    finally:
        await venue.adapter.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["BUY", "SELL"])
async def test_decibel_aptos_gtc_partial_resize_protection_and_cancel_exact(
    decibel, side
):
    opposite = "SELL" if side == "BUY" else "BUY"
    sl_price = "90" if side == "BUY" else "110"
    assert (await decibel.entry(side))["status"] == "FILLED"
    old = await decibel.stop(opposite, ".02", sl_price, "old-sl")
    pending = await decibel.limit(
        side, ".015", "98" if side == "BUY" else "102", "so-first"
    )
    other = await decibel.limit(
        side, ".02", "96" if side == "BUY" else "104", "so-second"
    )
    decibel.match(pending["orderId"], ".005", pending["price"])
    event = (await decibel.executor.fetch_order_event(SYMBOL, pending["orderId"]))["o"]
    assert event["X"] == "PARTIALLY_FILLED" and D(event["z"]) == D(".005")
    assert D(event["ap"]) == D(pending["price"])
    new_ref, _ = await decibel.executor.replace_native_stop(
        SYMBOL,
        old["algoId"],
        (decibel.position, decibel.average),
        D(sl_price),
    )
    assert (new_ref == old["algoId"]) is decibel.same_stop_id
    assert (
        "cancel_tp_sl_order_for_position" in decibel.mutations
    ) is not decibel.same_stop_id
    _, orders = await decibel.evidence.obligations()
    assert orders[(SYMBOL, True, new_ref)][4] == D(".025")
    assert orders[(SYMBOL, False, other["orderId"])][4] == D(".02")
    assert orders[(SYMBOL, False, pending["orderId"])][-1] == D(".005")
    await decibel.executor.cancel_order(SYMBOL, orderId=pending["orderId"])
    terminal = (await decibel.executor.fetch_order_event(SYMBOL, pending["orderId"]))[
        "o"
    ]
    assert terminal["X"] == "CANCELED" and D(terminal["z"]) == D(".005")
    await decibel.executor.cancel_order(SYMBOL, orderId=other["orderId"])
    await decibel.executor.cancel_order(SYMBOL, orderId=new_ref, is_algo_order=True)
    await decibel.executor.place_order(
        SYMBOL, opposite, "MARKET", closePosition=True, newClientOrderId="close"
    )
    assert await decibel.evidence.is_flat()
    await decibel.evidence.verify_checkpoint({})


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["BUY", "SELL"])
async def test_two_decibel_dca_fills_preserve_stop_and_resting_siblings(decibel, side):
    from tests.test_native_perp_risex_wire_lifecycle import exercise_dca_wire

    await exercise_dca_wire(decibel, side, same_stop_id=decibel.same_stop_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["BUY", "SELL"])
async def test_decibel_grid_and_partial_market_scale_in(decibel, side):
    from tests.test_native_perp_risex_wire_lifecycle import exercise_grid_scale_in_wire

    await exercise_grid_scale_in_wire(decibel, side)


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["BUY", "SELL"])
@pytest.mark.parametrize(
    "conditional", [False, True], ids=["final-tp", "conditional-exit"]
)
async def test_decibel_partial_tp_be_trail_and_exact_final_exit(
    decibel, side, monkeypatch, conditional
):
    from tests.test_native_perp_risex_wire_lifecycle import (
        exercise_management_and_exit_wire,
    )

    await exercise_management_and_exit_wire(
        decibel, side, monkeypatch, conditional=conditional
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 500, 0], ids=["429", "500", "timeout"])
async def test_decibel_account_read_outage_has_no_exchange_write(decibel, status):
    from tests.test_native_perp_risex_wire_lifecycle import exercise_read_outage

    await exercise_read_outage(decibel, status)
