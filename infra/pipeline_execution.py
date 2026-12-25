"""Settings and scoped token format for operator history jobs."""

import os
from datetime import date, datetime

from infra.job_capability import issue_job_token

PROFILE_CLASSES = {
    "economy": (2, 16384, 210_000, 3600),
    "standard": (4, 16384, 310_000, 3600),
    "expanded": (4, 24576, 360_000, 3600),
    "maximum": (8, 32768, 800_000, 3600),
}
POLICIES = {"ON_DEMAND", "SPOT_ONLY", "SPOT_PREFERRED"}
OPTIONS = "_pipeline_execution"
UPLOADS = "_worker_uploads"
CAPABILITY_PURPOSE = "history-worker"


def token_for(task_id, secret):
    return issue_job_token(CAPABILITY_PURPOSE, task_id, secret)


def settings(now: datetime):
    profile = os.getenv("HUB_PIPELINE_PROFILE", "baseline").strip().lower()
    if profile == "baseline":
        profile = "maximum"
    if profile not in PROFILE_CLASSES:
        raise ValueError("Unknown operator Data Pipeline profile")
    policy = os.getenv("HUB_PIPELINE_CAPACITY", "ON_DEMAND").strip().upper()
    if policy not in POLICIES:
        raise ValueError("Invalid Data Pipeline capacity policy")
    disk = int(os.getenv("HUB_PIPELINE_DISK_GIB", "20"))
    timeout = int(os.getenv("HUB_PIPELINE_RUN_SECONDS", "3600"))
    disk_rate = int(os.getenv("HUB_PIPELINE_DISK_RATE_MICROUSD_GIB_HOUR", "0"))
    public_ip = os.getenv("HUB_ECS_PUBLIC_IP", "DISABLED") == "ENABLED"
    if not (
        20 <= disk <= 200 and 60 <= timeout <= 21600 and 0 <= disk_rate <= 1_000_000
    ):
        raise ValueError(
            "Data Pipeline disk, price or timeout is outside configured bounds"
        )
    if disk > 20 and not disk_rate:
        raise ValueError("Set the regional rate for additional Fargate scratch space")
    isolated = os.getenv("HUB_PIPELINE_ISOLATED", "false").lower() == "true"
    if policy != "ON_DEMAND":
        if not isolated:
            raise ValueError("Spot requires the isolated Data Pipeline worker")
        spot_rate = read_spot_rate(now, PROFILE_CLASSES[profile][:2])
    else:
        spot_rate = 0
    return profile, {
        "capacity": policy,
        "disk_gib": disk,
        "public_ip": public_ip,
        "timeout_seconds": timeout,
        "spot_rate": spot_rate,
        "disk_rate": disk_rate,
        "isolated": isolated,
    }


def read_spot_rate(now, shape):
    region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")
    if not region or os.getenv("HUB_PIPELINE_SPOT_RATE_REGION") != region:
        raise ValueError("Set a Spot rate for the AWS deployment region")
    try:
        expiry = date.fromisoformat(os.environ["HUB_PIPELINE_SPOT_RATE_VALID_UNTIL"])
        cpu = int(os.environ["HUB_PIPELINE_SPOT_CPU_MICROUSD_HOUR"])
        memory = int(os.environ["HUB_PIPELINE_SPOT_MEMORY_MICROUSD_GIB_HOUR"])
    except (KeyError, ValueError) as exc:
        raise ValueError("Configure a dated Spot CPU and memory rate") from exc
    if not 0 <= (expiry - now.date()).days <= 14 or not all(
        0 < value <= 1_000_000 for value in (cpu, memory)
    ):
        raise ValueError("The configured Spot rate is expired or invalid")
    return cpu * shape[0] + memory * (shape[1] // 1024)
