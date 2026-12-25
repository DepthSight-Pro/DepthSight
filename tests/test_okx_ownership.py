from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from ccxt.async_support import okx

from bot_module.exchanges.ccxt_executor import CcxtExecutor
from bot_module.exchanges.okx_ownership import OkxMainnetEvidence
from bot_module.trading_ownership import CanarySettings, TradingWriteBlocked


CONFIG = {"uid": "100001", "mainUid": "100000", "posMode": "net_mode", "acctLv": "2"}
INSTRUMENT = "BTC-USDT-SWAP"
MARKET = {"id": INSTRUMENT, "linear": True, "settle": "USDT", "contractSize": 0.01}
POSITION = {
    "instId": INSTRUMENT,
    "pos": "12",
    "avgPx": "200",
    "posSide": "net",
    "mgnMode": "cross",
}
STOP = {
    "instId": INSTRUMENT,
    "algoId": "100",
    "posSide": "net",
    "tdMode": "cross",
    "side": "sell",
    "reduceOnly": "true",
    "ordType": "conditional",
    "sz": "12",
    "state": "live",
    "slOrdPx": "-1",
    "slTriggerPxType": "last",
    "slTriggerPx": "180",
}
SNAPSHOT = {
    "active_positions": {
        "BTCUSDT": {
            "symbol": "BTCUSDT",
            "mode": "live",
            "market_type": "futures_usdtm",
            "status": "OPEN",
            "direction": "LONG",
            "remaining_quantity": "0.12",
            "entry_price": "200",
            "current_sl_order_id": "100",
            "is_sl_algo_order": True,
            "current_sl_price": "180",
        }
    }
}


def mocked_okx(*, positions=(), orders=(), stop=None, grids=()):
    def rpc(methods, params):
        method = methods[0]
        if method == "privateGetAccountConfig":
            data = [CONFIG]
        elif method == "privateGetAccountPositions":
            data = positions
        elif method == "privateGetTradingBotGridOrdersAlgoPending":
            data = grids
        elif method == "privateGetTradeOrdersPending":
            data = orders
        elif method == "privateGetTradeOrdersAlgoPending":
            data = [stop] if stop and params["ordType"] == "conditional,oco" else []
        else:
            raise AssertionError(method)
        return {"code": "0", "data": list(data)}

    executor = SimpleNamespace(
        exchange_id="okx",
        market_type="futures_usdtm",
        sandbox=False,
        _call_exchange_method=AsyncMock(side_effect=rpc),
        _exchange=SimpleNamespace(
            load_markets=AsyncMock(return_value={"BTC/USDT:USDT": MARKET})
        ),
        format_client_order_id=lambda ref: "broker" + ref.replace("-", ""),
    )
    return OkxMainnetEvidence(executor)


@pytest.mark.asyncio
async def test_okx_accepts_only_exact_checkpoint_with_reduce_only_stop():
    evidence = mocked_okx(positions=[POSITION], stop=STOP)
    await evidence.verify_checkpoint(SNAPSHOT)
    calls = evidence.executor._call_exchange_method.await_args_list
    assert sum(call.args[0] == ["privateGetAccountPositions"] for call in calls) == 2
    assert all(
        any(call.args[1].get("ordType") == kind for call in calls)
        for kind in evidence._algo_types
    )
    wrong = mocked_okx(positions=[POSITION], stop={**STOP, "reduceOnly": "false"})
    with pytest.raises(TradingWriteBlocked, match="algorithmic order"):
        await wrong.verify_checkpoint(SNAPSHOT)


@pytest.mark.asyncio
async def test_okx_uses_subaccount_identity_and_requires_net_mode():
    evidence = mocked_okx()
    baseline = await evidence.account_scope()
    evidence.executor._call_exchange_method.side_effect = None
    evidence.executor._call_exchange_method.return_value = {
        "code": "0",
        "data": [{**CONFIG, "uid": "100002"}],
    }
    assert baseline != await evidence.account_scope()
    evidence.executor._call_exchange_method.return_value["data"][0]["posMode"] = (
        "long_short_mode"
    )
    with pytest.raises(TradingWriteBlocked, match="net mode"):
        await evidence.account_scope()


@pytest.mark.asyncio
async def test_okx_cancellation_needs_terminal_algo_evidence_and_exact_reference():
    evidence = mocked_okx()
    item = SimpleNamespace(
        symbol="BTCUSDT",
        is_algo=True,
        exchange_order_ref=None,
        client_order_ref="x-stop",
    )
    rpc = evidence.executor._call_exchange_method
    row = {
        "instId": INSTRUMENT,
        "algoId": "100",
        "algoClOrdId": "brokerxstop",
        "state": "live",
    }
    rpc.side_effect = None
    rpc.return_value = {"code": "0", "data": [row]}
    assert not await evidence.cancel_is_terminal(item)
    assert rpc.await_args.args == (
        ["privateGetTradeOrderAlgo"],
        {"algoClOrdId": "brokerxstop"},
    )
    row["state"] = "canceled"
    assert await evidence.cancel_is_terminal(item)
    row["instId"] = "ETH-USDT-SWAP"
    with pytest.raises(TradingWriteBlocked, match="mismatched"):
        await evidence.cancel_is_terminal(item)


