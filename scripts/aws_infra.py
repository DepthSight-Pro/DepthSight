"""Review and operate the DepthSight CloudFormation stack from a workstation."""

import argparse
from decimal import Decimal, InvalidOperation
from getpass import getpass
import hashlib
from ipaddress import IPv4Network
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryFile

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "infra" / "aws" / "stack.yml"
REQUIRED = {"HubBundle", "HubKeyPair", "AdminSshCidr", "VpcId"}
OPTIONAL = {
    "HubBlueprint",
    "ComputeImageDigest",
    "LegacyResearchDispatchEnabled",
    "HistoryVersion",
    "ArtifactBrowserOrigin",
    "EnterpriseArtifactOrigin",
    "BillingReadPolicyEnabled",
    "LargeResultOffloadMiB",
    "ConfirmationModelFile",
    "SimulationOracleFile",
    "VertexCredentials",
    "DatabaseName",
    "TradingAmi",
    "TradingInstanceType",
    "TradingWorkerEnvironment",
    "WorkerSubnet",
    "WorkerSubnetCidr",
}
PROTECTED = {
    "AWS::Lightsail::Instance",
    "AWS::Lightsail::StaticIp",
    "AWS::S3::Bucket",
    "AWS::ECR::Repository",
}


def read_parameters(path):
    parameters = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(parameters, dict) or not REQUIRED <= parameters.keys():
        raise ValueError(
            "The parameters file must include " + ", ".join(sorted(REQUIRED))
        )
    if parameters.keys() - REQUIRED - OPTIONAL:
        raise ValueError("Unknown stack parameter. Keep credentials out of this file.")
    if any(
        not isinstance(value, str) or not value
        for key, value in parameters.items()
        if key in REQUIRED
    ):
        raise ValueError("Required AWS parameters must be non-empty strings")
    if any(
        not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_./:-]*", value)
        for value in parameters.values()
    ):
        raise ValueError("Invalid character in a stack parameter")
    if IPv4Network(parameters["AdminSshCidr"]).prefixlen < 24:
        raise ValueError("Use a restricted admin SSH IPv4 CIDR (/24 or narrower)")
    existing, cidr = parameters.get("WorkerSubnet"), parameters.get("WorkerSubnetCidr")
    if bool(existing) == bool(cidr):
        raise ValueError("Set exactly one of WorkerSubnet and WorkerSubnetCidr")
    if cidr and not 20 <= IPv4Network(cidr).prefixlen <= 28:
        raise ValueError("Choose a dedicated IPv4 subnet between /20 and /28")
    return parameters


def estimate(items):
    allowed = {"fixed", "compute", "trading", "network", "storage", "logs"}
    if not isinstance(items, list) or not items:
        raise ValueError("Supply cost line items with regional prices")
    totals = dict.fromkeys(sorted(allowed), Decimal(0))
    for item in items:
        category = item["category"]
        if category not in totals:
            raise ValueError(f"Unknown cost category: {category}")
        units = Decimal(str(item["monthly_units"]))
        rate = Decimal(str(item["usd_per_unit"]))
        if not all(number.is_finite() and number >= 0 for number in (units, rate)):
            raise ValueError("Prices and monthly usage must be finite and non-negative")
        totals[category] += units * rate
    return {
        key: str(value.quantize(Decimal("0.01")))
        for key, value in {
            **totals,
            "estimated_monthly_usd": sum(totals.values()),
        }.items()
    }


