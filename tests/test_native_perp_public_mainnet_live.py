"""Opt-in, read-only real public MAINNET data verification.

NATIVE_PUBLIC_LIVE_ENABLED=1 pytest -q -rs tests/test_native_perp_public_mainnet_live.py
Add NATIVE_PUBLIC_EXHAUSTIVE=1 to opt into every active contract × adapter interval
(long-running; bounded sequential requests, no synthetic bars).

No private wallet, trade, alternate venue, synthetic order book, or fake OI.
The Geomi mainnet token, if configured, is a market-read gateway credential.
Connection/auth/unsupported capabilities skip with specific reasons; schema
violations fail. RISEx klines in stream_public use official chart REST polling,
not a candle WebSocket. Transport uses normal proxy environment configuration.
"""

import asyncio
from contextlib import aclosing
from decimal import Decimal
import math
import os
import time

import aiohttp
import pytest
import pytest_asyncio

from bot_module.exchanges import create_exchange_executor
from bot_module.exchanges.native.catalog import NativeReadUnavailable, NativeVenueError
from bot_module.exchanges.native.public import INTERVAL_MS

pytestmark = [
    pytest.mark.live_api,
    pytest.mark.skipif(
        os.getenv("NATIVE_PUBLIC_LIVE_ENABLED") != "1",
        reason="public mainnet probes require NATIVE_PUBLIC_LIVE_ENABLED=1",
    ),
    pytest.mark.asyncio(loop_scope="module"),
]

SYMBOL = "BTCUSDT"
MARKET = "futures_usdtm"


def positive(value):
    v = Decimal(str(value))
    assert v.is_finite() and v > 0
    return v


def fresh(timestamp, max_age_ms=120_000):
    assert -5_000 <= int(time.time() * 1000) - int(timestamp) <= max_age_ms


async def observe(label, operation, *, timeout=30):
    """Only distinguish expected availability failures; never swallow schema bugs."""
    try:
        async with asyncio.timeout(timeout):
            return await operation()
    except NativeReadUnavailable as exc:
        pytest.skip(f"{label}: {exc}")
    except NativeVenueError as exc:
        # No auth substitution from Testnet. Do not print gateway credentials or
        # arbitrary remote message bodies when reporting a failing request.
        if str(exc).endswith(("HTTP 401", "HTTP 403")):
            pytest.skip(
                f"{label}: market read not authorized ({str(exc).rsplit(' ', 1)[-1]})"
            )
        raise
    except aiohttp.WSServerHandshakeError as exc:
        if exc.status in (401, 403, 408, 429) or 500 <= exc.status <= 599:
            pytest.skip(f"{label}: websocket handshake HTTP {exc.status}")
        raise
    except (TimeoutError, ConnectionError, aiohttp.ClientConnectionError) as exc:
        # Certificate trust errors are not ordinary network outages.
        if isinstance(exc, aiohttp.ClientSSLError):
            raise
        pytest.skip(f"{label}: {type(exc).__name__}")


@pytest_asyncio.fixture(
    scope="module", loop_scope="module", params=("risex", "decibel")
)
async def venue(request):
    name = request.param
    async with aiohttp.ClientSession(trust_env=True) as session:
        executor = create_exchange_executor(
            exchange=name,
            api_key="",
            api_secret="",
            session=session,
            market_type=MARKET,
            sandbox=False,
        )
        assert executor.exchange_id == name
        assert executor.network.name == "mainnet"
        assert not executor.sandbox
        yield executor


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def catalog(venue):
    # One bounded retry of a *read*, never of a trade or schema error.
    try:
        return await venue.catalog()
    except NativeReadUnavailable:
        return await observe(f"{venue.exchange_id} catalog", venue.catalog)
    except NativeVenueError as exc:
        if str(exc).endswith(("HTTP 401", "HTTP 403")):
            pytest.skip(
                f"{venue.exchange_id} catalog: mainnet public-read authorization required"
            )
        raise


async def test_catalog_mainnet_scope_and_authoritative_contracts(venue, catalog):
    markets = (await venue.fetch_exchange_info())["symbols"]
    assert markets
    assert await venue.fetch_exchange_info(specific_market_type="spot") == {
        "symbols": []
    }
    active = catalog.resolve(SYMBOL)
    assert active.active and active.quote == "USDC"
    assert active.base == "BTC"
    assert active.tick > 0 and active.minimum > 0 and active.lot > 0
    assert catalog.by_native_id[active.native_id] is active
    assert all(
        m["contractType"] == "PERPETUAL"
        and m["settleAsset"] == "USDC"
        and not m["isSpotTradingAllowed"]
        for m in markets
    )
    assert len({m["marketId"] for m in markets}) == len(markets)
    print(
        f"{venue.exchange_id}: {len(markets)} symbol aliases, "
        f"{len(catalog.by_native_id)} exact contracts, BTC contract {active.native_id}"
    )


