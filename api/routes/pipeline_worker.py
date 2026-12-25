"""Job capabilities for the isolated history worker. It has no Hub DB or AWS role."""

import asyncio
from contextlib import aclosing
import os

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field, ValidationError
from api.cloud_compute import utc_now
from api.database import get_db
from api.job_capabilities import lock_worker_job, object_grant_ttl, reserve_object_grant
from infra.aws.storage import S3ObjectStore
from infra.history_incremental import ALLOW_ARCHIVE_GAPS, ARCHIVE_GAPS
from infra.history_layout import DAILY_PATH, load_layout, read_json
from infra.history_pipeline import TASK_NAME, candidate_limit_mib, staging_bucket
from infra.job_capability import accepts_job_token
from infra.pipeline_execution import CAPABILITY_PURPOSE, OPTIONS, UPLOADS

router = APIRouter(prefix="/api/internal/v1/history-worker", include_in_schema=False)


class Command(BaseModel):
    ref: str = Field(max_length=256)
    key: str = Field(default="", max_length=300)
    size: int = Field(default=0, ge=0, le=2 * 1024**3)
    checksum: str | None = Field(default=None, pattern=r"^[A-Za-z0-9+/]{43}=$")
    progress: int = Field(default=0, ge=0, le=100)


def history_key(job, key):
    if not DAILY_PATH.fullmatch(key):
        raise HTTPException(403, "Partition is outside this job")
    _, _, symbol, series, filename = key.split("/")
    request = job.request
    selected = (
        {f"kline_{interval}" for interval in request["timeframes"]}
        if "klines" in request["data_types"]
        else set()
    )
    selected |= {
        name for name in ("open_interest", "bookDepth") if name in request["data_types"]
    }
    if "aggTrades" in request["data_types"] or request["enrich_only"]:
        selected.update({"kline_1m", "aggTrade", "klines_1s"})
    retry = request.get(ALLOW_ARCHIVE_GAPS) is True and key in request.get(
        "retry_partitions", ()
    )
    if (
        symbol not in request["symbols"]
        or series not in selected
        or not (request["start_date"] <= filename[:-8] <= request["end_date"] or retry)
    ):
        raise HTTPException(403, "Partition is outside this job")
    return series


def candidate_key(job, key):
    if key in {"candidate.json", "catalog.json"}:
        return f"candidates/{job.task_id}/{key}"
    history_key(job, key)
    if (
        missing := job.request.get("missing_partitions")
    ) is not None and key not in missing:
        raise HTTPException(403, "The base version owns this partition")
    return f"candidates/{job.task_id}/{key}"


def signed_object(job, action, command):
    store = S3ObjectStore()
    if action == "read":
        if not job.request.get("enrich_only") or history_key(job, command.key) not in {
            "kline_1m",
            "aggTrade",
        }:
            raise HTTPException(403, "Input is outside this job")
        version = job.request["source_version"]
        if version != job.launch_config.get("historyVersion"):
            raise HTTPException(409, "History version is no longer available")
        bucket = os.environ["CLOUD_HISTORY_BUCKET"]
        prefix = os.getenv("CLOUD_HISTORY_PREFIX", "history").strip("/")
        layout = load_layout(store, bucket, prefix, version)
        origin = layout["partitions"].get(command.key, layout["base"])
        key = "/".join(filter(None, (prefix, origin, command.key)))
        method, params = "get_object", {"Bucket": bucket, "Key": key}
    else:
        key = candidate_key(job, command.key)
        if not command.size or (
            command.key.endswith(".json") and command.size > 4 * 1024**2
        ):
            raise HTTPException(422, "Invalid object length")
        method, params = (
            "put_object",
            {
                "Bucket": staging_bucket(),
                "Key": key,
                "ContentLength": command.size,
                "IfNoneMatch": "*",
            },
        )
        if command.checksum:
            params["ChecksumSHA256"] = command.checksum
    ttl = object_grant_ttl(job.deadline, utc_now(), maximum_seconds=120)
    return store.client.generate_presigned_url(method, Params=params, ExpiresIn=ttl)


