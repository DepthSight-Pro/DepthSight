"""Controller/ownership regression over a deterministic RISEx venue boundary.

The worker, adapter, EIP-712 wire gateway, exact order lookup, order-journal
reconciliation, VisualBuilderStrategy and controller are production code. Only
remote matching, persistence and incoming market snapshots are fixture data.
No network access or actual account credentials are needed.
"""

import asyncio
import base64
import logging
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
import pytest_asyncio

from tests.test_native_perp_lifecycle import NOW, TestnetRig as _TestnetRig

SYMBOL = "BTCUSDT"
MARKET = "futures_usdtm"


class RestingRiseRig(_TestnetRig):
    def __init__(self):
        super().__init__("risex_testnet")
        self.conditions = []
        self.average = D(0)
        self.writes = []
        self.fills = []
        self.stale_order = {}
        self.read_failure = None
        self.mark = D("100")
        self.public.get_mark_price_exact = AsyncMock(side_effect=lambda *_: self.mark)

    async def build(self, ownership):
        await super().build(ownership)
        self.owner.quarantine = AsyncMock()
        self.owner.save_checkpoint = AsyncMock()
        self.owner.native_read_paused = False
        self.owner.is_quarantined = AsyncMock(return_value=False)
        self.owner.reconcile_pending = self.owner.recover
        self.public.get_risex_testnet_execution_price = AsyncMock(
            side_effect=lambda *_a, **_k: self.mark
        )

    def read_rise(self, path, params):
        if path == "/v1/positions":
            if self.read_failure:
                raise self.read_failure
            result = super().read_rise(path, params)
            for row in result["positions"]:
                row["avg_entry_price"] = self.wad(self.average)
            return result
        if path == "/v1/trade-history":
            assert (
                params["account"] == self.account
                and params["market_id"] == self.market.native_id
            )
            return {
                "wallet_address": self.account,
                "trades": list(reversed(self.fills)),
            }
        if path == "/v1/orders/open":
            assert params["account"] == self.account
            opened = [
                dict(
                    account=self.account,
                    market_id=r["market_id"],
                    order_id=r["id"],
                    resting_order_id=str(i + 1),
                    size_steps=str(
                        int((D(r["size"]) - D(r["filled_size"])) / self.market.lot)
                    ),
                    price_ticks=str(int(D(r["price"]) / self.market.tick)),
                    side=0 if r["side"] == "BUY" else 1,
                    client_order_id=r["client_order_id"],
                    reduce_only=r["reduce_only"],
                )
                for i, r in enumerate(self.rows)
                if r["status"] == "ORDER_STATUS_OPEN"
            ]
            return {"orders": opened, "total_orders": str(len(opened))}
        if path == "/v1/orders/tpsl":
            assert ("account", self.account) in params
            live = any(k == "statuses" for k, _ in params)
            rows = [
                r.copy()
                for r in self.conditions
                if not live or r["status"] == "TPSL_ORDER_STATUS_ACCEPTED"
            ]
            return {"orders": rows, "total": str(len(rows))}
        result = super().read_rise(path, params)
        if path == "/v1/orders":
            result["orders"] = [
                self.stale_order.get(r["id"], r).copy() for r in result["orders"]
            ]
        return result

    def match(self, oid, amount, price):
        row = next(r for r in self.rows if r["id"] == oid)
        amount, price = D(str(amount)), D(str(price))
        before = D(row["filled_size"])
        assert amount > 0 and before + amount <= D(row["size"])
        sign = 1 if row["side"] == "BUY" else -1
        change = sign * amount
        if row["reduce_only"]:
            assert change * self.position < 0 and amount <= abs(self.position)
        else:
            assert not self.position or self.position * change > 0
            self.average = (abs(self.position) * self.average + amount * price) / (
                abs(self.position) + amount
            )
        self.position += change
        prior_value = before * D(row["avg_price"] or 0)
        row["filled_size"] = str(before + amount)
        row["avg_price"] = str((prior_value + amount * price) / (before + amount))
        row["status"] = (
            "ORDER_STATUS_FILLED"
            if before + amount == D(row["size"])
            else "ORDER_STATUS_OPEN"
        )
        self.fills.append(
            dict(
                id=str(len(self.fills) + 1),
                order_id=oid,
                market_id=row["market_id"],
                size=str(amount),
                price=str(price),
                side=row["side"],
                time=str((NOW * 1000 + len(self.fills) + 1) * 1_000_000),
                fee="0.001" if row["reduce_only"] else "0",
            )
        )
        if not self.position:
            self.average = D(0)

    async def rise_write(self, path, payload):
        # Tests assert outbound wire codes; responses use independently
        # specified public HTTP schemas (not adapter acknowledgement objects).
        self.writes.append((path, payload.copy()))
        if path == "/v1/orders/tpsl":
            assert (
                payload["account"] == self.account
                and payload["signer"] == self.delegate
            )
            assert len(base64.b64decode(payload["signature"], validate=True)) == 65
            assert payload["order_type"] == "MARKET" and payload["limit_price"] == "0"
            assert (
                payload["stop_price_option"] == "MARK_PRICE" and payload["tif"] == "IOC"
            )
            oid = str(UUID(int=len(self.writes)))
            self.conditions.append(
                {
                    **payload,
                    "order_id": oid,
                    "reduce_only": True,
                    "filled_size": "0",
                    "status": "TPSL_ORDER_STATUS_ACCEPTED",
                }
            )
            return {"order_id": oid, "status": "TPSL_ORDER_STATUS_ACCEPTED"}
        if path == "/v1/orders/tpsl/cancel":
            row = next(
                r for r in self.conditions if r["order_id"] == payload["order_id"]
            )
            assert row["status"] == "TPSL_ORDER_STATUS_ACCEPTED"
            if getattr(self, "require_replacement_before_cancel", False):
                replacement = [
                    r
                    for r in self.conditions
                    if r is not row and r["status"] == "TPSL_ORDER_STATUS_ACCEPTED"
                ]
                assert len(replacement) == 1
                assert D(replacement[0]["size"]) == abs(self.position)
                assert replacement[0]["stop_type"] == row["stop_type"] == "STOP_LOSS"
                assert (
                    replacement[0]["side"] == row["side"]
                    and replacement[0]["reduce_only"]
                )
                assert (
                    D(replacement[0]["stop_price"])
                    == D(row["stop_price"])
                    == D("46903")
                )
            row["status"] = "TPSL_ORDER_STATUS_CANCELLED"
            return {"success": True, "order_id": row["order_id"]}
        assert payload["permit"]["account"] == self.account
        assert payload["permit"]["signer"] == self.delegate
        assert (
            len(base64.b64decode(payload["permit"]["signature"], validate=True)) == 65
        )
        if path == "/v1/orders/cancel":
            row = next(r for r in self.rows if r["id"] == payload["order_id"])
            assert row["status"] == "ORDER_STATUS_OPEN"
            row["status"] = "ORDER_STATUS_CANCELLED"
            return {"success": True}
        assert path == "/v1/orders/place"
        qty, price = (
            payload["size_steps"] * self.market.lot,
            payload["price_ticks"] * self.market.tick,
        )
        tif = payload["time_in_force"]
        assert tif in {0, 3}
        oid = "0x" + f"{len(self.rows) + 1:048x}"
        row = dict(
            id=oid,
            sender=self.account,
            market_id=self.market.native_id,
            size=str(qty),
            filled_size="0",
            status="ORDER_STATUS_OPEN",
            price=str(price),
            avg_price=None,
            side="BUY" if payload["side"] == 0 else "SELL",
            client_order_id=payload["client_order_id"],
            created_at=str(NOW * 10**9),
            type="LIMIT",
            reduce_only=payload["reduce_only"],
        )
        self.rows.append(row)
        if tif == 3:
            fill = self.partial_next if self.partial_next is not None else qty
            self.partial_next = None
            if fill:
                self.match(oid, fill, self.mark)
            if fill != qty:
                row["status"] = "ORDER_STATUS_CANCELLED"
        if self.lose_next:
            self.lose_next = False
            raise TimeoutError("lost simulated write acknowledgement")
        return {
            "order_id": oid,
            "filled_quantity": self.wad(D(row["filled_size"])),
            "avg_filled_price": self.wad(D(row["avg_price"] or 0)),
        }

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
            newClientOrderId=cid,
            reduceOnly=True,
            workingType="MARK_PRICE",
        )


