from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot_module.exchanges.native.adapter import NativePerpAdapter
from bot_module.exchanges.native.catalog import Market, NativeVenueError, network_for
from bot_module.exchanges.native.runtime import prepare_native_worker

MAINNET = {
    "HUB_NATIVE_MAINNET_TRADING": "true",
    "HUB_TRADING_MAINNET_GATE": "exchange-and-handoff-accepted",
    "ACTIVE_TRADING_ENVIRONMENT": "mainnet",
    "DECIBEL_GEOMI_MAINNET_API_KEY": "mock-mainnet",
    "DEPTH_NATIVE_TESTNET_MAX_SLIPPAGE_BPS": "500",
    "DEPTH_NATIVE_TESTNET_ENTRY_MAX_SLIPPAGE_FRACTION_OF_TP": "0",
    "DEPTH_NATIVE_BUILDER_FEE_CREDIT_ENABLED": "1",
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "venue,side,price",
    [
        ("risex", "BUY", "100.5"),
        ("decibel", "SELL", "99.5"),
    ],
)
async def test_mainnet_preparation_and_market_order_use_own_cap(venue, side, price):
    net = network_for(venue)
    length = 40 if venue == "risex" else 64
    account, delegate = ("0x" + c * length for c in "ab")
    owner = account if venue == "risex" else "0x" + "c" * length
    recipient = "0x" + "d" * length
    prefix = f"DEPTH_{venue.upper()}_MAINNET_BUILDER_"
    env = {**MAINNET, prefix + "RECIPIENT": recipient, prefix + "MAX_UNITS": "500"}
    if venue == "risex":
        env.update({prefix + "ID": "146", prefix + "SLUG": "fixture"})
    binding = {
        "venue": venue,
        "network": "mainnet",
        "chain_id": net.chain_id,
        "user_id": 1,
        "runtime_key_id": 2,
        "expires_at": 200,
        "fee_units": 100,
        "builder": recipient,
        "sealed_key": "fixture",
        "account": account,
        "owner": owner,
        "delegate": delegate,
    }
    market = Market(
        "10",
        "BTC/USDC",
        "BTC",
        Decimal("0.1"),
        Decimal("0.0001"),
        Decimal("0.0001"),
        "OPEN",
        "perp",
    )
    pub = SimpleNamespace(
        network=net,
        sandbox=False,
        exchange_id=venue,
        catalog=AsyncMock(return_value=SimpleNamespace(resolve=lambda s: market)),
        get_mark_price_exact=AsyncMock(return_value=Decimal("100")),
        get_risex_testnet_execution_price=AsyncMock(
            side_effect=AssertionError("Testnet book used")
        ),
    )
    gateway = SimpleNamespace(place=AsyncMock(return_value={"status": "CANCELED"}))
    verifier = AsyncMock(return_value=True)
    gateway_factory = Mock(return_value=gateway)
    adapter, _ = await prepare_native_worker(
        binding,
        exchange=venue,
        user_id=1,
        key_id=2,
        session=None,
        decrypt=lambda _: "fake-delegate",
        verify_current=verifier,
        clock=lambda: 100,
        env=env,
        public_factory=lambda *a, **kw: pub,
        protocol_factory=lambda *a, **kw: SimpleNamespace(
            verify_delegation=AsyncMock()
        ),
        rise_gateway=gateway_factory,
        decibel_gateway=gateway_factory,
        operator_budget_reader=AsyncMock() if venue == "risex" else None,
    )
    assert gateway_factory.call_args.kwargs["builder_fee_bps"] == "1.00"
    assert (
        gateway_factory.call_args.kwargs[
            "builder_recipient" if venue == "risex" else "builder_subaccount"
        ]
        == recipient
    )
    assert adapter.testnet_entry_tp_guard_fraction is None
    await adapter.place_order(
        "BTCUSDT", side, "MARKET", quantity="0.0001", newClientOrderId="offline-test"
    )
    intent = gateway.place.await_args.args[0]
    assert intent.tif == "IOC" and intent.price_bound == Decimal(price)
    pub.get_risex_testnet_execution_price.assert_not_awaited()


@pytest.mark.parametrize(
    "venue,sandbox,cap",
    [
        ("risex", False, 101),
        ("decibel", False, 500),
        ("decibel", True, 50),
        ("decibel_testnet", False, 50),
        ("risex_testnet", True, 501),
    ],
)
def test_native_adapter_rejects_cross_network_and_out_of_range_caps(
    venue, sandbox, cap
):
    net = network_for(venue)
    accounts = SimpleNamespace(
        network=net,
        public=SimpleNamespace(
            network=net,
            sandbox=sandbox,
            exchange_id=net.venue,
        ),
    )
    with pytest.raises(NativeVenueError):
        NativePerpAdapter(accounts, market_price_cap_bps=cap)


def test_testnet_cap_and_entry_override_remain_separate():
    net = network_for("decibel_testnet")
    accounts = SimpleNamespace(
        network=net,
        public=SimpleNamespace(
            network=net,
            sandbox=True,
            exchange_id=net.venue,
        ),
    )
    adapter = NativePerpAdapter(
        accounts, market_price_cap_bps=500, testnet_entry_tp_guard_fraction="0"
    )
    assert adapter._market_cap == 500 and adapter.testnet_entry_tp_guard_fraction == 0
