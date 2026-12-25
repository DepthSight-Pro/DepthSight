"""Native market replay regressions at the consumer / Redis event boundary."""

import asyncio
import time
from types import SimpleNamespace

import pytest

from bot_module import data_consumer as dc
from bot_module.data_consumer import DataConsumer

pytestmark = pytest.mark.asyncio
MARKET = "futures_usdtm"
SYMBOL = "BTCUSDT"
STEP = 60_000


@pytest.fixture(autouse=True)
def isolate_native_replay_caches():
    caches = [
        dc._global_kline_cache,
        dc._global_kline_df_cache,
        dc._global_kline_last_update,
        dc._global_native_closed_candles,
        dc._global_active_pairs,
        dc._global_agg_trade_deques,
        dc._global_native_trade_ids,
        dc._global_depth_cache,
        dc._global_event_queues,
    ]
    originals = [cache.copy() for cache in caches]
    for cache in caches:
        cache.clear()
    yield
    for cache, original in zip(caches, originals):
        cache.clear()
        cache.update(original)


def consumer(venue="risex", *, mode="direct", queue=None, publisher=None):
    return DataConsumer(
        executor=SimpleNamespace(
            exchange_id=venue.removesuffix("_testnet"),
            sandbox=venue.endswith("_testnet"),
            market_type=MARKET,
            supports_public_stream=lambda _: True,
        ),
        event_queue=queue,
        market_data_mode=mode,
        market_data_publish_callback=publisher,
    )


def candle(ts, price, closed=False):
    return {
        "e": "kline",
        "k": {
            "t": ts,
            "o": price,
            "h": price + 1,
            "l": price - 1,
            "c": price,
            "v": 1,
            "x": closed,
        },
    }


def stream_key(venue, suffix):
    if suffix == "depth":
        suffix = getattr(dc.config, "BINANCE_DEPTH_STREAM_NAME", "@depth").removeprefix(
            "@"
        )
    return f"{venue}:{MARKET}:{SYMBOL.lower()}@{suffix}"


async def drain_tasks():
    # Cache writes schedule normal indicator/tape recalculation; let the
    # production task complete without acquiring any external I/O.
    for _ in range(3):
        await asyncio.sleep(0)


@pytest.mark.parametrize(
    "venue", ["risex", "risex_testnet", "decibel", "decibel_testnet"]
)
async def test_closed_replay_merges_history_without_duplicate_native_events(venue):
    queue = asyncio.Queue()
    c = consumer(venue, queue=queue)
    key = stream_key(venue, "kline_1m")
    dc._global_event_queues[key].add(queue)
    now_bucket = int(time.time() * 1000) // STEP * STEP
    oldest, closing, forming = now_bucket - 2 * STEP, now_bucket - STEP, now_bucket
    await c._update_local_cache("kline_1m", SYMBOL, candle(closing, 101), MARKET, venue)
    await c._update_local_cache("kline_1m", SYMBOL, candle(forming, 103), MARKET, venue)

    # Historical close from a reconnect poll: merge the missing row, but no
    # order-triggering CANDLE_CLOSE or backward movement of the live tail.
    await c._update_local_cache(
        "kline_1m", SYMBOL, candle(oldest, 99, True), MARKET, venue
    )
    assert queue.empty()
    assert await c.get_latest_price(SYMBOL) == 103

    # Real latest closed bar received after a provisional next bar.
    await c._update_local_cache(
        "kline_1m", SYMBOL, candle(closing, 102, True), MARKET, venue
    )
    event = queue.get_nowait()
    assert (
        event["exchange_id"],
        event["type"],
        event["timestamp_ms"],
        event["price"],
    ) == (
        venue,
        "CANDLE_CLOSE",
        closing,
        102,
    )
    assert await c.get_latest_price(SYMBOL) == 103

    # Cross-instance replay (new transport task, same actual venue stream).
    reconnect = consumer(venue, queue=queue)
    await reconnect._update_local_cache(
        "kline_1m", SYMBOL, candle(closing, 102, True), MARKET, venue
    )
    await reconnect._update_local_cache(
        "kline_1m", SYMBOL, candle(closing, 777), MARKET, venue
    )
    await reconnect._update_local_cache(
        "kline_1m", SYMBOL, candle(oldest, 888, True), MARKET, venue
    )
    assert queue.empty()
    frame = await reconnect.get_kline_history(SYMBOL, "1m")
    assert frame.index.is_unique and frame.index.is_monotonic_increasing
    assert frame["close"].tolist() == [99, 102, 103]
    raw_key = dc._kline_cache_key(SYMBOL, "1m", venue, MARKET)
    assert [row[0] for row in dc._global_kline_cache[raw_key]] == [
        oldest,
        closing,
        forming,
    ]
    await drain_tasks()