@pytest_asyncio.fixture
async def rise():
    from bot_module import trading_ownership

    venue = RestingRiseRig()
    await venue.build(trading_ownership)
    try:
        yield venue
    finally:
        await venue.adapter.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["BUY", "SELL"])
async def test_risex_wire_entry_ioc_partial_zero_fill_limit_and_exit(rise, side):
    opposite = "SELL" if side == "BUY" else "BUY"
    rise.partial_next = D(".008")
    first = await rise.entry(side)
    assert D(first["executedQty"]) == D(".008")
    event = await rise.executor.fetch_order_event(SYMBOL, first["orderId"])
    assert event["o"]["X"] == "CANCELED" and D(event["o"]["ap"]) == D("100")
    rise.partial_next = D(0)
    nofill = await rise.entry(side, cid="unfilled")
    event = await rise.executor.fetch_order_event(SYMBOL, nofill["orderId"])
    assert event["o"]["X"] == "CANCELED"
    assert D(event["o"]["z"]) == 0
    assert abs(rise.position) == D(".008")
    order = await rise.limit(
        side, ".012", "98.13" if side == "BUY" else "101.87", "gtc"
    )
    assert order["status"] == "NEW"
    assert D(order["price"]) == D("98.1" if side == "BUY" else "101.9")
    rise.match(order["orderId"], ".004", order["price"])
    partial = (await rise.executor.fetch_order_event(SYMBOL, order["orderId"]))["o"]
    assert partial["X"] == "PARTIALLY_FILLED" and D(partial["z"]) == D(".004")
    await rise.executor.cancel_order(SYMBOL, orderId=order["orderId"])
    terminal = (await rise.executor.fetch_order_event(SYMBOL, order["orderId"]))["o"]
    assert terminal["X"] == "CANCELED" and terminal["z"] == partial["z"]
    assert abs(rise.position) == D(".012")
    closed = await rise.executor.place_order(
        SYMBOL,
        opposite,
        "MARKET",
        closePosition=True,
        newClientOrderId="close-exact",
    )
    assert closed["reduceOnly"] is True and D(closed["executedQty"]) == D(".012")
    assert await rise.evidence.is_flat()
    await rise.evidence.verify_checkpoint({})
    await rise.entry(side, cid="reentry")
    assert abs(rise.position) == D(".02")


@pytest.mark.asyncio
async def test_risex_lost_gtc_ack_blocks_duplicate_and_recovers_scoped_order(rise):
    from bot_module.trading_ownership import TradingWriteBlocked

    rise.lose_next = True
    with pytest.raises(TimeoutError):
        await rise.limit("BUY", ".012", "98", "lost-gtc")
    with pytest.raises(TradingWriteBlocked):
        await rise.limit("BUY", ".012", "98", "lost-gtc")
    assert len(rise.writes) == 1
    await rise.owner.recover(rise.evidence)
    assert "place:lost-gtc" in rise.owner.resolved
    assert len(rise.writes) == 1
    positions, orders = await rise.evidence.obligations()
    assert positions == {} and len(orders) == 1


def make_controller(venue, pos):
    from bot_module.controller import (
        ActivePositionMap,
        TradingController,
        SignalDirection,
    )

    long = pos.direction == SignalDirection.LONG
    ctl = object.__new__(TradingController)
    ctl._active_positions = ActivePositionMap()
    ctl._active_positions[MARKET + ":" + SYMBOL] = pos
    ctl._positions_dict_lock = asyncio.Lock()
    ctl._symbol_locks = {}
    ctl.loop = asyncio.get_running_loop()
    ctl.api_key_id = venue.key
    ctl.redis_client = None
    ctl.trade_logger = Mock()
    ctl.trading_checkpoint = venue.owner, venue.evidence
    ctl._get_executor_for_symbol = AsyncMock(return_value=venue.executor)
    ctl._executor_for_market_type = lambda *_a, **_k: venue.executor
    ctl._get_market_info = AsyncMock(
        side_effect=lambda _, key, **_kw: {
            "tick_size": float(venue.market.tick),
            "lot_params": {"stepSize": float(venue.market.lot)},
            "min_notional": 0.0,
        }[key]
    )
    ctl._capture_runtime_state = AsyncMock(
        side_effect=lambda: {
            "active_positions": {
                MARKET + ":" + SYMBOL: ctl._active_position_get(
                    SYMBOL, MARKET
                ).to_dict()
            }
        }
    )

    ctl.rm = SimpleNamespace(
        _adjust_and_round_quantity=lambda quantity, *_args: float(
            venue.market.size_lots(str(quantity)) * venue.market.lot
        ),
        calculate_scaled_in_quantity=AsyncMock(return_value=0.01),
    )

    # Actual JSON strategy registry and controller management event, with
    # only the incoming market data and running-instance store replaced.
    from datetime import datetime, timezone
    from bot_module.strategy import create_strategy_instance

    cfg = {
        "entryConditions": {
            "type": "price_vs_level",
            "params": {
                "price_source": {"source": "candle", "key": "last_price", "shift": 0},
                "operator": "gt",
                "level_source": 1,
            },
        },
        "positionManagement": [],
        "initialization": {
            "type": "open_position",
            "params": {
                "direction": "LONG" if long else "SHORT",
                "order_type": "MARKET",
                "sl_type": "fixed_price",
                "sl_value": 90 if long else 110,
                "tp_type": "percent_from_price",
                "tp_value": 4,
            },
        },
    }
    pos.config_id = "wire-fixture-config"
    strategy = create_strategy_instance(
        "VisualBuilderStrategy", params={"config": cfg, "enabled": True}
    )
    assert strategy is not None
    ctl._find_running_instance_by_symbol = AsyncMock(
        return_value=(
            pos.config_id,
            strategy,
            {"config_data": cfg},
        )
    )
    ctl.consumer = SimpleNamespace(
        get_active_pair_by_symbol=AsyncMock(
            side_effect=lambda *_: {
                "symbol": SYMBOL,
                "last_price": 100.0,
                "high": 100.0,
                "low": 100.0,
                "tick_size": float(venue.market.tick),
                "timestamp_dt": datetime.fromtimestamp(NOW, timezone.utc),
            }
        )
    )
    ctl._gather_market_data_for_strategy = AsyncMock(return_value={})
    ctl.telegram_notifier = None
    ctl.user_telegram_chat_id = None
    return ctl


