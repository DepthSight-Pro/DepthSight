from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot_module.exchanges.bitget_ownership import BitgetClassicEvidence
from bot_module.exchanges.ccxt_executor import CcxtExecutor
from bot_module.exchanges.weex_ownership import WeexMainnetEvidence
from bot_module.trading_ownership import CanarySettings, TradingWriteBlocked


def test_managed_bitget_demo_pins_classic_routing():
    clients = [
        SimpleNamespace(
            options={"uta": True},
            sign=lambda *args: {
                "url": "https://api.bitget.com/api/v2/mix/account/accounts",
                "headers": {"Paptrading": "1"},
            },
            prepare_request_headers=lambda headers: headers,
        )
        for _ in range(2)
    ]
    demo = SimpleNamespace(
        exchange_id="bitget",
        sandbox=True,
        _exchange=clients[0],
        _exchange_pro=clients[1],
    )
    CcxtExecutor.verify_managed_demo_transport(demo)
    assert all(client.options["uta"] is False for client in clients)


def executor(venue, *responses):
    transport = AsyncMock(side_effect=responses)
    return SimpleNamespace(
        exchange_id=venue,
        market_type="futures_usdtm",
        sandbox=False,
        _call_exchange_method=transport,
        format_client_order_id=lambda value: value,
    ), transport


@pytest.mark.parametrize("venue", ["bitget", "weex"])
def test_new_venues_require_explicit_admission(venue):
    key = SimpleNamespace(id=1, exchange=venue)
    assert CanarySettings("hub", frozenset({1}), "mainnet").mode_for_key(key) is None
    settings = CanarySettings(
        "hub", frozenset({1}), "mainnet", accepted_new_venues=frozenset({venue})
    )
    assert settings.mode_for_key(key) == f"{venue}-mainnet"


@pytest.mark.asyncio
async def test_bitget_uses_signed_uid_and_refuses_hedged_mode():
    def success(data):
        return {"code": "00000", "data": data}

    good = success({"posMode": "one_way_mode", "marginCoin": "USDT"})
    hedge = success({"posMode": "hedge_mode", "marginCoin": "USDT"})
    exchange, transport = executor(
        "bitget", success({"userId": "1551"}), good, good, hedge
    )
    adapter = BitgetClassicEvidence(exchange)
    assert len(await adapter.account_scope()) <= 80
    await adapter.validate_order(
        "BTCUSDT", "STOP_MARKET", {"reduceOnly": True, "stopPrice": 99}
    )
    assert exchange._bitget_is_unilateral is True
    assert transport.await_args.args[1]["symbol"] == "BTCUSDT"
    with pytest.raises(TradingWriteBlocked, match="one-way"):
        await adapter.validate_order("BTCUSDT", "MARKET", {})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sandbox", "page", "empty"),
    [
        (True, {"entrustedList": None, "endId": None}, True),
        (True, {"entrustedList": None}, False),
        (True, {"entrustedList": None, "endId": "123"}, False),
        (False, {"entrustedList": None, "endId": None}, False),
    ],
)
async def test_bitget_demo_requires_an_explicit_empty_page(sandbox, page, empty):
    exchange, _ = executor("bitget", {"code": "00000", "data": page})
    exchange.sandbox = sandbox
    adapter = BitgetClassicEvidence(exchange, sandbox=sandbox)

    if empty:
        assert await adapter._pages(adapter.pending) == []
    else:
        with pytest.raises(TradingWriteBlocked, match="Incomplete Bitget order page"):
            await adapter._pages(adapter.pending)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sandbox", "quantity", "side", "accepted"),
    [
        (True, "8", "sell", True),
        (True, "8", "buy", False),
        (True, None, "sell", False),
        (False, "8", "sell", False),
    ],
)
async def test_bitget_demo_matches_position_stop_to_the_signed_position(
    sandbox, quantity, side, accepted
):
    account = {"posMode": "one_way_mode", "marginCoin": "USDT"}
    position = {
        **account,
        "symbol": "XRPUSDT",
        "total": quantity,
        "openPriceAvg": "0.7891",
        "holdSide": "long",
    }
    stop = {
        **account,
        "symbol": "XRPUSDT",
        "orderId": "42",
        "side": side,
        "planType": "pos_loss",
        "orderType": "market",
        "size": "0",
        "triggerPrice": "0.7654",
        "executePrice": "",
    }
    empty = {"entrustedList": []}
    exchange, _ = executor(
        "bitget",
        *(
            {"code": "00000", "data": response}
            for response in (
                account,
                [position] if quantity else [],
                empty,
                empty,
                empty,
                {"entrustedList": [stop]},
            )
        ),
    )
    exchange.sandbox = sandbox
    adapter = BitgetClassicEvidence(exchange, sandbox=sandbox)
    if accepted:
        _, orders = await adapter.obligations()
        assert orders["XRPUSDT", True, "42"][:6] == (
            "SELL",
            True,
            True,
            "STOP_MARKET",
            Decimal("0"),
            Decimal("0.7654"),
        )
    else:
        with pytest.raises(TradingWriteBlocked, match="Unsupported Bitget trigger"):
            await adapter.obligations()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "terminal"),
    [
        ("canceled", True),
        ("cancelled", True),
        ("live", False),
    ],
)
async def test_bitget_cancel_accepts_the_signed_order_detail_status(status, terminal):
    exchange, _ = executor(
        "bitget",
        {
            "code": "00000",
            "data": {
                "orderId": "42",
                "symbol": "XRPUSDT",
                "state": status,
            },
        },
    )
    entry = SimpleNamespace(
        symbol="XRPUSDT",
        is_algo=False,
        client_order_ref=None,
        exchange_order_ref="42",
    )
    assert await BitgetClassicEvidence(exchange).cancel_is_terminal(entry) is terminal


@pytest.mark.asyncio
async def test_weex_confirms_stop_and_distinguishes_cancel_pending():
    account = {"canTrade": True, "dualSidePosition": False}
    position = {
        "symbol": "BTCUSDT",
        "side": "LONG",
        "size": "0.02",
        "openValue": "1800",
        "asset": "USDT",
        "separatedMode": "COMBINED",
    }
    order = {
        "symbol": "BTCUSDT",
        "algoId": 123456,
        "clientAlgoId": "test-stop",
        "side": "SELL",
        "reduceOnly": True,
        "closePosition": False,
        "orderType": "STOP_MARKET",
        "quantity": "0.02",
        "triggerPrice": "87000",
        "price": "0",
        "algoStatus": "UNTRIGGERED",
    }
    exchange, transport = executor(
        "weex",
        {"uid": 42},
        account,
        account,
        [position],
        [],
        [],
        [order],
        [order],
        [],
        {"orders": [{**order, "algoStatus": "CANCELED"}]},
    )
    adapter = WeexMainnetEvidence(exchange)
    assert len(await adapter.account_scope()) <= 80
    positions, orders = await adapter.obligations()
    assert positions == {"BTCUSDT": (Decimal("0.02"), Decimal("90000"))}
    assert orders["BTCUSDT", True, "123456"][:6] == (
        "SELL",
        True,
        False,
        "STOP_MARKET",
        Decimal("0.02"),
        Decimal("87000"),
    )
    assert (
        transport.await_args_list[4].kwargs["fallback_path"]
        == "capi/v3/trailing/openOrders"
    )
    journal = SimpleNamespace(
        symbol="BTCUSDT",
        is_algo=True,
        exchange_order_ref="123456",
        client_order_ref=None,
    )
    assert not await adapter.cancel_is_terminal(journal)
    assert await adapter.cancel_is_terminal(journal)
