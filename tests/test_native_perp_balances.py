from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot_module.exchanges.native.accounts import NativeAccounts
from bot_module.exchanges.native.catalog import (
    NativeVenueError,
    aptos_address,
    network_for,
)


async def test_decibel_balance_uses_verified_subaccount_when_overview_omits_owner():
    owner, subaccount = aptos_address("0x12"), aptos_address("0x34")
    overview = {
        "perp_equity_balance": "110",
        "cross_available_to_trade": "70",
        "cross_free_collateral": "70",
        "usdc_cross_withdrawable_balance": "60",
        "unrealized_pnl": "5",
    }
    public = SimpleNamespace(
        network=network_for("decibel_testnet"),
        get=AsyncMock(
            side_effect=[
                [
                    {
                        "primary_account_address": owner,
                        "subaccount_address": subaccount,
                        "is_active": True,
                    }
                ],
                overview,
                {**overview, "owner": aptos_address("0x99")},
            ]
        ),
    )
    accounts = NativeAccounts(public, account=subaccount, owner_wallet=owner)

    balance = (await accounts.balance())["USDC"]
    assert (balance["free"], balance["equityWithPnl"], balance["unrealized_pnl"]) == (
        "70",
        "110",
        "5",
    )
    public.get.assert_awaited_with("/api/v1/account_overviews", {"account": subaccount})
    with pytest.raises(NativeVenueError, match="authenticated wallet owner"):
        await accounts.balance()


async def test_risex_balance_reports_venue_collateral_and_checks_account():
    address = "0x" + "12" * 20
    response = {
        "account": address,
        "summary": {
            "total_account_value": "110",
            "free_collateral": "70",
            "total_unrealized_pnl": "5",
            "cross_margin_balance": "110",
        },
    }
    public = SimpleNamespace(
        network=network_for("risex_testnet"),
        get=AsyncMock(
            side_effect=[
                {"data": response},
                {"data": {**response, "account": "0x" + "34" * 20}},
            ]
        ),
    )
    accounts = NativeAccounts(public, account=address, owner_wallet=address)

    balance = (await accounts.balance())["USDC"]
    assert (balance["free"], balance["locked"], balance["equityWithPnl"]) == (
        "70",
        "35",
        "110",
    )
    public.get.assert_awaited_with("/v1/portfolio/details", {"account": address})
    with pytest.raises(NativeVenueError, match="authenticated account"):
        await accounts.balance()


async def test_dashboard_uses_binding_for_native_futures_and_does_not_count_spot(
    monkeypatch,
):
    from api import depthsight_api
    from api.routes import native_wallets

    key = SimpleNamespace(id=1, user_id=2, name="Decibel", exchange="decibel_testnet")
    fetch = AsyncMock(
        return_value={
            "USDC": {
                "free": "70",
                "locked": "40",
                "equityWithPnl": "110",
                "unrealized_pnl": "5",
            }
        }
    )
    monkeypatch.setattr(native_wallets, "read_testnet_worker_balance", fetch)
    spot = await depthsight_api.fetch_api_key_market_balance(
        key_obj=key,
        http_session=None,
        market_type=depthsight_api.MARKET_TYPE_SPOT,
    )
    futures = await depthsight_api.fetch_api_key_market_balance(
        key_obj=key,
        http_session=None,
        market_type=depthsight_api.MARKET_TYPE_FUTURES,
    )
    fetch.assert_awaited_once_with(None, key)
    assert spot.total_equity == 0
    assert (
        futures.total_equity,
        futures.available_balance,
        futures.unrealized_pnl,
    ) == (110, 70, 5)
