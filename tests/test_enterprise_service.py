"""Exercise the actual HTTP application without AWS credentials or connections."""

import asyncio
from dataclasses import replace
import socket
from unittest.mock import AsyncMock, MagicMock

from httpx import ASGITransport, AsyncClient
import pytest
import uvicorn

from enterprise_service.journal import Journal
from enterprise_service.service import Runtime, Settings, create_app
from infra.cloud_execution import ComputeRequest, Execution, LaunchResult
from infra.enterprise import EnterpriseClient, EnterpriseComputeProvider
from infra.trading_workers import TradingWorker, WorkerState


TOKEN = "synthetic-loopback-enterprise-token-00000"
OBJECT_TOKEN = "synthetic-loopback-enterprise-object-token"
DEPLOYMENT = "test-deployment"
STOP_KEY = "synthetic-enterprise-hub-stop-key-01"
OBJECT_DELETE_TOKEN = "synthetic-enterprise-object-delete-token"


async def test_worker_stop_needs_fresh_single_use_hub_authorization(service):
    import time
    from infra.enterprise import worker_stop_signature

    async with client(service) as api:
        assert (
            await api.post(
                "workers/create",
                json={"deployment": DEPLOYMENT, "request_id": "worker-1"},
            )
        ).status_code == 200
        inputs = {"deployment": DEPLOYMENT, "ref": "i-test"}
        assert (await api.post("workers/terminate", json=inputs)).status_code >= 400

        def permit(request_id, expires, nonce):
            return {
                **inputs,
                "request_id": request_id,
                "expires": expires,
                "nonce": nonce,
                "proof": worker_stop_signature(
                    STOP_KEY, DEPLOYMENT, "i-test", request_id, expires, nonce
                ),
            }

        now = int(time.time())
        for invalid in (
            permit("worker-old", now + 10, "1" * 32),
            permit("worker-1", now - 2, "2" * 32),
        ):
            assert (
                await api.post("workers/terminate", json=invalid)
            ).status_code == 403
        service.workers.terminate.assert_not_called()
        valid = permit("worker-1", now + 20, "3" * 32)
        assert (await api.post("workers/terminate", json=valid)).status_code == 200
        assert (await api.post("workers/terminate", json=valid)).status_code == 403
        service.workers.terminate.assert_called_once_with(
            "i-test", request_id="worker-1"
        )


@pytest.fixture
def service(tmp_path):
    settings = Settings(
        DEPLOYMENT,
        TOKEN,
        frozenset({(1, 2048)}),
        1,
        1,
        120,
        "artifact-bucket",
        "artifacts",
        "history-bucket",
        "candles",
        OBJECT_TOKEN,
        STOP_KEY,
        OBJECT_DELETE_TOKEN,
    )
    journal = Journal(tmp_path / "enterprise.sqlite3", DEPLOYMENT)
    compute = MagicMock()
    compute.launch = AsyncMock(return_value=LaunchResult("execution-1"))
    compute.inspect = AsyncMock(return_value=Execution("execution-1"))
    compute.cancel = AsyncMock()
    compute.find_stopped = AsyncMock(return_value=None)
    compute.inventory = []

    async def inventory(_):
        for item in compute.inventory:
            yield item

    compute.owned_executions = inventory
    workers = MagicMock()
    workers.list_workers.return_value = []
    workers.create.return_value = TradingWorker(
        "i-test", "worker-1", WorkerState.STARTING
    )
    objects = MagicMock()
    objects.generate_presigned_url.return_value = (
        "https://objects.example.test/result?synthetic=yes"
    )
    return Runtime(
        settings,
        journal,
        compute,
        {"region": "test"},
        workers,
        "test-revision",
        objects,
    )


def client(service):
    return AsyncClient(
        transport=ASGITransport(app=create_app(service)),
        base_url="https://enterprise.example.test/v1/infrastructure/",
        headers={"Authorization": f"Bearer {TOKEN}"},
    )


