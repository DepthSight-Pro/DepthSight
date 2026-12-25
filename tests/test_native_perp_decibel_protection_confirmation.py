from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot_module.exchanges.native.catalog import NativeVenueError, parse_decibel_catalog
from bot_module.exchanges.native.decibel_deployments import decibel_package
from bot_module.exchanges.native.decibel_gateway import DecibelGateway
from bot_module.exchanges.native.decibel_onchain import (
    TESTNET,
    protection_view_rows,
    prove_indexed_book_order,
)
from bot_module.exchanges.native.execution import Intent
from bot_module.exchanges.native.protection import ProtectiveIntent


@pytest.fixture
def market():
    return parse_decibel_catalog(
        [
            {
                "asset_type": "perp",
                "market_addr": "0xa2",
                "market_name": "BTC/USD",
                "px_decimals": 6,
                "sz_decimals": 9,
                "tick_size": 1000,
                "lot_size": 1000,
                "min_size": 1000,
                "mode": "Open",
            }
        ]
    ).resolve("BTCUSDT")


def test_cancel_receipt_proves_subaccount_and_unfilled_quantity_despite_book_parent(
    market,
):
    row = {
        "transaction_version": 200,
        "status": "Cancelled",
        "order_id": "42",
        "parent": "0xc3",
        "client_order_id": "x-ptp-test",
        "is_buy": False,
    }
    data = {
        "user": "0xb4",
        "market": market.native_id,
        "client_order_id": {"vec": [row["client_order_id"]]},
        "order_id": "42",
        "parent": "0xc3",
        "status": {"__variant__": "CANCELLED"},
        "is_bid": False,
        "orig_size": "29840000",
        "size_delta": "29840000",
    }
    tx = {
        "success": True,
        "version": "200",
        "events": [
            {
                "type": decibel_package(TESTNET) + "::market_types::OrderEvent",
                "data": data,
            }
        ],
    }
    assert prove_indexed_book_order(tx, row, market, "0xb4") == Decimal("0.02984")
    with pytest.raises(NativeVenueError, match="verified subaccount"):
        prove_indexed_book_order(tx, row, market, "0xb5")
    with pytest.raises(NativeVenueError, match="verified subaccount"):
        prove_indexed_book_order(tx, {**row, "parent": "0xc4"}, market, "0xb4")


@pytest.mark.asyncio
async def test_gtc_waits_for_index_without_resubmitting(market, monkeypatch):
    gateway = object.__new__(DecibelGateway)
    gateway.scope = SimpleNamespace(network=TESTNET)
    report = {"orderId": "42", "executedQty": "0"}
    gateway.accounts = SimpleNamespace(
        order=AsyncMock(side_effect=[None, None, report])
    )
    gateway._submit_transaction_once = AsyncMock()
    monkeypatch.setattr(
        "bot_module.exchanges.native.decibel_gateway.asyncio.sleep", AsyncMock()
    )
    intent = Intent(
        market, "x-ptp-test", False, Decimal("0.02984"), Decimal("44798"), "GTC", True
    )
    assert await gateway._verified_order(intent, "42") == report
    assert gateway.accounts.order.await_count == 3
    gateway._submit_transaction_once.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancel_read_waits_for_terminal_index_instead_of_returning_open(
    monkeypatch,
):
    gateway = object.__new__(DecibelGateway)
    gateway.scope = SimpleNamespace(network=TESTNET)
    report = {"orderId": "42", "status": "CANCELED"}
    gateway.accounts = SimpleNamespace(
        order=AsyncMock(side_effect=[{"status": "NEW"}, report])
    )
    monkeypatch.setattr(
        "bot_module.exchanges.native.decibel_gateway.asyncio.sleep", AsyncMock()
    )
    assert await gateway._read_book_order("BTCUSDT", "42", terminal=True) == report
    assert gateway.accounts.order.await_count == 2