@pytest.mark.parametrize("tf", tuple(INTERVAL_MS))
async def test_rest_candles_from_exact_mainnet_symbol(venue, catalog, tf):
    step = INTERVAL_MS[tf]
    end = int(time.time() * 1000) // step * step
    # Weekly bars can be Monday-anchored rather than Unix-epoch anchored.
    # Recent venues may not yet own 160 weekly bars, so request a smaller
    # bounded window instead of misclassifying startup history as fabricated.
    limit = 30 if tf == "1w" else 90 if tf == "1d" else 160
    start = end - limit * step
    rows = await observe(
        f"{venue.exchange_id} candles {tf}",
        lambda: venue.fetch_ohlcv(
            SYMBOL, tf, since=start, limit=limit, params={"endTime": end}
        ),
    )
    closed = [r for r in rows if r[0] + step <= end]
    minimum = 5 if tf == "1w" else 10 if tf == "1d" else 60
    if len(closed) < minimum:
        pytest.skip(
            f"{venue.exchange_id} {tf}: fewer than {minimum} real closed candles"
        )
    ts = [r[0] for r in closed]
    assert sorted(set(ts)) == ts
    assert all(start <= t < end and (t - ts[0]) % step == 0 for t in ts)
    if tf != "1w":
        assert all(t % step == 0 for t in ts)
    for _, o, h, low, c, v in closed:
        assert all(math.isfinite(x) for x in (o, h, low, c, v))
        assert 0 < low <= min(o, c) <= max(o, c) <= h
        assert v >= 0
    print(
        f"{venue.exchange_id} {tf}: {len(closed)} closed rows "
        "(gaps are not silently filled)"
    )


@pytest.mark.parametrize("symbol", ("ETHUSDT", "XAUUSDT"))
async def test_non_btc_exact_native_market_data(venue, catalog, symbol):
    # The catalog test validates every row; sample independent crypto and
    # commodity markets as well as BTC, without assuming listings on both DEXs.
    market = catalog.by_symbol.get(symbol)
    if market is None or not market.active:
        pytest.skip(
            f"{venue.exchange_id}: {symbol} not currently active in venue catalog"
        )
    assert market.native_id != catalog.resolve(SYMBOL).native_id
    metadata = await venue.get_symbol_info(symbol)
    assert metadata["marketId"] == market.native_id
    assert metadata["symbol"] == symbol and metadata["quoteAsset"] == "USDC"
    mark = await observe(
        f"{venue.exchange_id} {symbol} mark",
        lambda: venue.get_mark_price_exact(symbol),
    )
    positive(mark)
    rows = await observe(
        f"{venue.exchange_id} {symbol} candles",
        lambda: venue.fetch_ohlcv(symbol, "1h", limit=70),
    )
    if len(rows) < 10:
        pytest.skip(
            f"{venue.exchange_id} {symbol}: insufficient actual candle coverage"
        )
    assert sorted(set(r[0] for r in rows)) == [r[0] for r in rows]
    assert all(
        0 < low <= min(o, c) <= max(o, c) <= h and v >= 0 for _, o, h, low, c, v in rows
    )
    print(
        f"{venue.exchange_id} {symbol}: exact contract {market.native_id}, "
        f"{len(rows)} real candle rows"
    )


async def test_rest_exact_mark_and_last_source(venue, catalog):
    mark = await observe(
        f"{venue.exchange_id} mark REST", lambda: venue.get_mark_price_exact(SYMBOL)
    )
    ticker = await observe(
        f"{venue.exchange_id} ticker REST", lambda: venue.get_ticker_price(SYMBOL)
    )
    positive(mark)
    positive(ticker["price"])
    assert ticker["symbol"] == SYMBOL
    assert ticker["priceSource"] == ("last" if venue.exchange_id == "risex" else "mark")


async def next_payload(venue, stream):
    async with aclosing(venue.stream_public(SYMBOL, stream)) as feed:
        return await anext(feed)


