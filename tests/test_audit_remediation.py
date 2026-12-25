from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot_module.managed_hedge import targets_position
from bot_module.trading_ownership import CanarySettings, OwnedExecutor
from enterprise_service.journal import Conflict, Journal
from infra.aws.compute import FargateProvider
from scripts.reconcile_cloud_launch import Receipt, reconcile_enterprise


async def test_quarantine_cancels_tracked_entry_and_rereads_exposure_after_racing_fill():
    stop = ("SELL", True, False, "STOP_MARKET", Decimal("1"), Decimal("90"), 0, 0)
    entry = ("BUY", False, False, "LIMIT", Decimal("1"), 0, Decimal("95"), 0)
    tracked = ("ETHUSDT", False, "dca")
    protection = ("ETHUSDT", True, "stop")
    unknown = ("ETHUSDT", False, "unknown")
    exchange = SimpleNamespace(
        obligations=AsyncMock(
            side_effect=[
                (
                    {"ETHUSDT": (Decimal("1"), Decimal("100"))},
                    {
                        tracked: entry,
                        protection: stop,
                        unknown: entry,
                    },
                ),
                (
                    {"ETHUSDT": (Decimal("1.5"), Decimal("97"))},
                    {
                        protection: stop,
                        unknown: entry,
                    },
                ),
            ]
        )
    )
    owner = SimpleNamespace(reconcile_pending=AsyncMock())
    executor = OwnedExecutor(Mock(), owner, exchange)
    executor._cancel_order = AsyncMock()
    result = await executor.contain_quarantine({tracked, protection})
    executor._cancel_order.assert_awaited_once_with(
        "ETHUSDT",
        "dca",
        None,
        False,
        confirmed_entry=True,
    )
    assert result[0]["ETHUSDT"][0] > result[1][protection][4]
    assert unknown in result[1]


@pytest.mark.parametrize("exchange", ["binance", "kucoin", "gateio", "bingx"])
async def test_mainnet_runner_routes_non_managed_accounts_without_opening_ec2_ordinary_path(
    exchange,
):
    from bot_runner import _key_execution_route

    user = SimpleNamespace(id=1)
    key = SimpleNamespace(id=2, exchange=exchange)
    hub = CanarySettings("hub", frozenset({3}), "mainnet")
    vm = CanarySettings("i-12345678", frozenset({3}), "mainnet")
    db = SimpleNamespace(get=AsyncMock(return_value=None))
    assert await _key_execution_route(hub, user, key, db, None) == "ordinary"
    assert await _key_execution_route(vm, user, key, db, None) is None
    db.get.return_value = object()
    assert await _key_execution_route(hub, user, key, db, None) is None


async def test_managed_enrollment_keeps_existing_spot_in_ordinary_runner():
    from bot_runner import _key_execution_route

    settings = CanarySettings("hub", frozenset({3}), "mainnet")
    user, key = SimpleNamespace(id=1), SimpleNamespace(id=3, exchange="binance")
    db = SimpleNamespace(get=AsyncMock(return_value=None))
    redis = SimpleNamespace(
        get=AsyncMock(
            return_value=json.dumps(
                {"active_positions": {"spot": {"market_type": "spot"}}}
            )
        )
    )
    assert await _key_execution_route(settings, user, key, db, redis) == "ordinary"
    redis.get.return_value = None
    assert (
        await _key_execution_route(settings, user, key, db, redis) == "binance-mainnet"
    )


def test_testnet_requires_single_inventoried_key(monkeypatch):
    monkeypatch.setenv("HUB_TRADING_OWNERSHIP", "binance-testnet")
    monkeypatch.setenv("ACTIVE_TRADING_ENVIRONMENT", "testnet")
    monkeypatch.setenv("HUB_TRADING_AUTOSCALE", "false")
    monkeypatch.setenv("HUB_TRADING_TESTNET_KEYS", "11,12")
    monkeypatch.setenv("HUB_TRADING_WORKER", "hub")
    with pytest.raises(ValueError, match="one inventoried key"):
        CanarySettings.from_env()


@pytest.mark.parametrize("confirmed", [False, True])
async def test_graceful_restart_releases_owner_only_after_controller_stops(confirmed):
    from bot_runner import _drain_managed_controllers

    events = []
    owner = SimpleNamespace(
        account_scope="scope",
        key_id=3,
        reconcile_pending=AsyncMock(),
        drain=AsyncMock(return_value=confirmed),
        finish_handoff=AsyncMock(side_effect=lambda: events.append("release")),
    )
    controller = SimpleNamespace(
        trading_canary=(owner, Mock()),
        _capture_runtime_state=AsyncMock(),
        stop=AsyncMock(side_effect=lambda: events.append("stop")),
    )
    await _drain_managed_controllers({1: {3: controller}})
    assert events == (["stop", "release"] if confirmed else ["stop"])


