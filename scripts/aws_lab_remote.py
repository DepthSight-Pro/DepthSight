"""Run one bounded, explicitly authorized Fargate smoke test in a sandbox account."""

import argparse
import json
import os
import re
import signal
from time import monotonic, sleep


TAG = "DepthSightAcceptance"


def plan(args):
    if (
        not re.fullmatch(r"[0-9]{12}", args.account)
        or not re.fullmatch(r"[a-z]{2}(?:-[a-z]+)+-[0-9]", args.region)
        or not re.fullmatch(r"ds-lab-[a-z0-9-]{4,32}", args.name)
        or not re.fullmatch(r"[a-f0-9]{32}", args.run_id)
        or not re.fullmatch(r"subnet-[a-f0-9]+", args.subnet)
        or not re.fullmatch(r"sg-[a-f0-9]+", args.security_group)
        or not 1 <= args.revision <= 100000
    ):
        raise ValueError("Use a dedicated sandbox account and a ds-lab-* deployment")
    estimate = (args.rate_microusd_hour * 300 + 3599) // 3600
    if not 0 < estimate <= args.cap_microusd <= 100_000:
        raise ValueError("The five-minute estimate must fit the cap (maximum $0.10)")
    arn = f"arn:aws:ecs:{args.region}:{args.account}:"
    return {
        "cluster": f"{arn}cluster/{args.name}",
        "definition": f"{arn}task-definition/{args.name}:{args.revision}",
        "estimated_microusd": estimate,
        "duration_estimated_seconds": 300,
        "cpu": 256,
        "memory_mib": 512,
        "max_tasks": 1,
        "run_id": args.run_id,
    }


def owned_tasks(ecs, config):
    pager = ecs.get_paginator("list_tasks")
    for page in pager.paginate(cluster=config["cluster"], startedBy=config["run_id"]):
        if refs := page.get("taskArns"):
            result = ecs.describe_tasks(
                cluster=config["cluster"], tasks=refs, include=["TAGS"]
            )
            for task in result["tasks"]:
                if (
                    task["startedBy"] != config["run_id"]
                    or task["taskDefinitionArn"] != config["definition"]
                    or {"key": TAG, "value": config["run_id"]}
                    not in task.get("tags", [])
                ):
                    raise ValueError(
                        "Run ID matched a task belonging to another operation"
                    )
                yield task


def confirm_definition(ecs, args, config):
    reply = ecs.describe_task_definition(
        taskDefinition=config["definition"], include=["TAGS"]
    )
    task = reply["taskDefinition"]
    (container,) = task["containerDefinitions"]
    image = rf"{args.account}\.dkr\.ecr\.{args.region}\.amazonaws\.com/{args.name}@sha256:[a-f0-9]{{64}}"
    if (
        {"key": TAG, "value": "sandbox"} not in reply.get("tags", [])
        or task["networkMode"] != "awsvpc"
        or "FARGATE" not in task["requiresCompatibilities"]
        or task["cpu"] != "256"
        or task["memory"] != "512"
        or task.get("taskRoleArn")
        or task.get("volumes")
        or task.get("ephemeralStorage", {}).get("sizeInGiB", 20) != 20
        or container.get("entryPoint")
        or container.get("restartPolicy", {}).get("enabled", False)
        or any(
            container.get(field)
            for field in (
                "secrets",
                "environment",
                "environmentFiles",
                "repositoryCredentials",
                "mountPoints",
            )
        )
        or not re.fullmatch(image, container["image"])
    ):
        raise ValueError(
            "Expected a tagged, credential-free lab definition with one pinned image"
        )
    return container["name"]


