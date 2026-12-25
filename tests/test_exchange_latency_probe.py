import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts import exchange_latency_probe as probe


def test_hyperliquid_rest_probe_is_a_fixed_public_query(monkeypatch):
    run = Mock(
        return_value=SimpleNamespace(
            returncode=0,
            stdout='{"BTC":"95000"}\n200 192.0.2.10 0.01 0.03 0.06 0.08 0.1',
        )
    )
    monkeypatch.setattr(probe.subprocess, "run", run)
    url, field, *_ = probe.EXCHANGES["hyperliquid"]
    sample = probe.rest_sample("hyperliquid", url, field)
    command = run.call_args.args[0]
    assert command[:4] == ["curl", "-q", "--noproxy", "*"]
    assert command[-2:] == ['{"type":"allMids"}', "https://api.hyperliquid.xyz/info"]
    assert sample["tcp_ms"] == pytest.approx(20)
    assert sample["tls_ms"] == pytest.approx(30)
    assert probe.summarize([sample])["timings"]["total_ms"] == {"p50": 100, "p95": 100}


@pytest.mark.asyncio
async def test_websocket_probe_distinguishes_subscription_ack_and_trade():
    from websockets.asyncio.server import serve

    async def market_data(ws):
        assert json.loads(await ws.recv()) == {"op": "subscribe"}
        await ws.send(json.dumps({"op": "subscribe", "success": True}))
        await ws.send(json.dumps({"topic": "trades", "data": [{"price": "1"}]}))
        await ws.wait_closed()

    async with serve(market_data, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        result = await probe.websocket_sample(
            f"ws://127.0.0.1:{port}", {"op": "subscribe"}, "topic", "trades"
        )
    assert result["remote_ip"] == "127.0.0.1"
    assert result["handshake_ms"] >= 0
    assert result["first_trade_ms"] >= 0
    assert result["ping_ms"] >= 0