@pytest.mark.asyncio
async def test_okx_repeating_page_and_unsupported_open_position_are_not_flat():
    evidence = mocked_okx(orders=[{"ordId": str(i)} for i in range(100, 0, -1)])
    with pytest.raises(TradingWriteBlocked, match="pagination"):
        await evidence.is_flat()
    assert evidence.executor._call_exchange_method.await_args.args[1]["after"] == "1"
    evidence = mocked_okx(positions=[{**POSITION, "instId": "BTC-USD-SWAP"}])
    with pytest.raises(TradingWriteBlocked, match="Unsupported instrument"):
        await evidence.is_flat()
    evidence = mocked_okx(grids=[{"algoId": "90"}])
    with pytest.raises(TradingWriteBlocked, match="grid is still active"):
        await evidence.is_flat()


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout", [False, True])
async def test_managed_okx_stop_uses_signed_algo_endpoint_once(monkeypatch, timeout):
    executor = object.__new__(CcxtExecutor)
    executor.exchange_id = "okx"
    executor.market_type = "futures_usdtm"
    executor.supports_positions = True
    executor.require_single_write_attempt = True
    client = okx()
    executor._exchange = client
    market = {
        **MARKET,
        "symbol": "BTC/USDT:USDT",
        "spot": False,
        "swap": True,
        "contract": True,
        "precision": {"amount": 1, "price": 0.1},
    }
    client.markets = {"BTC/USDT:USDT": market}
    client.market = MagicMock(return_value=market)
    client.load_markets = AsyncMock(return_value=client.markets)
    client.create_order = AsyncMock(
        side_effect=AssertionError("unexpected regular write")
    )
    client.privatePostTradeOrderAlgo = AsyncMock(
        side_effect=TimeoutError if timeout else None,
        return_value={"code": "0", "data": [{"algoId": "100", "sCode": "0"}]},
    )
    monkeypatch.setattr("bot_module.config.OKX_BROKER_ID", "broker", raising=False)
    result = await executor.place_order(
        "BTCUSDT",
        "SELL",
        "STOP_MARKET",
        stopPrice=180,
        quantity=0.12,
        reduceOnly="true",
        closePosition="true",
        newClientOrderId="x-stop",
    )
    if timeout:
        assert result["error"] is True
    else:
        assert result["orderId"] == "100"
        assert result["clientOrderId"] == "x-stop"
    client.create_order.assert_not_awaited()
    client.privatePostTradeOrderAlgo.assert_awaited_once()
    request = client.privatePostTradeOrderAlgo.await_args.args[0]
    assert request == {
        "instId": INSTRUMENT,
        "side": "sell",
        "ordType": "conditional",
        "sz": "12",
        "slTriggerPx": "180",
        "slOrdPx": "-1",
        "tag": "broker",
        "slTriggerPxType": "last",
        "reduceOnly": True,
        "algoClOrdId": "brokerxstop",
        "tdMode": "cross",
    }
    with pytest.raises(TradingWriteBlocked, match="risk flags"):
        OkxMainnetEvidence.validate_order("STOP_MARKET", {"stopPrice": 180})


def test_okx_requires_mainnet_acceptance_and_rejects_autoscale(monkeypatch):
    for key, value in {
        "HUB_TRADING_OWNERSHIP": "okx-mainnet",
        "HUB_TRADING_MANAGED_KEYS": "1",
        "HUB_TRADING_WORKER": "local",
        "ACTIVE_TRADING_ENVIRONMENT": "mainnet",
        "HUB_TRADING_MAINNET_GATE": "exchange-and-handoff-accepted",
        "HUB_TRADING_AUTOSCALE": "true",
    }.items():
        monkeypatch.setenv(key, value)
    with pytest.raises(ValueError, match="acceptance"):
        CanarySettings.from_env()
    monkeypatch.setenv("HUB_TRADING_AUTOSCALE", "false")
    assert CanarySettings.from_env().allows(SimpleNamespace(id=1, exchange="okx"))


def test_mixed_mainnet_selects_only_admitted_supported_venues():
    settings = CanarySettings("local", frozenset({1, 2, 3, 4, 5}), "mainnet")
    accounts = [
        SimpleNamespace(id=number, exchange=exchange)
        for number, exchange in enumerate(
            ["binance", "bybit_linear", "okx", "binance_testnet", "bitget", "binance"],
            1,
        )
    ]
    assert [settings.mode_for_key(item) for item in accounts] == [
        "binance-mainnet",
        "bybit-mainnet",
        "okx-mainnet",
        None,
        None,
        None,
    ]
