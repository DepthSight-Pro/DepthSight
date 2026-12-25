"""Exercise the compute control plane against the isolated Compose lab."""

import argparse
import asyncio
import json
import logging
import os
import ssl
from datetime import timedelta
from time import perf_counter
from urllib.error import URLError
from urllib.request import urlopen


def require_lab():
    endpoint = os.getenv("AWS_ENDPOINT_URL")
    expected = {
        "DEPTHSIGHT_AWS_LAB": "isolated-compose",
        "AWS_EC2_METADATA_DISABLED": "true",
        "POSTGRES_HOST": "postgres",
        "POSTGRES_DB": "aws_lab",
        "REDIS_HOST": "redis",
        "ACTIVE_TRADING_ENVIRONMENT": "testnet",
        "MINING_SETTLEMENT_ENABLED": "false",
    }
    if endpoint == "http://emulator:5000":
        expected["AWS_ACCESS_KEY_ID"] = "lab-fixture-key"
    elif endpoint == "https://127.0.0.1:9297":
        root = "/home/emulator/.aws/emulator/9297"
        expected.update(
            {
                "AWS_ACCESS_KEY_ID": "",
                "AWS_SECRET_ACCESS_KEY": "",
                "AWS_CONFIG_FILE": f"{root}/config",
                "AWS_CA_BUNDLE": f"{root}/ca.pem",
                "AWS_SHARED_CREDENTIALS_FILE": f"{root}/emulator_credentials",
            }
        )
    else:
        raise SystemExit("The cloud endpoint must belong to the isolated Docker lab.")
    if any(os.getenv(key) != value for key, value in expected.items()) or any(
        name.startswith("AWS_ENDPOINT_URL_") for name in os.environ
    ):
        raise SystemExit("Run this command through the isolated Docker lab.")


def aws(service, *, unreachable=False):
    import boto3
    from botocore.config import Config

    return boto3.client(
        service,
        endpoint_url="http://emulator:5001"
        if unreachable
        else os.environ["AWS_ENDPOINT_URL"],
        config=Config(
            connect_timeout=2,
            read_timeout=5 if unreachable else 60,
            retries={"total_max_attempts": 1},
            s3={"addressing_style": "path"},
        ),
    )


def inventory():
    cloud = aws("ec2")
    (vpc,) = cloud.describe_vpcs(
        Filters=[{"Name": "tag:Name", "Values": ["depthsight-test"]}]
    )["Vpcs"]
    filters = [{"Name": "vpc-id", "Values": [vpc["VpcId"]]}]
    (subnet,) = cloud.describe_subnets(Filters=filters)["Subnets"]
    (default_group,) = cloud.describe_security_groups(Filters=filters)["SecurityGroups"]
    return {
        "provider": "aws",
        "region": "us-east-1",
        "cluster": "depthsight-test",
        "taskDefinition": "depthsight-test:1",
        "launchType": "FARGATE",
        "platformVersion": "1.4.0",
        "count": 1,
        "networkConfiguration": {
            "awsvpcConfiguration": {
                "subnets": [subnet["SubnetId"]],
                "securityGroups": [default_group["GroupId"]],
                "assignPublicIp": "DISABLED",
            }
        },
        "tags": [{"key": "DepthSightComputeDeployment", "value": "depthsight-test"}],
    }


async def prepare():
    from botocore.exceptions import EndpointConnectionError, NoCredentialsError

    from api.database import AsyncSessionLocal
    from api.models import User
    from api.redis_client import get_redis_client

    for attempt in range(30):
        try:
            if os.environ["AWS_ENDPOINT_URL"].startswith("https:"):
                context = ssl.create_default_context(cafile=os.environ["AWS_CA_BUNDLE"])
                with urlopen(
                    f"{os.environ['AWS_ENDPOINT_URL']}/__admin/health",
                    timeout=3,
                    context=context,
                ) as response:
                    assert response.read() == b"ok"
                assert aws("sts").get_caller_identity()["Account"] == "000000000000"
            cloud = aws("ec2")
            cloud.describe_vpcs()
            break
        except (
            EndpointConnectionError,
            NoCredentialsError,
            FileNotFoundError,
            URLError,
        ):
            if attempt == 29:
                raise
            await asyncio.sleep(1)
    vpc = cloud.create_vpc(
        CidrBlock="10.42.0.0/16",
        TagSpecifications=[
            {
                "ResourceType": "vpc",
                "Tags": [{"Key": "Name", "Value": "depthsight-test"}],
            }
        ],
    )["Vpc"]
    cloud.create_subnet(VpcId=vpc["VpcId"], CidrBlock="10.42.5.0/24")
    ecs = aws("ecs")
    ecs.create_cluster(clusterName="depthsight-test")
    ecs.register_task_definition(
        family="depthsight-test",
        networkMode="awsvpc",
        requiresCompatibilities=["FARGATE"],
        cpu="1024",
        memory="2048",
        containerDefinitions=[
            {
                "name": "turbo",
                "image": "fixture/test:local",
                "essential": True,
            }
        ],
    )
    aws("s3").create_bucket(Bucket=os.environ["CLOUD_ARTIFACT_BUCKET"])
    async with AsyncSessionLocal.begin() as db:
        db.add(
            User(
                username="aws-lab",
                email="aws-lab@example.test",
                hashed_password="fixture",
                is_active=True,
            )
        )
    client = await get_redis_client()
    async with client:
        assert await client.ping()
    print("PostgreSQL, Redis, ECS, EC2 inventory and S3 reachable")