def cleanup(ecs, config, known_ref=None):
    pending = set()
    if known_ref:
        pending.add(known_ref)
    for attempt in range(12):
        for task in owned_tasks(ecs, config):
            if task["lastStatus"] != "STOPPED":
                pending.add(task["taskArn"])
        for ref in pending.copy():
            info = ecs.describe_tasks(cluster=config["cluster"], tasks=[ref])["tasks"]
            if info and info[0]["lastStatus"] == "STOPPED":
                pending.remove(ref)
            else:
                ecs.stop_task(
                    cluster=config["cluster"],
                    task=ref,
                    reason="DepthSight acceptance cleanup",
                )
        # Allow a lost RunTask response time to become visible in ListTasks.
        if not pending and attempt >= 3:
            return
        sleep(5)
    raise RuntimeError(
        "Task shutdown not confirmed. Run cleanup again for this run ID."
    )


def execute(args, config):
    import boto3
    from botocore.config import Config

    if any(name.startswith("AWS_ENDPOINT_URL") for name in os.environ):
        raise ValueError("Remove AWS endpoint overrides before a real lab run")
    if args.confirm_account != args.account or args.confirm_lab != args.name:
        raise ValueError(
            "Repeat the sandbox account ID and deployment name to authorize the operation"
        )
    session = boto3.Session(profile_name=args.profile, region_name=args.region)
    options = Config(
        ignore_configured_endpoint_urls=True,
        connect_timeout=4,
        read_timeout=8,
        retries={"total_max_attempts": 1},
    )
    if (
        session.client("sts", config=options).get_caller_identity()["Account"]
        != args.account
    ):
        raise ValueError("Current AWS credentials do not belong to the sandbox account")
    ecs = session.client("ecs", config=options)
    described = ecs.describe_clusters(clusters=[config["cluster"]], include=["TAGS"])
    (cluster,) = described["clusters"]
    if cluster["clusterArn"] != config["cluster"] or {
        "key": TAG,
        "value": "sandbox",
    } not in cluster.get("tags", []):
        raise ValueError("Expected a tagged, dedicated sandbox cluster")
    if args.action == "cleanup":
        cleanup(ecs, config)
        return
    name = confirm_definition(ecs, args, config)
    ref = None
    try:
        reply = ecs.run_task(
            cluster=config["cluster"],
            taskDefinition=config["definition"],
            clientToken=args.run_id,
            startedBy=args.run_id,
            count=1,
            launchType="FARGATE",
            enableExecuteCommand=False,
            tags=[{"key": TAG, "value": args.run_id}],
            networkConfiguration={
                "awsvpcConfiguration": {
                    "subnets": [args.subnet],
                    "securityGroups": [args.security_group],
                    "assignPublicIp": "ENABLED",
                }
            },
            overrides={
                "containerOverrides": [
                    {
                        "name": name,
                        "command": [
                            "python",
                            "-c",
                            "print('DepthSight AWS acceptance')",
                        ],
                    }
                ]
            },
        )
        (task,) = reply["tasks"]
        ref = task["taskArn"]
        deadline = monotonic() + 200
        while monotonic() < deadline:
            details = ecs.describe_tasks(cluster=config["cluster"], tasks=[ref])[
                "tasks"
            ]
            if details and details[0]["lastStatus"] == "STOPPED":
                (container,) = details[0]["containers"]
                if container.get("exitCode") != 0:
                    raise RuntimeError("Smoke test container exited unsuccessfully")
                print(
                    json.dumps(
                        {"run_id": args.run_id, "exit_code": 0, "state": "STOPPED"}
                    )
                )
                return
            sleep(5)
        raise TimeoutError("Fargate smoke test timed out")
    finally:
        cleanup(ecs, config, ref)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("plan", "run", "cleanup"))
    for option in ("account", "region", "name", "run-id", "subnet", "security-group"):
        parser.add_argument(f"--{option}", required=True)
    for option in ("revision", "rate-microusd-hour", "cap-microusd"):
        parser.add_argument(f"--{option}", required=True, type=int)
    parser.add_argument("--profile")
    parser.add_argument("--confirm-account")
    parser.add_argument("--confirm-lab")
    args = parser.parse_args()
    config = plan(args)
    print(json.dumps(config, indent=2), flush=True)
    if args.action != "plan":
        signal.signal(signal.SIGTERM, lambda *_: signal.raise_signal(signal.SIGINT))
        execute(args, config)


if __name__ == "__main__":
    main()
