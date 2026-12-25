"""Replay the native Testnet failure modes without exchange connectivity."""

import asyncio
from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import inspect
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api import models
from api.database import Base
from bot_module.controller import PartialTarget, SignalDirection
from bot_module.exchanges.native.adapter import NativePerpAdapter
from bot_module.exchanges.native.catalog import Market, NativeVenueError, network_for
from bot_module.exchanges.native.execution import IndeterminateOrder
from bot_module.exchanges.native.order_evidence import NativeOrderEvidence
from bot_module.exchanges.native.ownership_bridge import (
    NativeWriteNotSent,
    OwnershipJournalBridge,
    account_scope,
)
from bot_module.exchanges.native.public import NativePublicMarket
from bot_module.trading_ownership import (
    OwnedExecutor,
    TradingOwnership,
    TradingWriteBlocked,
    now,
)
from tests.test_native_perp_risex_stop_regression import (
    ENTRY,
    MARKET,
    SYMBOL,
    init_ladder,
    ladder_executor,
    make_controller,
    websocket_order,
)


@pytest.mark.asyncio
async def test_decibel_wallet_revalidates_after_startup_session_expires(monkeypatch):
    import bot_runner
    from api.native_wallet_store import WalletStore
    from bot_module.exchanges.native import runtime

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(
                lambda db: Base.metadata.create_all(
                    db,
                    tables=[models.User.__table__, models.ApiKey.__table__],
                )
            )
        sessions = async_sessionmaker(engine)
        async with sessions.begin() as db:
            db.add(
                models.User(
                    id=1,
                    username="fixture",
                    email="fixture@example.invalid",
                    hashed_password="fixture",
                    role="admin",
                )
            )
            db.add(
                models.ApiKey(
                    id=2,
                    user_id=1,
                    exchange="decibel_testnet",
                    name="fixture",
                    encrypted_api_key="pointer",
                    encrypted_api_secret="unused",
                    key_prefix="fixture",
                    is_active=True,
                    status="valid",
                )
            )
        binding = {
            "id": "fixture",
            "owner": "o",
            "account": "a",
            "delegate": "d",
            "fee_units": 0,
            "builder": "",
            "sealed_key": "s",
            "expires_at": 9999999999,
        }
        state = dict(binding)
        readers = []
        startup = None

        @asynccontextmanager
        async def reader():
            async with sessions() as db:
                readers.append(db)
                yield db

        async def linked_worker(self, uid, key, network, *_):
            assert (uid, key, network.name) == (1, 2, "testnet")
            # Real asynchronous DB work, not an expired/out-of-greenlet attribute read.
            assert (await self.db.get(models.ApiKey, key)).user_id == uid
            return dict(state) if state else None

        monkeypatch.setattr(WalletStore, "linked_worker", linked_worker)
        monkeypatch.setattr(bot_runner, "session_scope", reader)
        monkeypatch.setattr(
            bot_runner.security,
            "decrypt_data",
            lambda _: "native-wallet-pointer:fixture",
        )
        worker = AsyncMock(side_effect=lambda _row, **kw: kw["verify_current"])
        monkeypatch.setattr(runtime, "prepare_native_worker", worker)

        async with sessions() as db:
            startup = db
            user, key = await db.get(models.User, 1), await db.get(models.ApiKey, 2)
            verify = await bot_runner._prepare_native_key(user, key, db, object())
            await db.commit()
            assert "id" in inspect(user).expired_attributes
            assert "id" in inspect(key).expired_attributes
        # Fill normally, then TP and SL both revalidate without startup ORM.
        assert all(
            [await verify(binding), await verify(binding), await verify(binding)]
        )
        assert len({id(db) for db in readers}) == 3 and startup not in readers
        state["delegate"] = "rotated"
        assert await verify(binding) is False
        state.clear()
        assert await verify(binding) is False
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("reached_wire_boundary", [False, True])
async def test_owned_native_only_releases_a_proven_pre_wire_failure(
    reached_wire_boundary,
):
    network = network_for("decibel_testnet")
    account = "0x" + "0" * 63 + "1"
    scope = account_scope(network, account)
    journal = OwnershipJournalBridge(network, account)
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    tables = [
        models.User,
        models.ApiKey,
        models.TradingAccountOwner,
        models.TradingOrderWrite,
    ]
    try:
        async with engine.begin() as conn:
            await conn.run_sync(
                lambda db: Base.metadata.create_all(
                    db, tables=[t.__table__ for t in tables]
                )
            )
        sessions = async_sessionmaker(engine)
        ownership = TradingOwnership(
            1, 1, "hub", sessions=sessions, account_scope=scope
        )
        ownership.generation = 1
        async with sessions.begin() as db:
            db.add(
                models.User(
                    id=1,
                    username="fixture",
                    email="fixture@example.invalid",
                    hashed_password="fixture",
                )
            )
            db.add(
                models.ApiKey(
                    id=1,
                    user_id=1,
                    name="fixture",
                    exchange="decibel_testnet",
                    encrypted_api_key="fixture",
                    encrypted_api_secret="fixture",
                    key_prefix="fixture",
                    is_active=True,
                    status="valid",
                )
            )
            db.add(
                models.TradingAccountOwner(
                    api_key_id=1,
                    user_id=1,
                    account_scope=scope,
                    worker="hub",
                    generation=1,
                    token=ownership.token,
                    state="active",
                    updated_at=now(),
                )
            )
        durable = "test-sl"
        req = AsyncMock()

        async def place(*args, **kwargs):
            if reached_wire_boundary:
                await journal.reserve_once(
                    ("decibel", "testnet", "2", account, durable), ()
                )
            await req()

        req.side_effect = NativeWriteNotSent("preflight no wire")
        evidence = SimpleNamespace(canonical_symbol=AsyncMock(return_value=SYMBOL))
        ex = OwnedExecutor(
            SimpleNamespace(
                exchange_id="decibel", market_type=MARKET, place_order=place
            ),
            ownership,
            evidence,
        )
        with pytest.raises(
            TimeoutError if reached_wire_boundary else TradingWriteBlocked
        ):
            await ex.place_order(
                SYMBOL,
                "SELL",
                "STOP_MARKET",
                newClientOrderId=durable,
                reduceOnly=True,
                quantity=".02969",
                stopPrice="45584",
            )
        async with sessions() as db:
            row = await db.get(models.TradingOrderWrite, (1, "place:" + durable))
            assert (row is not None) == reached_wire_boundary
            if row:
                assert row.resolved_at is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exchange,direction,intended,filled",
    [
        ("decibel", SignalDirection.LONG, 46190, 46269),
        ("risex", SignalDirection.LONG, 45556.5, 45784.5),
        ("risex", SignalDirection.SHORT, 45556.5, 45328.5),
    ],
)
async def test_native_testnet_real_fill_reanchors_exits_and_initializes_dca(
    exchange, direction, intended, filled
):
    ex = ladder_executor(
        [
            {
                "orderId": "first",
                "origQty": ".037073",
                "price": str(filled),
                "status": "NEW",
            },
            {
                "orderId": "second",
                "origQty": ".048195",
                "price": str(filled),
                "status": "NEW",
            },
        ]
    )
    ex.exchange_id = exchange
    ex.get_ticker_price.return_value = {"price": filled}
    ex.evidence.network = network_for(exchange + "_testnet")
    ex.testnet_entry_tp_guard_fraction = Decimal("0")
    is_long = direction is SignalDirection.LONG
    multiplier = 1 if is_long else -1
    event = websocket_order("entry-order-id", "BUY" if is_long else "SELL", False)
    event["o"]["ap"] = str(filled)
    ex.fetch_order_event = AsyncMock(return_value=event)
    ctl, pos = make_controller(ex)
    ctl._get_executor_for_symbol = AsyncMock(return_value=ex)
    ctl._notify_confirmed_native_entry = AsyncMock()
    ctl._place_exchange_trailing_stop = AsyncMock()
    ctl._place_partial_tp = AsyncMock()
    ctl._publish_state_to_redis = AsyncMock()
    ctl.close_position = AsyncMock()
    pos.status, pos.direction = "PENDING_ENTRY", direction
    pos.trigger_price = pos.entry_price = intended
    pos.initial_stop_loss = pos.current_sl_price = intended - 700 * multiplier
    pos.initial_take_profit = intended + 139 * multiplier
    pos.original_partial_targets_plan = [PartialTarget(intended + 70 * multiplier, 0.2)]
    pos.dca_management_params = init_ladder(ctl, pos)
    ctl.rm._adjust_and_round_quantity = lambda qty, *_: int(qty * 1_000_000) / 1_000_000
    pos.dca_grid_init_in_progress = False
    placing, armed = asyncio.Event(), asyncio.Event()

    async def stop(current):
        assert current.current_sl_price == pytest.approx(filled - 700 * multiplier)
        placing.set()
        await armed.wait()
        current.current_sl_order_id = "stop-ack"
        return True

    ctl._place_stop_loss = AsyncMock(side_effect=stop)
    assert await ctl._confirm_native_entry(
        ex, SYMBOL, pos.entry_order_id, ENTRY, MARKET
    )
    await asyncio.wait_for(placing.wait(), 1)
    assert pos.managed_native_entry_price == str(filled)
    assert [r.target_price for r in pos.partial_tp_orders] == pytest.approx(
        [filled + 70 * multiplier, filled + 139 * multiplier],
    )
    assert sum(r.quantity for r in pos.partial_tp_orders) == pytest.approx(0.028518)
    ctl.close_position.assert_not_awaited()
    ex.place_order.assert_not_awaited()
    ladder = next(
        t
        for t in asyncio.all_tasks()
        if t.get_name() == f"ExecuteDCAGridInitOnEntry_{SYMBOL}"
    )
    armed.set()
    await ladder
    assert pos.dca_order_ids == ["first", "second"]
    assert ctl._place_partial_tp.await_count == 2


