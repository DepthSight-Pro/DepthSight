"""AWS ECS Fargate implementation of the finite compute execution contract."""

import asyncio
from contextlib import aclosing
import json
import logging
import math
import os
import re
from urllib.request import urlopen

from infra.cloud_execution import ComputeRequest, Execution, LaunchResult
from infra.pipeline_execution import token_for

logger = logging.getLogger(__name__)


def launch_config_from_env():
    def ids(name):
        return [value.strip() for value in os.environ[name].split(",") if value.strip()]

    definition = os.environ["HUB_ECS_TASK_DEFINITION"]
    pipeline = os.getenv("HUB_ECS_PIPELINE_TASK_DEFINITION")
    pipeline_group = os.getenv("HUB_ECS_PIPELINE_SECURITY_GROUP")
    ai = os.getenv("HUB_ECS_AI_TASK_DEFINITION")
    research = os.getenv("HUB_ECS_RESEARCH_TASK_DEFINITION")
    region = os.environ["AWS_REGION"]
    cluster = os.environ["HUB_ECS_CLUSTER"]
    subnets = ids("HUB_ECS_SUBNETS")
    security_groups = ids("HUB_ECS_SECURITY_GROUPS")
    public_ip = os.getenv("HUB_ECS_PUBLIC_IP", "DISABLED")
    deployment_id = os.getenv("HUB_ECS_DEPLOYMENT_ID", "").strip()
    if not (
        all(
            re.fullmatch(
                r"(?:arn:[a-z-]+:ecs:[a-z0-9-]+:[0-9]+:task-definition/)?[a-zA-Z0-9_-]+:[1-9][0-9]*",
                item,
            )
            for item in (
                definition,
                pipeline or definition,
                ai or definition,
                research or definition,
            )
        )
        and cluster
        and region
        and subnets
        and security_groups
        and public_ip in {"ENABLED", "DISABLED"}
        and (not deployment_id or re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", deployment_id))
    ):
        raise ValueError(
            "Configure a revision-pinned Fargate definition and its VPC network"
        )
    settings = {
        "provider": "aws",
        "region": region,
        "cluster": cluster,
        "taskDefinition": definition,
        "launchType": "FARGATE",
        "platformVersion": "1.4.0",
        "count": 1,
        "networkConfiguration": {
            "awsvpcConfiguration": {
                "subnets": subnets,
                "securityGroups": security_groups,
                "assignPublicIp": public_ip,
            }
        },
    }
    if deployment_id:
        settings["tags"] = [
            {"key": "DepthSightComputeDeployment", "value": deployment_id}
        ]
    if version := os.getenv("CLOUD_HISTORY_VERSION"):
        settings["historyVersion"] = version
    if pipeline:
        settings["pipelineDefinition"] = pipeline
    if pipeline_group:
        settings["pipelineSecurityGroup"] = pipeline_group
    if ai:
        settings["aiDefinition"] = ai
    if research:
        settings["researchDefinition"] = research
    return settings


def run_request(config, request: ComputeRequest):
    if request.capacity not in {"ON_DEMAND", "SPOT_ONLY", "SPOT_PREFERRED"}:
        raise ValueError("Unknown Fargate capacity mode")
    if request.capacity != "ON_DEMAND" and not request.isolated_pipeline:
        raise ValueError("Fargate Spot requires the isolated pipeline definition")
    payload = {
        **{
            key: value
            for key, value in config.items()
            if key
            not in {
                "region",
                "provider",
                "historyVersion",
                "pipelineDefinition",
                "pipelineSecurityGroup",
                "aiDefinition",
                "researchDefinition",
                "spotFallback",
            }
        },
        "clientToken": request.task_id,
        "startedBy": request.task_id,
        "overrides": {
            "cpu": str(request.vcpu * 1024),
            "memory": str(request.memory_mib),
            "containerOverrides": [
                {
                    "name": "turbo",
                    "command": [
                        "timeout",
                        "--kill-after=10s",
                        f"{request.timeout_seconds}s",
                        "python",
                        "-m",
                        "infra.turbo_worker",
                        request.task_id,
                    ],
                }
            ],
        },
    }
    if request.disk_gib != 20:
        if not 21 <= request.disk_gib <= 200:
            raise ValueError("Invalid Fargate scratch capacity")
        payload["overrides"]["ephemeralStorage"] = {"sizeInGiB": request.disk_gib}
    if request.isolated_pipeline:
        from infra.enterprise import checked_url

        definition = config["pipelineDefinition"]
        family = definition.rsplit("/", 1)[-1].rpartition(":")[0]
        shared_families = {
            candidate.rsplit("/", 1)[-1].rpartition(":")[0]
            for candidate in (config["taskDefinition"], config.get("aiDefinition"))
            if candidate
        }
        if not family or family in shared_families:
            raise ValueError("Pipeline must use a separate task definition")
        network = config["networkConfiguration"]["awsvpcConfiguration"]
        group = config.get("pipelineSecurityGroup")
        if not group or group in network["securityGroups"]:
            raise ValueError("Pipeline must use a separate security group")
        origin = os.environ["HUB_PIPELINE_ORIGIN"].rstrip("/")
        url = checked_url(origin)
        if url.path or url.query:
            raise ValueError("Configure the HTTPS Hub origin for Data Pipeline")
        payload["taskDefinition"] = definition
        payload["networkConfiguration"] = {
            "awsvpcConfiguration": {**network, "securityGroups": [group]}
        }
        container = payload["overrides"]["containerOverrides"][0]
        container["name"] = "pipeline"
        container["command"][-2] = "infra.pipeline_worker"
        container["environment"] = [
            {"name": "PIPELINE_HUB_ORIGIN", "value": origin},
            {
                "name": "PIPELINE_JOB_TOKEN",
                "value": request.pipeline_token
                or token_for(request.task_id, os.environ["HUB_PIPELINE_SIGNING_KEY"]),
            },
        ]
    if request.isolated_research:
        from infra.enterprise import checked_url
        from infra.research_execution import token_for as research_token

        if request.isolated_pipeline or request.ai_worker:
            raise ValueError("An execution can have only one workload boundary")
        definition = config.get("researchDefinition", "")
        family = definition.rsplit("/", 1)[-1].rpartition(":")[0]
        shared_families = {
            candidate.rsplit("/", 1)[-1].rpartition(":")[0]
            for candidate in (
                config["taskDefinition"],
                config.get("aiDefinition"),
                config.get("pipelineDefinition"),
            )
            if candidate
        }
        network = config["networkConfiguration"]["awsvpcConfiguration"]
        group = config.get("pipelineSecurityGroup")
        origin = os.environ.get("HUB_RESEARCH_ORIGIN", "").rstrip("/")
        url = checked_url(origin)
        if (
            not family
            or family in shared_families
            or not group
            or group in network["securityGroups"]
            or url.path
            or url.query
        ):
            raise ValueError(
                "Configure a separate research definition, isolated network and HTTPS Hub origin"
            )
        payload["taskDefinition"] = definition
        payload["networkConfiguration"] = {
            "awsvpcConfiguration": {**network, "securityGroups": [group]}
        }
        container = payload["overrides"]["containerOverrides"][0]
        container["name"] = "research"
        container["command"][-2] = "infra.research_worker"
        token = request.research_token or research_token(
            request.task_id, os.environ["HUB_RESEARCH_SIGNING_KEY"]
        )
        container["environment"] = [
            {"name": "RESEARCH_HUB_ORIGIN", "value": origin},
            {"name": "RESEARCH_JOB_TOKEN", "value": token},
        ]
    if request.ai_worker:
        if (
            request.isolated_pipeline
            or config["aiDefinition"] == config["taskDefinition"]
        ):
            raise ValueError("AI workflows require a dedicated task definition")
        payload["taskDefinition"] = config["aiDefinition"]
    if request.capacity != "ON_DEMAND":
        payload.pop("launchType", None)
        payload["capacityProviderStrategy"] = [
            {"capacityProvider": "FARGATE_SPOT", "weight": 1}
        ]
    if config.get("spotFallback"):
        payload["clientToken"] += "-on-demand"
    return payload


def ecs_client(region):
    import boto3
    from botocore.config import Config

    return boto3.client(
        "ecs",
        region_name=region,
        config=Config(
            connect_timeout=3,
            read_timeout=5,
            retries={"total_max_attempts": 1},
        ),
    )


def execution(task):
    started = task.get("pullStartedAt") or task.get("createdAt")
    stopped = task.get("stoppedAt")
    return Execution(
        task["taskArn"],
        stopped=task["lastStatus"] == "STOPPED",
        stopping=task.get("desiredStatus") == "STOPPED",
        billable_seconds=max(60, math.ceil((stopped - started).total_seconds()))
        if started and stopped
        else None,
        stopped_at=stopped,
        interrupted=task.get("stopCode") == "SpotInterruption",
    )


class FargateProvider:
    name = "aws"

    def __init__(self, client_factory=ecs_client):
        self.client_factory = client_factory
        self.clients = {}

    def client(self, config):
        region = config.get("region")
        if region not in self.clients:
            self.clients[region] = self.client_factory(region)
        return self.clients[region]

    async def launch(self, config, request):
        try:
            payload = run_request(config, request)
        except (KeyError, ValueError) as exc:
            # Validation precedes the AWS call: no execution could have started.
            logger.error(
                "Invalid Fargate launch for %s (%s)",
                request.task_id,
                type(exc).__name__,
            )
            return LaunchResult(rejected=True)
        response = await asyncio.to_thread(self.client(config).run_task, **payload)
        tasks = response.get("tasks", [])
        if tasks:
            return LaunchResult(execution_ref=tasks[0]["taskArn"])
        failures = response.get("failures", [])
        return LaunchResult(
            rejected=bool(failures),
            spot_unavailable=request.capacity != "ON_DEMAND"
            and bool(failures)
            and all(
                item.get("reason", "")
                .lower()
                .startswith(("capacity is unavailable", "fargate_spot_capacity"))
                for item in failures
            ),
        )

    async def find(self, config, task_id):
        refs = []
        async for page in self._task_pages(config, startedBy=task_id):
            refs.extend(page)
        return list(dict.fromkeys(refs))

    async def _task_pages(self, config, **filters):
        client = self.client(config)
        parameters = {"cluster": config["cluster"], **filters}
        seen = set()
        while True:
            page = await asyncio.to_thread(client.list_tasks, **parameters)
            yield page.get("taskArns", [])
            token = page.get("nextToken")
            if not token:
                break
            if token in seen or len(seen) == 19:
                raise RuntimeError("ECS inventory is incomplete")
            seen.add(token)
            parameters["nextToken"] = token

    async def find_stopped(self, config, task_id):
        if not config.get("taskDefinition"):
            return None
        client = self.client(config)
        definitions = tuple(
            dict.fromkeys(
                config[key]
                for key in (
                    "pipelineDefinition",
                    "aiDefinition",
                    "researchDefinition",
                    "taskDefinition",
                )
                if key in config
            )
        )
        families = dict.fromkeys(
            item.rsplit("/", 1)[-1].split(":", 1)[0] for item in definitions
        )
        for family in families:
            found = await self._find_stopped_in_family(config, task_id, family, client)
            if found:
                return found
        return None

    async def _find_stopped_in_family(self, config, task_id, family, client):
        async with aclosing(
            self._task_pages(config, family=family, desiredStatus="STOPPED")
        ) as pages:
            async for refs in pages:
                if not refs:
                    continue
                tags = config.get("tags", [])
                described = await asyncio.to_thread(
                    client.describe_tasks,
                    cluster=config["cluster"],
                    tasks=refs,
                    **({"include": ["TAGS"]} if tags else {}),
                )
                for task in described.get("tasks", []):
                    if (
                        task.get("startedBy") == task_id
                        and task.get("lastStatus") == "STOPPED"
                        and all(tag in task.get("tags", []) for tag in tags)
                    ):
                        return execution(task)
        return None

    async def inspect(self, config, ref):
        response = await asyncio.to_thread(
            self.client(config).describe_tasks, cluster=config["cluster"], tasks=[ref]
        )
        tasks = response.get("tasks", [])
        return execution(tasks[0]) if tasks else None

    async def cancel(self, config, ref, reason):
        await asyncio.to_thread(
            self.client(config).stop_task,
            cluster=config["cluster"],
            task=ref,
            reason=reason,
        )

    async def owned_executions(self, config):
        tags = config.get("tags", [])
        if not tags:
            return
        client = self.client(config)
        cluster = config["cluster"]
        params = {"cluster": cluster, "maxResults": 100}
        while True:
            page = await asyncio.to_thread(client.list_tasks, **params)
            if refs := page.get("taskArns"):
                status = await asyncio.to_thread(
                    client.describe_tasks, cluster=cluster, tasks=refs, include=["TAGS"]
                )
                for task in status.get("tasks", []):
                    task_id = task.get("startedBy") or ""
                    if (
                        task.get("launchType") == "FARGATE"
                        and tags[0] in task.get("tags", [])
                        and re.fullmatch(r"[0-9a-f]{32}", task_id)
                    ):
                        yield task_id, task["taskArn"]
            if not (token := page.get("nextToken")):
                return
            params["nextToken"] = token


def current_execution_ref():
    endpoint = os.getenv("ECS_CONTAINER_METADATA_URI_V4")
    if not endpoint:
        return None
    with urlopen(f"{endpoint}/task", timeout=2) as response:
        ref = json.load(response).get("TaskARN")
    return ref if ref and ":task/" in ref else None