async def setup_position(venue, side):
    from bot_module.controller import LivePosition, PartialTpOrderInfo, SignalDirection

    long = side == "BUY"
    opposite = "SELL" if long else "BUY"
    entry = await venue.entry(side)
    old_sl = await venue.stop(opposite, ".02", "90" if long else "110", "initial-sl")
    tp = await venue.limit(
        opposite, ".02", "104" if long else "96", "initial-tp", reduce=True
    )
    pos = LivePosition(
        symbol=SYMBOL,
        direction=SignalDirection.LONG if long else SignalDirection.SHORT,
        status="OPEN",
        mode="live",
        entry_price=100,
        managed_native_entry_price="100",
        initial_quantity=0.02,
        remaining_quantity=0.02,
        entry_time=NOW,
        strategy="VisualBuilderStrategy",
        entry_client_order_id="entry",
        entry_order_id=entry["orderId"],
        initial_stop_loss=90 if long else 110,
        current_sl_order_id=old_sl["algoId"],
        current_sl_client_order_id="initial-sl",
        current_sl_price=90 if long else 110,
        is_sl_algo_order=True,
        dca_active_sos=0,
        initial_take_profit=104.0 if long else 96.0,
        partial_tp_orders=[
            PartialTpOrderInfo(
                float(tp["price"]),
                1.0,
                0.02,
                tp["orderId"],
                "initial-tp",
                native_limit_price=tp["price"],
                native_orig_quantity=tp["origQty"],
            )
        ],
    )
    return make_controller(venue, pos), pos


async def exercise_dca_wire(venue, side, *, same_stop_id=False):
    from bot_module.controller import LivePosition

    ctl, pos = await setup_position(venue, side)
    long = side == "BUY"
    opposite = "SELL" if long else "BUY"
    pos.dca_grid_init_in_progress = True
    # Real controller DCA ladder initialization checks armed protection and
    # registers each native acknowledgement. Use three siblings so that
    # two filled safety orders leave an independently verifiable third order.
    await ctl._execute_dca_grid(
        pos,
        {
            "max_safety_orders": 3,
            "step_type": "percentage",
            "step_value": 2.0,
            "step_multiplier": 1.0,
            "volume_multiplier": 1.0,
        },
        {"last_price": 100.0},
    )
    dcas = list(pos.dca_orders)
    assert len(dcas) == 3
    assert [float(x.target_price) for x in dcas] == (
        [98.0, 96.0, 94.0] if long else [102.0, 104.0, 106.0]
    )
    first = dcas[0]
    partial_amount = venue.market.lot * 2
    assert partial_amount < D(str(first.quantity))
    venue.match(first.order_id, partial_amount, first.target_price)
    assert await ctl._recover_native_entries(venue.executor, SYMBOL, MARKET)
    assert pos.dca_active_sos == 0 and first.status == "PARTIALLY_FILLED"
    assert D(str(pos.remaining_quantity)) == abs(venue.position)
    assert await venue.executor.signed_stop_price(
        SYMBOL,
        pos.current_sl_order_id,
        True,
        (venue.position, D(pos.managed_native_entry_price)),
    ) == D("90" if long else "110")
    # Duplicate and then stale open-read packets must not add quantity twice
    # or cancel a resting sibling. RISEx supplies exact order history; an
    # incomplete Decibel snapshot is exercised separately in gateway tests.
    before = len(venue.owner.items)
    assert not await ctl._recover_native_entries(venue.executor, SYMBOL, MARKET)
    assert len(venue.owner.items) == before
    if venue.rise:
        row = next(r for r in venue.rows if r["id"] == first.order_id)
        venue.stale_order[first.order_id] = dict(
            row, status="ORDER_STATUS_OPEN", filled_size="0", avg_price=None
        )
        assert not await ctl._recover_native_entries(venue.executor, SYMBOL, MARKET)
        assert len(venue.owner.items) == before
        venue.stale_order.clear()
    # Simulate upgrading an older checkpoint in the middle of equal-sized
    # partial fills. Its applied cumulative journal is authoritative even
    # when historical execution events lack the new native_fill_ref field.
    old_checkpoint = pos.to_dict()
    old_checkpoint["execution_events"] = [
        {k: v for k, v in event.items() if k != "native_fill_ref"}
        for event in old_checkpoint["execution_events"]
    ]
    pos = LivePosition.from_dict(old_checkpoint)
    ctl._active_positions[MARKET + ":" + SYMBOL] = pos
    dcas = list(pos.dca_orders)
    assert not await ctl._recover_native_entries(venue.executor, SYMBOL, MARKET)
    assert len(pos.execution_events) == 1
    old_stop_id = pos.current_sl_order_id
    for step, order in enumerate(dcas[:2], 1):
        delta = D(str(order.quantity)) - (partial_amount if step == 1 else D(0))
        venue.match(order.order_id, delta, order.target_price)
        assert await ctl._recover_native_entries(venue.executor, SYMBOL, MARKET)
        assert D(str(pos.remaining_quantity)) == abs(venue.position)
        expected = (
            D(venue.wad(venue.average)).scaleb(-18) if venue.rise else venue.average
        )
        assert D(pos.managed_native_entry_price) == expected
        assert order.status == "FILLED" and pos.dca_active_sos == step
        assert (pos.current_sl_order_id == old_stop_id) is same_stop_id
        old_stop_id = pos.current_sl_order_id
        positions, obligations = await venue.evidence.obligations()
        stop = obligations[(SYMBOL, True, old_stop_id)]
        assert stop[4] == abs(venue.position)
        assert stop[5] == D("90" if long else "110")
        assert sum(
            o[4]
            for o in obligations.values()
            if o[:4] == (opposite, True, False, "LIMIT")
        ) == abs(venue.position)
        for sibling in dcas[step:]:
            terms = obligations[(SYMBOL, False, sibling.order_id)]
            assert terms[4] == D(str(sibling.quantity)) and terms[6] == D(
                str(sibling.target_price)
            )
        assert (
            pos.partial_tp_orders[-1].target_price < 104
            if long
            else pos.partial_tp_orders[-1].target_price > 96
        )
        before = len(venue.owner.items)
        assert not await ctl._recover_native_entries(venue.executor, SYMBOL, MARKET)
        assert len(venue.owner.items) == before
    venue.owner.quarantine.assert_not_awaited()
    snapshot = LivePosition.from_dict(pos.to_dict())
    assert snapshot.managed_scale_in_fills == pos.managed_scale_in_fills
    assert snapshot.current_sl_order_id == pos.current_sl_order_id
    assert len(snapshot.execution_events) == 3
    assert sum(D(str(e["quantity"])) for e in snapshot.execution_events) == abs(
        venue.position
    ) - D(".02")
    refs = [
        e["native_fill_ref"]
        for e in snapshot.execution_events
        if "native_fill_ref" in e
    ]
    assert len(refs) == len(set(refs)) == 2
    ctl._active_positions[MARKET + ":" + SYMBOL] = snapshot
    assert (
        await venue.evidence.verify_checkpoint(
            {"active_positions": {MARKET + ":" + SYMBOL: snapshot.to_dict()}}
        )
        == await venue.evidence.obligations()
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["BUY", "SELL"])
async def test_two_risex_dca_fills_resize_real_stop_and_leave_other_orders(rise, side):
    await exercise_dca_wire(rise, side)


