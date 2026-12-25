from types import SimpleNamespace

import httpx
import pytest

from scripts.aws_lab_remote import plan
from scripts.trading_testnet_probe import probe_venue


def test_remote_plan_is_offline_and_limits_cost_and_capacity():
    args = SimpleNamespace(
        account="111111111111",
        region="us-east-1",
        name="ds-lab-compute",
        run_id="a" * 32,
        subnet="subnet-abc",
        security_group="sg-abc",
        revision=1,
        rate_microusd_hour=25_000,
        cap_microusd=10_000,
    )
    assert plan(args)["estimated_microusd"] == 2084
    assert plan(args)["max_tasks"] == 1
    args.cap_microusd = 2000
    with pytest.raises(ValueError, match="estimate must fit"):
        plan(args)
    args.name = "production"
    with pytest.raises(ValueError, match="dedicated sandbox"):
        plan(args)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "venue", ("bitget-demo", "weex-simulation", "hyperliquid-testnet")
)
async def test_venue_probe_sends_only_designated_read_requests(venue, monkeypatch):
    address = "0x" + "1" * 40
    monkeypatch.setenv("TESTNET_HYPERLIQUID_WALLET", address)
    monkeypatch.setenv("TESTNET_HYPERLIQUID_AGENT_KEY", "01" * 32)
    for name in ("BITGET", "WEEX"):
        for field in ("API_KEY", "API_SECRET", "PASSPHRASE"):
            monkeypatch.setenv(f"TESTNET_{name}_{field}", "synthetic")
    sent = []

    def reply(request):
        sent.append(request)
        if venue == "bitget-demo":
            assert request.url.host == "api.bitget.com" and request.method == "GET"
            assert (
                request.headers["paptrading"] == "1" and request.headers["ACCESS-SIGN"]
            )
            return httpx.Response(
                200,
                json={
                    "code": "00000",
                    "data": {"uid": "111", "userId": "111", "holdMode": "one_way_mode"},
                },
            )
        if venue == "weex-simulation":
            assert request.url.host == "api-sim.weex.com" and request.method == "GET"
            assert request.headers["ACCESS-SIGN"]
            payload = (
                {"dualSidePosition": False}
                if request.url.path.endswith("accountConfig")
                else []
            )
            return httpx.Response(200, json=payload)
        assert (
            request.url.host == "api.hyperliquid-testnet.xyz"
            and request.url.path == "/info"
        )
        assert b"userRole" in request.content
        return httpx.Response(200, json={"role": "agent", "data": {"user": address}})

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: client(transport=httpx.MockTransport(reply), **kw),
    )
    result = await probe_venue(venue)
    assert sent and result["exchange"] == venue
    assert "synthetic" not in str(result)