def test_decibel_ladder_checkpoint_uses_venue_lot_instead_of_requested_fraction():
    from bot_module.controller import _acknowledged_ladder_terms
    from bot_module.trading_ownership import checkpoint_matches

    symbol = "BTCUSDT"
    requested_qty, requested_price = 0.038792, 44403.0
    orders = {
        (symbol, False, "42"): (
            "BUY",
            False,
            False,
            "LIMIT",
            Decimal("0.03879"),
            Decimal(0),
            Decimal("44403"),
            Decimal(0),
        ),
        (symbol, True, "43"): (
            "SELL",
            True,
            False,
            "STOP_MARKET",
            Decimal("0.02984"),
            Decimal("43912"),
            Decimal(0),
            Decimal(0),
        ),
    }
    position = {
        "symbol": symbol,
        "mode": "live",
        "market_type": "futures_usdtm",
        "status": "OPEN",
        "direction": "LONG",
        "remaining_quantity": 0.02984,
        "entry_price": 44582,
        "current_sl_order_id": "43",
        "current_sl_price": 43912,
        "is_sl_algo_order": True,
        "dca_orders": [
            {
                "status": "NEW",
                "order_id": "42",
                "quantity": requested_qty,
                "target_price": requested_price,
            }
        ],
    }
    snapshot = {"active_positions": {symbol: position}}
    positions = {symbol: (Decimal("0.02984"), Decimal("44582"))}
    assert not checkpoint_matches(snapshot, positions, orders)
    venue = {"origQty": "0.03879", "price": "44403"}
    qty, price = _acknowledged_ladder_terms(
        SimpleNamespace(exchange_id="decibel"), venue, requested_qty, requested_price
    )
    position["dca_orders"][0].update(quantity=qty, target_price=price)
    assert checkpoint_matches(snapshot, positions, orders)
    assert _acknowledged_ladder_terms(
        SimpleNamespace(exchange_id="binance"), venue, requested_qty, requested_price
    ) == (requested_qty, requested_price)


@pytest.mark.asyncio
async def test_stop_confirmation_diff_uses_independent_position_view_and_keeps_old_stop(
    market,
):
    def stop(order_id, price):
        return {
            "__variant__": "V1",
            "account": "0xb4",
            "order_id": {"order_id": order_id},
            "size": {"vec": ["29840000"]},
            "limit_price": {"vec": []},
            "trigger_price": price,
        }

    def snapshot(version, stops):
        return list(
            protection_view_rows(
                "0xb4",
                market,
                {"is_long": True, "size": "29840000"},
                version,
                stops,
                [],
                {"vec": []},
                {"vec": []},
            )
        )

    old, new = stop("40", "43800000000"), stop("42", "44003000000")
    gateway = object.__new__(DecibelGateway)
    gateway.scope = SimpleNamespace(network=TESTNET)
    gateway.package = decibel_package(TESTNET)
    gateway.journal = AsyncMock()
    gateway._builder = None
    gateway._prepare_gas_submission = AsyncMock(return_value=object())
    gateway._submit_transaction_once = AsyncMock(
        return_value={"version": "200", "hash": "0x1"}
    )
    gateway.accounts = SimpleNamespace(
        account="0xb4",
        public=SimpleNamespace(
            get_mark_price_exact=AsyncMock(return_value=Decimal("44673"))
        ),
        positions=AsyncMock(
            return_value=[
                {
                    "symbol": market.symbol,
                    "positionAmt": "0.02984",
                    "positionSide": "BOTH",
                }
            ]
        ),
        decibel_protection_snapshot=AsyncMock(
            side_effect=lambda symbol, version=None: snapshot(
                version or 201, [old] if version == 199 else [old, new]
            )
        ),
        conditional_orders=AsyncMock(
            side_effect=AssertionError("Should not use the lagging order index")
        ),
    )
    intent = ProtectiveIntent(
        market, "x-sl-test", False, Decimal("0.02984"), Decimal("44003"), True
    )
    report = await gateway._place_protective(intent, SimpleNamespace(submitted_units=0))
    assert report["orderId"] == report["algoId"] == "42"
    assert report["clientOrderId"] == "x-sl-test"
    gateway._submit_transaction_once.assert_awaited_once()
    gateway.journal.record_confirmation.assert_awaited_once()
