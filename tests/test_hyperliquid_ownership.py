from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot_module.exchanges.ccxt_executor import CcxtExecutor
from bot_module.exchanges.hyperliquid_ownership import HyperliquidMainnetEvidence
from bot_module.trading_ownership import (
    CanarySettings,
    TradingWriteBlocked,
    scale_in_order_id,
)


def make_adapter(*responses):
    transport = AsyncMock(side_effect=responses)
    executor = SimpleNamespace(
        exchange_id="hyperliquid",
        market_type="futures_usdtm",
        sandbox=False,
        _exchange=SimpleNamespace(walletAddress="0x" + "ab" * 20),
        _call_exchange_method=transport,
        _to_legacy_symbol=CcxtExecutor._to_legacy_symbol,
    )
    executor.format_client_order_id = lambda value: CcxtExecutor.format_client_order_id(
        executor, value
    )
    return HyperliquidMainnetEvidence(executor), transport


def test_hyperliquid_explicitly_admitted_per_exchange():
    key = SimpleNamespace(id=3, exchange="hyperliquid")
    assert CanarySettings("hub", frozenset({3}), "mainnet").mode_for_key(key) is None
    settings = CanarySettings(
        "hub", frozenset({3}), "mainnet", accepted_new_venues=frozenset({"hyperliquid"})
    )
    assert settings.mode_for_key(key) == "hyperliquid-mainnet"
    demo_key = SimpleNamespace(id=3, exchange="hyperliquid_testnet")
    demo = CanarySettings("hub", frozenset({3}), "cex-testnet")
    assert demo.mode_for_key(demo_key) == "hyperliquid-testnet"
    assert demo.mode_for_key(key) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["complete", "missing-dex", "foreign-order", "missing-order"]
)
async def test_hyperliquid_testnet_requires_complete_snapshot(case):
    dexes = [None, *({"name": f"dex{i}"} for i in range(70))]
    adapter, _ = make_adapter(dexes, [])
    adapter.executor.sandbox = True
    adapter = HyperliquidMainnetEvidence(adapter.executor, sandbox=True)
    reports = [
        ("", {"assetPositions": []}),
        *((d["name"], {"assetPositions": []}) for d in dexes[1:]),
    ]
    if case == "missing-dex":
        reports.pop()
    orders = []
    if case in {"foreign-order", "missing-order"}:
        orders.append(
            {"oid": 42, "coin": "dex1:BTC" if case == "foreign-order" else "BTC"}
        )
    adapter._testnet_snapshot = AsyncMock(
        return_value=(reports, {"dex": "ALL_DEXS", "orders": orders})
    )
    if case == "complete":
        assert await adapter.obligations() == ({}, {})
    else:
        with pytest.raises(TradingWriteBlocked):
            await adapter.obligations()


def test_hyperliquid_client_id_is_formatted_once():
    adapter, _ = make_adapter()
    order_id = adapter.executor.format_client_order_id("x-entry-synthetic")
    assert len(order_id) == 34 and order_id[:2] == "0x"
    assert adapter.executor.format_client_order_id(order_id) == order_id
    assert adapter.executor.format_client_order_id("0x" + "z" * 32) != "0x" + "z" * 32


@pytest.mark.asyncio
async def test_hyperliquid_validates_native_ticker_from_numeric_ccxt_market_id():
    adapter, _ = make_adapter()
    adapter.executor._normalize_symbol = lambda symbol: "BTC/USDC:USDC"
    client = adapter.executor._exchange
    client.load_markets = AsyncMock()
    market = {"id": "3", "swap": True, "settle": "USDC", "info": {"name": "BTC"}}
    client.market = lambda symbol: market
    await adapter.validate_order("BTCUSDT", "MARKET", {})
    market["info"]["name"] = "other:BTC"
    with pytest.raises(TradingWriteBlocked, match="native Hyperliquid"):
        await adapter.validate_order("BTCUSDT", "MARKET", {})