class Aws:
    def __init__(self, args):
        self.stack = args.stack
        self.account = args.account
        self.region = args.region
        self.profile = args.profile
        self.base = [
            "aws",
            "--no-cli-pager",
            "--output",
            "json",
            "--profile",
            self.profile,
            "--region",
            self.region,
        ]
        if self.call("sts", "get-caller-identity")["Account"] != self.account:
            raise ValueError("AWS profile points to a different account")

    def call(self, *parts, missing=None):
        result = subprocess.run(
            [*self.base, *parts], capture_output=True, text=True, check=False
        )
        if result.returncode:
            if missing and missing in result.stderr:
                return None
            raise RuntimeError(
                result.stderr.strip() or f"AWS CLI command failed: {parts[0]}"
            )
        return json.loads(result.stdout) if result.stdout.strip() else None

    def describe_stack(self):
        result = self.call(
            "cloudformation",
            "describe-stacks",
            "--stack-name",
            self.stack,
            missing=f"Stack with id {self.stack} does not exist",
        )
        return result["Stacks"][0] if result else None

    def outputs(self):
        stack = self.describe_stack()
        if not stack:
            raise ValueError("The selected stack does not exist")
        return {
            entry["OutputKey"]: entry["OutputValue"]
            for entry in stack.get("Outputs", [])
        }

    def subnet(self, subnet_id):
        return self.call("ec2", "describe-subnets", "--subnet-ids", subnet_id)[
            "Subnets"
        ][0]

    def check_network(self, params):
        vpc = params["VpcId"]
        networks = self.call("ec2", "describe-vpcs", "--vpc-ids", vpc)["Vpcs"]
        if not networks or not networks[0]["IsDefault"]:
            raise ValueError("Lightsail peering requires the regional default VPC")
        routes = []
        if subnet_id := params.get("WorkerSubnet"):
            subnet = self.subnet(subnet_id)
            if (
                subnet["VpcId"] != vpc
                or IPv4Network(subnet["CidrBlock"]).prefixlen < 20
            ):
                raise ValueError(
                    "Choose a dedicated worker subnet (/20 or narrower) in the default VPC"
                )
            routes = self.call(
                "ec2",
                "describe-route-tables",
                "--filters",
                f"Name=association.subnet-id,Values={subnet_id}",
            )["RouteTables"]
        elif not IPv4Network(params["WorkerSubnetCidr"]).subnet_of(
            IPv4Network(networks[0]["CidrBlock"])
        ):
            raise ValueError("WorkerSubnetCidr must be inside the default VPC")
        if not routes:
            routes = self.call(
                "ec2",
                "describe-route-tables",
                "--filters",
                f"Name=vpc-id,Values={vpc}",
                "Name=association.main,Values=true",
            )["RouteTables"]
        if not any(
            route.get("DestinationCidrBlock") == "0.0.0.0/0"
            and route.get("GatewayId", "").startswith("igw-")
            and route.get("State") == "active"
            for table in routes
            for route in table["Routes"]
        ):
            raise ValueError(
                "Worker subnet needs a public internet gateway route for ECR and exchange data"
            )


def create_change_set(aws, args):
    params = read_parameters(args.parameters)
    aws.check_network(params)
    stack = aws.describe_stack()
    kind = (
        "UPDATE" if stack and stack["StackStatus"] != "REVIEW_IN_PROGRESS" else "CREATE"
    )
    payload = [
        {"ParameterKey": key, "ParameterValue": value}
        for key, value in sorted(params.items())
        if key != "WorkerSubnetCidr" or value
    ]
    revision = ""
    if kind == "UPDATE":
        revision = stack.get("LastUpdatedTime", stack["CreationTime"])
    fingerprint = hashlib.sha256(
        TEMPLATE.read_bytes() + json.dumps([revision, payload]).encode()
    ).hexdigest()[:12]
    name = f"preview-{fingerprint}"
    existing = (
        aws.call(
            "cloudformation",
            "describe-change-set",
            "--stack-name",
            aws.stack,
            "--change-set-name",
            name,
            missing="does not exist",
        )
        if stack
        else None
    )
    if existing:
        return show_change_set(
            aws,
            existing["ChangeSetId"],
            wait=existing["Status"] in {"CREATE_PENDING", "CREATE_IN_PROGRESS"},
        )
    submitted = aws.call(
        "cloudformation",
        "create-change-set",
        "--stack-name",
        aws.stack,
        "--change-set-name",
        name,
        "--change-set-type",
        kind,
        "--template-body",
        f"file://{TEMPLATE.as_posix()}",
        "--capabilities",
        "CAPABILITY_IAM",
        "--parameters",
        json.dumps(payload),
    )
    return show_change_set(aws, submitted["Id"], wait=True)


