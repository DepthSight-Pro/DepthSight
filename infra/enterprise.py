"""DepthSight client's v1 infrastructure service transport and adapters."""

import asyncio
from dataclasses import asdict
import json
import hmac
from datetime import datetime
import os
import re
import time
from uuid import uuid4
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from infra.cloud_execution import Execution, LaunchResult
from infra.trading_workers import TradingWorker, WorkerState


API_PATH = "/v1/infrastructure"
MAX_RESPONSE_BYTES = 1024 * 1024


class InfrastructureError(RuntimeError):
    pass


class RejectRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise InfrastructureError("Infrastructure requests cannot be redirected")


def checked_url(value):
    if not isinstance(value, str):
        raise ValueError("Invalid infrastructure URL")
    url = urlsplit(value)
    if (
        not url.hostname
        or url.username is not None
        or url.password is not None
        or url.fragment
        or (
            url.scheme != "https"
            and not (url.scheme == "http" and url.hostname in {"127.0.0.1", "::1"})
        )
    ):
        raise ValueError("Infrastructure URLs require HTTPS or a loopback test server")
    return url


class EnterpriseClient:
    def __init__(self, origin, deployment, token):
        url = checked_url(origin)
        if url.path not in {"", "/"} or url.query:
            raise ValueError("Configure the infrastructure service origin")
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", deployment):
            raise ValueError("Invalid infrastructure deployment scope")
        if not re.fullmatch(r"[a-zA-Z0-9_.~+/=-]{32,512}", token):
            raise ValueError("Set a dedicated infrastructure service token")
        self.origin = origin.rstrip("/")
        self.deployment = deployment
        self._token = token
        self.opener = build_opener(ProxyHandler({}), RejectRedirects())

    @classmethod
    def from_env(cls, *, objects=False):
        return cls(
            os.environ["HUB_ENTERPRISE_ORIGIN"],
            os.environ["HUB_ENTERPRISE_DEPLOYMENT"],
            os.environ[
                "HUB_ENTERPRISE_OBJECT_TOKEN" if objects else "HUB_ENTERPRISE_TOKEN"
            ],
        )

    def request(self, operation, /, **payload):
        body = json.dumps({"deployment": self.deployment, **payload}).encode()
        request = Request(
            f"{self.origin}{API_PATH}/{operation}",
            data=body,
            headers={
                "Authorization": f"Bearer {self._token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )
        try:
            with self.opener.open(request, timeout=8) as response:
                data = response.read(MAX_RESPONSE_BYTES + 1)
            if len(data) > MAX_RESPONSE_BYTES:
                raise InfrastructureError("Infrastructure response is too large")
            result = json.loads(data)
        except (OSError, ValueError):
            # HTTP errors and malformed acknowledgements are uncertain outcomes.
            # Avoid logging signed URLs, request bodies or authorization headers.
            raise InfrastructureError("Infrastructure response unavailable") from None
        if not isinstance(result, dict):
            raise InfrastructureError("Invalid infrastructure response")
        return result


def reference(value):
    if not isinstance(value, str) or not value or len(value) > 255:
        raise InfrastructureError("Invalid infrastructure resource reference")
    return value


def inventory(result, field):
    items = result.get(field)
    if not isinstance(items, list):
        raise InfrastructureError("Incomplete infrastructure inventory")
    return items


class EnterpriseComputeProvider:
    name = "enterprise-v1"

    def __init__(self, client):
        self.client = client

    def launch_config(self):
        return {"provider": self.name, "deployment": self.client.deployment}

    async def _request(self, config, operation, **payload):
        if {
            k: v for k, v in config.items() if k != "historyVersion"
        } != self.launch_config():
            raise InfrastructureError(
                "Persisted execution belongs to another deployment"
            )
        return await asyncio.to_thread(
            self.client.request, f"compute/{operation}", **payload
        )

    async def launch(self, config, request):
        from infra.pipeline_execution import token_for

        from infra.research_execution import token_for as research_token

        options = asdict(request)
        options.pop("pipeline_token")
        options.pop("research_token")
        if request.isolated_research:
            options["research_token"] = research_token(
                request.task_id, os.environ["HUB_RESEARCH_SIGNING_KEY"]
            )

        if request.isolated_pipeline:
            options["pipeline_token"] = token_for(
                request.task_id, os.environ["HUB_PIPELINE_SIGNING_KEY"]
            )
        for name, default in {
            "disk_gib": 20,
            "capacity": "ON_DEMAND",
            "isolated_pipeline": False,
            "ai_worker": False,
            "isolated_research": False,
        }.items():
            if options[name] == default:
                del options[name]
        if version := config.get("historyVersion"):
            options["history_version"] = version
        result = await self._request(config, "launch", **options)
        if result.get("status") == "accepted":
            return LaunchResult(execution_ref=reference(result.get("ref")))
        if result.get("status") == "rejected":
            return LaunchResult(
                rejected=True, spot_unavailable=result.get("spot_unavailable") is True
            )
        raise InfrastructureError("Infrastructure launch outcome is uncertain")

    async def find(self, config, task_id):
        result = await self._request(config, "find", task_id=task_id)
        return [reference(ref) for ref in inventory(result, "refs")]

    @staticmethod
    def _execution(result):
        data = result["execution"]
        if data is None:
            return None
        if not isinstance(data, dict):
            raise InfrastructureError("Invalid execution evidence")
        state = data.get("state")
        if state not in {"active", "stopping", "stopped"}:
            raise InfrastructureError("Invalid execution state")
        seconds = data.get("billable_seconds")
        if seconds is not None and (type(seconds) is not int or seconds < 0):
            raise InfrastructureError("Invalid execution duration")
        stopped_at = None
        if timestamp := data.get("stopped_at"):
            try:
                stopped_at = datetime.fromisoformat(timestamp)
                if stopped_at.tzinfo is None:
                    raise ValueError
            except (TypeError, ValueError):
                raise InfrastructureError("Invalid execution stop time") from None
        return Execution(
            reference(data.get("ref")),
            state == "stopped",
            state == "stopping",
            seconds,
            stopped_at,
            data.get("interrupted") is True,
        )

    async def find_stopped(self, config, task_id):
        execution = self._execution(
            await self._request(config, "find-stopped", task_id=task_id)
        )
        if execution and not execution.stopped:
            raise InfrastructureError("Missing terminal execution evidence")
        return execution

    async def inspect(self, config, ref):
        execution = self._execution(await self._request(config, "inspect", ref=ref))
        if execution and execution.ref != ref:
            raise InfrastructureError("Mismatched execution reference")
        return execution

    async def cancel(self, config, ref, reason):
        result = await self._request(config, "cancel", ref=ref, reason=reason)
        if result.get("accepted") is not True:
            raise InfrastructureError("Infrastructure cancellation is uncertain")

    async def owned_executions(self, config):
        result = await self._request(config, "list")
        for task in inventory(result, "executions"):
            yield reference(task["task_id"]), reference(task["ref"])


def worker_stop_signature(key, deployment, ref, request_id, expires, nonce):
    payload = json.dumps(
        ["idle-worker-stop/v1", deployment, ref, request_id, expires, nonce],
        separators=(",", ":"),
    )
    return hmac.digest(key.encode(), payload.encode(), "sha256").hex()


class EnterpriseTradingWorkers:
    def __init__(self, client, stop_key=""):
        self.client = client
        self.stop_key = stop_key

    @staticmethod
    def _worker(data):
        ref = reference(data["ref"])
        if ref == "hub" or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", ref):
            raise InfrastructureError("Invalid trading worker reference")
        return TradingWorker(
            ref, reference(data["request_id"]), WorkerState(data["state"])
        )

    def create(self, request_id):
        result = self.client.request("workers/create", request_id=request_id)
        worker = self._worker(result["worker"])
        if worker.request_id != request_id:
            raise InfrastructureError("Mismatched worker request")
        return worker

    def list_workers(self):
        result = self.client.request("workers/list")
        return [self._worker(item) for item in inventory(result, "workers")]

    def terminate(self, reference, *, request_id=None):
        if len(self.stop_key) < 32 or not request_id:
            raise InfrastructureError("Missing Hub idle-worker authorization")
        expires = int(time.time()) + 20
        nonce = uuid4().hex
        proof = worker_stop_signature(
            self.stop_key, self.client.deployment, reference, request_id, expires, nonce
        )
        result = self.client.request(
            "workers/terminate",
            ref=reference,
            request_id=request_id,
            expires=expires,
            nonce=nonce,
            proof=proof,
        )
        if result.get("accepted") is not True:
            raise InfrastructureError("Infrastructure termination is uncertain")