@pytest.mark.parametrize(
    "network,fraction",
    [
        ("decibel_testnet", "nan"),
        ("risex_testnet", "-1"),
        ("decibel_testnet", "1.001"),
        ("risex", "0"),
        ("decibel", "0"),
    ],
)
def test_guard_config_invalid_and_never_reaches_mainnet(network, fraction):
    net = network_for(network)
    public = SimpleNamespace(exchange_id=net.venue, sandbox=net.name == "testnet")
    accounts = SimpleNamespace(network=net, public=public)
    with pytest.raises(NativeVenueError):
        NativePerpAdapter(accounts, testnet_entry_tp_guard_fraction=fraction)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "buy,quote,expected",
    [
        (False, "45784.5", "45326.7"),
        (True, "45784.5", "46242.3"),
    ],
)
async def test_risex_close_uses_book_not_mark_and_keeps_signed_bound(
    buy, quote, expected
):
    public = NativePublicMarket("risex_testnet")
    market = Market(
        "1",
        "BTC-USDC",
        "BTC",
        Decimal(".1"),
        Decimal(".000001"),
        Decimal(".000001"),
        "active",
        "crypto",
    )
    public.catalog = AsyncMock(return_value=SimpleNamespace(resolve=lambda s: market))
    public.get_mark_price_exact = AsyncMock(
        return_value=Decimal("46076.189677407055269458")
    )

    async def stream(*_):
        from time import time_ns

        ts = time_ns() // 1_000_000
        yield {
            "E": ts - 4000,
            "s": SYMBOL,
            "b": [["99999", "1"]],
            "a": [["99998", "1"]],
        }
        yield {"E": ts, "s": "ETHUSDT", "b": [["45784", "1"]], "a": [["45785", "1"]]}
        yield {
            "E": ts,
            "s": SYMBOL,
            "b": [[quote if not buy else "45784.4", "1"]],
            "a": [[quote if buy else "45784.6", "1"]],
        }

    public.stream_public = stream
    accounts = SimpleNamespace(
        public=public,
        network=public.network,
        positions=AsyncMock(
            return_value=[
                {
                    "symbol": SYMBOL,
                    "positionSide": "BOTH",
                    "positionAmt": "-.029288" if buy else ".029288",
                }
            ],
        ),
    )
    wire = AsyncMock()
    adapter = NativePerpAdapter(
        accounts, place_protected=wire, market_price_cap_bps=100
    )
    await adapter.place_order(
        SYMBOL,
        "BUY" if buy else "SELL",
        "MARKET",
        newClientOrderId="close-test",
        quantity=".029288",
        reduceOnly=True,
        closePosition=True,
    )
    intent = wire.await_args.args[0]
    assert (intent.price_bound, intent.quantity, intent.tif, intent.reduce_only) == (
        Decimal(expected),
        Decimal(".029288"),
        "IOC",
        True,
    )
    public.get_mark_price_exact.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "history", ["zero", "partial", "unknown", "flat", "changed", "mainnet"]
)
async def test_risex_stuck_close_retries_only_a_verified_terminal_zero(history):
    evidence = object.__new__(NativeOrderEvidence)
    evidence.network = network_for("risex" if history == "mainnet" else "risex_testnet")
    scope = "risex:testnet:fixture"
    evidence.account_scope = AsyncMock(return_value=scope)
    evidence.terminal_hedge_order = AsyncMock(
        side_effect=IndeterminateOrder("not indexed")
    )
    exact = Decimal(".029288")
    average = Decimal("45784.500000000000")
    pos_amount = Decimal(".028288") if history == "changed" else exact
    evidence.obligations = AsyncMock(
        return_value=(
            {} if history == "flat" else {SYMBOL: (pos_amount, average)},
            {},
        )
    )
    old = "old-canceled"
    previous = websocket_order(old, "SELL", True)
    previous["o"].update(
        q=str(exact), z=".001" if history == "partial" else "0", X="CANCELED"
    )
    original = websocket_order("entry-order-id", "BUY", False)
    ex = SimpleNamespace(
        exchange_id="risex",
        evidence=evidence,
        ladder_order_id=OwnedExecutor.ladder_order_id,
        fetch_order_event=AsyncMock(
            side_effect=lambda _, ref: (
                original
                if ref == "entry-order-id"
                else None
                if history == "unknown"
                else previous
            )
        ),
        place_order=AsyncMock(return_value={"orderId": "next-ioc"}),
    )
    ctl, pos = make_controller(ex)
    pos.status = "CLOSING"
    pos.remaining_quantity = float(exact)
    pos.managed_native_entry_price = str(average)
    pos.managed_native_close_order_id = old
    pos.exit_reason = "ENTRY_SLIPPAGE_GUARD"
    owner = SimpleNamespace(
        account_scope=scope,
        quarantine=AsyncMock(),
        is_quarantined=AsyncMock(return_value=True),
        recorded_place_intent=AsyncMock(return_value=False),
    )
    ctl.trading_checkpoint = owner, evidence
    ctl._save_runtime_state = AsyncMock()
    ctl._publish_state_to_redis = AsyncMock()
    await ctl.close_position(
        SYMBOL, "ENTRY_SLIPPAGE_GUARD", MARKET, expected_entry_id=ENTRY
    )
    if history == "zero":
        ex.place_order.assert_awaited_once_with(
            SYMBOL,
            "SELL",
            "MARKET",
            quantity="0.029288",
            reduceOnly=True,
            closePosition=True,
            newClientOrderId=OwnedExecutor.ladder_order_id(
                ENTRY, "close", ["confirmed-zero-fill", old]
            ),
        )
        assert pos.managed_native_close_order_id == "next-ioc"
    else:
        ex.place_order.assert_not_awaited()
    ctl._save_runtime_state.assert_not_awaited()


