import asyncio
from time import time_ns
from unittest import TestCase
from unittest.mock import AsyncMock

import pytest

from bot_module.exchanges.native.mark_bus import MarkBus, bus_for


class NativeMarkBusTests(TestCase):
    def test_network_streams_use_different_buses(self):
        self.assertIs(bus_for("risex_testnet"), bus_for("risex_testnet"))
        self.assertIsNot(bus_for("risex"), bus_for("risex_testnet"))
        self.assertIsNot(bus_for("risex"), bus_for("decibel"))

    def test_coalescing_does_not_cross_symbols_or_overwrite_fresher_marks(self):
        bus = MarkBus("risex")
        a, b = asyncio.Queue(maxsize=1), asyncio.Queue(maxsize=1)
        bus._listeners = {a: {"ETHUSDT"}, b: {"APTUSDT"}}
        now = time_ns() // 1_000_000
        bus.publish(
            [
                {"symbol": "ETHUSDT", "price": "9.5", "timestamp": now},
                {"symbol": "APTUSDT", "price": "1.2", "timestamp": now - 180_000},
            ]
        )
        bus.publish([{"symbol": "ETHUSDT", "price": "1", "timestamp": now - 2000}])
        self.assertEqual(a.get_nowait()["ETHUSDT"]["price"], "9.5")
        self.assertTrue(b.empty())


@pytest.mark.asyncio
async def test_native_mark_stream_releases_auth_session_before_streaming(monkeypatch):
    from api.routes.diagnostics import proxy_native_perp_marks

    db = AsyncMock()
    bus = MarkBus("decibel_testnet")

    async def listen(symbols):
        db.close.assert_awaited_once()
        assert symbols == {"BTCUSDT"}
        yield {"BTCUSDT": {"price": "44500"}}

    monkeypatch.setattr(bus, "listen", listen)
    monkeypatch.setattr("bot_module.exchanges.native.mark_bus.bus_for", lambda _: bus)
    response = await proxy_native_perp_marks(
        "decibel_testnet", "BTCUSDT", current_user=object(), db=db
    )
    db.close.assert_awaited_once()
    assert '"price": "44500"' in await anext(response.body_iterator)
    await response.body_iterator.aclose()