def preview_history_activation(aws, previous_stack, version):
    stack = aws.describe_stack()
    if (
        not stack
        or stack["StackId"] != previous_stack["StackId"]
        or (
            stack.get("LastUpdatedTime", stack["CreationTime"])
            != previous_stack.get("LastUpdatedTime", previous_stack["CreationTime"])
        )
        or stack["StackStatus"] != previous_stack["StackStatus"]
    ):
        raise ValueError(
            "The stack changed during publication. Review the current history base."
        )
    current = {
        entry["ParameterKey"]: entry["ParameterValue"] for entry in stack["Parameters"]
    }
    if not current.get("ComputeImageDigest") or "HistoryVersion" not in current:
        raise ValueError(
            "The stack must have a pinned compute image and history version"
        )
    if current["HistoryVersion"] == version:
        return {"status": "already_active", "version": version}
    params = [
        {"ParameterKey": key, "ParameterValue": version}
        if key == "HistoryVersion"
        else {"ParameterKey": key, "UsePreviousValue": True}
        for key in sorted(current)
    ]
    revision = stack.get("LastUpdatedTime", stack["CreationTime"])
    fingerprint = hashlib.sha256(
        f"{stack['StackId']}:{revision}:{version}".encode()
    ).hexdigest()[:24]
    name = f"history-{fingerprint}"
    existing = aws.call(
        "cloudformation",
        "describe-change-set",
        "--stack-name",
        aws.stack,
        "--change-set-name",
        name,
        missing="does not exist",
    )
    if existing:
        reference = existing["ChangeSetId"]
    else:
        submitted = aws.call(
            "cloudformation",
            "create-change-set",
            "--stack-name",
            aws.stack,
            "--change-set-name",
            name,
            "--change-set-type",
            "UPDATE",
            "--use-previous-template",
            "--capabilities",
            "CAPABILITY_IAM",
            "--parameters",
            json.dumps(params),
        )
        reference = submitted["Id"]
    preview = show_change_set(
        aws,
        reference,
        wait=not existing
        or existing["Status"]
        in {
            "CREATE_PENDING",
            "CREATE_IN_PROGRESS",
        },
    )
    check_change_set(preview)
    if not preview["Changes"] or any(
        change["ResourceChange"]["ResourceType"] != "AWS::ECS::TaskDefinition"
        or change["ResourceChange"]["LogicalResourceId"]
        not in {"ComputeDefinition", "AIComputeDefinition"}
        or change["ResourceChange"]["Action"] != "Modify"
        for change in preview["Changes"]
    ):
        raise ValueError("The history activation would modify unrelated infrastructure")
    return preview


def show_change_set(aws, reference, *, wait=False):
    if wait:
        try:
            aws.call(
                "cloudformation",
                "wait",
                "change-set-create-complete",
                "--stack-name",
                aws.stack,
                "--change-set-name",
                reference,
            )
        except RuntimeError:
            pass  # Include the authoritative status and reason in the preview.
    return aws.call(
        "cloudformation",
        "describe-change-set",
        "--stack-name",
        aws.stack,
        "--change-set-name",
        reference,
    )


def check_change_set(change_set):
    if (
        change_set["Status"] != "CREATE_COMPLETE"
        or change_set["ExecutionStatus"] != "AVAILABLE"
    ):
        raise ValueError("CloudFormation change set is not ready to execute")
    for change in change_set["Changes"]:
        resource = change["ResourceChange"]
        if resource["ResourceType"] in PROTECTED and (
            resource["Action"] == "Remove"
            or resource.get("Replacement") in {"True", "Conditional"}
        ):
            raise ValueError(
                f"Protected resource would be removed or replaced: {resource['LogicalResourceId']}"
            )


