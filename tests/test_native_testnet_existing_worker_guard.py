"""Exercise actual command listener and recovery response without starting worker or network."""

import ast
import asyncio
from contextlib import asynccontextmanager
import json
import logging
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

ROOT = Path(__file__).resolve().parents[1]


def definitions(path, names, globals_):
    tree = ast.parse((ROOT / path).read_text())
    selected = [node for node in tree.body if getattr(node, "name", None) in names]
    assert {node.name for node in selected} == set(names)
    exec(
        compile(ast.Module(body=selected, type_ignores=[]), str(path), "exec"), globals_
    )
    return globals_


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "venue,network,state,prepare,matches,expected",
    [
        (
            "decibel",
            "testnet",
            "quarantined",
            True,
            True,
            ("error", "native_testnet_worker_quarantined"),
        ),
        (
            "risex",
            "testnet",
            "recovery_needed",
            True,
            False,
            ("error", "native_testnet_worker_quarantined"),
        ),
        (
            "decibel",
            "testnet",
            "active",
            True,
            False,
            ("error", "native_testnet_worker_unavailable"),
        ),
        ("decibel", "testnet", "active", True, True, ("ok", "already_active")),
        ("decibel", "mainnet", "quarantined", True, True, ("ok", "already_active")),
        ("decibel", "testnet", "quarantined", False, True, ("ok", "already_active")),
    ],
)
async def test_actual_runner_activation_ack(
    venue, network, state, prepare, matches, expected
):
    @asynccontextmanager
    async def begin():
        yield NS()

    owner = NS(
        user_id=13,
        key_id=75,
        sessions=NS(begin=begin),
        owner=AsyncMock(return_value=NS(state=state)),
        matches=lambda row: matches,
    )
    controller = NS(
        trading_checkpoint=(owner, NS(network=NS(name=network, venue=venue)))
    )
    # The actual listener must never stop this controller or call a mutation.
    controller.stop = AsyncMock(
        side_effect=AssertionError("Must not stop running owner")
    )
    message = {
        "type": "message",
        "data": json.dumps(
            {
                "command": "ACTIVATE_API_KEY",
                "command_id": "request",
                "payload": {
                    "user_id": 13,
                    "api_key_id": 75,
                    "prepare_controller": prepare,
                },
            }
        ),
    }
    pubsub = NS(
        subscribe=AsyncMock(),
        unsubscribe=AsyncMock(),
        get_message=AsyncMock(side_effect=[message, asyncio.CancelledError()]),
    )
    ack = AsyncMock()
    env = definitions(
        "bot_runner.py",
        {"_existing_native_testnet_activation", "_run_command_listener"},
        {
            "asyncio": asyncio,
            "json": json,
            "logger": logging.getLogger(__name__),
            "user_controllers": {13: {75: controller}},
            "config": NS(REDIS_COMMAND_CHANNEL="commands"),
            "_coerce_int": int,
            "_api_key_belongs_to_shard": lambda *args: True,
            "publish_command_ack": ack,
        },
    )
    await env["_run_command_listener"](
        NS(rollback=AsyncMock()), None, NS(pubsub=lambda: pubsub), None, 0, 1
    )
    ack.assert_awaited_once()
    assert ack.await_args.args[1] == "request"
    assert (
        ack.await_args.kwargs["status"],
        ack.await_args.kwargs["detail"],
    ) == expected
    controller.stop.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "detail,status",
    [
        ("native_testnet_worker_quarantined", 409),
        ("native_testnet_worker_unavailable", 503),
    ],
)
async def test_actual_api_start_does_not_retry_unknown_live_worker(detail, status):
    recover = AsyncMock(return_value=False)
    activate = AsyncMock(return_value=(False, detail))
    env = definitions(
        "api/native_quarantine_recovery.py",
        {"NativeRecoveryBlocked", "prepare_native_testnet_strategy_worker"},
        {
            "recover_fenced_native_testnet": recover,
            "FENCED_STATES": {"quarantined", "recovery_needed"},
        },
    )
    with pytest.raises(env["NativeRecoveryBlocked"]) as err:
        await env["prepare_native_testnet_strategy_worker"](NS(id=13), 75, activate)
    assert err.value.status_code == status
    if status == 409:
        assert "signing safety window" in str(err.value)
    recover.assert_awaited_once()
    activate.assert_awaited_once()
