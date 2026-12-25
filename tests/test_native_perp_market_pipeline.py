"""Deterministic native market pipeline tests; mocks only HTTP/WS and Redis I/O."""

import asyncio
import copy
import json
import math
import time
from unittest.mock import AsyncMock

import pytest

from bot_module import data_consumer as dc
from bot_module.data_consumer import DataConsumer
from bot_module.exchanges.native.public import NativePublicMarket, INTERVAL_MS
from bot_module.strategy import VisualBuilderStrategy
from market_data_service import MarketDataService, _snapshot_key
from tests.native_market_pipeline import NativePipeline, FULL_REGISTRY

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def isolated_market_caches(monkeypatch):
    # Preserve shared containers' identities imported by MarketDataService; do
    # not erase unrelated tests' state even when pytest executes the whole folder.
    names = (
        "_global_active_pairs",
        "_global_depth_cache",
        "_global_kline_cache",
        "_global_kline_df_cache",
        "_global_agg_trade_deques",
        "_global_history_loaded_keys",
        "_global_history_download_tasks",
        "_global_history_backfill_attempts",
        "_global_kline_last_update",
        "_global_ws_registry",
        "_global_event_queues",
        "_global_native_closed_candles",
        "_global_native_trade_ids",
    )
    saved = []
    for name in names:
        container = getattr(dc, name)
        saved.append((container, container.copy()))
        container.clear()
    yield
    for container, content in saved:
        container.clear()
        container.update(content)