async def enqueue():
    from sqlalchemy import select

    from api.cloud_compute import (
        ComputeUnavailable,
        budget_usage,
        hold_compute_lock,
        reserve_job,
        utc_now,
    )
    from api.database import AsyncSessionLocal
    from api.models import User

    async def submit():
        try:
            async with AsyncSessionLocal.begin() as db:
                user_id = await db.scalar(
                    select(User.id).where(User.username == "aws-lab")
                )
                await hold_compute_lock(db)
                return await reserve_job(
                    db, user_id, {}, 1, task_type="lab", resource_class="small"
                )
        except ComputeUnavailable as exc:
            assert "busy" in str(exc) or "budget" in str(exc)
            return None

    # Each reservation is about 10,625 µUSD. Set a ceiling that permits one
    # even if both requests pass the advisory lock in separate transactions.
    async with AsyncSessionLocal() as db:
        os.environ["HUB_COMPUTE_MONTHLY_MICROUSD"] = str(
            20_000 + await budget_usage(db, utc_now())
        )
    (task,) = [task for task in await asyncio.gather(submit(), submit()) if task]
    print(task)


async def tick():
    from infra.aws.compute import FargateProvider
    from infra.compute_dispatcher import dispatch_tick

    await dispatch_tick(inventory(), FargateProvider(lambda _: aws("ecs")))


async def unavailable(task_id):
    from api.cloud_compute import LAUNCHING
    from api.database import AsyncSessionLocal
    from api.models import CloudComputeJob
    from infra.aws.compute import FargateProvider
    from infra.compute_dispatcher import dispatch_tick

    await dispatch_tick(
        inventory(), FargateProvider(lambda _: aws("ecs", unreachable=True))
    )
    async with AsyncSessionLocal() as db:
        job = await db.get(CloudComputeJob, task_id)
        assert job.state == LAUNCHING and job.attempts == 1 and not job.execution_ref
        assert job.reserved_microusd > 0
    assert not aws("ecs").list_tasks(cluster=inventory()["cluster"])["taskArns"]
    print(
        json.dumps(
            {
                "scenario": "unavailable_ecs",
                "task": task_id,
                "reservation_retained": True,
            }
        )
    )


async def work(task_id, *, hold, duplicate):
    from api.cloud_compute import claim_execution
    from api.database import AsyncSessionLocal
    from api.redis_client import get_redis_client
    from infra.compute_worker import archive_result, persist_result

    async with AsyncSessionLocal.begin() as db:
        job = await claim_execution(db, task_id)
        if duplicate:
            assert job is None
            return
        assert job and job.execution_ref
        user_id = job.user_id
    if hold:
        await asyncio.sleep(180)
        raise AssertionError("Test harness did not kill the worker")

    client = await get_redis_client()
    async with client:
        count = await client.incr(f"lab:execution:{task_id}")
        assert count == 1
    result = {"executions": count, "payload": "u" * 1_048_576}
    assert await persist_result(task_id, user_id, result, None)
    await archive_result(task_id, user_id, result)


async def wait_claim(task_id):
    from api.database import AsyncSessionLocal
    from api.models import CloudComputeJob

    for _ in range(30):
        async with AsyncSessionLocal() as db:
            if (await db.get(CloudComputeJob, task_id)).claimed_at:
                return
        await asyncio.sleep(1)
    raise AssertionError("No durable ownership recorded by the test worker")


