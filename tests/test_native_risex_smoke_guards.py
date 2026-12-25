"""Offline tests for the explicitly opt-in, isolated Testnet smoke gates."""

from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from eth_account import Account

from bot_module.exchanges.native.catalog import Market
from tests.native_live import risex_smoke as smoke


def env_pair():
    owner, delegate = Account.create(), Account.create()
    env = {
        "DEX_RISEX_SMOKE": "read-only-testnet",
        "DEX_RISEX_TESTNET_OWNER": owner.address,
        "DEX_RISEX_TESTNET_API_KEY": delegate.key.hex(),
        "ACTIVE_TRADING_ENVIRONMENT": "testnet",
    }
    if not env["DEX_RISEX_TESTNET_API_KEY"].startswith("0x"):
        env["DEX_RISEX_TESTNET_API_KEY"] = "0x" + env["DEX_RISEX_TESTNET_API_KEY"]
    return env, owner, delegate


def test_secret_guard_never_uses_owner_key_or_production():
    env, owner, delegate = env_pair()
    assert smoke.credentials(env)[:2] == (
        owner.address.lower(),
        delegate.address.lower(),
    )
    for replacement in (
        {"DEX_RISEX_SMOKE": ""},
        {"ACTIVE_TRADING_ENVIRONMENT": "mainnet"},
        {"HUB_NATIVE_MAINNET_TRADING": "true"},
        {"HUB_TRADING_MANAGED_KEYS": "10"},
        {"DEPTH_NATIVE_BUILDER_FEE_CREDIT_ENABLED": "true"},
        {"DEX_RISEX_TESTNET_API_KEY": "0x" + bytes(owner.key).hex()},
    ):
        with pytest.raises(smoke.Blocked):
            smoke.credentials({**env, **replacement})


def test_mutation_requires_isolated_stopped_worker_and_one_exact_binding():
    env, owner, _ = env_pair()
    args = SimpleNamespace(user_id=10, key_id=11, binding_id="1" * 32, slippage_bps=100)
    with pytest.raises(smoke.Blocked):
        smoke.mutation_settings(env, args, owner.address.lower())
    env.update(
        {
            "DEX_RISEX_SMOKE_WRITES": "isolated-verified-testnet-only",
            "DEPTH_NATIVE_TESTNET_RUNTIME": "verified-binding-only",
            "HUB_TRADING_OWNERSHIP": "native-testnet",
            "HUB_TRADING_WORKER": "native-smoke-test",
            "POSTGRES_DB": "dex_testnet_smoke",
            "DEX_RISEX_SMOKE_DB": "dex_testnet_smoke",
            "DEX_RISEX_SMOKE_ISOLATED_ACCOUNT": owner.address.lower(),
            "HUB_TRADING_NATIVE_TESTNET_KEYS": "11",
        }
    )
    assert smoke.mutation_settings(env, args, owner.address.lower()) is None
    for replacement in (
        {"POSTGRES_DB": "production"},
        {"HUB_TRADING_AUTOSCALE": "true"},
        {"HUB_NATIVE_TESTNET_TRADING": "true"},
        {"HUB_TRADING_NATIVE_TESTNET_KEYS": "11,12"},
        {"HUB_TRADING_WORKER": "hub"},
    ):
        with pytest.raises(smoke.Blocked):
            smoke.mutation_settings({**env, **replacement}, args, owner.address.lower())
    args.slippage_bps = 101
    with pytest.raises(smoke.Blocked):
        smoke.mutation_settings(env, args, owner.address.lower())