async def exercise_grid_scale_in_wire(venue, side):
    from datetime import datetime, timezone
    from bot_module.trading_ownership import TradingWriteBlocked

    ctl, pos = await setup_position(venue, side)
    long = side == "BUY"
    opposite = "SELL" if long else "BUY"
    await ctl._execute_grid_ladder(
        pos,
        {
            "levels": 2,
            "lower_bound": 96 if long else 102,
            "upper_bound": 98 if long else 104,
        },
    )
    assert len(pos.grid_pending_orders) == 2
    first, sibling = pos.grid_pending_orders
    venue.match(first["order_id"], first["quantity"], first["target_price"])
    assert await ctl._recover_native_entries(venue.executor, SYMBOL, MARKET)
    assert first["status"] == "FILLED" and sibling["status"] == "NEW"
    assert D(str(pos.remaining_quantity)) == abs(venue.position)
    before = len(venue.owner.items)
    venue.partial_next = D(".005") if not venue.rise else D(".004")
    # Simulate the strategy issuing its configured scale-in decision using
    # one stable candle ID. The production controller places bounded IOC,
    # reconciles only the actually executed portion and resizes protection.
    info = {
        "last_price": 100.0,
        "timeframe": "1m",
        "timestamp_dt": datetime.fromtimestamp(NOW, timezone.utc),
    }
    await ctl._execute_scale_in(pos, 50.0, info)
    assert D(str(pos.remaining_quantity)) == abs(venue.position)
    assert D(str(pos.remaining_quantity)) == D(".04") + (
        D(".004") if venue.rise else D(".005")
    )
    obligations = (await venue.evidence.obligations())[1]
    assert obligations[(SYMBOL, False, sibling["order_id"])][4] == D(
        str(sibling["quantity"])
    )
    assert obligations[(SYMBOL, True, pos.current_sl_order_id)][4] == abs(
        venue.position
    )
    assert sum(
        o[4] for o in obligations.values() if o[:4] == (opposite, True, False, "LIMIT")
    ) == abs(venue.position)
    assert len(venue.owner.items) > before
    before = len(venue.owner.items)
    with pytest.raises(TradingWriteBlocked):
        await ctl._execute_scale_in(pos, 50.0, info)
    assert len(venue.owner.items) == before
    venue.owner.quarantine.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["BUY", "SELL"])
async def test_risex_grid_and_partial_market_scale_in(rise, side):
    await exercise_grid_scale_in_wire(rise, side)