async def test_compute_idempotence_capacity_and_terminal_evidence_survive_restart(
    service,
):
    launch = {
        "deployment": DEPLOYMENT,
        "task_id": "task-1",
        "vcpu": 1,
        "memory_mib": 2048,
        "timeout_seconds": 100,
    }
    provider_entered = asyncio.Event()
    release = asyncio.Event()

    async def first_launch(*_):
        provider_entered.set()
        await release.wait()
        return LaunchResult("execution-1")

    service.compute.launch.side_effect = first_launch
    async with client(service) as api:
        request = asyncio.create_task(api.post("compute/launch", json=launch))
        try:
            await asyncio.wait_for(provider_entered.wait(), timeout=3)
            duplicate = await api.post("compute/launch", json=launch)
            assert duplicate.status_code == 409
            capacity = await api.post(
                "compute/launch", json={**launch, "task_id": "task-2"}
            )
            assert capacity.json() == {"status": "rejected"}
        finally:
            release.set()
        assert (await request).json() == {"status": "accepted", "ref": "execution-1"}
        assert (
            await api.post(
                "compute/cancel",
                json={"deployment": DEPLOYMENT, "ref": "foreign", "reason": "test"},
            )
        ).status_code == 400
        service.compute.cancel.assert_not_awaited()
        assert (
            await api.post(
                "compute/cancel",
                json={"deployment": DEPLOYMENT, "ref": "execution-1", "reason": "test"},
            )
        ).json() == {"accepted": True}
        service.compute.inspect.return_value = None
        inputs = {"deployment": DEPLOYMENT, "task_id": "task-1"}
        assert (await api.post("compute/find-stopped", json=inputs)).json() == {
            "execution": None
        }
        service.compute.inspect.return_value = Execution(
            "execution-1", stopped=True, billable_seconds=62
        )
        assert (await api.post("compute/find-stopped", json=inputs)).json()[
            "execution"
        ]["state"] == "stopped"

    service.journal = Journal(service.journal.path, DEPLOYMENT)
    async with client(service) as api:
        assert (await api.post("compute/launch", json=launch)).json()[
            "ref"
        ] == "execution-1"
        changed = await api.post(
            "compute/launch", json={**launch, "timeout_seconds": 110}
        )
        assert changed.status_code == 409
        assert (await api.post("compute/find-stopped", json=inputs)).json()[
            "execution"
        ]["billable_seconds"] == 62
    service.compute.launch.assert_awaited_once()


async def test_history_revision_mismatch_cannot_launch_or_change_existing_job(service):
    service.compute_config["historyVersion"] = "history-v1"
    service.compute.launch.return_value = LaunchResult("execution-1")
    async with client(service) as api:
        request = {
            "deployment": DEPLOYMENT,
            "task_id": "task-1",
            "vcpu": 1,
            "memory_mib": 2048,
            "timeout_seconds": 100,
        }
        stale = {**request, "history_version": "history-v2"}
        assert (await api.post("compute/launch", json=stale)).status_code == 409
        service.compute.launch.assert_not_awaited()
        current = {**request, "history_version": "history-v1"}
        assert (await api.post("compute/launch", json=current)).status_code == 200
        service.compute_config["historyVersion"] = "history-v2"
        assert (await api.post("compute/launch", json=stale)).status_code == 409
        assert (await api.post("compute/launch", json=current)).json()[
            "ref"
        ] == "execution-1"
    service.compute.launch.assert_awaited_once()


async def test_vm_disappearance_is_unknown_and_positive_termination_is_durable(service):
    async with client(service) as api:
        request = {"deployment": DEPLOYMENT, "request_id": "worker-1"}
        assert (await api.post("workers/create", json=request)).json()["worker"][
            "state"
        ] == "starting"
        await api.post("workers/create", json=request)
        service.workers.create.assert_called_once_with("worker-1")
        listing = {"deployment": DEPLOYMENT}
        assert (await api.post("workers/list", json=listing)).json()["workers"][0][
            "state"
        ] == "unknown"
        service.workers.list_workers.return_value = [
            TradingWorker("i-test", "worker-1", WorkerState.TERMINATED)
        ]
        assert (await api.post("workers/list", json=listing)).json()["workers"][0][
            "state"
        ] == "terminated"
        service.workers.list_workers.return_value = []
        service.journal = Journal(service.journal.path, DEPLOYMENT)
        assert (await api.post("workers/list", json=listing)).json()["workers"][0][
            "state"
        ] == "terminated"