async def test_redis_replay_does_not_advance_native_scope_watermark_on_other_venue():
    now_bucket = int(time.time() * 1000) // STEP * STEP
    for venue in ("risex", "risex_testnet", "decibel"):
        queue = asyncio.Queue()
        c = consumer(venue, mode="redis", queue=queue)
        key = stream_key(venue, "kline_1m")
        spec = {
            "stream_key": key,
            "symbol": SYMBOL,
            "market_type": MARKET,
            "exchange_id": venue,
            "data_type_key": "kline_1m",
        }
        c._redis_market_stream_keys.add(key)
        c._redis_market_stream_specs[key] = spec
        historical = dict(
            spec, type="market_payload", payload=candle(now_bucket - 2 * STEP, 99, True)
        )
        latest = dict(
            spec, type="market_payload", payload=candle(now_bucket - STEP, 100, True)
        )
        await c._handle_redis_market_payload(historical)
        assert queue.empty()
        await c._handle_redis_market_payload(latest)
        assert queue.get_nowait()["exchange_id"] == venue
        await c._handle_redis_market_payload(latest)
        assert queue.empty()


async def test_risex_native_trade_replay_drops_duplicate_old_or_wrong_symbol():
    venue = "risex"
    now = int(time.time() * 1000)
    queue = asyncio.Queue()
    c = consumer(venue, queue=queue)
    dc._global_event_queues[stream_key(venue, "aggTrade")].add(queue)

    def trade(ref, ts, price, symbol=SYMBOL):
        return {
            "e": "aggTrade",
            "a": ref,
            "T": ts,
            "s": symbol,
            "p": str(price),
            "q": "1",
            "m": False,
        }

    await c._update_local_cache(
        "aggTrade", SYMBOL, trade("10", now - 500, 100), MARKET, venue
    )
    reconnect = consumer(venue, queue=queue)
    await reconnect._update_local_cache(
        "aggTrade", SYMBOL, trade("10", now - 500, 100), MARKET, venue
    )
    await reconnect._update_local_cache(
        "aggTrade", SYMBOL, trade("9", now - 900, 98), MARKET, venue
    )
    await reconnect._update_local_cache(
        "aggTrade", SYMBOL, trade("old", now - 301000, 1), MARKET, venue
    )
    await reconnect._update_local_cache(
        "aggTrade", SYMBOL, trade("wrong", now, 99, "ETHUSDT"), MARKET, venue
    )
    await reconnect._update_local_cache(
        "aggTrade", SYMBOL, trade("11", now, 101), MARKET, venue
    )
    assert queue.qsize() == 2
    frame = await reconnect.get_recent_trades(SYMBOL, market_type=MARKET)
    assert frame["price"].tolist() == [100, 101]
    assert await reconnect.get_latest_price(SYMBOL) == 101
    raw_key = dc._trade_cache_key(SYMBOL, venue, MARKET)
    assert [row["a"] for row in dc._global_agg_trade_deques[raw_key]] == ["10", "11"]
    await drain_tasks()