async def exercise_management_and_exit_wire(
    venue, side, monkeypatch, *, conditional=False
):
    from datetime import datetime, timezone
    from contextlib import asynccontextmanager
    from bot_module import controller as controller_module
    from bot_module.trading_ownership import TradingOwnership

    long = side == "BUY"
    ctl, pos = await setup_position(venue, side)
    ctl.api_key_name = venue.net.venue
    ctl.user_id = 10
    ctl._last_position_close_time_per_symbol = {}
    ctl.executors = {"live": venue.executor}
    ctl.market_executors = {MARKET: venue.executor}
    ctl.rm.update_trade_result = AsyncMock()
    ctl._record_managed_hedge_close = AsyncMock()
    ctl._closing_managed_symbols = set()
    ctl.realtime_ml_logger = None
    ctl._publish_state_to_redis = AsyncMock()
    ctl._publish_trades_event = AsyncMock()
    ctl._accumulate_realized_pnl = Mock()
    ctl._capture_runtime_state = AsyncMock(
        side_effect=lambda: {
            "active_positions": {
                key: p.to_dict() for key, p in ctl._active_positions.items()
            }
        }
    )
    ctl.telegram_notifier = SimpleNamespace(
        position_closed=AsyncMock(),
        partial_tp_filled=AsyncMock(),
        sl_moved_to_be=AsyncMock(),
    )
    ctl.user_telegram_chat_id = "fixture"
    venue.owner._native_exit_checks = 0
    venue.owner.hold_native_exit_check = (
        TradingOwnership.hold_native_exit_check.__get__(venue.owner)
    )

    @asynccontextmanager
    async def session():
        yield SimpleNamespace(commit=AsyncMock(), rollback=AsyncMock())

    ctl._owned_session = session
    records = AsyncMock()
    monkeypatch.setattr(
        controller_module,
        "crud",
        SimpleNamespace(
            get_trade_by_uuid=AsyncMock(return_value=None),
            create_trade=records,
            get_config=AsyncMock(return_value=None),
        ),
    )
    # Establish a true partial target and terminal target via the controller.
    first_target, final_target = (102.0, 108.0) if long else (98.0, 92.0)
    assert await ctl._replace_take_profit(
        SYMBOL,
        final_target,
        MARKET,
        partial_targets=[(first_target, 0.4 if venue.rise else 0.5, False)],
    )
    assert len(pos.partial_tp_orders) == 2
    first, last = pos.partial_tp_orders
    first_qty = D(".008") if venue.rise else D(".01")
    final_qty = D(".02") - first_qty
    assert D(str(first.quantity)) == first_qty and D(str(last.quantity)) == final_qty
    # Independent native order ID is the source of the exit evidence; price
    # and quantity are obtained from the real adapter, not a fabricated WS.
    for step in range(1, 3):
        venue.match(first.order_id, first_qty / 2, first.native_limit_price)
        event = (await venue.executor.fetch_order_event(SYMBOL, first.order_id))["o"]
        for _ in range(2):
            await ctl._handle_partial_tp_fill(
                SYMBOL,
                0,
                float(event["ap"]),
                0.0,
                "USDC",
                market_type=MARKET,
                managed_fill=(first.order_id, float(event["z"]), 0.0, event["X"]),
                exact_execution=False,
            )
        assert D(str(pos.remaining_quantity)) == D(".02") - step * first_qty / 2
    await asyncio.sleep(0)
    assert first.status == "FILLED" and D(str(pos.remaining_quantity)) == final_qty
    exit_events = [
        e for e in pos.execution_events if e["execution_type"] == "PARTIAL_TAKE_PROFIT"
    ]
    assert len(exit_events) == 2
    assert sum(D(str(e["quantity"])) for e in exit_events) == first_qty
    assert sum(D(str(e["commission"])) for e in exit_events) == D(".002")
    assert D(pos.managed_tp_fills[first.order_id]["commission"]) == D(".002")
    assert ctl.telegram_notifier.partial_tp_filled.await_count == 1
    _, obligations = await venue.evidence.obligations()
    assert obligations[(SYMBOL, True, pos.current_sl_order_id)][4] == final_qty
    assert obligations[(SYMBOL, False, last.order_id)][4] == final_qty
    # Execute the real strategy's break-even and trailing management blocks.
    strategy = ctl._find_running_instance_by_symbol.return_value[1]
    cfg = strategy._instance_params["config"]
    mark = D("103") if long else D("97")
    if venue.rise:
        venue.mark = mark
    else:
        venue.public.get_mark_price_exact.return_value = mark
    market = {
        "symbol": SYMBOL,
        "last_price": float(mark),
        "high": float(mark),
        "low": float(mark),
        "tick_size": float(venue.market.tick),
        "timestamp_dt": datetime.fromtimestamp(NOW + 60, timezone.utc),
    }
    ctl.consumer.get_active_pair_by_symbol.side_effect = lambda *_: dict(market)
    cfg["positionManagement"] = [
        {
            "id": "be",
            "type": "move_to_breakeven",
            "params": {
                "target_type": "percent_from_price",
                "target_value": 2.0,
                "offset_pips": 1,
            },
        }
    ]
    await ctl._handle_event(
        {"type": "CANDLE_CLOSE", "symbol": SYMBOL, "market_type": MARKET},
        await_native_tp=True,
    )
    assert pos.is_stop_at_be
    expected_be = D("100") + venue.market.tick * (1 if long else -1)
    assert D(str(pos.current_sl_price)) == expected_be
    cfg["positionManagement"] = [
        {
            "id": "trail",
            "type": "trailing_stop",
            "params": {"type": "Percentage", "value": 1.0, "mode": "local"},
        }
    ]
    await ctl._handle_event(
        {"type": "CANDLE_CLOSE", "symbol": SYMBOL, "market_type": MARKET},
        await_native_tp=True,
    )
    assert (
        D(str(pos.current_sl_price)) > expected_be
        if long
        else D(str(pos.current_sl_price)) < expected_be
    )
    _, obligations = await venue.evidence.obligations()
    assert obligations[(SYMBOL, True, pos.current_sl_order_id)][4] == final_qty
    assert obligations[(SYMBOL, False, last.order_id)][4] == final_qty
    # A conditional exit is intentionally false at this price; management
    # runs the production condition tree but must not close the position.
    cfg["positionManagement"] = [
        {
            "id": "conditional",
            "type": "conditional_exit",
            "params": {
                "conditions": {
                    "type": "price_vs_level",
                    "params": {
                        "price_source": {
                            "source": "candle",
                            "key": "last_price",
                            "shift": 0,
                        },
                        "operator": "gt",
                        "level_source": 1000.0,
                    },
                }
            },
        }
    ]
    await ctl._handle_event(
        {"type": "CANDLE_CLOSE", "symbol": SYMBOL, "market_type": MARKET},
        await_native_tp=True,
    )
    assert ctl._active_position_get(SYMBOL, MARKET) is pos
    # The positive branch exercises actual managed close submission and
    # verification, not merely a boolean strategy decision.
    if conditional:
        cfg["positionManagement"][0]["params"]["conditions"]["params"][
            "level_source"
        ] = 1.0
        await ctl._handle_event(
            {
                "type": "CANDLE_CLOSE",
                "symbol": SYMBOL,
                "market_type": MARKET,
            },
            await_native_tp=True,
        )
        for task in list(asyncio.all_tasks()):
            if task.get_name() == f"StrategyMgmtClose_{SYMBOL}":
                await asyncio.wait_for(task, timeout=3.0)
        expected_reason, expected_pnl = (
            "CONDITIONAL_EXIT",
            float(first_qty * 2 + final_qty * 3),
        )
    else:
        # Trigger independent native final TP, then prove exact PnL.
        venue.match(last.order_id, last.quantity, last.native_limit_price)
        assert await ctl._try_native_exit_before_quarantine(
            venue.executor, SYMBOL, MARKET, expected_position=pos
        )
        expected_reason, expected_pnl = (
            "TAKE_PROFIT",
            float(first_qty * 2 + final_qty * 8),
        )
    assert await venue.evidence.is_flat()
    assert not ctl._active_positions
    assert records.await_count == 1
    trade = records.await_args.kwargs["trade_data"]
    assert trade["exit_reason"] == expected_reason and trade["pnl"] == pytest.approx(
        expected_pnl
    )
    assert trade["quantity"] == pytest.approx(0.02)
    assert trade["commission"] == pytest.approx(0.003)
    assert sum(
        e["quantity"]
        for e in trade["signal_details_json"]["execution_events"]
        if e["type"] == "EXIT"
    ) == pytest.approx(0.02)
    assert trade["signal_details_json"]["price_source"] == "native_execution_history"
    await asyncio.sleep(0)
    assert ctl.telegram_notifier.position_closed.await_count == 1
    assert ctl.telegram_notifier.position_closed.await_args.kwargs[
        "pnl"
    ] == pytest.approx(expected_pnl)
    venue.owner.quarantine.assert_not_awaited()
    await ctl._reconcile_native_position_exit(venue.executor, SYMBOL, MARKET)
    assert records.await_count == 1
    if venue.rise:
        venue.mark = D("100")
    else:
        venue.public.get_mark_price_exact.return_value = D("100")
    await venue.entry(side, cid="after-tp")
    assert abs(venue.position) == D(".02")


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["BUY", "SELL"])
@pytest.mark.parametrize(
    "conditional", [False, True], ids=["final-tp", "conditional-exit"]
)
async def test_risex_partial_tp_be_trail_and_exact_final_exit(
    rise, side, monkeypatch, conditional
):
    await exercise_management_and_exit_wire(
        rise, side, monkeypatch, conditional=conditional
    )


