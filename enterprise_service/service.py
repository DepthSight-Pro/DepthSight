"""Infrastructure v1 server. Provider credentials stay outside the Hub."""

import asyncio
from contextlib import aclosing
from dataclasses import asdict, dataclass, field, replace
import hmac
import json
import logging
import re
import time

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from enterprise_service.journal import Conflict
from infra.cloud_execution import ComputeRequest
from infra.enterprise import API_PATH, MAX_RESPONSE_BYTES, worker_stop_signature
from infra.trading_workers import WorkerState


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Settings:
    deployment: str
    token: str = field(repr=False)
    compute_profiles: frozenset[tuple[int, int]]
    max_jobs: int
    max_workers: int
    max_seconds: int
    artifact_bucket: str
    artifact_prefix: str
    history_bucket: str
    history_prefix: str
    object_token: str = field(default="", repr=False)
    worker_stop_key: str = field(default="", repr=False)
    object_delete_token: str = field(default="", repr=False)

    def __post_init__(self):
        if (
            not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", self.deployment)
            or not re.fullmatch(r"[a-zA-Z0-9_.~+/=-]{32,512}", self.token)
            or self.object_token
            and (
                self.object_token == self.token
                or not re.fullmatch(r"[a-zA-Z0-9_.~+/=-]{32,512}", self.object_token)
            )
            or not 0 <= self.max_jobs <= 200
            or self.object_delete_token
            and (
                self.object_delete_token
                in {self.token, self.object_token, self.worker_stop_key}
                or not re.fullmatch(
                    r"[a-zA-Z0-9_.~+/=-]{32,512}", self.object_delete_token
                )
            )
            or not 0 <= self.max_workers <= 4
            or self.max_workers
            and (
                not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", self.worker_stop_key)
                or self.worker_stop_key in {self.token, self.object_token}
            )
            or not 1 <= self.max_seconds <= 86400
            or not self.compute_profiles
            or not all(
                len(profile) == 2 and min(profile) > 0
                for profile in self.compute_profiles
            )
            or not all(
                re.fullmatch(r"[a-zA-Z0-9_-]+(?:/[a-zA-Z0-9_-]+)*", value)
                for value in (self.artifact_prefix, self.history_prefix)
            )
        ):
            raise ValueError("Invalid Enterprise service configuration")
        if self.artifact_bucket == self.history_bucket and (
            under(self.artifact_prefix, self.history_prefix)
            or under(self.history_prefix, self.artifact_prefix)
            or self.artifact_prefix == self.history_prefix
        ):
            raise ValueError("Artifact and history storage scopes overlap")


def under(key, prefix):
    return key.startswith(prefix + "/")


def identifier(value):
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", value):
        raise ValueError("Invalid request identifier")
    return value


def execution_data(item):
    return {
        "ref": item.ref,
        "state": "stopped"
        if item.stopped
        else "stopping"
        if item.stopping
        else "active",
        "billable_seconds": item.billable_seconds,
        "stopped_at": item.stopped_at.isoformat() if item.stopped_at else None,
        **({"interrupted": True} if item.interrupted else {}),
    }


def worker_data(item):
    return {"ref": item.reference, "request_id": item.request_id, "state": item.state}


