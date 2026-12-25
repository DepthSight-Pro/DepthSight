"""The Mainnet connection may verify an external owner grant, never sign it."""

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from api import native_wallet_operator as op
from bot_module.exchanges.native.catalog import NativeVenueError, network_for
from bot_module.exchanges.native.protection import RiseOperatorBudget

MAINNET = network_for("risex")
OWNER, DELEGATE, OPERATOR = ("0x" + x * 40 for x in ("1", "2", "3"))
BINDING = "a" * 32
NOW = 1798163000


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case,ready",
    [
        ("fresh", "ready"),
        ("absent", "absent_or_expired"),
        ("spent", "spent"),
        ("expiring", "expires_soon"),
        ("not-final", "pending_finality_or_unverified"),
    ],
)
async def test_mainnet_operator_read_never_signs_or_switches_network(
    monkeypatch, case, ready
):
    store = SimpleNamespace(
        verified_row=AsyncMock(
            return_value={
                "account": OWNER,
                "owner": OWNER,
                "delegate": DELEGATE,
            }
        )
    )
    session = SimpleNamespace(post=AsyncMock(), put=AsyncMock(), send=AsyncMock())
    expiry = 0 if case == "absent" else NOW + (120 if case == "expiring" else 60 * 60)
    remaining = Decimal(0 if case in {"absent", "spent"} else "250")
    observation = RiseOperatorBudget(MAINNET, OWNER, OPERATOR, remaining, NOW, expiry)
    reader = SimpleNamespace(
        read_latest=AsyncMock(return_value=observation),
        read_existing=AsyncMock(return_value=observation),
    )
    if case == "not-final":
        reader.read_existing.side_effect = NativeVenueError("Not yet finalized")
    monkeypatch.setattr(op, "risex_mainnet_operator_reader", lambda *a, **kw: reader)
    result = await op.mainnet_operator_status(
        store, session, uid=12, binding_id=BINDING, clock=lambda: NOW
    )
    store.verified_row.assert_awaited_once_with(12, BINDING, MAINNET, NOW)
    scope = reader.read_latest.await_args.args[0]
    assert (scope.network, scope.account, scope.delegate, scope.owner_wallet) == (
        MAINNET,
        OWNER,
        DELEGATE,
        OWNER,
    )
    assert result["chain_id"] == 4153 and result["operator"] == OPERATOR
    assert result["readiness"] == ready and result["ready"] is (ready == "ready")
    assert result["live_trading"] is False and "signature" not in result
    assert "revocation_preview" not in result
    session.post.assert_not_awaited()
    session.put.assert_not_awaited()
    session.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_mainnet_operator_read_refuses_foreign_or_testnet_binding(monkeypatch):
    store = SimpleNamespace(verified_row=AsyncMock(return_value=None))
    reader = AsyncMock()
    monkeypatch.setattr(op, "risex_mainnet_operator_reader", reader)
    with pytest.raises(NativeVenueError, match="Mainnet wallet binding not found"):
        await op.mainnet_operator_status(
            store, None, uid=73, binding_id=BINDING, clock=lambda: NOW
        )
    store.verified_row.assert_awaited_once_with(73, BINDING, MAINNET, NOW)
    reader.assert_not_called()
