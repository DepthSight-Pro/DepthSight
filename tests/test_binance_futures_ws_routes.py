from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest

from bot_module import config
from bot_module.executor import BinanceExecutor


def test_native_futures_listener_uses_private_query_for_replacement_keys():
    executor = BinanceExecutor.__new__(BinanceExecutor)
    executor.ws_base_url = config.BINANCE_FUTURES_USDTM_MAINNET_USER_DATA_WS_URL
    for key in ("initial-key", "rotated+key"):
        url = urlsplit(executor._user_data_stream_url(key))
        assert url.netloc == "fstream.binance.com"
        assert url.path == "/private/ws"
        assert parse_qs(url.query) == {"listenKey": [key]}


@pytest.mark.parametrize(
    "base_url",
    [
        config.BINANCE_SPOT_MAINNET_USER_DATA_WS_URL,
        config.BINANCE_SPOT_TESTNET_USER_DATA_WS_URL,
        config.BINANCE_FUTURES_TESTNET_USER_DATA_WS_URL,
    ],
)
def test_native_spot_and_testnet_keep_their_configured_path(base_url):
    executor = BinanceExecutor.__new__(BinanceExecutor)
    executor.ws_base_url = base_url
    assert (
        executor._user_data_stream_url("local-fixture") == f"{base_url}/local-fixture"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operation", "route"),
    [
        ("depth", "public"),
        ("kline", "market"),
        ("trade", "public"),
        ("aggTrade", "market"),
        ("orders", "private"),
    ],
)
async def test_ccxt_pro_binance_mainnet_uses_supported_routes(
    monkeypatch, operation, route
):
    from ccxt.pro import binance

    class RouteCaptured(Exception):
        pass

    client = binance({"options": {"defaultType": "future"}})
    symbol = "BTC/USDT:USDT"
    client.set_markets(
        [
            dict(
                id="BTCUSDT",
                lowercaseId="btcusdt",
                symbol=symbol,
                base="BTC",
                quote="USDT",
                settle="USDT",
                type="swap",
                spot=False,
                swap=True,
                future=False,
                linear=True,
                inverse=False,
                contract=True,
                option=False,
            ),
        ]
    )

    async def authenticate(params):
        # CCXT resolves USD-M Futures authentication to the linear bucket.
        assert params["type"] == "linear"
        client.options.setdefault(params["type"], {})["listenKey"] = "local-fixture"

    monkeypatch.setattr(client, "authenticate", authenticate)
    monkeypatch.setattr(client, "load_markets", AsyncMock(return_value=client.markets))
    monkeypatch.setattr(
        client, "fetch", AsyncMock(side_effect=AssertionError("Network blocked"))
    )

    async def capture(url, *_args, **_kwargs):
        raise RouteCaptured(url)

    monkeypatch.setattr(client, "watch", capture)
    monkeypatch.setattr(client, "watch_multiple", capture)
    try:
        with pytest.raises(RouteCaptured) as caught:
            if operation == "depth":
                await client.watch_order_book(symbol)
            elif operation == "kline":
                await client.watch_ohlcv(symbol, "1m")
            elif operation == "trade":
                await client.watch_trades(symbol)
            elif operation == "aggTrade":
                await client.watch_trades(symbol, params={"name": "aggTrade"})
            else:
                await client.watch_orders()
        actual = urlsplit(str(caught.value))
        assert actual.netloc == "fstream.binance.com"
        assert actual.path.split("/")[1] == route
        if operation == "orders":
            assert parse_qs(actual.query)["listenKey"] == ["local-fixture"]
    finally:
        await client.close()