class VenueBoundary:
    def __init__(self, exchange, price):
        self.exchange = exchange
        self.price = price
        self.executor = NativePublicMarket(exchange, api_token="offline-fixture-only")
        self.executor.get = AsyncMock(side_effect=self.rest)
        self.executor._frames = self.frames
        self.market_id = (
            "14" if exchange.startswith("risex") else "0x" + "0" * 62 + "55"
        )

    async def rest(self, path, params=None):
        params = params or {}
        rise = self.exchange.startswith("risex")
        if path == "/v1/markets":
            return {
                "markets": [
                    {
                        "market_id": self.market_id,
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
        if path == "/api/v1/markets":
            return [
                {
                    "asset_type": "perp",
                    "market_addr": "0x55",
                    "market_name": "BTC/USD",
                    "px_decimals": 6,
                    "sz_decimals": 5,
                    "tick_size": 10,
                    "lot_size": 100,
                    "min_size": 100,
                    "mode": "Open",
                    "category": "crypto",
                }
            ]
        if "trading-view-data" in path:
            step, start, end = (
                int(params[k]) // 1_000_000 for k in ("interval", "from", "to")
            )
        elif path == "/api/v1/candlesticks":
            step = INTERVAL_MS[params["interval"]]
            start, end = int(params["startTime"]), int(params["endTime"])
        else:
            raise AssertionError(f"Unexpected offline venue route {path}")
        start = (start + step - 1) // step * step
        rows = []
        for i, stamp in enumerate(range(start, end + 1, step)):
            direction = -1 if step >= INTERVAL_MS["1h"] else 1
            close = self.price + direction * i * 0.6 + 4 * math.sin(i / 4)
            o, h, low, c, v = close - 0.2, close + 1.3, close - 1.4, close, 10 + i * 0.1
            if rise:
                rows.append(
                    {
                        "market_id": self.market_id,
                        "time": str(stamp * 1_000_000),
                        "interval": str(step * 1_000_000),
                        "open": str(o),
                        "high": str(h),
                        "low": str(low),
                        "close": str(c),
                        "volume": str(v),
                    }
                )
            else:
                rows.append(
                    {
                        "t": stamp,
                        "o": str(o),
                        "h": str(h),
                        "l": str(low),
                        "c": str(c),
                        "v": str(v),
                    }
                )
        return {"data": rows} if rise else rows

    async def frames(self, subscription):
        now = int(time.time() * 1000)
        if self.exchange.startswith("risex"):
            channel = subscription["params"]["channel"]
            common = {
                "channel": channel,
                "market_id": int(self.market_id),
                "worker_timestamp": str(now * 1_000_000),
            }
            if channel == "orderbook":
                yield dict(
                    common,
                    type="snapshot",
                    block_number=1,
                    log_index=1,
                    data={
                        "bids": [{"price": str(self.price - 1), "quantity": "2"}],
                        "asks": [{"price": str(self.price + 1), "quantity": "3"}],
                    },
                )
            elif channel == "trades":
                for i, maker in enumerate((0, 1)):
                    row = dict(
                        common,
                        type="update",
                        log_index=i,
                        tx_hash=f"0x{i}",
                        data={
                            "id": str(i),
                            "price": str(self.price),
                            "size": "1",
                            "maker_side": maker,
                        },
                    )
                    yield row
                    yield row  # duplicate native frame must be ignored by Seen
            elif channel == "oracle":
                yield {
                    "channel": "oracle",
                    "type": "update",
                    "data": {
                        "timestamp": now // 1000,
                        "prices": {
                            self.market_id: {
                                "mark_price": str(int(self.price * 10**18))
                            }
                        },
                    },
                }
            else:
                raise AssertionError(channel)
        else:
            topic = subscription["topic"]
            if topic.startswith("depth:"):
                yield {
                    "topic": topic,
                    "market": self.market_id,
                    "unix_ms": now,
                    "bids": [{"price": str(self.price - 1), "size": "2"}],
                    "asks": [{"price": str(self.price + 1), "size": "3"}],
                }
            elif topic.startswith("market_price:"):
                yield {
                    "topic": topic,
                    "price": {
                        "market": self.market_id,
                        "mark_px": self.price,
                        "transaction_unix_ms": now,
                    },
                }
            else:
                raise AssertionError(topic)


@pytest.mark.parametrize(
    "exchange", ["risex", "risex_testnet", "decibel", "decibel_testnet"]
)
async def test_native_adapter_full_pipeline_registry(exchange):
    boundary = VenueBoundary(exchange, price=47000)
    pipe = NativePipeline(boundary.executor)
    info = await boundary.executor.fetch_exchange_info(
        specific_market_type="futures_usdtm"
    )
    assert info["symbols"][0]["symbol"] == "BTCUSDT"
    assert info["symbols"][0]["quoteAsset"] == "USDC"
    rows = await pipe.seed_candles()
    for tf, expected in rows.items():
        actual = await pipe.consumer.get_kline_history(
            "BTCUSDT", tf, market_type="futures_usdtm"
        )
        assert len(actual) == len(expected) == 100
        assert actual["close"].tolist() == [r[4] for r in expected]
    async for payload in boundary.executor.stream_public("BTCUSDT", "depth"):
        await pipe.ingest("depth", payload)
    marks = [p async for p in boundary.executor.stream_public("BTCUSDT", "mark")]
    assert len(marks) == 1 and float(marks[0]["price"]) == 47000
    if boundary.executor.supports_public_stream("aggTrade"):
        for payload in [
            p async for p in boundary.executor.stream_public("BTCUSDT", "aggTrade")
        ]:
            await pipe.ingest("aggTrade", payload)
    pair, data = await pipe.snapshot()
    assert math.isfinite(pair["RSI_14"]) and 0 <= pair["RSI_14"] <= 100
    assert data["depth_trading"]["bids"] == [[46999.0, 2.0]]
    assert data["open_interest"] is None
    if boundary.executor.supports_public_stream("aggTrade"):
        assert len(data["aggTrade"]) == 2
        assert pair["tape_count_30s"] == 2
    else:
        assert data["aggTrade"] is None and "tape_count_30s" not in pair
    results = await pipe.exercise_registry()
    assert len(results) == len(FULL_REGISTRY) + 12
    # Explicitly unsupported inputs fail closed (no OI/tape defaults).
    assert results["p_oi"][0] is False
    if not boundary.executor.supports_public_stream("aggTrade"):
        assert results["p_tapea"][0] is False


async def test_native_global_caches_isolated_same_symbol_mainnet_testnet_and_ccxt():
    rise = NativePipeline(VenueBoundary("risex", 47000).executor)
    dec = NativePipeline(VenueBoundary("decibel", 51000).executor)
    rise_test = NativePipeline(VenueBoundary("risex_testnet", 42000).executor)
    cex = DataConsumer(
        executor=type(
            "CCXT",
            (),
            {"market_type": "futures_usdtm", "exchange_id": "bybit", "sandbox": False},
        )()
    )
    stamp = int(time.time() * 1000)
    await cex._update_local_cache(
        "depth",
        "BTCUSDT",
        {
            "e": "depthUpdate",
            "s": "BTCUSDT",
            "E": stamp,
            "b": [[64000, 1]],
            "a": [[64002, 1]],
        },
        "futures_usdtm",
        "bybit",
    )
    await cex._update_local_cache(
        "kline_1m",
        "BTCUSDT",
        {
            "e": "kline",
            "k": {
                "t": stamp,
                "o": 64001,
                "h": 64002,
                "l": 64000,
                "c": 64001,
                "v": 1,
                "x": False,
            },
        },
        "futures_usdtm",
        "bybit",
    )
    for pipe, price in ((rise, 47000), (dec, 51000), (rise_test, 42000)):
        await pipe.ingest(
            "kline_1m",
            {
                "e": "kline",
                "k": {
                    "t": stamp,
                    "o": price,
                    "h": price + 1,
                    "l": price - 1,
                    "c": price,
                    "v": 1,
                    "x": False,
                },
            },
        )
        await pipe.ingest(
            "depth",
            {
                "e": "depthUpdate",
                "s": "BTCUSDT",
                "E": stamp,
                "b": [[price - 1, 1]],
                "a": [[price + 1, 1]],
            },
        )
    for consumer, price in (
        (rise.consumer, 47000),
        (dec.consumer, 51000),
        (rise_test.consumer, 42000),
        (cex, 64001),
    ):
        assert await consumer.get_latest_price("BTCUSDT") == price
        assert (await consumer.get_latest_depth("BTCUSDT"))["bids"][0][0] == price - 1
    # No shared fallback permits a new native market to borrow a CEX/venue price.
    unknown = DataConsumer(executor=VenueBoundary("decibel_testnet", 38000).executor)
    assert await unknown.get_latest_price("BTCUSDT") is None
    assert await unknown.get_latest_depth("BTCUSDT") is None
    assert await unknown.get_recent_trades("BTCUSDT") is None
    assert await unknown.get_kline_history("BTCUSDT", "1m") is None
    assert await unknown.get_open_interest("BTCUSDT") is None


class RedisBoundary:
    def __init__(self):
        self.values = {}
        self.events = []

    async def set(self, key, value, ex):
        self.values[key] = value

    async def get(self, key):
        return self.values.get(key)

    async def publish(self, channel, value):
        self.events.append((channel, json.loads(value)))


@pytest.mark.parametrize("exchange", ["risex", "decibel"])
async def test_native_market_service_redis_snapshot_and_live_scope(exchange):
    # Exercise actual producer/consumer serialization and snapshot replay with
    # Redis I/O mocked, not the production MarketDataService/DataConsumer.
    boundary = VenueBoundary(exchange, 43000)
    service = MarketDataService()
    service.redis = RedisBoundary()
    producer = service._get_consumer(exchange)
    producer._executor.get = boundary.executor.get
    producer._executor._frames = boundary.executor._frames
    worker = DataConsumer(executor=boundary.executor, market_data_mode="redis")
    spec = worker._stream_specs_for_subscription("depth", "BTCUSDT", True)[0]
    assert spec["exchange_id"] == exchange and spec["market_type"] == "futures_usdtm"
    assert len(worker._stream_specs_for_subscription("depth", "BTCUSDT", True)) == 1
    assert worker._stream_specs_for_subscription("open_interest", "BTCUSDT") == []
    if exchange == "decibel":
        assert worker._stream_specs_for_subscription("aggTrade", "BTCUSDT") == []
    stream = spec["stream_key"]
    worker._redis_market_stream_keys.add(stream)
    worker._redis_market_stream_specs[stream] = spec
    worker._redis_market_client = service.redis
    command = {
        "type": "subscribe",
        "subscriber_id": worker._market_data_subscriber_id,
        "stream_keys": [spec],
        "required_metrics": [],
    }
    await service._handle_command(command)
    try:
        # The actual central service now owns the native WS task (wire frames
        # from the offline boundary); don't call the cache writer directly.
        async with asyncio.timeout(2):
            while _snapshot_key(stream) not in service.redis.values:
                await asyncio.sleep(0.01)
        assert service._stream_subscribers[stream] == {
            worker._market_data_subscriber_id
        }
    finally:
        await service._handle_command(dict(command, type="unsubscribe"))
    assert stream not in service._stream_specs
    # Simulate an independent worker process, clearing producer's cache only.
    dc._global_depth_cache.clear()
    genuine = service.redis.values[_snapshot_key(stream)]
    for changed in (
        {"symbol": "ETHUSDT"},
        {"data_type_key": "aggTrade"},
        {"stream_key": stream + "-foreign"},
        {"created_at_ms": 1},
        {"exchange_id": "binance"},
    ):
        service.redis.values[_snapshot_key(stream)] = json.dumps(
            dict(json.loads(genuine), **changed)
        )
        assert not await worker._load_market_snapshot_from_redis(spec)
        assert await worker.get_latest_depth("BTCUSDT") is None
    service.redis.values[_snapshot_key(stream)] = genuine
    assert await worker._load_market_snapshot_from_redis(spec)
    assert (await worker.get_latest_depth("BTCUSDT"))["bids"][0][0] == 42999
    dc._global_depth_cache.clear()
    payload = service.redis.events[-1][1]
    mismatched = dict(payload, exchange_id="binance")
    await worker._handle_redis_market_payload(mismatched)
    assert await worker.get_latest_depth("BTCUSDT") is None
    await worker._handle_redis_market_payload(payload)
    assert (await worker.get_latest_depth("BTCUSDT"))["bids"][0][0] == 42999


@pytest.mark.parametrize("exchange", ["risex", "decibel"])
async def test_native_pipeline_links_positive_negative_and_missing_senior_tf(exchange):
    pipe = NativePipeline(VenueBoundary(exchange, 45000).executor)
    await pipe.seed_candles()
    pair, data = await pipe.snapshot()
    strategy = VisualBuilderStrategy(params={"enabled": True})

    def evaluate(node, source=data):
        return strategy._evaluate_condition_tree(
            node=node,
            pair_info=dict(pair),
            market_data=source,
            prev_pair_info={},
            context={},
        )

    def cmp_node(id_, operator, value):
        return {
            "id": id_,
            "type": "value_comparison",
            "params": {
                "left": {"source": "candle", "key": "close", "shift": 0},
                "operator": operator,
                "right": {"source": "constant", "value": value},
            },
        }

    actual = float(data["kline_1m"]["close"].iloc[-1])
    yes = cmp_node("positive", "gt", actual - 10)
    no = cmp_node("negative", "lt", actual - 10)
    assert evaluate(yes)[0] is True
    assert evaluate(no)[0] is False
    assert evaluate({"id": "and", "type": "AND", "children": [yes, no]})[0] is False
    assert evaluate({"id": "or", "type": "OR", "children": [yes, no]})[0] is True
    for node, expected in ((yes, True), (no, False)):
        dispatch = VisualBuilderStrategy(
            params={
                "enabled": True,
                "config": {
                    "entryTrigger": {"type": "on_candle_close", "timeframe": "1m"},
                    "entryConditions": node,
                    "initialization": {
                        "id": "init",
                        "type": "open_position",
                        "params": {
                            "direction": "LONG",
                            "stop_loss": 1,
                            "take_profit": 2,
                        },
                    },
                },
            }
        )
        signal, weight, trace = dispatch.check_signal_sync(
            pair_info=dict(pair), market_data=data, prev_pair_info={}
        )
        assert (signal is not None) is expected
        assert isinstance(weight, (int, float))
        if signal:
            assert signal.symbol == "BTCUSDT" and signal.direction.value == "LONG"

    # The first block must actually resolve a level from venue OHLCV.
    link = {
        "id": "linked",
        "type": "AND",
        "children": [
            {
                "id": "lvl",
                "type": "local_level",
                "params": {
                    "lookback": 50,
                    "is_data_provider": True,
                },
            },
            {
                "id": "level-check",
                "type": "value_comparison",
                "params": {
                    "left": {
                        "source": "block_result",
                        "block_id": "lvl",
                        "key": "detected_level",
                    },
                    "operator": "gt",
                    "right": {"source": "constant", "value": 0},
                },
            },
        ],
    }
    linked, trace = evaluate(link)
    assert linked is True and trace["children"][0]["details"]["detected_level"] > 0
    htf_close = float(data["kline_1h"]["close"].iloc[-1])
    htf_node = {
        "id": "htf",
        "type": "senior_tf_confluence",
        "params": {"timeframe": "1h"},
        "children": [cmp_node("htf-price", "lt", htf_close + 1)],
    }
    result, trace = evaluate(htf_node)
    assert result is True
    assert trace["details"]["htf_last_price"] == float(
        data["kline_1h"]["close"].iloc[-1]
    )
    # A forming tail with very different price must not affect HTF semantics.
    forming = data["kline_1h"].iloc[-1:].copy()
    forming.index = forming.index + __import__("pandas").Timedelta(hours=1)
    forming.loc[:, ["open", "high", "low", "close"]] = [80000, 80001, 79999, 80000]
    with_forming = {
        **data,
        "kline_1h": __import__("pandas").concat([data["kline_1h"], forming]),
    }
    result, trace = evaluate(htf_node, with_forming)
    assert result is True and trace["details"]["htf_last_price"] == htf_close

    htf_node["children"] = [copy.deepcopy(yes)]
    missing = {k: v for k, v in data.items() if k != "kline_1h"}
    result, trace = evaluate(htf_node, missing)
    assert result is False
    assert "HTF" in trace["details"]["error"]
    # All three production evaluation paths use the same fail-closed contract.
    result, trace = strategy._evaluate_condition_tree_fast(
        node=htf_node,
        pair_info=dict(pair),
        market_data=missing,
        prev_pair_info={},
        context={},
    )
    assert result is False and "HTF" in trace["details"]["error"]
    compiled = strategy._compile_condition_tree(htf_node)
    result, trace = strategy._evaluate_compiled_condition_tree_fast(
        node=compiled,
        pair_info=dict(pair),
        market_data=missing,
        prev_pair_info={},
        context={},
    )
    assert result is False and "HTF" in trace["details"]["error"]


@pytest.mark.parametrize(
    "exchange", ["risex", "decibel", "risex_testnet", "decibel_testnet"]
)
async def test_native_history_backfill_ends_at_latest_closed_candle(exchange):
    boundary = VenueBoundary(exchange, 45000)
    consumer = DataConsumer(executor=boundary.executor)
    key = dc._kline_cache_key("BTCUSDT", "1m", exchange, "futures_usdtm")
    await consumer._download_initial_kline_history_for_key(
        key, "BTCUSDT", "1m", "futures_usdtm", exchange
    )
    rows = await consumer.get_kline_history("BTCUSDT", "1m")
    assert rows is not None and len(rows) == 1000
    latest = int(rows.index[-1].timestamp() * 1000)
    now = int(time.time() * 1000)
    assert 0 < now - latest < 120000


@pytest.mark.parametrize("exchange", ["risex", "decibel"])
async def test_native_indicators_interleaved_timeframes_and_orderbook_semantics(
    exchange,
):
    boundary = VenueBoundary(exchange, 45000)
    pipe = NativePipeline(boundary.executor)
    await pipe.seed_candles()
    # Recalculate the descending 1h AFTER ascending 1m. Prior single-symbol
    # pair-state cache let the last arriving TF silently win for every strategy.
    await pipe.consumer._recalculate_kline_indicators(
        "BTCUSDT", "1h", pipe.market, pipe.exchange
    )
    pair, data = await pipe.snapshot()
    frames = pair["_native_indicator_frames"]
    assert frames["1m"]["RSI_14"] > 50 > frames["1h"]["RSI_14"]
    assert pair["RSI_14"] == frames["1m"]["RSI_14"]
    assert pair["last_price"] == float(data["kline_1m"]["close"].iloc[-1])
    for tf, direction in (("1m", "gt"), ("1h", "lt")):
        node = {
            "id": "rsi",
            "type": "rsi_condition",
            "params": {
                "period": 14,
                "operator": direction,
                "value": 50,
            },
        }
        strat = VisualBuilderStrategy(
            params={
                "enabled": True,
                "config": {
                    "tradingTimeframe": tf,
                    "entryConditions": node,
                    "initialization": {
                        "type": "open_position",
                        "params": {
                            "direction": "LONG",
                            "sl_type": "percent_from_price",
                            "sl_value": 1,
                            "tp_type": "percent_from_price",
                            "tp_value": 2,
                        },
                    },
                },
            }
        )
        projected = dict(pair)
        projected.pop("candle_timeframe", None)
        signal, _, _ = strat.check_signal_sync(projected, data, prev_pair_info={})
        assert signal is not None
        assert projected["RSI_14"] == frames[tf]["RSI_14"]

    for payload in [
        p async for p in boundary.executor.stream_public("BTCUSDT", "depth")
    ]:
        await pipe.ingest("depth", payload)
    pair, data = await pipe.snapshot()
    strat = VisualBuilderStrategy(params={"enabled": True})

    def book(minimum, source):
        return strat._evaluate_condition_tree(
            node={
                "id": "book",
                "type": "orderbook_condition",
                "params": {"side": "support", "min_density_usd": minimum},
            },
            pair_info=pair,
            market_data=source,
            prev_pair_info={},
            context={},
        )

    result, trace = book(1, data)
    assert result is True and trace["details"]["support_found_at"] == 44999
    assert book(10**12, data)[0] is False
    result, trace = book(1, {k: v for k, v in data.items() if k != "depth_trading"})
    assert (
        result is False
        and trace["details"]["error"] == "Native trading depth unavailable"
    )
    # A newly forming candle can update the last observed price, but a delayed
    # close-triggered recalculation must not include its unconfirmed indicators.
    before_rsi = pair["RSI_14"]
    forming_open = int(time.time() * 1000) // 60_000 * 60_000
    await pipe.ingest(
        "kline_1m",
        {
            "e": "kline",
            "k": {
                "t": forming_open,
                "o": 40000,
                "h": 40001,
                "l": 39999,
                "c": 40000,
                "v": 1,
                "x": False,
            },
        },
    )
    await pipe.consumer._recalculate_kline_indicators(
        "BTCUSDT", "1m", pipe.market, pipe.exchange
    )
    updated, _ = await pipe.snapshot()
    assert updated["RSI_14"] == before_rsi
    assert updated["last_price"] == 40000


@pytest.mark.parametrize("venue", ["risex", "decibel"])
async def test_native_redis_history_default_exchange_never_uses_binance_or_legacy_rows(
    venue,
):
    boundary = VenueBoundary(venue, 41000)
    worker = DataConsumer(executor=boundary.executor, market_data_mode="redis")
    current = int(time.time() * 1000) // 60000 * 60000
    fake_rows = [
        (current - 60000 * i, 68000, 68001, 67999, 68000, 1) for i in reversed(range(3))
    ]
    for key in (
        "BTCUSDT:1m",
        "binance:BTCUSDT:1m",
        dc._kline_cache_key("BTCUSDT", "1m", "binance", "futures_usdtm"),
    ):
        dc._global_kline_cache[key].extend(fake_rows)
        dc._global_kline_df_cache[key] = dc._build_kline_dataframe_from_cache_rows(
            fake_rows
        )
    # Legacy default exchange argument deliberately omitted. A native request
    # must warm its actual REST path, not mark readiness from Binance.
    assert await worker._ensure_history_loaded(
        "kline_1m", "BTCUSDT", "1m", "futures_usdtm"
    )
    df = await worker.get_kline_history("BTCUSDT", "1m")
    assert len(df) == 1000 and float(df["close"].iloc[-1]) < 50000
    assert any(
        "candlesticks" in args.args[0] or "trading-view-data" in args.args[0]
        for args in boundary.executor.get.await_args_list
    )


@pytest.mark.parametrize("exchange", ["risex", "decibel"])
async def test_native_redis_indicator_snapshot_exact_tf_and_no_stale_overwrite(
    exchange,
):
    source = VenueBoundary(exchange, 45000)
    service = MarketDataService()
    service.redis = RedisBoundary()
    producer = service._get_consumer(exchange)
    producer._executor.get = source.executor.get
    producer._executor._frames = source.executor._frames
    worker = DataConsumer(executor=source.executor, market_data_mode="redis")
    specs = []
    for tf in ("1m", "1h"):
        spec = worker._stream_specs_for_subscription(f"kline_{tf}", "BTCUSDT")[0]
        specs.append(spec)
        stream = spec["stream_key"]
        worker._redis_market_stream_specs[stream] = spec
        worker._redis_market_stream_keys.add(stream)
        command = {
            "type": "subscribe",
            "subscriber_id": worker._market_data_subscriber_id,
            "stream_keys": [spec],
            "required_metrics": ["RSI_14"],
        }
        await service._handle_command(command)
        # Actual history warmup, indicator calc and snapshot, no direct cache fixture.
        assert _snapshot_key(stream) in service.redis.values
        await service._handle_command(dict(command, type="unsubscribe"))
    # Fresh independent process has no producer cache, only snapshots.
    dc._global_active_pairs.clear()
    dc._global_kline_cache.clear()
    dc._global_kline_df_cache.clear()
    worker._redis_market_client = service.redis
    for spec in reversed(specs):
        assert await worker._load_market_snapshot_from_redis(spec)
    pair = await worker.get_active_pair_by_symbol("BTCUSDT")
    assert pair["_native_indicator_frames"]["1m"]["RSI_14"] > 50
    assert pair["_native_indicator_frames"]["1h"]["RSI_14"] < 50
    assert pair["RSI_14"] == pair["_native_indicator_frames"]["1m"]["RSI_14"]
    spec = specs[0]
    original = service.redis.values[_snapshot_key(spec["stream_key"])]
    snapshot = json.loads(original)
    snapshot["rows"] = snapshot["rows"][:-1]
    snapshot["last_candle_ms"] = snapshot["rows"][-1][0]
    service.redis.values[_snapshot_key(spec["stream_key"])] = json.dumps(snapshot)
    assert not await worker._load_market_snapshot_from_redis(spec)
    assert (await worker.get_kline_history("BTCUSDT", "1m")).shape[0] == 1000
