"""On-demand EC2 lifecycle for one tagged trading fleet."""

import re

from infra.trading_workers import TradingWorker, WorkerState

FLEET_TAG = "DepthSightTradingFleet"
REQUEST_TAG = "DepthSightTradingRequest"
STATES = {
    "pending": WorkerState.STARTING,
    "running": WorkerState.RUNNING,
    "stopping": WorkerState.STOPPING,
    "shutting-down": WorkerState.STOPPING,
    "stopped": WorkerState.STOPPED,
    "terminated": WorkerState.TERMINATED,
}


class EC2TradingWorkers:
    def __init__(
        self, client, fleet, template_id=None, template_version=None, subnet=None
    ):
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", fleet):
            raise ValueError("Configure a valid trading fleet name")
        self.client = client
        self.fleet = fleet
        self.template_id = template_id
        self.template_version = template_version
        self.subnet = subnet

    def _worker(self, instance):
        tags = {tag["Key"]: tag["Value"] for tag in instance.get("Tags", [])}
        if tags.get(FLEET_TAG) != self.fleet:
            raise ValueError("EC2 returned a worker outside this fleet")
        return TradingWorker(
            instance["InstanceId"],
            tags.get(REQUEST_TAG, ""),
            STATES.get(instance["State"]["Name"], WorkerState.UNKNOWN),
        )

    def create(self, request_id):
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", request_id):
            raise ValueError("Use a persistent launch request identifier")
        if not (
            self.template_id
            and self.subnet
            and re.fullmatch(r"[1-9][0-9]*", str(self.template_version))
        ):
            raise ValueError("Pin an EC2 launch template version and subnet")
        version = str(self.template_version)
        definitions = self.client.describe_launch_template_versions(
            LaunchTemplateId=self.template_id, Versions=[version]
        )["LaunchTemplateVersions"]
        if len(definitions) != 1 or definitions[0]["LaunchTemplateData"].get(
            "InstanceMarketOptions"
        ):
            raise ValueError("Trading workers require an on-demand launch template")
        definition = definitions[0]["LaunchTemplateData"]
        images = self.client.describe_images(ImageIds=[definition["ImageId"]])["Images"]
        if len(images) != 1 or images[0].get("Architecture") != "x86_64":
            raise ValueError("Trading workers require a known x86-64 AMI")
        image = images[0]
        volumes = {
            item["DeviceName"]: item for item in image.get("BlockDeviceMappings", [])
        }
        volumes.update(
            {
                item["DeviceName"]: item
                for item in definition.get("BlockDeviceMappings", [])
            }
        )
        root = volumes.get(image.get("RootDeviceName"), {}).get("Ebs", {})
        if root.get("DeleteOnTermination") is not True or not all(
            (item["Ebs"].get("DeleteOnTermination") is True)
            if "Ebs" in item
            else (
                "NoDevice" in item
                or re.fullmatch(r"ephemeral[0-9]+", item.get("VirtualName", ""))
            )
            for item in volumes.values()
        ):
            raise ValueError("Trading worker disks must be deleted with the instance")
        network = definition.get("NetworkInterfaces")
        if network and (len(network) != 1 or network[0].get("SubnetId") != self.subnet):
            raise ValueError("The launch template does not use the configured subnet")
        response = self.client.run_instances(
            LaunchTemplate={"LaunchTemplateId": self.template_id, "Version": version},
            **({} if network else {"SubnetId": self.subnet}),
            MinCount=1,
            MaxCount=1,
            ClientToken=request_id,
            TagSpecifications=[
                {
                    "ResourceType": "instance",
                    "Tags": [
                        {"Key": FLEET_TAG, "Value": self.fleet},
                        {"Key": REQUEST_TAG, "Value": request_id},
                    ],
                }
            ],
        )
        return self._worker(response["Instances"][0])

    def list_workers(self):
        pages = self.client.get_paginator("describe_instances").paginate(
            Filters=[
                {"Name": f"tag:{FLEET_TAG}", "Values": [self.fleet]},
                {
                    "Name": "instance-state-name",
                    "Values": [
                        "pending",
                        "running",
                        "stopping",
                        "stopped",
                        "shutting-down",
                        "terminated",
                    ],
                },
            ]
        )
        return [
            self._worker(instance)
            for page in pages
            for reservation in page["Reservations"]
            for instance in reservation["Instances"]
        ]

    def terminate(self, reference, *, request_id=None):
        if not re.fullmatch(r"i-[0-9a-f]{8,17}", reference):
            raise ValueError("Invalid EC2 instance reference")
        response = self.client.describe_instances(InstanceIds=[reference])
        instances = [
            instance
            for reservation in response["Reservations"]
            for instance in reservation["Instances"]
        ]
        worker = self._worker(instances[0]) if len(instances) == 1 else None
        if (
            not worker
            or worker.reference != reference
            or worker.request_id != request_id
        ):
            raise ValueError("Could not verify EC2 fleet membership")
        self.client.terminate_instances(InstanceIds=[reference])