def verify_candidate(task_id, request, uploads):
    from infra.aws.history_promotion import candidate_checksums, validate_candidate

    store = S3ObjectStore()
    bucket, prefix = staging_bucket(), f"candidates/{task_id}/"
    manifest = read_json(store, bucket, prefix + "candidate.json")
    if manifest["request"] != request or not isinstance(manifest["objects"], dict):
        raise HTTPException(409, "The candidate does not match the admitted job")
    try:
        objects = validate_candidate(manifest)
        checksums = candidate_checksums(
            manifest, objects, required=request.get("auto_publish", False)
        )
    except ValueError as exc:
        raise HTTPException(
            409, "The candidate has incomplete or invalid partitions"
        ) from exc
    for key, expected_size in {
        **objects,
        "catalog.json": uploads.get("catalog.json", 0),
    }.items():
        if not expected_size or uploads.get(key) != expected_size:
            raise HTTPException(409, "The candidate cites unapproved uploads")
        item = store.client.head_object(
            Bucket=bucket, Key=prefix + key, ChecksumMode="ENABLED"
        )
        if item["ContentLength"] != expected_size:
            raise HTTPException(409, "The candidate contains an incomplete object")
        if key in checksums and item.get("ChecksumSHA256") != checksums[key]:
            raise HTTPException(409, "The candidate checksum does not match S3")
    if request.get(ALLOW_ARCHIVE_GAPS) is True and set(uploads) != (
        set(objects) | {"catalog.json", "candidate.json"}
    ):
        raise HTTPException(409, "The partial candidate has unaccounted uploads")
    result = {
        "candidate": f"s3://{bucket}/{prefix}",
        "objects": len(objects),
        "bytes": sum(objects.values()),
    }
    if request.get(ALLOW_ARCHIVE_GAPS) is True:
        gaps = manifest[ARCHIVE_GAPS]
        deferred = len(request.get("deferred_partitions", []))
        result.update(
            {
                ARCHIVE_GAPS: gaps,
                "deferred_partitions_count": deferred,
                "coverage": (
                    "deferred"
                    if not objects
                    else "partial"
                    if gaps or deferred
                    else "complete"
                ),
            }
        )
    if request.get("auto_publish"):
        result["publication"] = "pending"
    return result


@router.post("/{task_id}/{operation}")
async def pipeline_command(
    task_id: str,
    operation: str,
    request: Request,
    authorization: str = Header(default=""),
    db=Depends(get_db),
):
    if os.getenv("HUB_PIPELINE_ISOLATED", "false").lower() != "true":
        raise HTTPException(404)
    if not accepts_job_token(
        CAPABILITY_PURPOSE,
        task_id,
        os.getenv("HUB_PIPELINE_SIGNING_KEY", ""),
        authorization,
    ):
        raise HTTPException(403, "Invalid job capability")
    if operation not in {"claim", "progress", "read", "write", "complete"}:
        raise HTTPException(404)
    data = bytearray()
    async with aclosing(request.stream()) as chunks:
        async for chunk in chunks:
            if len(chunk) + len(data) > 4096:
                raise HTTPException(413, "Job command is too large")
            data.extend(chunk)
    try:
        command = Command.model_validate_json(data)
    except ValidationError as exc:
        raise HTTPException(422, "Invalid job command") from exc
    now = utc_now()
    job, task = await lock_worker_job(
        db,
        task_id,
        command.ref,
        workload=TASK_NAME,
        admitted=lambda job: job.request.get(OPTIONS, {}).get("isolated"),
        now=now,
    )
    if task.status in {"COMPLETED", "SUCCESS"}:
        if operation == "complete":
            return {"accepted": True}
        raise HTTPException(409, "Job is terminal")
    params = {
        key: value
        for key, value in job.request.items()
        if key not in {OPTIONS, UPLOADS}
    }
    if operation == "claim":
        if job.claimed_at is None:
            job.claimed_at = now
        task.status = "RUNNING"
        result = {
            "params": params,
            "bucket": staging_bucket(),
            "max_mib": candidate_limit_mib(),
        }
    elif job.claimed_at is None:
        raise HTTPException(409, "The execution must claim this job")
    elif operation in {"read", "write"}:
        if operation == "write":
            candidate_key(job, command.key)
            uploads = reserve_object_grant(
                job.request.get(UPLOADS, {}),
                command.key,
                command.size,
                max_objects=5002,
                max_bytes=(candidate_limit_mib() + 8) * 1024**2,
            )
            job.request = {**job.request, UPLOADS: uploads}
        result = {
            "url": await asyncio.to_thread(signed_object, job, operation, command)
        }
    elif operation == "progress":
        task.results = {
            "progress": max((task.results or {}).get("progress", 0), command.progress)
        }
        result = {"accepted": True}
    else:
        task.results = await asyncio.to_thread(
            verify_candidate, task_id, params, job.request.get(UPLOADS, {})
        )
        task.status = "COMPLETED"
        task.completed_at = now
        result = {"accepted": True}
    job.heartbeat_at = now
    await db.commit()
    return result
