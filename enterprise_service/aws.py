"""AWS bindings for the standalone Enterprise process."""

import os
from pathlib import Path

from botocore.config import Config
import boto3

from enterprise_service.journal import Journal
from enterprise_service.service import Runtime, Settings, create_app
from infra.aws.compute import FargateProvider, launch_config_from_env
from infra.aws.trading import EC2TradingWorkers


def app_factory():
    deployment = os.environ["HUB_ENTERPRISE_DEPLOYMENT"]
    token_file = Path(os.environ["ENTERPRISE_TOKEN_FILE"])
    profiles = frozenset(
        tuple(map(int, profile.split(":")))
        for profile in os.environ["ENTERPRISE_COMPUTE_PROFILES"].split(",")
    )
    settings = Settings(
        deployment,
        token_file.read_text(encoding="utf-8").strip(),
        profiles,
        int(os.getenv("ENTERPRISE_MAX_COMPUTE", "0")),
        int(os.getenv("ENTERPRISE_MAX_WORKERS", "0")),
        int(os.getenv("ENTERPRISE_MAX_COMPUTE_SECONDS", "14400")),
        os.environ["CLOUD_ARTIFACT_BUCKET"],
        os.getenv("CLOUD_ARTIFACT_PREFIX", "artifacts"),
        os.environ["CLOUD_HISTORY_BUCKET"],
        os.getenv("CLOUD_HISTORY_PREFIX", "candles"),
        Path(os.environ["ENTERPRISE_OBJECT_TOKEN_FILE"])
        .read_text(encoding="utf-8")
        .strip(),
        os.getenv("HUB_ENTERPRISE_WORKER_STOP_KEY", ""),
        os.getenv("HUB_ENTERPRISE_OBJECT_DELETE_TOKEN", ""),
    )
    compute_config = launch_config_from_env()
    region = compute_config["region"]
    compute_config["tags"] = [
        {"key": "DepthSightComputeDeployment", "value": deployment}
    ]
    session = boto3.Session(region_name=region)
    config = Config(
        connect_timeout=3, read_timeout=5, retries={"total_max_attempts": 1}
    )
    if (
        session.client("sts", config=config).get_caller_identity()["Account"]
        != os.environ["AWS_ACCOUNT_ID"]
    ):
        raise ValueError("Configured AWS account does not match the service identity")
    compute = FargateProvider(
        lambda selected: session.client("ecs", region_name=selected, config=config)
    )
    workers = None
    worker_revision = ""
    if settings.max_workers:
        fleet = os.environ["HUB_TRADING_STACK"]
        template = os.environ["HUB_TRADING_TEMPLATE"]
        version = os.environ["HUB_TRADING_TEMPLATE_VERSION"]
        subnet = os.environ["HUB_TRADING_SUBNET"]
        worker_revision = f"{region}:{fleet}:{template}:{version}:{subnet}"
        workers = EC2TradingWorkers(
            session.client("ec2", config=config), fleet, template, version, subnet
        )
    objects = session.client(
        "s3", config=config.merge(Config(signature_version="s3v4"))
    )
    return create_app(
        Runtime(
            settings,
            Journal(os.environ["ENTERPRISE_STATE_PATH"], deployment),
            compute,
            compute_config,
            workers,
            worker_revision,
            objects,
        )
    )
