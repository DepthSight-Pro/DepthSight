import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot_module import config, private_stream_registry as streams
from bot_module.exchanges.ccxt_executor import CcxtExecutor
from bot_module.exchanges.market_catalog import PublicMarketCatalog
from bot_module.trading_idle import _spot_flat, has_obligations


@pytest.mark.asyncio
async def test_catalog_deduplicates_serializes_and_recovers(monkeypatch):
    now = 100.0
    monkeypatch.setattr(
        "bot_module.exchanges.market_catalog.time",
        SimpleNamespace(monotonic=lambda: now),
    )
    cache = PublicMarketCatalog(ttl=10)
    snapshot = SimpleNamespace(markets={"BTC": {}}, markets_by_id={"BTC": [{}]})
    running = 0
    peak = 0

    async def build():
        nonlocal running, peak
        running += 1
        peak = max(running, peak)
        await asyncio.sleep(0)
        running -= 1
        return snapshot

    builder = AsyncMock(side_effect=build)
    keys = ["same"] * 10 + ["other"] * 10
    assert all(
        item is snapshot
        for item in await asyncio.gather(*(cache.load(key, builder) for key in keys))
    )
    assert builder.await_count == 2 and peak == 1
    now += 20
    failure = AsyncMock(side_effect=RuntimeError)
    assert all(
        item is snapshot
        for item in await asyncio.gather(
            *(cache.load("same", failure) for _ in range(10))
        )
    )
    assert failure.await_count == 1
    now += 20
    fresh = SimpleNamespace(markets={"ETH": {}}, markets_by_id={"ETH": [{}]})
    assert await cache.load("same", AsyncMock(return_value=fresh)) is fresh


@pytest.mark.asyncio
async def test_compatible_clients_adopt_same_public_catalog(monkeypatch):
    monkeypatch.setattr(config, "CCXT_SHARED_PUBLIC_MARKETS", True)
    market = {
        "id": "BTCUSDT",
        "symbol": "BTC/USDT",
        "spot": True,
        "type": "spot",
        "base": "BTC",
        "baseId": "BTC",
        "quote": "USDT",
        "quoteId": "USDT",
        "precision": {"price": 0.01, "amount": 0.001},
    }
    calls = []

    async def make_markets(client, reload=False):
        calls.append(client.apiKey)
        return client.set_markets([market])

    from bot_module.exchanges.ccxt_executor import ccxt

    monkeypatch.setattr(ccxt.binance, "load_markets", make_markets)
    a = CcxtExecutor(
        "binance", "tenant-a", "secret-a", market_type="spot", rest_only=True
    )
    b = CcxtExecutor(
        "binance", "tenant-b", "secret-b", market_type="spot", rest_only=True
    )
    try:
        first, second = await asyncio.gather(
            a._exchange.load_markets(), b._exchange.load_markets()
        )
        assert calls == [""]
        assert first is second
        assert a._exchange.apiKey == "tenant-a"
        assert b._exchange.apiKey == "tenant-b"
    finally:
        await a.close()
        await b.close()


@pytest.mark.asyncio
async def test_private_stream_closes_previous_transport_before_handoff(monkeypatch):
    monkeypatch.setattr(streams, "_entries", {})
    monkeypatch.setattr(streams, "_open_attempts", {})
    history = []

    async def attach(name):
        async def open_(router):
            history.append("open " + name)
            return True

        async def close():
            history.append("close " + name)

        return await streams.ensure_stream(
            "binance", 1, name, AsyncMock(), lambda cid: False, open_, close
        )

    assert await attach("one")
    assert await attach("two")
    await streams.release_stream("binance", 1, "one")
    await streams.release_stream("binance", 1, "two")
    assert history == ["open one", "close one", "open two", "close two"]
    assert not streams._entries


@pytest.mark.asyncio
async def test_private_stream_closes_orphan_when_last_subscriber_leaves_during_open(
    monkeypatch,
):
    monkeypatch.setattr(streams, "_entries", {})
    opening = asyncio.Event()
    released = asyncio.Event()
    close = AsyncMock()

    async def open_(router):
        opening.set()
        await released.wait()
        return True

    task = asyncio.create_task(
        streams.ensure_stream(
            "binance", 2, "first", AsyncMock(), lambda cid: False, open_, close
        )
    )
    await opening.wait()
    await streams.release_stream("binance", 2, "first")
    released.set()
    assert not await task
    close.assert_awaited_once()
    assert not streams._entries


@pytest.mark.asyncio
async def test_rest_only_does_not_construct_pro_and_preserves_bingx_demo(monkeypatch):
    monkeypatch.setattr(config, "CCXT_SHARED_PUBLIC_MARKETS", False)
    executor = CcxtExecutor("bingx", "fake", "fake", sandbox=True, rest_only=True)
    try:
        assert executor._exchange_pro is None
        assert (
            executor._exchange.urls["api"]["swap"]
            == "https://open-api-vst.bingx.com/openApi"
        )
    finally:
        await executor.close()


@pytest.mark.asyncio
async def test_unknown_and_protective_spot_orders_cannot_prove_flatness():
    client = SimpleNamespace(
        privateGetOpenOrders=AsyncMock(return_value=[]),
        privateGetOpenOrderList=AsyncMock(return_value=[{"orderListId": 5}]),
    )
    assert not await _spot_flat(
        SimpleNamespace(exchange_id="binance", _exchange=client)
    )
    client.privateGetOpenOrderList.return_value = {}
    assert not await _spot_flat(
        SimpleNamespace(exchange_id="binance", _exchange=client)
    )
    client.privateGetOpenOrderList.return_value = []
    assert await _spot_flat(SimpleNamespace(exchange_id="binance", _exchange=client))
    assert not await _spot_flat(SimpleNamespace(exchange_id="weex", _exchange=client))


@pytest.mark.parametrize(
    "field",
    [
        "active_positions",
        "running_strategies",
        "closing_managed_symbols",
        "strategy_runtime",
    ],
)
def test_runtime_obligations_pin_controller(field):
    assert has_obligations({field: {"tracked": True}})
    assert not has_obligations({field: {}})


@pytest.mark.asyncio
async def test_screener_off_keeps_common_market_data_started(monkeypatch):
    from bot_module.data_consumer import DataConsumer

    monkeypatch.setattr(config, "SCREENER_BACKGROUND_ENABLED", False)
    monkeypatch.setattr(config, "SYMBOL_SOURCE_MODE", "MAIN_APP")
    consumer = DataConsumer.__new__(DataConsumer)
    consumer._running = False
    consumer._market_data_mode = "redis"
    consumer._use_redis_market_data = True
    consumer._redis_market_client = None
    consumer._redis_market_pubsub = None
    consumer._redis_market_listener_task = None
    consumer._ensure_redis_market_data_started = AsyncMock(return_value=True)
    consumer._main_app_ws_url = "wss://unused.invalid"
    consumer._main_app_ws_task = None
    await consumer.start()
    consumer._ensure_redis_market_data_started.assert_awaited_once()
    assert consumer._running
    assert consumer._main_app_ws_task is None