@pytest.mark.asyncio
async def test_risex_flat_after_ack_loss_matches_journalled_close_without_new_wire():
    scope = "risex:testnet:fixture"
    evidence = object.__new__(NativeOrderEvidence)
    evidence.network = network_for("risex_testnet")
    evidence.account_scope = AsyncMock(return_value=scope)
    evidence.obligations = AsyncMock(return_value=({}, {}))
    close_ref = "confirmed-close"
    amount = Decimal(".028518")
    response = {
        "orderId": close_ref,
        "side": "SELL",
        "reduceOnly": True,
        "origQty": str(amount),
    }
    evidence.terminal_hedge_order = AsyncMock(return_value=response)
    close_cid = OwnedExecutor.ladder_order_id(ENTRY, "close", "native-manual")
    owner = SimpleNamespace(
        account_scope=scope, recorded_place_intent=AsyncMock(return_value=True)
    )
    ex = SimpleNamespace(
        exchange_id="risex",
        evidence=evidence,
        ladder_order_id=OwnedExecutor.ladder_order_id,
        fetch_order_event=AsyncMock(
            side_effect=lambda _, ref: websocket_order(
                ref,
                "SELL" if ref == close_ref else "BUY",
                ref == close_ref,
            )
        ),
        managed_exit_trades=AsyncMock(
            return_value=[
                {
                    "id": "close-fill",
                    "side": "sell",
                    "timestamp": 1798004154000,
                    "amount": str(amount),
                    "price": "45780",
                    "fee": {"cost": ".01", "currency": "USDC"},
                }
            ]
        ),
        place_order=AsyncMock(),
    )
    ctl, pos = make_controller(ex)
    ctl.trading_checkpoint = owner, evidence
    ctl._handle_final_exit = AsyncMock()
    pos.status, pos.exit_reason = "CLOSING", "ENTRY_SLIPPAGE_GUARD"
    assert not pos.managed_native_close_order_id
    await ctl.close_position(SYMBOL, pos.exit_reason, MARKET, expected_entry_id=ENTRY)
    owner.recorded_place_intent.assert_awaited_once_with(SYMBOL, close_cid)
    evidence.terminal_hedge_order.assert_awaited_once_with(SYMBOL, close_cid)
    ex.place_order.assert_not_awaited()
    assert ctl._handle_final_exit.await_args.args[1:3] == (
        "ENTRY_SLIPPAGE_GUARD",
        45780,
    )
