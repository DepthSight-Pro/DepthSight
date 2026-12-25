"""Proven Decibel submission rejection must not become an unknown write."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api.models import ApiKey, TradingAccountOwner, TradingOrderWrite, User
from bot_module.exchanges.native.catalog import network_for
from bot_module.exchanges.native.ownership_bridge import (
    NativeWriteNotSent,
    NativeWriteRejected,
    OwnershipJournalBridge,
)
from bot_module.trading_ownership import (
    OwnedExecutor,
    TradingOwnership,
    TradingWriteBlocked,
    now,
)


async def _owned(exchange):
    """Real SQLAlchemy ownership/journal rows; only the venue boundary is mocked."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        for table in (
            User.__table__,
            ApiKey.__table__,
            TradingAccountOwner.__table__,
            TradingOrderWrite.__table__,
        ):
            await conn.run_sync(table.create)
    network = network_for(exchange)
    account = "0x" + ("11" * (32 if network.venue == "decibel" else 20))
    bridge = OwnershipJournalBridge(network, account)
    owner = TradingOwnership(1, 75, "hub", sessions, account_scope=bridge.scope)
    owner.generation = 7
    async with sessions.begin() as db:
        db.add(
            User(
                id=1,
                username="fixture",
                email="fixture@example.test",
                hashed_password="fixture",
                is_active=True,
            )
        )
        db.add(
            ApiKey(
                id=75,
                user_id=1,
                name="fixture",
                exchange=exchange,
                encrypted_api_key="fixture",
                encrypted_api_secret="fixture",
                key_prefix="fixture",
                is_active=True,
            )
        )
        db.add(
            TradingAccountOwner(
                api_key_id=75,
                user_id=1,
                worker=owner.worker,
                generation=7,
                token=owner.token,
                state="active",
                updated_at=now(),
                account_scope=bridge.scope,
            )
        )
    return engine, sessions, network, account, owner, bridge


async def _writes(sessions):
    async with sessions() as db:
        return (await db.scalars(select(TradingOrderWrite))).all()


@pytest.mark.asyncio
@pytest.mark.parametrize("network_name", ["decibel_testnet", "decibel"])
async def test_exact_decibel_gas_rejection_releases_protection_and_close(network_name):
    engine, sessions, network, account, owner, bridge = await _owned(network_name)
    attempts = []
    reject = True

    async def venue(symbol, side, order_type, **kwargs):
        client = kwargs["newClientOrderId"]
        await bridge.reserve_once(
            (network.venue, network.name, str(network.chain_id), account, client), ()
        )
        attempts.append((client, order_type))
        if reject:
            raise NativeWriteRejected("Aptos rejected insufficient transaction fee")
        return {"orderId": "confirmed-fixture"}

    adapter = SimpleNamespace(
        exchange_id="decibel",
        market_type="futures_usdtm",
        place_order=venue,
    )
    executor = OwnedExecutor(
        adapter,
        owner,
        SimpleNamespace(
            canonical_symbol=AsyncMock(return_value="BTCUSDT"), async_cancel=False
        ),
    )
    try:
        # Exactly the protective TP/SL and close mutations rejected in the
        # incident. Each definite nonacceptance removes only its own slot.
        for client, kind in (
            ("tp", "LIMIT"),
            ("sl", "STOP_MARKET"),
            ("close", "MARKET"),
        ):
            with pytest.raises(
                TradingWriteBlocked, match="insufficient transaction fee"
            ):
                await executor.place_order(
                    "BTCUSDT", "SELL", kind, newClientOrderId=client, reduceOnly=True
                )
            assert await _writes(sessions) == []
        # A subsequent explicit attempt with the same ID is legitimate only
        # after a conclusive previous rejection; no automatic replay.
        reject = False
        assert (
            await executor.place_order(
                "BTCUSDT", "SELL", "STOP_MARKET", newClientOrderId="sl", reduceOnly=True
            )
        )["orderId"] == "confirmed-fixture"
        rows = await _writes(sessions)
        assert len(rows) == 1 and rows[0].operation_id == "place:sl"
        assert rows[0].resolved_at is not None
        assert attempts == [
            ("tp", "LIMIT"),
            ("sl", "STOP_MARKET"),
            ("close", "MARKET"),
            ("sl", "STOP_MARKET"),
        ]
        assert not await owner.is_quarantined()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exchange,exception,consume,deleted",
    [
        ("decibel_testnet", TimeoutError, True, False),
        ("decibel_testnet", NativeWriteNotSent, True, False),
        ("decibel_testnet", NativeWriteNotSent, False, True),
        ("decibel_testnet", NativeWriteRejected, False, False),
        ("risex_testnet", NativeWriteRejected, True, False),
    ],
)
async def test_only_consumed_decibel_definitive_rejection_can_release(
    exchange, exception, consume, deleted
):
    engine, sessions, network, account, owner, bridge = await _owned(exchange)
    attempts = []

    async def venue(symbol, side, order_type, **kwargs):
        if consume:
            await bridge.reserve_once(
                (
                    network.venue,
                    network.name,
                    str(network.chain_id),
                    account,
                    kwargs["newClientOrderId"],
                ),
                (),
            )
        attempts.append(kwargs["newClientOrderId"])
        raise exception("fixture refusal or unknown")

    executor = OwnedExecutor(
        SimpleNamespace(
            exchange_id=network.venue, market_type="futures_usdtm", place_order=venue
        ),
        owner,
        SimpleNamespace(
            canonical_symbol=AsyncMock(return_value="BTCUSDT"), async_cancel=False
        ),
    )
    try:
        with pytest.raises(TradingWriteBlocked if deleted else TimeoutError):
            await executor.place_order(
                "BTCUSDT", "BUY", "MARKET", newClientOrderId="entry"
            )
        rows = await _writes(sessions)
        if deleted:
            assert rows == []
        else:
            assert len(rows) == 1 and rows[0].resolved_at is None
            with pytest.raises(TradingWriteBlocked, match="unresolved"):
                await executor.place_order(
                    "BTCUSDT", "BUY", "MARKET", newClientOrderId="next"
                )
        assert attempts == ["entry"]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_exact_decibel_gas_rejected_cancel_does_not_leave_ambiguous_slot():
    engine, sessions, network, account, owner, bridge = await _owned("decibel_testnet")

    async def cancel(symbol, **kwargs):
        await bridge.reserve_once(
            (
                "decibel",
                "testnet",
                str(network.chain_id),
                account,
                "cancel",
                kwargs["orderId"],
            ),
            (),
        )
        raise NativeWriteRejected("Aptos rejected insufficient transaction fee")

    executor = OwnedExecutor(
        SimpleNamespace(
            exchange_id="decibel", market_type="futures_usdtm", cancel_order=cancel
        ),
        owner,
        SimpleNamespace(
            canonical_symbol=AsyncMock(return_value="BTCUSDT"), async_cancel=False
        ),
    )
    try:
        with pytest.raises(TradingWriteBlocked, match="insufficient transaction fee"):
            await executor.cancel_order("BTCUSDT", orderId="fixture-order")
        assert await _writes(sessions) == []
    finally:
        await engine.dispose()