class Runtime:
    def __init__(
        self,
        settings,
        journal,
        compute,
        compute_config,
        workers,
        worker_revision,
        objects,
    ):
        self.settings = settings
        self.journal = journal
        self.compute = compute
        self.compute_config = compute_config
        self.workers = workers
        self.worker_revision = worker_revision
        self.objects = objects

    async def launch(
        self,
        task_id,
        vcpu,
        memory_mib,
        timeout_seconds,
        history_version=None,
        *,
        disk_gib=20,
        capacity="ON_DEMAND",
        isolated_pipeline=False,
        ai_worker=False,
        pipeline_token=None,
        isolated_research=False,
        research_token=None,
    ):
        request = ComputeRequest(
            identifier(task_id),
            vcpu,
            memory_mib,
            timeout_seconds,
            disk_gib=disk_gib,
            capacity=capacity,
            isolated_pipeline=isolated_pipeline,
            ai_worker=ai_worker,
            isolated_research=isolated_research,
        )
        if any(type(value) is not int for value in (vcpu, memory_mib, timeout_seconds)):
            raise ValueError("Compute resources require integer inputs")
        if (
            type(disk_gib) is not int
            or not 20 <= disk_gib <= 200
            or type(isolated_pipeline) is not bool
            or type(ai_worker) is not bool
            or capacity not in ("ON_DEMAND", "SPOT_ONLY")
        ):
            raise ValueError("Unsupported compute execution settings")
        if not isolated_pipeline and (disk_gib != 20 or capacity != "ON_DEMAND"):
            raise ValueError(
                "This execution mode requires a separate pipeline definition"
            )
        if (
            isolated_pipeline
            and (
                not isinstance(pipeline_token, str)
                or not re.fullmatch(r"[0-9a-f]{64}", pipeline_token)
            )
            or not isolated_pipeline
            and pipeline_token is not None
        ):
            raise ValueError(
                "A pipeline capability must be scoped to a history execution"
            )
        if type(isolated_research) is not bool or (
            isolated_research and (isolated_pipeline or ai_worker)
        ):
            raise ValueError("Unsupported research execution boundary")
        if (
            isolated_research
            and (
                not isinstance(research_token, str)
                or not re.fullmatch(r"[0-9a-f]{64}", research_token)
            )
        ) or (not isolated_research and research_token is not None):
            raise ValueError(
                "A research capability must be scoped to a research execution"
            )
        request_data = asdict(request)
        request_data.pop("pipeline_token")
        request_data.pop("research_token")
        for name, default in {
            "disk_gib": 20,
            "capacity": "ON_DEMAND",
            "isolated_pipeline": False,
            "ai_worker": False,
            "isolated_research": False,
        }.items():
            if request_data[name] == default:
                del request_data[name]
        specification = {"request": request_data, "config": self.compute_config}
        existing = self.journal.row("compute", request_id=task_id)
        if existing:
            recorded = json.loads(existing["specification"])
            if recorded["request"] != specification["request"]:
                raise Conflict("Launch parameters differ from the recorded request")
            # Retry the original immutable launch definition after a service upgrade.
            specification = recorded
        if history_version is not None and history_version != specification[
            "config"
        ].get("historyVersion"):
            raise Conflict("Compute history revision differs from the Hub")
        if existing and existing["ref"]:
            return {"status": "accepted", "ref": existing["ref"]}
        if existing and existing["state"] == "rejected":
            return {"status": "rejected"}
        if (
            not self.settings.max_jobs
            or isolated_pipeline
            and not self.compute_config.get("pipelineDefinition")
            or isolated_research
            and not self.compute_config.get("researchDefinition")
            or ai_worker
            and (isolated_pipeline or not self.compute_config.get("aiDefinition"))
            or (vcpu, memory_mib) not in self.settings.compute_profiles
            or not 1 <= timeout_seconds <= self.settings.max_seconds
        ):
            if existing:
                raise Conflict("Previously attempted launch requires reconciliation")
            return {"status": "rejected"}
        if not existing:
            async for known_id, ref in self.compute.owned_executions(
                self.compute_config
            ):
                known = self.journal.row("compute", request_id=known_id)
                if (
                    not known
                    or known["ref"] not in (None, ref)
                    or known["state"] in {"terminal", "rejected"}
                ):
                    raise Conflict(
                        "Provider contains an execution outside the current journal"
                    )
        row, submit = self.journal.reserve(
            "compute", task_id, specification, self.settings.max_jobs
        )
        if not submit:
            if row and row["ref"]:
                return {"status": "accepted", "ref": row["ref"]}
            return {"status": "rejected"}
        reply = await self.compute.launch(
            specification["config"],
            replace(
                request, pipeline_token=pipeline_token, research_token=research_token
            ),
        )
        if reply.execution_ref:
            self.journal.record("compute", task_id, reply.execution_ref, "active")
            return {"status": "accepted", "ref": reply.execution_ref}
        if reply.rejected:
            # A different attempt may already have reached the provider.
            if row:
                raise Conflict(
                    "Provider rejected a retry with an uncertain launch outcome"
                )
            self.journal.record("compute", task_id, None, "rejected")
            return {
                "status": "rejected",
                **({"spot_unavailable": True} if reply.spot_unavailable else {}),
            }
        raise Conflict("Launch outcome is uncertain")

    async def inspect_row(self, row):
        if row["state"] == "terminal":
            return json.loads(row["evidence"])
        config = json.loads(row["specification"])["config"]
        item = await self.compute.inspect(config, row["ref"])
        if item is None:
            return None
        if item.ref != row["ref"]:
            raise Conflict("Mismatched execution reference")
        evidence = execution_data(item)
        if item.stopped:
            self.journal.record("compute", row["id"], item.ref, "terminal", evidence)
        return evidence

    async def find(self, task_id):
        row = self.journal.row("compute", request_id=identifier(task_id))
        if not row or row["state"] in {"terminal", "rejected"}:
            return {"refs": []}
        if row["ref"]:
            return {"refs": [row["ref"]]}
        config = json.loads(row["specification"])["config"]
        refs = [
            ref
            async for request_id, ref in self.compute.owned_executions(config)
            if request_id == task_id
        ]
        if len(set(refs)) > 1:
            raise Conflict("Multiple executions for the same request")
        if refs:
            self.journal.record("compute", task_id, refs[0], "active")
        return {"refs": refs[:1]}

    async def find_stopped(self, task_id):
        row = self.journal.row("compute", request_id=identifier(task_id))
        if not row or row["state"] == "rejected":
            return {"execution": None}
        if row["state"] == "terminal" or row["ref"]:
            evidence = await self.inspect_row(row)
        else:
            config = json.loads(row["specification"])["config"]
            item = await self.compute.find_stopped(config, task_id)
            evidence = execution_data(item) if item and item.stopped else None
            if evidence:
                self.journal.record("compute", task_id, item.ref, "terminal", evidence)
        return {
            "execution": evidence
            if evidence and evidence["state"] == "stopped"
            else None
        }

    async def inspect(self, ref):
        row = self.journal.row("compute", ref=ref)
        return {"execution": await self.inspect_row(row) if row else None}

    async def cancel(self, ref, reason):
        row = self.journal.row("compute", ref=ref)
        if not row or not isinstance(reason, str) or len(reason) > 255:
            raise ValueError("Invalid execution cancellation")
        if row["state"] != "terminal":
            await self.compute.cancel(
                json.loads(row["specification"])["config"], ref, reason
            )
        return {"accepted": True}

    async def executions(self):
        executions = []
        for row in self.journal.active("compute"):
            if row["ref"]:
                executions.append({"task_id": row["id"], "ref": row["ref"]})
            # Reconciliation of unknown launches takes place through compute/find.
        return {"executions": executions}

    def worker_inventory(self):
        if self.workers is None:
            return []
        result = {}
        for item in self.workers.list_workers():
            row = self.journal.row("worker", request_id=item.request_id)
            if row is None:
                if item.state != WorkerState.TERMINATED:
                    raise Conflict("Provider fleet contains an unjournalled VM")
                continue
            if item.request_id in result:
                raise Conflict("Multiple VMs for the same request")
            evidence = worker_data(item)
            self.journal.record(
                "worker",
                item.request_id,
                item.reference,
                "terminal" if item.state == WorkerState.TERMINATED else "active",
                evidence,
            )
            result[item.request_id] = evidence
        for row in self.journal.active("worker"):
            if row["ref"] and row["id"] not in result:
                result[row["id"]] = {
                    "ref": row["ref"],
                    "request_id": row["id"],
                    "state": "unknown",
                }
        for row in self.journal.recent_termination("worker"):
            result.setdefault(row["id"], json.loads(row["evidence"]))
        return list(result.values())

    def create_worker(self, request_id):
        request_id = identifier(request_id)
        if self.workers is None or not self.settings.max_workers:
            raise Conflict("Trading workers are disabled")
        existing = self.journal.row("worker", request_id=request_id)
        if existing and existing["ref"]:
            return {"worker": json.loads(existing["evidence"])}
        if not existing:
            self.worker_inventory()
        row, submit = self.journal.reserve(
            "worker",
            request_id,
            {"revision": self.worker_revision},
            self.settings.max_workers,
        )
        if not submit:
            if row and row["evidence"]:
                return {"worker": json.loads(row["evidence"])}
            raise Conflict("Worker capacity unavailable")
        item = self.workers.create(request_id)
        if item.request_id != request_id:
            raise Conflict("Provider returned another VM request")
        evidence = worker_data(item)
        self.journal.record(
            "worker",
            request_id,
            item.reference,
            "terminal" if item.state == WorkerState.TERMINATED else "active",
            evidence,
        )
        return {"worker": evidence}

    def terminate_worker(self, ref, request_id, expires, nonce, proof):
        row = self.journal.row("worker", ref=ref)
        at = int(time.time())
        if (
            not self.settings.worker_stop_key
            or self.workers is None
            or not row
            or row["id"] != request_id
            or type(expires) is not int
            or not at <= expires <= at + 20
            or not isinstance(nonce, str)
            or not re.fullmatch(r"[0-9a-f]{32}", nonce)
            or not isinstance(proof, str)
            or not hmac.compare_digest(
                proof,
                worker_stop_signature(
                    self.settings.worker_stop_key,
                    self.settings.deployment,
                    ref,
                    request_id,
                    expires,
                    nonce,
                ),
            )
            or not self.journal.consume_worker_stop_permit(nonce, expires, at)
        ):
            raise HTTPException(403, "Invalid Hub idle-worker authorization")
        if row["state"] != "terminal":
            self.workers.terminate(ref, request_id=request_id)
        return {"accepted": True}

    def object_scope(self, bucket, key, operation):
        if (
            not isinstance(key, str)
            or len(key.encode()) > 1024
            or any(
                not re.fullmatch(r"[a-zA-Z0-9_:.@=+-]+", segment)
                or segment in {".", ".."}
                for segment in key.split("/")
            )
        ):
            raise ValueError("Invalid object key")
        if bucket == self.settings.artifact_bucket and under(
            key, self.settings.artifact_prefix
        ):
            return
        if (
            operation in {"read", "size"}
            and bucket == self.settings.history_bucket
            and under(key, self.settings.history_prefix)
        ):
            return
        raise ValueError("Object is outside this deployment's scope")

    def object_grant(
        self,
        operation,
        bucket,
        key,
        expires,
        content_length=None,
        filename=None,
        write_once=False,
    ):
        self.object_scope(bucket, key, operation)
        if type(expires) is not int or not 1 <= expires <= 300:
            raise ValueError("Invalid object grant duration")
        params = {"Bucket": bucket, "Key": key}
        if operation == "size":
            return {"size": self.objects.head_object(**params)["ContentLength"]}
        if type(write_once) is not bool or write_once and operation != "write":
            raise ValueError("Invalid object write condition")
        if (
            operation == "write"
            and type(content_length) is int
            and 0 <= content_length <= 5 * 1024**3
        ):
            params["ContentLength"] = content_length
            if write_once:
                params["IfNoneMatch"] = "*"
            return {
                "url": self.objects.generate_presigned_url(
                    "put_object",
                    Params=params,
                    ExpiresIn=expires,
                )
            }
        if (
            operation == "download"
            and isinstance(filename, str)
            and re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", filename)
        ):
            params.update(
                ResponseContentDisposition=f'attachment; filename="{filename}"',
                ResponseContentType="application/json",
                ResponseCacheControl="private, no-store",
            )
        elif operation != "read":
            raise ValueError("Unsupported object operation or invalid grant parameters")
        return {
            "url": self.objects.generate_presigned_url(
                "get_object", Params=params, ExpiresIn=expires
            )
        }

    def delete_object(self, bucket, key):
        self.object_scope(bucket, key, "delete")
        self.objects.delete_object(Bucket=bucket, Key=key)
        return {"accepted": True}