async def test_access_scope_object_policy_and_no_payload_proxy(service):
    async with client(service) as api:
        inputs = {
            "deployment": DEPLOYMENT,
            "operation": "read",
            "bucket": "history-bucket",
            "key": "candles/v1/day.parquet",
            "expires": 120,
        }
        assert (
            await api.post(
                "objects/grant", json=inputs, headers={"Authorization": "Bearer wrong"}
            )
        ).status_code == 401
        assert (
            await api.post("objects/grant", json={**inputs, "deployment": "another"})
        ).status_code == 403
        assert (await api.post("objects/grant", json=inputs)).status_code == 403
        object_headers = {"Authorization": f"Bearer {OBJECT_TOKEN}"}
        assert (
            await api.post(
                "objects/grant",
                json={**inputs, "key": "candles/../other"},
                headers=object_headers,
            )
        ).status_code == 400
        assert (
            await api.post(
                "objects/grant",
                json={**inputs, "operation": "write", "content_length": 2},
                headers=object_headers,
            )
        ).status_code == 400
        assert (
            await api.post(
                "compute/list", json={"deployment": DEPLOYMENT}, headers=object_headers
            )
        ).status_code == 403
        assert (
            await api.post(
                "workers/list", json={"deployment": DEPLOYMENT}, headers=object_headers
            )
        ).status_code == 403
        assert (
            (await api.post("objects/grant", json=inputs, headers=object_headers))
            .json()["url"]
            .startswith("https://")
        )
        write = {
            **inputs,
            "operation": "write",
            "bucket": "artifact-bucket",
            "key": "artifacts/9/job/result.json",
            "content_length": 2,
        }
        response = await api.post("objects/grant", json=write, headers=object_headers)
        assert (
            response.status_code == 200
            and response.headers["Cache-Control"] == "no-store"
        )
        assert (
            service.objects.generate_presigned_url.call_args.kwargs["Params"][
                "ContentLength"
            ]
            == 2
        )
        forbidden = await api.post(
            "objects/delete",
            json={key: inputs[key] for key in ("deployment", "bucket", "key")},
        )
        assert forbidden.status_code == 403
        delete_input = {key: write[key] for key in ("deployment", "bucket", "key")}
        assert (
            await api.post("objects/delete", json=delete_input, headers=object_headers)
        ).status_code == 403
        service.objects.delete_object.assert_not_called()
        delete_headers = {"Authorization": f"Bearer {OBJECT_DELETE_TOKEN}"}
        assert (
            await api.post("objects/delete", json=delete_input, headers=delete_headers)
        ).status_code == 200
        assert (
            await api.post(
                "compute/list", json={"deployment": DEPLOYMENT}, headers=delete_headers
            )
        ).status_code == 403
        service.objects.delete_object.assert_called_once_with(
            Bucket="artifact-bucket", Key="artifacts/9/job/result.json"
        )


async def test_compute_lost_acknowledgement_recovers_tagged_reference(service):
    request = {
        "deployment": DEPLOYMENT,
        "task_id": "task-1",
        "vcpu": 1,
        "memory_mib": 2048,
        "timeout_seconds": 100,
    }
    service.compute.launch.side_effect = TimeoutError()
    async with client(service) as api:
        assert (await api.post("compute/launch", json=request)).status_code == 503
        service.compute.inventory = [("task-1", "execution-1")]
        service.journal = Journal(service.journal.path, DEPLOYMENT)
        inputs = {"deployment": DEPLOYMENT, "task_id": "task-1"}
        assert (await api.post("compute/find", json=inputs)).json() == {
            "refs": ["execution-1"]
        }
        assert (await api.post("compute/launch", json=request)).json()[
            "ref"
        ] == "execution-1"
        service.compute.launch.assert_awaited_once()


def test_overlap_storage_and_reused_journal_rejected(service):
    with pytest.raises(ValueError, match="overlap"):
        replace(
            service.settings,
            history_bucket="artifact-bucket",
            history_prefix="artifacts/history",
        )
    with pytest.raises(ValueError, match="another deployment"):
        Journal(service.journal.path, "another")


async def test_public_kernel_client_uses_the_enterprise_server_over_http(service):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(
            uvicorn.Config(
                create_app(service), log_config=None, access_log=False, ws="none"
            )
        )
        server.install_signal_handlers = lambda: None
        running = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    if running.done():
                        await running
                        pytest.fail("Enterprise HTTP server stopped before startup")
                    await asyncio.sleep(0.01)
            connection = EnterpriseClient(f"http://127.0.0.1:{port}", DEPLOYMENT, TOKEN)
            provider = EnterpriseComputeProvider(connection)
            config = provider.launch_config()
            request = ComputeRequest("task-contract", 1, 2048, 100)
            result = await provider.launch(config, request)
            assert result.execution_ref == "execution-1" and not result.rejected
            assert await provider.find(config, request.task_id) == ["execution-1"]
            await provider.cancel(config, result.execution_ref, "local test")
            service.compute.inspect.return_value = Execution(
                "execution-1", stopped=True, billable_seconds=60
            )
            assert (
                await provider.find_stopped(config, request.task_id)
            ).billable_seconds == 60
        finally:
            server.should_exit = True
            await asyncio.wait_for(running, timeout=5)
