from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from bot_module.exchanges import create_exchange_executor
from bot_module.trading_ownership import (
    CanarySettings,
    TradingWriteBlocked,
    mainnet_evidence,
    managed_cex_evidence,
)


@pytest.fixture
def demo_env(monkeypatch):
    for key, value in {
        "HUB_TRADING_OWNERSHIP": "cex-testnet",
        "ACTIVE_TRADING_ENVIRONMENT": "testnet",
        "HUB_TRADING_AUTOSCALE": "false",
        "HUB_TRADING_EC2_CANARY": "enabled-testnet",
        "HUB_TRADING_RUNTIME_LOCK": "/app/trading-runtime/owner.lock",
        "HUB_TRADING_WORKER": "hub",
        "HUB_TRADING_TESTNET_KEYS": "10,20,30",
    }.items():
        monkeypatch.setenv(key, value)


def test_demo_venue_and_account_allowlist(demo_env):
    settings = CanarySettings.from_env()
    for key_id, venue in [(10, "bybit"), (20, "okx"), (30, "bitget")]:
        assert settings.mode_for_key(SimpleNamespace(id=key_id, exchange=venue)) is None
        assert (
            settings.mode_for_key(
                SimpleNamespace(id=key_id, exchange=f"{venue}_testnet")
            )
            == f"{venue}-testnet"
        )
        assert (
            settings.mode_for_key(
                SimpleNamespace(id=key_id + 1, exchange=f"{venue}_testnet")
            )
            is None
        )
    assert (
        settings.mode_for_key(SimpleNamespace(id=10, exchange="binance_testnet"))
        is None
    )
    assert settings.fleet_scope() is None


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("HUB_TRADING_AUTOSCALE", "true"),
        ("HUB_TRADING_EC2_CANARY", "enabled-mainnet"),
        ("ACTIVE_TRADING_ENVIRONMENT", "mainnet"),
    ],
)
def test_demo_rejects_live_configuration(demo_env, monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    with pytest.raises(ValueError):
        CanarySettings.from_env()


@pytest.mark.asyncio
async def test_demo_bot_rejects_misconfigured_runtime_lock(demo_env, monkeypatch):
    from bot_runner import run_bot

    with pytest.raises(ValueError, match="single-worker runtime lock"):
        await run_bot(num_workers=2)
    monkeypatch.delenv("HUB_TRADING_RUNTIME_LOCK")
    with pytest.raises(ValueError, match="single-worker runtime lock"):
        await run_bot()


@pytest.mark.parametrize(
    ("venue", "path", "access", "host", "marker"),
    [
        ("bybit", "v5/order/create", ["private"], "api-demo.bybit.com", None),
        ("okx", "trade/order", ["private"], "www.okx.com", "x-simulated-trading"),
        (
            "bitget",
            "v2/mix/order/place-order",
            ["private", "mix"],
            "api.bitget.com",
            "paptrading",
        ),
    ],
)
@pytest.mark.asyncio
async def test_ccxt_demo_order_signing_stays_in_demo(venue, path, access, host, marker):
    executor = create_exchange_executor(
        exchange=f"{venue}_testnet",
        api_key="synthetic",
        api_secret="synthetic",
        password="synthetic",
        session=None,
        market_type="futures_usdtm",
        **({"bybit_demo": True} if venue == "bybit" else {}),
    )
    try:
        assert (
            managed_cex_evidence(executor, f"{venue}-testnet").environment == "testnet"
        )
        with pytest.raises(TradingWriteBlocked):
            mainnet_evidence(executor, f"{venue}-mainnet")
        for client in (executor._exchange, executor._exchange_pro):
            request = client.sign(path, access, "POST", {})
            assert urlsplit(request["url"]).hostname == host
            if marker:
                headers = client.prepare_request_headers(request["headers"])
                assert {k.lower(): v for k, v in headers.items()}[marker] == "1"
        if venue == "bybit":
            executor._exchange.enable_demo_trading(False)
        else:
            executor._exchange.set_sandbox_mode(False)
        with pytest.raises(TradingWriteBlocked):
            managed_cex_evidence(executor, f"{venue}-testnet")
    finally:
        await executor.close()