async def exercise_read_outage(venue, status):
    import httpx
    from bot_module.trading_ownership import NativeWritePaused

    ctl, pos = await setup_position(venue, "BUY")
    before = await venue.evidence.obligations()
    pending = len(venue.owner.items)
    request = httpx.Request("GET", "https://offline.invalid/positions")
    venue.read_failure = (
        TimeoutError("offline read timeout")
        if status == 0
        else httpx.HTTPStatusError(
            "offline venue error",
            request=request,
            response=httpx.Response(status, request=request),
        )
    )
    # Real signed protection check: classify transient failure at the read
    # boundary; do not interpret it as missing stop/position.
    assert not await ctl._check_native_scale_in_stop(venue.executor, pos, 0.01, 98.0)
    assert venue.owner.native_read_paused
    venue.owner.quarantine.assert_not_awaited()
    with pytest.raises(NativeWritePaused):
        await venue.limit("BUY", ".01", "98", "blocked-during-outage")
    assert len(venue.owner.items) == pending
    await ctl._retry_native_read_pause()
    assert venue.owner.native_read_paused
    venue.read_failure = None
    await ctl._retry_native_read_pause()
    assert not venue.owner.native_read_paused
    assert await venue.evidence.obligations() == before
    assert len(venue.owner.items) == pending
    venue.owner.quarantine.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 500, 0], ids=["429", "500", "timeout"])
async def test_risex_account_read_outage_has_no_exchange_write(rise, status):
    await exercise_read_outage(rise, status)


class LoggedRiseRig(RestingRiseRig):
    # Reproduce the logged BTC contract's 0.000001 base lot; the
    # wallet, signing key and venue receipts remain synthetic.
    def __init__(self):
        super().__init__()
        self.operator_notional = D("10000")
        self.require_replacement_before_cancel = True

    def read_rise(self, path, params):
        value = super().read_rise(path, params)
        if path == "/v1/markets":
            value["markets"][0]["config"].update(
                step_size="0.000001", min_order_size="0.000001"
            )
        return value


@pytest_asyncio.fixture
async def logged_rise():
    from bot_module import trading_ownership

    venue = LoggedRiseRig()
    await venue.build(trading_ownership)
    try:
        yield venue
    finally:
        await venue.adapter.close()


async def setup_logged_dca(venue):
    from bot_module.controller import (
        DcaOrderInfo,
        LivePosition,
        PartialTpOrderInfo,
        SignalDirection,
    )

    initial_qty = D(".010571")
    entry_px = D("47186.379765395894428152")
    venue.mark = entry_px
    entry = await venue.executor.place_order(
        SYMBOL,
        "BUY",
        "MARKET",
        quantity=str(initial_qty),
        maxExecutionPrice="48004.1",
        newClientOrderId="logged-entry",
    )
    venue.mark = D("47528.854152887753487942")
    sl = await venue.stop("SELL", str(initial_qty), "46903", "logged-sl")
    tp = await venue.limit(
        "SELL", str(initial_qty), "47328.1", "logged-tp", reduce=True
    )
    dca1 = await venue.limit("BUY", ".013742", "47092", "logged-so1")
    dca2 = await venue.limit("BUY", ".017864", "46969.3", "logged-so2")
    pos = LivePosition(
        symbol=SYMBOL,
        direction=SignalDirection.LONG,
        status="OPEN",
        mode="live",
        entry_price=float(entry_px),
        managed_native_entry_price=str(entry_px),
        initial_quantity=float(initial_qty),
        remaining_quantity=float(initial_qty),
        entry_time=NOW,
        strategy="VisualBuilderStrategy",
        entry_client_order_id="logged-entry",
        entry_order_id=entry["orderId"],
        initial_stop_loss=46903.0,
        initial_take_profit=47328.1,
        current_sl_price=46903.0,
        current_sl_order_id=sl["algoId"],
        current_sl_client_order_id="logged-sl",
        is_sl_algo_order=True,
        dca_active_sos=0,
        dca_order_ids=[dca1["orderId"], dca2["orderId"]],
        dca_orders=[
            DcaOrderInfo(
                float(row["price"]),
                float(row["origQty"]),
                row["orderId"],
                row["clientOrderId"],
            )
            for row in [dca1, dca2]
        ],
        partial_tp_orders=[
            PartialTpOrderInfo(
                47328.1,
                1.0,
                float(initial_qty),
                tp["orderId"],
                "logged-tp",
                native_limit_price=tp["price"],
                native_orig_quantity=tp["origQty"],
            )
        ],
    )
    ctl = make_controller(venue, pos)
    config = ctl._find_running_instance_by_symbol.return_value[1]._instance_params[
        "config"
    ]
    config["initialization"]["params"].update(sl_value=46903, tp_value=0.3)
    return ctl, pos, dca1["orderId"], dca2["orderId"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "phase", ["before-place", "after-place", "after-cancel", "before-tp-cancel"]
)
async def test_logged_risex_dca_book_read_lag_does_not_quarantine(logged_rise, phase):
    from bot_module.trading_ownership import TradingWriteBlocked

    venue = logged_rise
    ctl, pos, dca1, dca2 = await setup_logged_dca(venue)
    old_sl = pos.current_sl_order_id
    initial_writes = len(venue.writes)
    entered, release = asyncio.Event(), asyncio.Event()
    injected = False
    after_attach_reads = 0
    underlying = venue.public.get.side_effect

    async def book_with_one_stale_remaining(path, params=None):
        nonlocal injected, after_attach_reads
        value = await underlying(path, params)
        active_stops = [
            r for r in venue.conditions if r["status"] == "TPSL_ORDER_STATUS_ACCEPTED"
        ]
        if path == "/v1/orders/open" and pos.current_sl_order_id != old_sl:
            after_attach_reads += 1
        at_phase = (
            (phase == "before-place" and len(venue.conditions) == 1)
            or (phase == "after-place" and len(active_stops) == 2)
            or (
                phase == "after-cancel"
                and len(venue.conditions) == 2
                and len(active_stops) == 1
            )
            or (phase == "before-tp-cancel" and after_attach_reads >= 2)
        )
        if path == "/v1/orders/open" and at_phase and not injected:
            injected = True
            row = next(r for r in value["orders"] if r["order_id"] == dca1)
            # Neither the original 13742 steps nor current 5820 residual.
            # False or stale venue data must not be silently accepted.
            row["size_steps"] = "6300"
            entered.set()
            await release.wait()
        return value

    venue.public.get.side_effect = book_with_one_stale_remaining
    venue.match(dca1, ".007922", "47092")
    task = asyncio.create_task(
        ctl._recover_native_entries(venue.executor, SYMBOL, MARKET)
    )
    try:
        await asyncio.wait_for(entered.wait(), 3.0)
        assert venue.owner._native_exit_checks > 0
        # The guard is held across the exact transition; an unrelated entry
        # cannot slip in while the remaining-quantity read is inconsistent.
        with pytest.raises(TradingWriteBlocked):
            await venue.limit("BUY", ".001", "46950", "blocked-during-resize")
    finally:
        release.set()
    assert await asyncio.wait_for(task, 5.0)
    assert injected and not venue.owner.native_read_paused
    venue.owner.quarantine.assert_not_awaited()
    assert venue.owner._native_exit_checks == 0
    assert pos.current_sl_order_id != old_sl
    writes = venue.writes[initial_writes:]
    assert [p for p, _ in writes] == [
        "/v1/orders/tpsl",
        "/v1/orders/tpsl/cancel",
        "/v1/orders/cancel",
        "/v1/orders/place",
    ]
    assert pos.remaining_quantity == 0.018493
    assert pos.partial_tp_orders[-1].target_price == pytest.approx(47287.4)
    for cumulative, delta in [
        (".008402", ".000480"),
        (".008615", ".000213"),
        (".013742", ".005127"),
    ]:
        venue.match(dca1, delta, "47092")
        assert await ctl._recover_native_entries(venue.executor, SYMBOL, MARKET)
        exposure, orders = await venue.evidence.obligations()
        assert exposure[SYMBOL][0] == D(".010571") + D(cumulative)
        assert orders[(SYMBOL, True, pos.current_sl_order_id)][4:6] == (
            exposure[SYMBOL][0],
            D("46903"),
        )
        assert (
            orders[(SYMBOL, False, pos.partial_tp_orders[-1].order_id)][4]
            == exposure[SYMBOL][0]
        )
        assert orders[(SYMBOL, False, dca2)][4:7] == (D(".017864"), D(0), D("46969.3"))
    assert pos.remaining_quantity == 0.024313
    assert pos.partial_tp_orders[-1].target_price == pytest.approx(47274.5)
    assert pos.dca_orders[0].status == "FILLED" and pos.dca_orders[1].status in {
        "PENDING",
        "NEW",
    }
    assert D(pos.managed_scale_in_fills[dca1]["quantity"]) == D(".013742")
    venue.owner.quarantine.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["before-place", "after-place"])