@pytest.mark.parametrize("venue", ["risex", "decibel"])
async def test_native_older_depth_does_not_replace_current_book(venue):
    c = consumer(venue)
    now = int(time.time() * 1000)

    def depth(ts, bid, ref, symbol=SYMBOL):
        return {
            "e": "depthUpdate",
            "s": symbol,
            "E": ts,
            "u": ref,
            "b": [[bid, 2]],
            "a": [[bid + 1, 2]],
        }

    await c._update_local_cache("depth", SYMBOL, depth(now, 100, 10), MARKET, venue)
    await c._update_local_cache("depth", SYMBOL, depth(now - 500, 80, 9), MARKET, venue)
    await c._update_local_cache("depth", SYMBOL, depth(now, 1, 10), MARKET, venue)
    await c._update_local_cache(
        "depth", SYMBOL, depth(now, 2, 11, "ETHUSDT"), MARKET, venue
    )
    book = await c.get_latest_depth(SYMBOL)
    assert book["bids"][0][0] == 100 and book["lastUpdateId"] == 10


async def test_replay_id_index_is_bounded_and_reset_from_redis_snapshot(monkeypatch):
    # Use a small limit to exercise eviction without thousands of rows.
    monkeypatch.setattr(dc, "_NATIVE_TRADE_ID_LIMIT", 3)
    venue = "risex"
    key = dc._trade_cache_key(SYMBOL, venue, MARKET)
    c = consumer(venue, mode="redis")
    now = int(time.time() * 1000)
    spec = {
        "stream_key": stream_key(venue, "aggTrade"),
        "exchange_id": venue,
        "market_type": MARKET,
        "symbol": SYMBOL,
        "data_type_key": "aggTrade",
    }
    c._redis_market_stream_keys.add(spec["stream_key"])
    c._redis_market_stream_specs[spec["stream_key"]] = spec
    rows = [
        {"a": str(i), "T": now - 10 + i, "p": "100", "q": "1", "m": False}
        for i in range(4)
    ]
    assert await c._apply_market_snapshot(
        dict(
            spec,
            type="market_snapshot",
            rows=rows,
            created_at_ms=now,
        )
    )
    assert list(dc._global_native_trade_ids[key]) == ["1", "2", "3"]
    # Same immutable ID even if the replay arrives with a newer timestamp.
    await c._update_local_cache(
        "aggTrade",
        SYMBOL,
        {
            "e": "aggTrade",
            "a": "3",
            "T": now,
            "p": "100",
            "q": "1",
            "m": False,
            "s": SYMBOL,
        },
        MARKET,
        venue,
    )
    assert len(dc._global_agg_trade_deques[key]) == 4
    await c._update_local_cache(
        "aggTrade",
        SYMBOL,
        {
            "e": "aggTrade",
            "a": "4",
            "T": now,
            "p": "100",
            "q": "1",
            "m": False,
            "s": SYMBOL,
        },
        MARKET,
        venue,
    )
    assert len(dc._global_agg_trade_deques[key]) == 5
    assert list(dc._global_native_trade_ids[key]) == ["2", "3", "4"]


async def test_historical_gap_repair_is_forwarded_without_candle_signal():
    published = []

    async def publish(message):
        published.append(message)

    venue = "risex"
    queue = asyncio.Queue()
    c = consumer(venue, queue=queue, publisher=publish)
    key = stream_key(venue, "kline_1m")
    dc._global_event_queues[key].add(queue)
    current = int(time.time() * 1000) // STEP * STEP
    await c._update_local_cache("kline_1m", SYMBOL, candle(current, 103), MARKET, venue)
    missing = candle(current - 2 * STEP, 99, True)
    await c._update_local_cache("kline_1m", SYMBOL, missing, MARKET, venue)
    assert published[-1]["payload"] == missing
    assert queue.empty()
    assert await c.get_latest_price(SYMBOL) == 103


