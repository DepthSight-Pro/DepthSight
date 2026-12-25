from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot_module.exchanges.bybit_ownership import BybitMainnetExchange
from bot_module.trading_ownership import TradingWriteBlocked


def bybit(*responses):
    method = AsyncMock(
        side_effect=[{"retCode": 0, "result": data} for data in responses]
    )
    return BybitMainnetExchange(
        SimpleNamespace(
            exchange_id="bybit",
            market_type="futures_usdtm",
            sandbox=False,
            _call_exchange_method=method,
        )
    ), method


def page(*items, cursor=""):
    return {"category": "linear", "list": list(items), "nextPageCursor": cursor}


@pytest.mark.asyncio
async def test_account_scope_uses_remote_user_id_across_api_keys():
    first, _ = bybit({"uta": 1, "userID": 10001})
    second, _ = bybit({"uta": 1, "userID": "10001"})
    assert await first.account_scope() == await second.account_scope()


@pytest.mark.asyncio
async def test_bybit_reads_all_pages_and_requires_terminal_cancellation():
    reference = SimpleNamespace(
        symbol="BTCUSDT", exchange_order_ref="target", client_order_ref=None
    )
    venue, method = bybit(
        page({"orderId": "regular", "triggerPrice": "0"}, cursor="p2"),
        page({"orderId": "stopped", "triggerPrice": "20"}),
        page({"symbol": "BTCUSDT", "orderId": "target", "orderStatus": "New"}),
    )
    assert await venue.open_order_refs() == [("regular", False), ("stopped", True)]
    assert method.await_args_list[1].args[1]["cursor"] == "p2"
    assert not await venue.cancel_is_terminal(reference)
    venue, method = bybit(
        page(),
        page(),
        page({"symbol": "BTCUSDT", "orderId": "target", "orderStatus": "Cancelled"}),
    )
    assert await venue.cancel_is_terminal(reference)
    assert method.await_args.args[1]["orderStatus"] == "Cancelled"


@pytest.mark.asyncio
async def test_bybit_repeated_cursor_and_incomplete_state_fail_closed():
    venue, _ = bybit(page(cursor="p2"), page(cursor="p2"))
    with pytest.raises(TradingWriteBlocked, match="pagination"):
        await venue.open_order_refs()
    venue, _ = bybit(
        page({"symbol": "BTCUSDT", "positionIdx": 1, "size": "1", "avgPrice": "100"})
    )
    with pytest.raises(TradingWriteBlocked, match="position"):
        await venue.verify_checkpoint(None)