async def test_persistent_risex_dca_book_mismatch_does_not_cancel_protection(
    logged_rise, phase, monkeypatch
):
    venue = logged_rise
    ctl, pos, dca1, dca2 = await setup_logged_dca(venue)
    before = list(venue.writes)
    underlying = venue.public.get.side_effect
    monkeypatch.setattr("bot_module.trading_ownership.asyncio.sleep", AsyncMock())

    async def persistent_mismatch(path, params=None):
        value = await underlying(path, params)
        if path == "/v1/orders/open" and (
            phase == "before-place" or len(venue.conditions) > 1
        ):
            row = next(r for r in value["orders"] if r["order_id"] == dca1)
            row["size_steps"] = "6300"
        return value

    venue.public.get.side_effect = persistent_mismatch
    venue.match(dca1, ".007922", "47092")
    assert not await ctl._recover_native_entries(venue.executor, SYMBOL, MARKET)
    venue.owner.quarantine.assert_awaited()
    assert venue.owner._native_exit_checks == 0
    after_paths = [p for p, _ in venue.writes[len(before) :]]
    assert after_paths == ([] if phase == "before-place" else ["/v1/orders/tpsl"])
    # An unconfirmed replacement must never cancel the previous stop,
    # the next resting DCA order, or send a second protective mutation.
    assert all(r["status"] == "TPSL_ORDER_STATUS_ACCEPTED" for r in venue.conditions)


@pytest.mark.asyncio
async def test_logged_risex_open_book_original_size_with_exact_partial_fill_history(
    logged_rise,
):
    venue = logged_rise
    ctl, pos, dca1, dca2 = await setup_logged_dca(venue)
    underlying = venue.public.get.side_effect
    history_reads = 0

    async def original_size_book(path, params=None):
        nonlocal history_reads
        value = await underlying(path, params)
        if path == "/v1/orders/open":
            for row in value["orders"]:
                if row["order_id"] == dca1:
                    # Observed API schema supplies only size_steps. Model
                    # stable original-size semantics, not a changing outage.
                    row["size_steps"] = "13742"
        if path == "/v1/trade-history":
            history_reads += 1
        return value

    venue.public.get.side_effect = original_size_book
    for cumulative, delta, tp_price in [
        (".007922", ".007922", "47287.4"),
        (".008402", ".000480", "47286.1"),
        (".008615", ".000213", "47285.5"),
        (".013742", ".005127", "47274.5"),
    ]:
        before = len(venue.writes)
        venue.match(dca1, delta, "47092")
        assert await ctl._recover_native_entries(venue.executor, SYMBOL, MARKET)
        exposure, orders = await venue.evidence.obligations()
        qty = D(".010571") + D(cumulative)
        assert exposure[SYMBOL][0] == qty == D(str(pos.remaining_quantity))
        assert [key for key in orders if key[1]] == [
            (SYMBOL, True, pos.current_sl_order_id)
        ]
        assert all(
            r["status"] == "TPSL_ORDER_STATUS_CANCELLED"
            for r in venue.conditions
            if r["order_id"] != pos.current_sl_order_id
        )
        assert orders[(SYMBOL, True, pos.current_sl_order_id)][4:6] == (qty, D("46903"))
        assert orders[(SYMBOL, False, pos.partial_tp_orders[-1].order_id)][4:7] == (
            qty,
            D(0),
            D(tp_price),
        )
        assert orders[(SYMBOL, False, dca2)][4:7] == (D(".017864"), D(0), D("46969.3"))
        assert [p for p, _ in venue.writes[before:]] == [
            "/v1/orders/tpsl",
            "/v1/orders/tpsl/cancel",
            "/v1/orders/cancel",
            "/v1/orders/place",
        ]
        venue.owner.quarantine.assert_not_awaited()
        assert not venue.owner.native_read_paused
    assert history_reads > 0
    assert pos.dca_orders[0].status == "FILLED"
    assert pos.dca_orders[1].status in {"PENDING", "NEW"}
    assert D(pos.managed_scale_in_fills[dca1]["quantity"]) == D(".013742")
    assert venue.owner._native_exit_checks == 0