def test_minimum_size_notional_and_both_sides_inside_cap():
    m = Market(
        "1", "BTC/USDC", "BTC", D(".1"), D(".0001"), D(".0002"), "OPEN", "perpetual"
    )
    book = {"b": [["9990", ".0002"]], "a": [["10010", ".0002"]]}
    assert smoke.plan(m, D("10000"), book, D("100"), 100) == (
        D(".0002"),
        D("10100"),
        D("9900"),
    )
    with pytest.raises(smoke.Blocked, match="liquidity"):
        smoke.plan(
            m, D("10000"), {"b": [["9800", ".1"]], "a": book["a"]}, D("100"), 100
        )
    with pytest.raises(smoke.Blocked, match="liquidity"):
        smoke.plan(
            m, D("10000"), {"b": book["b"], "a": [["10010", ".0001"]]}, D("100"), 100
        )
    with pytest.raises(smoke.Blocked, match="cap"):
        smoke.plan(m, D("10000"), book, D("1"), 100)
    with pytest.raises(smoke.Blocked, match="cap"):
        smoke.plan(m, D("10000"), book, D("100"), 500)


@pytest.mark.asyncio
async def test_preflight_existing_exposure_never_runs_signed_smoke(monkeypatch, capsys):
    env, _, _ = env_pair()
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    fake_observation = ({"BTCUSDT": (D(".001"), D("10000"))}, {})
    signed = AsyncMock(side_effect=AssertionError("write attempted"))
    fake_preflight = AsyncMock(
        return_value=(fake_observation, D("100"), Mock(), D("10000"), {})
    )
    with (
        patch.object(smoke, "observations", fake_preflight),
        patch.object(smoke, "signed_smoke", signed),
    ):
        args = SimpleNamespace(
            secret_prompt=False,
            writes=False,
            use_env_proxy=False,
            symbol="BTCUSDT",
            slippage_bps=100,
        )
        assert await smoke.main(args) == 0
    signed.assert_not_awaited()
    assert "existing positions/orders" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_writes_reject_nonflat_before_importing_db_or_claiming():
    args = SimpleNamespace(slippage_bps=100)
    for obligations in (
        ({"BTCUSDT": (D("1"), D("100"))}, {}),
        ({}, {("BTCUSDT", False, "resting"): ()}),
    ):
        preflight = (obligations, D("100"), None, None, None)
        with pytest.raises(smoke.Blocked, match="Account not flat"):
            await smoke.signed_smoke(
                None, None, args, "not used", "not used", "not used", preflight
            )


@pytest.mark.asyncio
async def test_run_cycle_zero_fill_never_retries_or_places_orphan_protection(
    monkeypatch,
):
    m = Market(
        "1", "BTC/USDC", "BTC", D(".1"), D(".0001"), D(".0002"), "OPEN", "perpetual"
    )
    book = {"b": [["9990", ".0002"]], "a": [["10010", ".0002"]]}
    monkeypatch.setattr(smoke, "fresh_book", AsyncMock(return_value=book))
    public = SimpleNamespace(
        catalog=AsyncMock(return_value=SimpleNamespace(resolve=lambda _: m)),
        get_mark_price_exact=AsyncMock(return_value=D("10000")),
    )
    account = "0x" + "11" * 20
    accounts = SimpleNamespace(account=account)
    evidence = SimpleNamespace(accounts=accounts, verify_checkpoint=AsyncMock())
    executor = SimpleNamespace(
        get_account_balance=AsyncMock(return_value={"USDC": {"free": "100"}}),
        check_entry_protection=AsyncMock(),
    )

    async def place(symbol, side, kind, **kw):
        assert kw["timeInForce"] == "FOK"  # no dust exposure for min > lot
        scope = ":".join(
            (smoke.NET.venue, smoke.NET.name, str(smoke.NET.chain_id), account)
        )
        accounts.order = AsyncMock(
            return_value={
                "symbol": symbol,
                "side": "BUY",
                "status": "CANCELED",
                "orderId": "native",
                "clientOrderId": str(
                    smoke.risex_client_id(scope, kw["newClientOrderId"])
                ),
                "origQty": str(kw["quantity"]),
                "executedQty": "0",
                "reduceOnly": False,
            }
        )
        return {"orderId": "native"}

    executor.place_order = AsyncMock(side_effect=place)
    assert (
        await smoke.run_cycle(
            executor,
            evidence,
            public,
            SimpleNamespace(symbol="BTCUSDT", slippage_bps=100),
        )
        is False
    )
    executor.place_order.assert_awaited_once()
    assert evidence.verify_checkpoint.await_count >= 2