def create_app(runtime):
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    async_operations = {
        "compute/launch": runtime.launch,
        "compute/find": runtime.find,
        "compute/find-stopped": runtime.find_stopped,
        "compute/inspect": runtime.inspect,
        "compute/cancel": runtime.cancel,
        "compute/list": runtime.executions,
    }
    sync_operations = {
        "workers/create": runtime.create_worker,
        "workers/list": lambda: {"workers": runtime.worker_inventory()},
        "workers/terminate": runtime.terminate_worker,
        "objects/grant": runtime.object_grant,
        "objects/delete": runtime.delete_object,
    }

    @app.get("/health")
    async def health():
        return {"status": "ready", "contract": "v1"}

    @app.post(API_PATH + "/{operation:path}")
    async def dispatch(operation: str, request: Request):
        token = request.headers.get("Authorization", "").encode()
        operator = hmac.compare_digest(
            token, f"Bearer {runtime.settings.token}".encode()
        )
        object_client = runtime.settings.object_token and hmac.compare_digest(
            token, f"Bearer {runtime.settings.object_token}".encode()
        )
        object_delete = runtime.settings.object_delete_token and hmac.compare_digest(
            token, f"Bearer {runtime.settings.object_delete_token}".encode()
        )
        if not operator and not object_client and not object_delete:
            raise HTTPException(401, "Invalid infrastructure credentials")
        if operation == "objects/delete" and not object_delete:
            raise HTTPException(
                403, "Object deletion requires separate Hub credentials"
            )
        if operation == "objects/grant" and not object_client:
            raise HTTPException(
                403, "Infrastructure control credentials cannot grant objects"
            )
        if not operator and not operation.startswith("objects/"):
            raise HTTPException(
                403, "Object credentials cannot manage compute resources"
            )
        data = bytearray()
        async with aclosing(request.stream()) as chunks:
            async for chunk in chunks:
                data.extend(chunk)
            if len(data) > 8192:
                raise HTTPException(413, "Request too large")
        try:
            payload = json.loads(data)
            if not isinstance(payload, dict):
                raise ValueError("Expected a JSON object")
            if payload.pop("deployment", None) != runtime.settings.deployment:
                raise HTTPException(403, "Invalid deployment")
            if operation in async_operations:
                answer = await async_operations[operation](**payload)
            elif operation in sync_operations:
                answer = await asyncio.to_thread(sync_operations[operation], **payload)
            else:
                raise HTTPException(404, "Unknown infrastructure operation")
            response = JSONResponse(answer, headers={"Cache-Control": "no-store"})
            if len(response.body) > MAX_RESPONSE_BYTES:
                raise Conflict("Infrastructure inventory exceeds the response limit")
            return response
        except HTTPException:
            raise
        except Conflict as exc:
            raise HTTPException(409, str(exc)) from None
        except (ValueError, TypeError):
            raise HTTPException(400, "Invalid infrastructure inputs") from None
        except Exception as exc:
            logger.warning("Infrastructure operation failed (%s)", type(exc).__name__)
            raise HTTPException(503, "Infrastructure evidence unavailable") from None

    return app