@pytest.mark.asyncio
async def test_already_fenced_risex_unknown_resting_read_keeps_hard_fence(
    logged_rise, caplog, monkeypatch
):
    venue = logged_rise
    ctl, pos, dca1, dca2 = await setup_logged_dca(venue)
    ctl.api_key_name = "synthetic-risex"
    ctl.sl_placement_grace_period = 20
    ctl._recover_stuck_closing_positions = AsyncMock()
    venue.owner.is_quarantined.return_value = True
    venue.owner.pause_native_reads = (
        Mock()
    )  # Real hard-fenced owner declines temporary read pause.
    before = len(venue.writes)
    underlying = venue.public.get.side_effect

    inconsistent_reads = 0

    async def inconsistent_read(path, params=None):
        nonlocal inconsistent_reads
        result = await underlying(path, params)
        if path == "/v1/orders/open":
            inconsistent_reads += 1
            row = next(r for r in result["orders"] if r["order_id"] == dca1)
            row["size_steps"] = "6300"
        return result

    venue.public.get.side_effect = inconsistent_read
    # Typed unknown evidence on an already fenced owner is neither a flat
    # proof nor another new missing-stop incident. No exception aborts the
    # periodic task and no repeat cancellation/placement is attempted.
    # Capture from the actual controller logger: other tests can configure
    # application logging without propagating to pytest's root handler.
    logger = logging.getLogger("bot_module.controller")
    caplog.set_level(logging.WARNING, logger=logger.name)
    monkeypatch.setattr(logger, "propagate", False)
    caplog.clear()
    logger.addHandler(caplog.handler)
    try:
        await ctl._check_and_close_positions_without_sl()
        await ctl._check_and_close_positions_without_sl()
        assert await ctl._try_native_exit_before_quarantine(
            venue.executor,
            SYMBOL,
            MARKET,
            expected_position=pos,
        )
        await ctl._reconcile_native_position_exit(
            venue.executor,
            SYMBOL,
            MARKET,
            already_fenced=True,
            expected_position=pos,
        )
    finally:
        logger.removeHandler(caplog.handler)
    assert inconsistent_reads >= 4
    assert len(venue.writes) == before
    assert ctl._active_position_get(SYMBOL, MARKET) is pos and pos.status == "OPEN"
    assert not venue.owner.native_read_paused and await venue.owner.is_quarantined()
    venue.owner.quarantine.assert_not_awaited()
    assert (
        sum(
            "retaining quarantine and existing protection" in r.message
            for r in caplog.records
        )
        == 1
    )


@pytest.mark.asyncio
async def test_risex_owner_busy_defers_stop_audit_before_local_fill_mutation(
    logged_rise,
):
    venue = logged_rise
    ctl, pos, dca1, dca2 = await setup_logged_dca(venue)
    ctl.api_key_name = "synthetic-risex"
    ctl.sl_placement_grace_period = 20
    ctl._recover_stuck_closing_positions = AsyncMock()
    before = len(venue.writes)
    venue.match(dca1, ".007922", "47092")
    old_position = pos.to_dict()
    old_stop = pos.current_sl_order_id
    await venue.owner.write_lock.acquire()
    try:
        # Reproduce an unrelated signed write already in flight: a missing
        # stop audit cannot claim the owner's guard until that write returns.
        await ctl._check_and_close_positions_without_sl()
        assert len(venue.writes) == before
        assert pos.to_dict() == old_position
        venue.owner.quarantine.assert_not_awaited()
        assert venue.owner._native_exit_checks == 0
    finally:
        venue.owner.write_lock.release()
    # The next exact check can adopt the fill and safely resize both exits.
    await ctl._check_and_close_positions_without_sl()
    assert pos.remaining_quantity == 0.018493 and pos.current_sl_order_id != old_stop
    assert (await venue.evidence.obligations())[1][
        (SYMBOL, True, pos.current_sl_order_id)
    ][4] == D(".018493")
    assert len(venue.writes) == before + 4
    venue.owner.quarantine.assert_not_awaited()


@pytest.mark.asyncio
async def test_risex_stop_second_confirmation_required_before_old_cancel(
    logged_rise, monkeypatch
):
    venue = logged_rise
    ctl, pos, dca1, dca2 = await setup_logged_dca(venue)
    before = len(venue.writes)
    underlying = venue.public.get.side_effect
    first_confirmation = False
    changed = False

    async def extra_fill_after_first_confirmation(path, params=None):
        nonlocal first_confirmation, changed
        value = await underlying(path, params)
        if path == "/v1/orders/open" and len(venue.conditions) == 2 and not changed:
            if first_confirmation:
                # The signed position really changed, so the now smaller
                # replacement is no longer enough to retire the prior SL.
                venue.match(dca1, ".000480", "47092")
                changed = True
                value = await underlying(path, params)
            else:
                first_confirmation = True
        return value

    venue.public.get.side_effect = extra_fill_after_first_confirmation
    venue.match(dca1, ".007922", "47092")
    # Consistent second-read proof fails if any exposure or inventory
    # changes between the two observations. Keep both reduce-only stops.
    assert not await ctl._recover_native_entries(venue.executor, SYMBOL, MARKET)
    assert changed
    venue.owner.quarantine.assert_awaited()
    assert [p for p, _ in venue.writes[before:]] == ["/v1/orders/tpsl"]
    assert all(r["status"] == "TPSL_ORDER_STATUS_ACCEPTED" for r in venue.conditions)


@pytest.mark.asyncio
async def test_risex_persistent_tp_preflight_outage_does_not_accept_stale_tp_checkpoint(
    logged_rise, monkeypatch
):
    venue = logged_rise
    ctl, pos, dca1, dca2 = await setup_logged_dca(venue)
    old_sl = pos.current_sl_order_id
    old_tp = pos.partial_tp_orders[0].order_id
    before = len(venue.writes)
    underlying = venue.public.get.side_effect
    reads_after_attach = 0
    monkeypatch.setattr("bot_module.trading_ownership.asyncio.sleep", AsyncMock())

    async def persistently_inconsistent_tp_preflight(path, params=None):
        nonlocal reads_after_attach
        result = await underlying(path, params)
        if path == "/v1/orders/open" and pos.current_sl_order_id != old_sl:
            reads_after_attach += 1
            if reads_after_attach >= 2:
                row = next(r for r in result["orders"] if r["order_id"] == dca1)
                row["size_steps"] = "6300"
        return result

    venue.public.get.side_effect = persistently_inconsistent_tp_preflight
    venue.match(dca1, ".007922", "47092")
    assert not await ctl._recover_native_entries(venue.executor, SYMBOL, MARKET)
    venue.owner.quarantine.assert_awaited_once()
    assert pos.current_sl_order_id != old_sl
    assert pos.partial_tp_orders[0].order_id == old_tp
    assert [p for p, _ in venue.writes[before:]] == [
        "/v1/orders/tpsl",
        "/v1/orders/tpsl/cancel",
    ]
    assert [
        r["order_id"]
        for r in venue.conditions
        if r["status"] == "TPSL_ORDER_STATUS_ACCEPTED"
    ] == [pos.current_sl_order_id]