async def test_native_quiet_tape_expires_each_metric_window_without_inventing_zero(
    monkeypatch,
):
    venue = "risex"
    c = consumer(venue)
    clock_ms = [int(time.time() * 1000)]
    monkeypatch.setattr(dc.time, "time", lambda: clock_ms[0] / 1000)
    ts = clock_ms[0]
    payload = {
        "e": "aggTrade",
        "s": SYMBOL,
        "a": "source-1",
        "T": ts,
        "p": "100",
        "q": "2",
        "m": False,
    }
    await c._update_local_cache("aggTrade", SYMBOL, payload, MARKET, venue)
    await c._recalculate_tape_metrics(SYMBOL, ts, MARKET, venue)
    await drain_tasks()
    pair = await c.get_active_pair_by_symbol(SYMBOL)
    assert pair["tape_total_count_5s"] == 1
    assert pair["tape_delta_volume_usd_5s"] == 200
    assert pair["tape_total_count_30s"] == 1

    # No new events (quiet period or transport interruption): no fabricated
    # zero or still-positive metric for a window that has already expired.
    clock_ms[0] += 6000
    pair = await c.get_active_pair_by_symbol(SYMBOL)
    assert "tape_total_count_5s" not in pair
    assert "tape_accel_mult_count_5s_60s" not in pair
    assert pair["tape_total_count_30s"] == 1
    assert await c.get_recent_trades(SYMBOL) is not None

    # No tape metric is safe when every supported recent window has expired.
    clock_ms[0] += 120000
    pair = await c.get_active_pair_by_symbol(SYMBOL)
    assert not any(key.startswith("tape_") for key in pair)
    assert await c.get_recent_trades(SYMBOL) is None

    # A verified fresh event restores live metrics through normal calculation.
    ts = clock_ms[0]
    await c._update_local_cache(
        "aggTrade", SYMBOL, dict(payload, a="source-2", T=ts), MARKET, venue
    )
    await c._recalculate_tape_metrics(SYMBOL, ts, MARKET, venue)
    pair = await c.get_active_pair_by_symbol(SYMBOL)
    assert pair["tape_total_count_5s"] == 1
    assert await c.get_recent_trades(SYMBOL) is not None
    await drain_tasks()


async def test_native_tape_redis_update_needs_monotonic_observed_trade_provenance(
    monkeypatch,
):
    venue = "risex"
    c = consumer(venue, mode="redis")
    now = int(time.time() * 1000)
    clock_ms = [now]
    monkeypatch.setattr(dc.time, "time", lambda: clock_ms[0] / 1000)
    spec = {
        "stream_key": stream_key(venue, "aggTrade"),
        "exchange_id": venue,
        "market_type": MARKET,
        "symbol": SYMBOL,
        "data_type_key": "aggTrade",
    }
    c._redis_market_stream_keys.add(spec["stream_key"])
    c._redis_market_stream_specs[spec["stream_key"]] = spec
    raw = {
        "e": "aggTrade",
        "s": SYMBOL,
        "a": "source",
        "T": now - 100,
        "p": "100",
        "q": "1",
        "m": False,
    }
    await c._handle_redis_market_payload(dict(spec, type="market_payload", payload=raw))
    await c._handle_redis_market_payload(
        dict(spec, type="indicator_update", metrics={"tape_total_count_5s": 999})
    )
    assert "tape_total_count_5s" not in await c.get_active_pair_by_symbol(SYMBOL)

    metric = {"tape_total_count_5s": 1, "_native_tape_asof_ms": now - 100}
    await c._handle_redis_market_payload(
        dict(spec, type="indicator_update", metrics=metric)
    )
    assert (await c.get_active_pair_by_symbol(SYMBOL))["tape_total_count_5s"] == 1
    await c._handle_redis_market_payload(
        dict(
            spec,
            type="indicator_update",
            metrics={"tape_total_count_5s": 999, "_native_tape_asof_ms": now - 200},
        )
    )
    assert (await c.get_active_pair_by_symbol(SYMBOL))["tape_total_count_5s"] == 1

    # A delayed other-stream snapshot may contain aggregate pair state, but
    # cannot replace the exact aggTrade-derived values.
    await c._apply_pair_state_update(
        {
            "symbol": SYMBOL,
            "exchange_id": venue,
            "market_type": MARKET,
            "data_type_key": "kline_1m",
            "pair_state": {
                "tape_total_count_5s": 999,
                "_native_tape_asof_ms": now - 100,
            },
        }
    )
    assert (await c.get_active_pair_by_symbol(SYMBOL))["tape_total_count_5s"] == 1
    clock_ms[0] += 6000
    assert "tape_total_count_5s" not in await c.get_active_pair_by_symbol(SYMBOL)
