from decimal import Decimal
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from eth_account import Account

from bot_module.exchanges.native.accounts import NativeAccounts
from bot_module.exchanges.native.catalog import NativeVenueError, parse_risex_catalog
from bot_module.exchanges.native.execution import Intent, RequestScope
from bot_module.exchanges.native.public import NativePublicMarket
from bot_module.exchanges.native.risex_gateway import RiseXGateway


async def test_plain_order_does_not_require_operator_but_entry_with_stop_does(
    monkeypatch,
):
    from types import SimpleNamespace

    from bot_module.exchanges.native import risex_gateway
    from bot_module.controller import TradingController

    public = NativePublicMarket("risex_testnet")
    public.get_mark_price_exact = AsyncMock(return_value=Decimal("100"))
    owner, signer = Account.create(), Account.create()
    accounts = NativeAccounts(public, account=owner.address, owner_wallet=owner.address)
    accounts.open_orders = AsyncMock(
        return_value=[
            {"reduceOnly": False, "remainingQty": "1", "price": "99"},
            {"reduceOnly": True, "remainingQty": "2", "price": "115"},
        ]
    )
    send = AsyncMock(return_value={"orderId": "native-order"})
    monkeypatch.setattr(risex_gateway, "submit_risex_limit", send)
    gateway = RiseXGateway(
        accounts=accounts,
        scope=RequestScope(public.network, accounts.account, signer.address, True),
        delegate_key=signer.key,
        journal=AsyncMock(),
    )
    operator = "0x" + "35" * 20
    gateway._signing_context = AsyncMock(return_value=({}, "", 0, 0, operator))
    market = parse_risex_catalog(
        {
            "markets": [
                {
                    "market_id": "71",
                    "active": True,
                    "config": {
                        "name": "BTC/USDC",
                        "step_price": "0.1",
                        "step_size": "0.001",
                        "min_order_size": "0.002",
                        "unlocked": True,
                    },
                }
            ]
        }
    ).resolve("BTCUSDT")
    ordinary = Intent(market, "plain-entry", True, Decimal("2"), Decimal("101"), "IOC")
    assert (await gateway.place(ordinary))["orderId"] == "native-order"
    assert send.await_args.kwargs["intent"].quantity == Decimal("2")
    send.reset_mock()

    executor = SimpleNamespace(
        exchange_id="risex", check_entry_protection=gateway.check_entry_protection
    )
    guard = TradingController._check_risex_entry_stop
    assert await guard(executor, "BTCUSDT", 2, 101, None, no_stop=True)
    assert not await guard(executor, "BTCUSDT", 2, 101, 95, no_stop=False)
    send.assert_not_awaited()

    check_budget = AsyncMock()
    monkeypatch.setattr(gateway, "_need_trigger_budget", check_budget)
    monkeypatch.setattr(gateway, "_verify_operator_budget", AsyncMock())
    assert await guard(executor, "BTCUSDT", 2, 101, 95, no_stop=False)
    check_budget.assert_awaited_once_with(operator, Decimal("303"))
    assert not await guard(executor, "BTCUSDT", 2, 101, None, no_stop=False)
    assert await guard(
        SimpleNamespace(exchange_id="hyperliquid"), "BTCUSDT", 2, 101, 95, no_stop=False
    )


class NativeRiseXGatewayTests(IsolatedAsyncioTestCase):
    async def test_revoked_delegate_denies_http_mutations(self):
        client = NativePublicMarket("risex_testnet")
        owner = "0x" + "ac" * 20
        signer = Account.create("gateway local fixture")
        accounts = NativeAccounts(client, account=owner, owner_wallet=owner)
        client.get = AsyncMock(
            side_effect=lambda p, params=None: {
                "/v1/auth/eip712-domain": {
                    "name": "RISEx",
                    "version": "1",
                    "chain_id": client.network.chain_id,
                    "verifying_contract": "0x" + "a1" * 20,
                },
                "/v1/system/config": {
                    "addresses": {"auth": "0x" + "a1" * 20, "router": "0x" + "a2" * 20}
                },
                f"/v1/nonce-state/{owner}": {
                    "nonce_anchor": "0",
                    "current_bitmap_index": 0,
                },
                "/v1/auth/session-key-status": {"status": 3},
            }[p]
        )
        send = AsyncMock()
        scope = RequestScope(client.network, owner, signer.address, True)
        gate = RiseXGateway(
            accounts=accounts,
            scope=scope,
            delegate_key=signer.key,
            journal=AsyncMock(),
            post_once=send,
        )
        cat = parse_risex_catalog(
            {
                "markets": [
                    {
                        "market_id": "71",
                        "active": True,
                        "config": {
                            "name": "BTC/USDC",
                            "step_price": "0.1",
                            "step_size": "0.001",
                            "min_order_size": "0.002",
                            "unlocked": True,
                        },
                    }
                ]
            }
        )
        with self.assertRaises(NativeVenueError):
            await gate.place(
                Intent(
                    cat.resolve("BTCUSDT"),
                    "mock-test",
                    True,
                    Decimal("0.01"),
                    Decimal("7"),
                    "IOC",
                )
            )
        send.assert_not_awaited()