@pytest.mark.asyncio
async def test_hyperliquid_checkpoint_verifies_limit_tp_at_wire_precision():
    adapter, _ = make_adapter()
    adapter.executor._normalize_symbol = lambda _: "BTC/USDC:USDC"
    adapter.executor._exchange.load_markets = AsyncMock()
    adapter.executor._exchange.price_to_precision = Mock(return_value="42433")
    amount = Decimal("0.0003")
    stop = (
        "BUY",
        True,
        False,
        "STOP_MARKET",
        amount,
        Decimal("47353"),
        Decimal(0),
        Decimal(0),
    )
    limit = (
        "BUY",
        True,
        False,
        "LIMIT",
        amount,
        Decimal(0),
        Decimal("42433"),
        Decimal(0),
    )
    positions = {"BTCUSDT": (-amount, Decimal("45507"))}
    orders = {("BTCUSDT", True, "41"): stop, ("BTCUSDT", False, "42"): limit}
    adapter.obligations = AsyncMock(return_value=(positions, orders))
    tp = {
        "order_id": "42",
        "quantity": "0.0003",
        "target_price": 42433.2,
        "status": "PENDING",
    }
    state = {
        "active_positions": {
            "BTCUSDT": {
                "symbol": "BTCUSDT",
                "direction": "SHORT",
                "mode": "live",
                "market_type": "futures_usdtm",
                "status": "OPEN",
                "remaining_quantity": "0.0003",
                "entry_price": "45507",
                "current_sl_order_id": "41",
                "current_sl_price": "47353",
                "is_sl_algo_order": True,
                "partial_tp_orders": [tp],
            }
        }
    }
    await adapter.verify_checkpoint(state)
    assert tp["target_price"] == 42433.2
    adapter.executor._exchange.price_to_precision.assert_called_once_with(
        "BTC/USDC:USDC", 42433.2
    )
    orders["BTCUSDT", False, "42"] = (*limit[:6], Decimal("42432"), limit[7])
    with pytest.raises(TradingWriteBlocked, match="differ"):
        await adapter.verify_checkpoint(state)


@pytest.mark.asyncio
async def test_hyperliquid_proves_agent_account_and_persists_scope():
    reply = {"role": "agent", "data": {"user": "0x" + "ab" * 20}}
    adapter, transport = make_adapter(reply, reply, {"role": "missing"})
    adapter.executor._exchange.privateKey = "0x" + "11" * 32
    scope = await adapter.account_scope()
    adapter.executor._exchange.privateKey = "0x" + "22" * 32
    assert await adapter.account_scope() == scope
    assert 0 < len(scope) <= 80
    assert transport.await_args_list[0] != transport.await_args_list[1]
    with pytest.raises(TradingWriteBlocked, match="agent does not belong"):
        await adapter.account_scope()


@pytest.mark.asyncio
async def test_hyperliquid_reconciles_exact_journal_reference():
    order = {"coin": "BTC", "isTrigger": True, "oid": 9181}
    observation = {"status": "order", "order": {"order": order, "status": "open"}}
    adapter, transport = make_adapter(
        observation, {"status": "unknownOid"}, observation
    )
    client_id = "x-stop-synthetic"
    order["cloid"] = adapter.executor.format_client_order_id(client_id)
    assert await adapter.has_order("BTCUSDT", order["cloid"], True)
    assert transport.await_args.args[1]["oid"] == order["cloid"]
    item = SimpleNamespace(symbol="BTCUSDT", is_algo=True, exchange_order_ref="9181")
    assert not await adapter.cancel_is_terminal(item)
    observation["order"]["status"] = "canceled"
    assert await adapter.cancel_is_terminal(item)
    assert transport.await_args.args[1]["oid"] == 9181


@pytest.mark.asyncio
async def test_hyperliquid_reads_position_protective_stop_and_other_dexes():
    native = {
        "assetPositions": [
            {
                "type": "oneWay",
                "position": {
                    "coin": "BTC",
                    "szi": "0.01",
                    "entryPx": "90000",
                },
            }
        ]
    }
    stop = {
        "coin": "BTC",
        "side": "A",
        "oid": 9181,
        "isTrigger": True,
        "reduceOnly": True,
        "isPositionTpsl": False,
        "orderType": "Stop Market",
        "origSz": "0.01",
        "sz": "0.01",
        "triggerPx": "87000",
        "limitPx": "82650",
    }
    adapter, _ = make_adapter(
        [None, {"name": "other"}], native, [stop], {"assetPositions": []}, []
    )
    positions, orders = await adapter.obligations()
    assert positions == {"BTCUSDT": (Decimal("0.01"), Decimal("90000"))}
    assert orders["BTCUSDT", True, "9181"][:6] == (
        "SELL",
        True,
        False,
        "STOP_MARKET",
        Decimal("0.01"),
        Decimal("87000"),
    )
    adapter, _ = make_adapter([None, {"name": "other"}], native, [], native, [])
    with pytest.raises(TradingWriteBlocked, match="another Hyperliquid DEX"):
        await adapter.obligations()


def test_managed_scale_in_replay_preserves_operation_identity():
    timestamp = datetime(2026, 12, 5, 1, tzinfo=timezone.utc)
    signal = {"timestamp_dt": timestamp, "timeframe": "1m"}
    replay = {
        **signal,
        "timestamp_dt": timestamp.astimezone(timezone(timedelta(hours=2))),
    }
    assert scale_in_order_id("entry-1", signal) == scale_in_order_id("entry-1", replay)
    assert scale_in_order_id("entry-2", signal) != scale_in_order_id("entry-1", signal)
    with pytest.raises(TradingWriteBlocked, match="stable signal ID"):
        scale_in_order_id("entry-1", {"trading_webhook": True})