def apply(aws, review_arn):
    stack = aws.describe_stack()
    if not stack:
        raise ValueError("Create and review a change set first")
    change_set = show_change_set(aws, review_arn)
    if (
        review_arn != change_set["ChangeSetId"]
        or stack["StackId"] != change_set["StackId"]
    ):
        raise ValueError("Supply the exact reviewed change-set ARN from this stack")
    if change_set["ExecutionStatus"] == "EXECUTE_COMPLETE":
        if stack["StackStatus"] not in {"CREATE_COMPLETE", "UPDATE_COMPLETE"}:
            raise ValueError(
                f"Check the existing stack operation: {stack['StackStatus']}"
            )
        aws.call(
            "cloudformation",
            "update-termination-protection",
            "--stack-name",
            aws.stack,
            "--enable-termination-protection",
        )
        return aws.outputs()
    check_change_set(change_set)
    first = stack["StackStatus"] == "REVIEW_IN_PROGRESS"
    aws.call(
        "cloudformation",
        "execute-change-set",
        "--stack-name",
        aws.stack,
        "--change-set-name",
        review_arn,
    )
    aws.call(
        "cloudformation",
        "wait",
        "stack-create-complete" if first else "stack-update-complete",
        "--stack-name",
        aws.stack,
    )
    aws.call(
        "cloudformation",
        "update-termination-protection",
        "--stack-name",
        aws.stack,
        "--enable-termination-protection",
    )
    return aws.outputs()


def publish(aws):
    # Match the compute Dockerfile's public application inputs and lock the tag to a Git revision.
    tracked = [
        "api",
        "bot_module",
        "infra",
        "tasks.py",
        "VERSION",
        "Dockerfile.compute",
        "requirements.txt",
        "Dockerfile.compute.dockerignore",
        "scripts/sequential_portfolio_simulator.py",
        "scripts/download_pipeline.py",
        "scripts/export_cloud_klines.py",
    ]

    def git(*parts):
        return subprocess.check_output(
            ["git", "-C", str(ROOT), *parts], text=True
        ).strip()

    if git("status", "--porcelain", "--untracked-files=all", "--", *tracked):
        raise ValueError("Publish from a clean, reviewed revision of the image inputs")
    tag = git("rev-parse", "HEAD")
    outputs = aws.outputs()
    uri, name = outputs["ComputeRegistry"], outputs["ComputeRepositoryName"]
    lookup = (
        "ecr",
        "describe-images",
        "--repository-name",
        name,
        "--image-ids",
        f"imageTag={tag}",
    )
    existing = aws.call(*lookup, missing="ImageNotFoundException")
    if existing:
        return existing["imageDetails"][0]["imageDigest"]
    password = subprocess.check_output([*aws.base, "ecr", "get-login-password"])
    registry = uri.split("/")[0]
    subprocess.run(
        ["docker", "login", "--username", "AWS", "--password-stdin", registry],
        input=password,
        check=True,
    )
    try:
        image = f"{uri}:{tag}"
        # Build only from Git objects. Ignored files in an otherwise clean
        # checkout must never be sent to the ECR build or included in an image.
        with TemporaryFile() as context:
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(ROOT),
                    "archive",
                    "--format=tar",
                    tag,
                    "--",
                    *tracked,
                ],
                stdout=context,
                check=True,
            )
            context.seek(0)
            subprocess.run(
                [
                    "docker",
                    "build",
                    "--platform",
                    "linux/amd64",
                    "-f",
                    "Dockerfile.compute",
                    "--target",
                    "turbo",
                    "-t",
                    image,
                    "-",
                ],
                stdin=context,
                check=True,
            )
        subprocess.run(["docker", "push", image], check=True)
    finally:
        subprocess.run(["docker", "logout", registry], check=True)
    return aws.call(*lookup)["imageDetails"][0]["imageDigest"]