async def test_terminal_ecs_lookup_follows_pages_but_requires_the_same_deployment():
    client = Mock()
    client.list_tasks.side_effect = [
        {"taskArns": ["unrelated"], "nextToken": "page-2"},
        {"taskArns": ["execution"]},
    ]
    tag = {"key": "DepthSightComputeDeployment", "value": "test"}
    client.describe_tasks.side_effect = [
        {"tasks": [{"startedBy": "job", "lastStatus": "STOPPED"}]},
        {
            "tasks": [
                {
                    "startedBy": "job",
                    "lastStatus": "STOPPED",
                    "taskArn": "execution",
                    "tags": [tag],
                }
            ]
        },
    ]
    provider = FargateProvider(lambda _: client)
    result = await provider.find_stopped(
        {"cluster": "test", "taskDefinition": "test-compute:2", "tags": [tag]}, "job"
    )
    assert result.stopped and result.ref == "execution"
    assert client.list_tasks.call_args.kwargs["nextToken"] == "page-2"


def test_reviewed_enterprise_launch_releases_capacity_without_replaying(tmp_path):
    journal = Journal(tmp_path / "journal.sqlite", "lab")
    request = "1" * 32
    assert journal.reserve("compute", request, {"params": 1}, 1)[1]
    assert journal.reserve("compute", "2" * 32, {"params": 2}, 1) == (None, False)
    now = datetime.now(timezone.utc)
    receipt = Receipt(
        "compute",
        request,
        "enterprise-v1:lab",
        "never-created",
        None,
        now.isoformat(),
        "a" * 64,
    )
    with pytest.raises(Conflict, match="Recent launch"):
        reconcile_enterprise(receipt, journal, now)
    with journal.connect() as db:
        db.execute(
            "UPDATE resource SET updated = ?",
            ((now - timedelta(minutes=15)).timestamp(),),
        )
    reconcile_enterprise(receipt, journal, now)
    reconcile_enterprise(receipt, journal, now)
    assert not journal.reserve("compute", request, {"params": 1}, 1)[1]
    assert journal.reserve("compute", "2" * 32, {"params": 2}, 1)[1]


def test_replayed_hedge_close_matches_only_the_original_leg():
    payload = {"target_entry": "entry-old", "group": "pair"}
    position = SimpleNamespace(
        mode="live",
        entry_client_order_id="entry-old",
        signal_details={"hedge_group_id": "pair"},
    )
    assert targets_position(payload, position)
    position.entry_client_order_id = "entry-new"
    assert not targets_position(payload, position)
    assert not targets_position({**payload, "target_entry": None}, position)


def test_compute_definition_does_not_inject_hub_secrets():
    root = Path(__file__).resolve().parents[1]
    text = (root / "infra/aws/stack.yml").read_text()
    definition = text.split("  ComputeDefinition:", 1)[1].split(
        "  TradingLaunchTemplate:", 1
    )[0]
    assert "JWT_SECRET_KEY" not in definition and "API_ENCRYPTION_KEY" not in definition
    assert "Value: research" in definition
    assert "DepthSightExecutionBoundary" in definition


async def test_oversized_cloud_result_cannot_use_the_inline_fallback(monkeypatch):
    from infra import compute_worker

    monkeypatch.setattr(compute_worker, "MAX_INLINE_RESULT_BYTES", 128)
    small = {"report": "x" * 20}
    oversized = {"report": "x" * 200}
    assert compute_worker.inline_result_fits(small)
    assert not compute_worker.inline_result_fits(oversized)
    session = AsyncMock()
    session.__aenter__.return_value = session
    monkeypatch.setattr(compute_worker, "AsyncSessionLocal", lambda: session)
    monkeypatch.setattr(
        compute_worker,
        "claim_execution",
        AsyncMock(
            return_value=SimpleNamespace(
                user_id=1,
                request={},
                task_name="run_optimization_task",
                launch_config={},
            )
        ),
    )
    monkeypatch.setattr(
        compute_worker, "execute_registered", Mock(side_effect=[small, oversized])
    )
    offload = AsyncMock(return_value=None)
    persist = AsyncMock(return_value=True)
    progress = Mock()
    monkeypatch.setattr(compute_worker, "offload_result", offload)
    monkeypatch.setattr(compute_worker, "persist_result", persist)
    monkeypatch.setattr(compute_worker, "Progress", Mock(return_value=progress))

    await compute_worker.run("small")
    persist.assert_awaited_once_with("small", 1, small, None, artifact=None)
    persist.reset_mock()
    progress.reset_mock()
    with pytest.raises(ValueError, match="archive is unavailable"):
        await compute_worker.run("large")
    assert offload.await_args.kwargs == {"needs_archive": True}
    assert persist.await_count == 1
    assert persist.await_args.args[:3] == ("large", 1, None)
    assert [call.kwargs["state"] for call in progress.update_state.call_args_list] == [
        "STARTED",
        "FAILURE",
    ]


def test_compute_month_rollover_preserves_total_cost_and_stop_rounding():
    from api.cloud_compute import cost_after

    boundary = datetime(2026, 12, 1, tzinfo=timezone.utc)
    closed = boundary + timedelta(seconds=30)
    assert cost_after(101, 60, closed, boundary) == 51
    assert cost_after(101, 60, closed, boundary - timedelta(days=30)) == 101
    assert cost_after(101, None, closed, boundary) == 101
