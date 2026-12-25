import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from infra.cloud_execution import ComputeRequest
from infra.enterprise import (
    EnterpriseClient,
    EnterpriseComputeProvider,
    EnterpriseTradingWorkers,
    InfrastructureError,
)
from infra.enterprise_storage import EnterpriseObjectStore
from infra.trading_workers import WorkerState


@pytest.fixture
def enterprise_service():
    token = "synthetic-local-token-with-32-characters"
    requests = []
    jobs = {}
    objects = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            assert self.headers["Authorization"] == f"Bearer {token}"
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert data.pop("deployment") == "local-depthsight"
            operation = self.path.removeprefix("/v1/infrastructure/")
            requests.append((operation, data))
            ref = "fixture-run"
            worker = {"ref": "vm-local", "request_id": "intent", "state": "starting"}
            if operation == "compute/launch":
                task = data["task_id"]
                jobs.setdefault(task, {"ref": ref, "state": "active"})
                reply = {"status": "accepted", "ref": ref}
            elif operation == "compute/find":
                reply = {"refs": [ref] if data["task_id"] in jobs else []}
            elif operation == "compute/inspect":
                reply = {"execution": next(iter(jobs.values()))}
            elif operation == "compute/find-stopped":
                execution = jobs.get(data["task_id"])
                reply = {
                    "execution": execution
                    if execution and execution["state"] == "stopped"
                    else None
                }
            elif operation == "compute/list":
                reply = {"executions": [{"task_id": key, "ref": ref} for key in jobs]}
            elif operation == "compute/cancel":
                next(iter(jobs.values())).update(state="stopped", billable_seconds=62)
                reply = {"accepted": True}
            elif operation == "workers/create":
                reply = {"worker": worker}
            elif operation == "workers/list":
                reply = {"workers": [worker]}
            elif operation == "workers/terminate":
                reply = {"accepted": data["ref"] == "vm-local"}
            elif operation == "objects/grant":
                reply = {"url": f"{origin}/object/{data['key']}"}
            elif operation == "objects/delete":
                objects.pop(f"/object/{data['key']}")
                reply = {"accepted": True}
            elif operation == "redirect":
                self.send_response(307)
                self.send_header("Location", f"{origin}/external")
                self.end_headers()
                return
            else:
                self.send_error(503)
                return
            payload = json.dumps(reply).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_PUT(self):
            assert "Authorization" not in self.headers
            objects[self.path] = self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.end_headers()

        def do_GET(self):
            assert "Authorization" not in self.headers
            data = objects.get(self.path)
            if data is None:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    origin = f"http://127.0.0.1:{server.server_port}"
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield EnterpriseClient(origin, "local-depthsight", token), requests
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


async def test_compute_contract_over_http(enterprise_service):
    client, calls = enterprise_service
    provider = EnterpriseComputeProvider(client)
    config = provider.launch_config()
    request = ComputeRequest("synthetic-job", 2, 8192, 100)
    first = await provider.launch(config, request)
    assert first == await provider.launch(config, request)
    assert (
        calls[0][1]
        == calls[1][1]
        == {
            "task_id": request.task_id,
            "vcpu": request.vcpu,
            "memory_mib": request.memory_mib,
            "timeout_seconds": request.timeout_seconds,
        }
    )
    assert await provider.find(config, request.task_id) == [first.execution_ref]
    assert not (await provider.inspect(config, first.execution_ref)).stopped
    assert [entry async for entry in provider.owned_executions(config)] == [
        (request.task_id, first.execution_ref)
    ]
    with pytest.raises(InfrastructureError, match="another deployment"):
        await provider.cancel(
            {**config, "deployment": "other"}, first.execution_ref, "cancel"
        )
    await provider.cancel(config, first.execution_ref, "cancel")
    assert (await provider.find_stopped(config, request.task_id)).billable_seconds == 62
    with pytest.raises(InfrastructureError):
        client.request("redirect")
    with pytest.raises(InfrastructureError):
        client.request("unavailable")


def test_object_and_vm_contract_over_http(enterprise_service, tmp_path):
    client, calls = enterprise_service
    vm = EnterpriseTradingWorkers(
        client, "synthetic-worker-termination-key-used-for-tests"
    )
    worker = vm.create("intent")
    assert worker.state == WorkerState.STARTING and vm.list_workers() == [worker]
    vm.terminate(worker.reference, request_id=worker.request_id)

    objects = EnterpriseObjectStore(client, delete_client=client)
    path = tmp_path / "data.json"
    data = b'{"result": "synthetic"}'
    path.write_bytes(data)
    objects.upload("fixture", "owner/job/result.json", path)
    with objects.open("fixture", "owner/job/result.json") as obj:
        assert obj.size == len(data) and obj.stream.read() == data
    assert objects.download_url(
        "fixture", "owner/job/result.json", "result.json", 60
    ).startswith(client.origin)
    objects.delete("fixture", "owner/job/result.json")
    assert calls[-1][0] == "objects/delete"
    with pytest.raises(InfrastructureError):
        with objects.open("fixture", "owner/job/result.json"):
            pytest.fail("deleted object was returned")