@pytest.mark.parametrize("kind", ("depth", "aggTrade", "mark", "kline_1m"))
async def test_normalized_live_stream_event(venue, catalog, kind):
    if not venue.supports_public_stream(kind):
        pytest.skip(f"{venue.exchange_id}: {kind} has no verified adapter stream")
    payload = await observe(
        f"{venue.exchange_id} {kind}", lambda: next_payload(venue, kind)
    )
    if kind == "depth":
        assert payload["e"] == "depthUpdate" and payload["s"] == SYMBOL
        fresh(payload["E"])
        bids = [(positive(p), positive(q)) for p, q in payload["b"]]
        asks = [(positive(p), positive(q)) for p, q in payload["a"]]
        assert bids and asks
        assert bids == sorted(bids, reverse=True)
        assert asks == sorted(asks)
        assert bids[0][0] < asks[0][0]
    elif kind == "aggTrade":
        assert payload["e"] == "aggTrade"
        fresh(payload["T"])
        positive(payload["p"])
        positive(payload["q"])
        assert type(payload["m"]) is bool
    elif kind == "mark":
        assert payload["kind"] == "mark" and payload["symbol"] == SYMBOL
        fresh(payload["timestamp"])
        positive(payload["price"])
    else:
        assert payload["e"] == "kline"
        k = payload["k"]
        fresh(k["t"], max_age_ms=4 * INTERVAL_MS["1m"])
        assert positive(k["l"]) <= min(positive(k["o"]), positive(k["c"]))
        assert positive(k["h"]) >= max(positive(k["o"]), positive(k["c"]))
        assert Decimal(k["v"]).is_finite() and Decimal(k["v"]) >= 0
        assert type(k["x"]) is bool
        if venue.exchange_id == "risex":
            assert payload["source"] == "venue-chart-poll"
    print(f"{venue.exchange_id} {kind}: real normalized event")


async def test_open_interest_adapter_capability(venue, catalog):
    # RISEx exposes an instantaneous OI field on its market REST response;
    # that is not a verified historical OI pipeline. Neither native adapter
    # currently publishes an OI history or stream to trading strategies.
    assert not venue.supports_public_stream("open_interest")
    pytest.skip(f"{venue.exchange_id}: native OI history/stream not implemented")


async def test_live_native_candles_to_production_strategy(venue, catalog):
    # No hand-built pair_info/TA fields. Reuse the same production-cache
    # integration harness as deterministic tests, but fetch real candles here.
    from tests.native_market_pipeline import NativePipeline

    pipeline = NativePipeline(venue, symbol=SYMBOL)
    rows_by_tf = await observe(
        f"{venue.exchange_id} production candle/indicator pipeline",
        lambda: pipeline.seed_candles(timeframes=("1m", "5m", "15m", "1h"), limit=150),
        timeout=90,
    )
    short = [tf for tf, rows in rows_by_tf.items() if len(rows) < 60]
    if short:
        pytest.skip(
            f"{venue.exchange_id} production registry: insufficient real history in {short}"
        )
    # Supported feeds are independently verified above. Do not invent tape
    # or L2 if a live socket fails to supply them; data-dependent checkers
    # in the registry must fail closed in that case.
    for kind in ("depth", "aggTrade"):
        if venue.supports_public_stream(kind):
            try:
                async with asyncio.timeout(15):
                    payload = await next_payload(venue, kind)
            except (TimeoutError, NativeReadUnavailable, aiohttp.ClientConnectionError):
                continue
            await pipeline.ingest(kind, payload)
    pair_info, market_data = await pipeline.snapshot()
    for tf, rows in rows_by_tf.items():
        history = market_data[f"kline_{tf}"]
        assert len(history) >= len(rows)
        assert float(history["close"].iloc[-1]) == rows[-1][4]
    assert market_data.get("open_interest") is None
    result = await pipeline.exercise_registry()
    assert result
    print(
        f"{venue.exchange_id}: production candle/indicator/strategy registry "
        f"evaluated {len(result)} trees; present data {list(market_data)}"
    )


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def hl():
    """Existing CCXT path serves as a read-only independent venue reference."""
    from ccxt.base.errors import NetworkError

    async with aiohttp.ClientSession(trust_env=True) as session:
        executor = create_exchange_executor(
            exchange="hyperliquid",
            api_key="",
            api_secret="",
            session=session,
            market_type=MARKET,
            sandbox=False,
        )
        try:
            # Catalog must really load on HL. The CcxtExecutor exchange-info
            # compatibility fallback alone is not evidence of a real market.
            try:
                async with asyncio.timeout(25):
                    markets = await executor._exchange.load_markets()
            except (NetworkError, TimeoutError) as exc:
                pytest.skip(f"hyperliquid catalog: {type(exc).__name__}")
            assert executor.exchange_id == "hyperliquid" and not executor.sandbox
            market = markets[executor._normalize_symbol(SYMBOL)]
            assert market["swap"] and market["settle"] == "USDC"
            yield executor
        finally:
            await executor.close()


async def test_hyperliquid_mainnet_reference(hl):
    rows = await observe(
        "hyperliquid REST candles", lambda: hl.fetch_ohlcv(SYMBOL, "1m", limit=100)
    )
    if not rows:
        pytest.skip("hyperliquid: CcxtExecutor did not return real candles")
    assert len(rows) >= 60
    assert sorted(set(r[0] for r in rows)) == [r[0] for r in rows]
    assert all(
        0 < r[3] <= min(r[1], r[4]) <= max(r[1], r[4]) <= r[2] and r[5] >= 0
        for r in rows
    )
    ticker = await observe(
        "hyperliquid REST ticker", lambda: hl.get_ticker_price(SYMBOL)
    )
    assert ticker is not None
    positive(ticker["price"])