def hub_env(aws):
    outputs = aws.outputs()
    definition = outputs.get("ComputeTaskDefinition")
    if not definition:
        raise ValueError(
            "Publish the compute image, then create the worker task definition"
        )
    parameters = {
        item["ParameterKey"]: item["ParameterValue"]
        for item in aws.describe_stack()["Parameters"]
    }
    environment = {
        "AWS_REGION": aws.region,
        "DEPTHSIGHT_DEPLOYMENT": "aws-cloud",
        "HUB_COMPUTE_MODE": "fargate",
        "HUB_ECS_CLUSTER": outputs["ComputeClusterName"],
        "HUB_ECS_TASK_DEFINITION": definition,
        "HUB_ECS_SUBNETS": outputs["ComputeSubnet"],
        "HUB_ECS_SECURITY_GROUPS": outputs["ComputeSecurityGroup"],
        "HUB_ECS_DEPLOYMENT_ID": aws.stack,
        "HUB_ECS_PUBLIC_IP": "ENABLED",
        "HUB_WORKER_PRIVATE_IP": outputs["HubPrivateIp"],
        "HUB_WORKER_SUBNET_CIDR": aws.subnet(outputs["ComputeSubnet"])["CidrBlock"],
        "CLOUD_HISTORY_BUCKET": outputs["HistoryBucket"],
        "CLOUD_HISTORY_PREFIX": "history",
        "CLOUD_HISTORY_VERSION": parameters["HistoryVersion"],
        "CLOUD_HISTORY_PIPELINE_BUCKET": outputs["PipelineBucket"],
        "CLOUD_ARTIFACT_BUCKET": outputs["ArtifactBucket"],
        "CLOUD_ARTIFACT_PREFIX": "artifacts",
    }
    if origin := parameters.get("EnterpriseArtifactOrigin"):
        environment.update(
            CLOUD_ARTIFACT_STORAGE_SCHEME="enterprise",
            HUB_ENTERPRISE_ORIGIN=origin,
            HUB_ENTERPRISE_DEPLOYMENT=aws.stack,
        )
    if pipeline := outputs.get("PipelineTaskDefinition"):
        environment.update(
            HUB_ECS_PIPELINE_TASK_DEFINITION=pipeline,
            HUB_PIPELINE_ISOLATED="true",
            HUB_COMPUTE_REQUIRE_JOB_ISOLATION="true",
        )
        environment["HUB_ECS_PIPELINE_SECURITY_GROUP"] = outputs[
            "PipelineSecurityGroup"
        ]
    if research := outputs.get("ResearchTaskDefinition"):
        environment["HUB_ECS_RESEARCH_TASK_DEFINITION"] = research
    if ai := outputs.get("AIComputeTaskDefinition"):
        environment["HUB_ECS_AI_TASK_DEFINITION"] = ai
    return environment


def configure_secrets(aws, replace, enterprise_object_token=False):
    import boto3
    from botocore.exceptions import ClientError

    if not sys.stdin.isatty():
        raise ValueError("Run configure-secrets in an interactive terminal")
    session = boto3.Session(profile_name=aws.profile, region_name=aws.region)
    if session.client("sts").get_caller_identity()["Account"] != aws.account:
        raise ValueError("AWS SDK credentials point to a different account")
    store = session.client("ssm")
    prefix = f"/depthsight/{aws.stack}/compute/"
    names = (
        "POSTGRES_USER",
        "POSTGRES_PASSWORD",
        "REDIS_PASSWORD",
    )
    if enterprise_object_token:
        names += ("HUB_ENTERPRISE_OBJECT_TOKEN",)
    state = {}
    for key in names:
        name = prefix + key
        if not replace:
            try:
                store.get_parameter(Name=name, WithDecryption=False)
                state[key] = "already exists"
                continue
            except ClientError as exc:
                if exc.response["Error"]["Code"] != "ParameterNotFound":
                    raise
        value = (
            "depthsight_research"
            if key == "POSTGRES_USER"
            else getpass(f"{key} (hidden): ")
        )
        if not value:
            raise ValueError(f"No value supplied for {key}")
        if key == "HUB_ENTERPRISE_OBJECT_TOKEN" and not re.fullmatch(
            r"[a-zA-Z0-9_.~+/=-]{32,512}", value
        ):
            raise ValueError("Invalid object service token")
        store.put_parameter(
            Name=name, Value=value, Type="SecureString", Overwrite=replace
        )
        state[key] = "saved"
    return state