async def finish(task_id, scenario):
    from types import SimpleNamespace

    from fastapi import Response
    from sqlalchemy import select

    from api.cloud_compute import CLOSED, utc_now
    from api.database import AsyncSessionLocal
    from api.models import CloudComputeJob, Task
    from api.routes.tasks import get_cloud_result_artifact

    cluster = inventory()["cluster"]
    ecs = aws("ecs")
    async with AsyncSessionLocal.begin() as db:
        job = await db.get(CloudComputeJob, task_id)
        ref, user_id = job.execution_ref, job.user_id
        if scenario == "crash":
            # Simulate elapsed time after the container was positively killed.
            job.heartbeat_at = utc_now() - timedelta(seconds=100)
    if scenario == "success":
        ecs.stop_task(cluster=cluster, task=ref, reason="Lab worker exited normally")
    for _ in range(20):
        await tick()
        async with AsyncSessionLocal() as db:
            if (await db.get(CloudComputeJob, task_id)).state == CLOSED:
                break
        await asyncio.sleep(1)
    else:
        raise AssertionError(
            "Compute dispatcher did not close the task after ECS stopped it"
        )
    assert not ecs.list_tasks(cluster=cluster)["taskArns"]
    async with AsyncSessionLocal() as db:
        task = await db.scalar(
            select(Task).where(Task.task_id == task_id, Task.user_id == user_id)
        )
        job = await db.get(CloudComputeJob, task_id)
        assert job.spent_microusd > 0
        if scenario == "success":
            assert task.status == "COMPLETED"
            signed = await get_cloud_result_artifact(
                task_id, Response(), SimpleNamespace(id=user_id), db
            )
            url = signed["data"]["url"]
            assert url.startswith(os.environ["AWS_ENDPOINT_URL"] + "/")
            context = ssl.create_default_context(cafile=os.getenv("AWS_CA_BUNDLE"))
            with urlopen(url, timeout=5, context=context) as response:
                assert json.load(response) == task.results
        else:
            assert task.status == "FAILED" and job.result_artifact is None
        print(
            json.dumps(
                {
                    "scenario": scenario,
                    "task": task_id,
                    "active_ecs_tasks": 0,
                    "status": task.status,
                    "charged_microusd": job.spent_microusd,
                }
            )
        )


async def load(users, intensity):
    import httpx
    from sqlalchemy import select

    from api.database import AsyncSessionLocal
    from api.models import User
    from api.redis_client import get_redis_client
    from api.security import create_access_token

    rounds, concurrency = {"idle": (1, 1), "normal": (2, 8), "burst": (5, 16)}[
        intensity
    ]
    async with AsyncSessionLocal.begin() as db:
        db.add_all(
            User(
                username=f"lab-load-{users}-{index}",
                email=f"lab-load-{users}-{index}@example.test",
                hashed_password="fixture",
                is_active=True,
            )
            for index in range(users)
        )
    client = await get_redis_client()
    active = asyncio.Semaphore(concurrency)

    async def sample(http, index):
        async with active:
            start = perf_counter()
            name = f"lab-load-{users}-{index}"
            if index % 4:
                token = create_access_token({"sub": name})
                reply = await http.get(
                    "/api/v1/tasks/all", headers={"Authorization": f"Bearer {token}"}
                )
                assert reply.status_code == 200 and reply.json()["data"]["total"] == 0
                await client.hset("lab:research", name, intensity)
            else:
                async with AsyncSessionLocal() as db:
                    user_id = await db.scalar(
                        select(User.id).where(User.username == name)
                    )
                    assert user_id is not None
                await client.hset("lab:trading", str(user_id), intensity)
            return round((perf_counter() - start) * 1000, 3)

    started = perf_counter()
    samples = []
    async with (
        client,
        httpx.AsyncClient(
            base_url="http://hub-api:8000", timeout=15, trust_env=False
        ) as http,
    ):
        for _ in range(rounds):
            samples.extend(
                await asyncio.gather(*(sample(http, i) for i in range(users)))
            )
        research = await client.hlen("lab:research")
        trading = await client.hlen("lab:trading")
        await client.delete("lab:research", "lab:trading")
    assert research + trading == users
    samples.sort()
    print(
        json.dumps(
            {
                "scenario": "hub_api_postgres_redis_synthetic",
                "users": users,
                "intensity": intensity,
                "requests": len(samples),
                "research_users": research,
                "trading_users": trading,
                "seconds": round(perf_counter() - started, 3),
                "p50_ms": samples[(len(samples) - 1) // 2] if samples else None,
                "p95_ms": samples[(len(samples) * 95 - 1) // 100] if samples else None,
            }
        )
    )


def main():
    require_lab()
    for logger_name in ("botocore", "httpcore", "httpx", "urllib3"):
        logging.getLogger(logger_name).setLevel(logging.WARNING)
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in (
        "prepare",
        "enqueue",
        "tick",
        "work",
        "wait-claim",
        "finish",
        "load",
        "unavailable",
    ):
        arg = commands.add_parser(command)
        if command in {"work", "wait-claim", "finish", "unavailable"}:
            arg.add_argument("task_id")
        if command == "work":
            flags = arg.add_mutually_exclusive_group()
            flags.add_argument("--hold", action="store_true")
            flags.add_argument("--duplicate", action="store_true")
        if command == "finish":
            arg.add_argument("scenario", choices=("success", "crash"))
        if command == "load":
            arg.add_argument("users", type=int, choices=(0, 10, 100, 500, 1000))
            arg.add_argument("intensity", choices=("idle", "normal", "burst"))
    args = vars(parser.parse_args())
    command = args.pop("command")
    actions = {
        "prepare": prepare,
        "enqueue": enqueue,
        "tick": tick,
        "work": work,
        "wait-claim": wait_claim,
        "finish": finish,
        "load": load,
        "unavailable": unavailable,
    }
    asyncio.run(actions[command](**args))


if __name__ == "__main__":
    main()