async def hl_observe(label, operation):
    from ccxt.base.errors import NetworkError, NotSupported

    try:
        return await observe(label, operation)
    except (NetworkError, NotSupported) as exc:
        pytest.skip(f"{label}: {type(exc).__name__}")


@pytest.mark.parametrize("kind", ("depth", "trades", "candles", "open_interest"))
async def test_hyperliquid_reference_streams(hl, kind):
    symbol = hl._normalize_symbol(SYMBOL)
    if kind == "open_interest":
        method = hl._exchange.fetch_open_interest
        if not hl._exchange.has.get("fetchOpenInterest"):
            pytest.skip("hyperliquid: CCXT fetchOpenInterest unavailable")
        row = await hl_observe("hyperliquid exact OI REST", lambda: method(symbol))
        assert row["symbol"] == symbol
        amount = row.get("openInterestAmount")
        if amount is None:
            pytest.skip("hyperliquid: no exact OI amount in public response")
        assert Decimal(str(amount)).is_finite() and Decimal(str(amount)) >= 0
        return
    ws = hl._exchange_pro
    if kind == "depth":
        event = await hl_observe(
            "hyperliquid depth WS", lambda: ws.watch_order_book(symbol)
        )
        assert event["symbol"] == symbol
        assert positive(event["bids"][0][0]) < positive(event["asks"][0][0])
        positive(event["bids"][0][1])
        positive(event["asks"][0][1])
    elif kind == "trades":
        events = await hl_observe(
            "hyperliquid trade WS", lambda: ws.watch_trades(symbol)
        )
        assert events
        for row in events:
            assert row["symbol"] == symbol
            fresh(row["timestamp"])
            positive(row["price"])
            positive(row["amount"])
            assert row["side"] in ("buy", "sell")
    else:
        events = await hl_observe(
            "hyperliquid candle WS", lambda: ws.watch_ohlcv(symbol, "1m")
        )
        assert events
        assert all(
            0 < row[3] <= min(row[1], row[4]) <= max(row[1], row[4]) <= row[2]
            and row[5] >= 0
            for row in events
        )


@pytest.mark.skipif(
    os.getenv("NATIVE_PUBLIC_EXHAUSTIVE") != "1",
    reason="every active market × interval needs NATIVE_PUBLIC_EXHAUSTIVE=1",
)
async def test_exhaustive_active_native_contract_intervals(venue, catalog):
    """All active aliases and adapter-declared candle intervals; explicitly slow.

    One request at a time, delay between calls. Empty candles or retryable
    outages are recorded as incomplete rather than counted as passing
    coverage; genuine schema/identity failures are never swallowed.
    """
    incomplete = []
    checked = 0
    active = tuple(m for m in catalog.by_symbol.values() if m.active)
    assert active
    for market in active:
        assert catalog.by_native_id[market.native_id] == market
        info = await venue.get_symbol_info(market.symbol)
        assert info["marketId"] == market.native_id and info["quoteAsset"] == "USDC"
        for tf, step in INTERVAL_MS.items():
            await asyncio.sleep(1)
            now = int(time.time() * 1000)
            end = now // step * step
            start = end - 12 * step
            try:
                async with asyncio.timeout(20):
                    rows = await venue.fetch_ohlcv(
                        market.symbol,
                        tf,
                        since=start,
                        limit=12,
                        params={"endTime": end},
                    )
            except (NativeReadUnavailable, TimeoutError) as exc:
                incomplete.append(f"{market.symbol}/{tf}:{type(exc).__name__}")
                continue
            if not rows:
                incomplete.append(f"{market.symbol}/{tf}:no venue bars")
                continue
            ts = [r[0] for r in rows]
            assert ts == sorted(set(ts)), (market.symbol, tf, ts)
            assert all(start <= t <= end and (t - ts[0]) % step == 0 for t in ts)
            assert all(
                0 < low <= min(o, c) <= max(o, c) <= h
                and v >= 0
                and all(math.isfinite(x) for x in (o, h, low, c, v))
                for _, o, h, low, c, v in rows
            ), (market.symbol, tf)
            checked += 1
    expected = len(active) * len(INTERVAL_MS)
    print(
        f"{venue.exchange_id}: exhaustive coverage {checked}/{expected}. "
        f"Incomplete ({len(incomplete)}): {', '.join(incomplete)}"
    )
    if incomplete:
        pytest.skip(
            f"exhaustive {venue.exchange_id}: only {checked}/{expected} observed; "
            f"{len(incomplete)} cases incomplete (see coverage report)"
        )
    assert checked == expected