def run(args):
    command = args.command
    if command == "plan":
        return {
            "parameters": read_parameters(args.parameters),
            "template": str(TEMPLATE),
            "cost_scenario": estimate(
                json.loads(args.costs.read_text(encoding="utf-8"))
            ),
        }
    if (
        command
        in {
            "apply",
            "publish",
            "peer",
            "discard-preview",
            "configure-secrets",
            "history-publish",
        }
        and args.confirm != args.stack
    ):
        raise ValueError(
            "Confirm this operation with --confirm and the exact stack name"
        )
    aws = Aws(args)
    if command == "preview":
        return create_change_set(aws, args)
    if command == "apply":
        return apply(aws, args.reference)
    if command == "publish":
        return {"ComputeImageDigest": publish(aws)}
    if command == "peer":
        if not aws.call("lightsail", "is-vpc-peered")["isPeered"]:
            aws.call("lightsail", "peer-vpc")
        return aws.call("lightsail", "is-vpc-peered")
    if command == "hub-env":
        return hub_env(aws)
    if command == "configure-secrets":
        return configure_secrets(aws, args.replace, args.enterprise_object_token)
    if command in {"history-preview", "history-publish", "history-inspect"}:
        import boto3

        from infra.aws.history_promotion import inspect_version, promote

        stack = aws.describe_stack()
        if not stack or stack["StackStatus"] not in {
            "CREATE_COMPLETE",
            "UPDATE_COMPLETE",
            "UPDATE_ROLLBACK_COMPLETE",
        }:
            raise ValueError(
                "The selected stack must be stable before promoting history"
            )
        outputs = {item["OutputKey"]: item["OutputValue"] for item in stack["Outputs"]}
        parameters = {
            item["ParameterKey"]: item["ParameterValue"] for item in stack["Parameters"]
        }
        session = boto3.Session(profile_name=aws.profile, region_name=aws.region)
        client = session.client("s3")
        if command == "history-inspect":
            if len(args.partition) > 20:
                raise ValueError("Inspect at most 20 sample partitions per command")
            return inspect_version(
                client,
                aws.account,
                outputs["HistoryBucket"],
                "history",
                args.version or parameters["HistoryVersion"],
                args.partition,
            )
        activate = command == "history-publish" and getattr(args, "activate", False)
        if activate:
            if not re.fullmatch(r"[a-f0-9]{64}", args.digest):
                raise ValueError("Supply the exact reviewed publication digest")
            target_version = f"overlay-{args.digest[:32]}"
            scope = {
                "stack": aws.stack,
                "account": aws.account,
                "region": aws.region,
                "base": args.base,
            }
            if parameters["HistoryVersion"] == target_version:
                return {
                    "digest": args.digest,
                    "activation": {
                        **scope,
                        "status": "already_active",
                        "outputs": outputs,
                    },
                    **inspect_version(
                        client,
                        aws.account,
                        outputs["HistoryBucket"],
                        "history",
                        target_version,
                        [],
                    ),
                }
        if parameters["HistoryVersion"] != args.base:
            raise ValueError(
                "The requested base is no longer the active stack history version"
            )
        publication = promote(
            client,
            aws.account,
            outputs["PipelineBucket"],
            outputs["HistoryBucket"],
            "history",
            args.base,
            args.candidate,
            apply_digest=getattr(args, "digest", None),
        )
        if command == "history-publish" and (
            getattr(args, "activation_preview", False) or activate
        ):
            preview = preview_history_activation(aws, stack, publication["version"])
            publication["activation"] = preview
            if activate and preview.get("status") != "already_active":
                reviewed = {
                    item["ParameterKey"]: (
                        parameters.get(item["ParameterKey"])
                        if item.get("UsePreviousValue")
                        else item.get("ParameterValue")
                    )
                    for item in preview.get("Parameters", [])
                }
                if reviewed != {**parameters, "HistoryVersion": publication["version"]}:
                    raise ValueError(
                        "The change set does not match the reviewed history version and stack parameters"
                    )
                publication["activation"] = {
                    **scope,
                    "status": "active",
                    "outputs": apply(aws, preview["ChangeSetId"]),
                }
        return publication
    if command == "trading-status":
        import boto3

        from infra.aws.trading import EC2TradingWorkers

        session = boto3.Session(profile_name=aws.profile, region_name=aws.region)
        return [
            vars(worker)
            for worker in EC2TradingWorkers(
                session.client("ec2"), aws.stack
            ).list_workers()
        ]
    if command == "discard-preview":
        preview = show_change_set(aws, args.reference)
        if preview["ChangeSetId"] != args.reference or preview[
            "ExecutionStatus"
        ] not in {"AVAILABLE", "UNAVAILABLE", "OBSOLETE"}:
            raise ValueError("Provide a non-executing change-set ARN")
        aws.call(
            "cloudformation",
            "delete-change-set",
            "--stack-name",
            aws.stack,
            "--change-set-name",
            args.reference,
        )
        return {"discarded": args.reference}
    outputs = aws.outputs()
    cluster = aws.call(
        "ecs", "describe-clusters", "--clusters", outputs["ComputeClusterName"]
    )
    return {
        "stack": aws.describe_stack()["StackStatus"],
        "peering": aws.call("lightsail", "is-vpc-peered")["isPeered"],
        "hub": aws.call(
            "lightsail", "get-instance-state", "--instance-name", outputs["HubInstance"]
        )["state"]["name"],
        "cluster": cluster["clusters"][0],
        "outputs": outputs,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan", help="Offline cost scenario and parameter check")
    plan.add_argument("--parameters", type=Path, required=True)
    plan.add_argument("--costs", type=Path, required=True)
    for command in (
        "preview",
        "apply",
        "status",
        "peer",
        "publish",
        "hub-env",
        "trading-status",
        "discard-preview",
        "configure-secrets",
        "history-inspect",
        "history-preview",
        "history-publish",
    ):
        cloud = commands.add_parser(command)
        cloud.add_argument("--profile", required=True)
        cloud.add_argument("--region", required=True)
        cloud.add_argument("--account", required=True)
        cloud.add_argument("--stack", required=True)
        if command == "preview":
            cloud.add_argument("--parameters", type=Path, required=True)
        if command in {"apply", "discard-preview"}:
            cloud.add_argument("reference", help="Exact change-set ARN from preview")
        if command in {
            "apply",
            "peer",
            "publish",
            "discard-preview",
            "configure-secrets",
            "history-publish",
        }:
            cloud.add_argument("--confirm", required=True)
        if command == "configure-secrets":
            cloud.add_argument("--replace", action="store_true")
            cloud.add_argument("--enterprise-object-token", action="store_true")
        if command in {"history-preview", "history-publish"}:
            cloud.add_argument("--base", required=True)
            cloud.add_argument("--candidate", required=True)
        if command == "history-publish":
            cloud.add_argument("--digest", required=True)
            activation = cloud.add_mutually_exclusive_group()
            activation.add_argument("--activation-preview", action="store_true")
            activation.add_argument(
                "--activate",
                action="store_true",
                help="Apply the verified history-only change set after publication",
            )
        if command == "history-inspect":
            cloud.add_argument("--version")
            cloud.add_argument("--partition", action="append", default=[])
    args = parser.parse_args()
    try:
        if hasattr(args, "stack") and not (
            re.fullmatch(r"[a-zA-Z][a-zA-Z0-9-]{0,47}", args.stack)
            and re.fullmatch(r"[0-9]{12}", args.account)
            and re.fullmatch(r"[a-z]{2}(?:-[a-z0-9]+)+-[0-9]+", args.region)
        ):
            raise ValueError("Invalid account, region or stack name")
        print(json.dumps(run(args), indent=2))
    except (
        ValueError,
        OSError,
        RuntimeError,
        subprocess.SubprocessError,
        KeyError,
        InvalidOperation,
    ) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
