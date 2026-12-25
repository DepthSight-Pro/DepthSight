import io
import json
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml

from infra.aws.trading import EC2TradingWorkers
from infra.history_pipeline import pipeline_request, stage_history
from infra.trading_workers import WorkerState
from scripts.aws_infra import TEMPLATE, check_change_set, estimate


def test_websocket_autopilot_and_http_use_the_dispatcher_budget_configuration():
    path = Path(__file__).resolve().parents[1] / "docker-compose.hub.yml"
    config = yaml.safe_load(path.read_text(encoding="utf-8"))
    shared_limits = config["x-hub-compute-limits"]
    assert shared_limits["HUB_COMPUTE_MONTHLY_MICROUSD"].endswith(":-0}")
    for service in ("api", "websocket", "compute-control"):
        environment = config["services"][service]["environment"]
        assert {key: environment[key] for key in shared_limits} == shared_limits


def test_stack_protects_persistent_resources_and_has_no_always_on_workers():
    class Loader(yaml.SafeLoader):
        pass

    def load_intrinsic(loader, tag, node):
        method = (
            loader.construct_sequence
            if isinstance(node, yaml.SequenceNode)
            else loader.construct_scalar
        )
        return {tag: method(node)}

    Loader.add_multi_constructor("!", load_intrinsic)
    source = TEMPLATE.read_text(encoding="utf-8")
    assert not any(isinstance(token, yaml.AliasToken) for token in yaml.scan(source))
    stack = yaml.load(source, Loader=Loader)
    resources = stack["Resources"]
    for resource in ("Hub", "HubAddress", "History", "Artifacts", "ComputeRepository"):
        assert (
            resources[resource]["DeletionPolicy"]
            == resources[resource]["UpdateReplacePolicy"]
            == "Retain"
        )
    for family in ("Compute", "AICompute", "Pipeline", "Research"):
        definition = resources[f"{family}Definition"]
        assert definition["DeletionPolicy"] == "Retain"
        assert definition["UpdateReplacePolicy"] == "Retain"
    assert not {"AWS::ECS::Service", "AWS::EC2::Instance", "AWS::EC2::NatGateway"} & {
        resource["Type"] for resource in resources.values()
    }
    assert all(
        inbound["FromPort"] in {22, 80, 443}
        for inbound in resources["Hub"]["Properties"]["Networking"]["Ports"]
    )

    # Production policy cannot launch legacy workers or pass their shared roles.
    assert stack["Parameters"]["LegacyResearchDispatchEnabled"]["Default"] == "false"
    statements = resources["DispatcherPolicy"]["Properties"]["PolicyDocument"][
        "Statement"
    ]
    for action, expected, legacy in (
        ("ecs:RunTask", ["-pipeline:*", "-research:*"], ["-compute:*", "-ai:*"]),
        (
            "iam:PassRole",
            ["PipelineExecutionRole.Arn"],
            ["ComputeExecutionRole.Arn", "ComputeTaskRole.Arn"],
        ),
    ):
        grants = next(
            item["Resource"] for item in statements if item["Action"] == action
        )
        always = [next(iter(grant.values())) for grant in grants if "If" not in grant]
        assert len(always) == len(expected)
        assert all(value.endswith(suffix) for value, suffix in zip(always, expected))
        conditional = []
        for grant in grants:
            if "If" in grant:
                condition, enabled, disabled = grant["If"]
                assert condition == "AllowLegacyResearchDispatch"
                assert disabled == {"Ref": "AWS::NoValue"}
                conditional.append(next(iter(enabled.values())))
        assert len(conditional) == len(legacy)
        assert all(value.endswith(suffix) for value, suffix in zip(conditional, legacy))


def test_protected_change_set_and_scenario_costs():
    ready = {"Status": "CREATE_COMPLETE", "ExecutionStatus": "AVAILABLE"}
    change = {
        "ResourceType": "AWS::S3::Bucket",
        "LogicalResourceId": "History",
        "Action": "Modify",
    }
    for replacement in ("True", "Conditional"):
        with pytest.raises(ValueError, match="History"):
            check_change_set(
                {
                    **ready,
                    "Changes": [
                        {"ResourceChange": {**change, "Replacement": replacement}}
                    ],
                }
            )
    check_change_set(
        {**ready, "Changes": [{"ResourceChange": {**change, "Replacement": "False"}}]}
    )
    assert (
        estimate(
            [
                {"category": "storage", "monthly_units": 50, "usd_per_unit": ".02"},
                {"category": "fixed", "monthly_units": 1, "usd_per_unit": "25"},
            ]
        )["estimated_monthly_usd"]
        == "26.00"
    )
    with pytest.raises(ValueError, match="non-negative"):
        estimate([{"category": "fixed", "monthly_units": "NaN", "usd_per_unit": 1}])


def test_ec2_scope_and_spot_guard():
    client = MagicMock()
    instance = {
        "InstanceId": "i-00000000000000001",
        "State": {"Name": "pending"},
        "Tags": [
            {"Key": "DepthSightTradingFleet", "Value": "staging"},
            {"Key": "DepthSightTradingRequest", "Value": "launch-id"},
        ],
    }
    client.run_instances.return_value = {"Instances": [instance]}
    definition = client.describe_launch_template_versions
    definition.return_value = {
        "LaunchTemplateVersions": [
            {
                "LaunchTemplateData": {
                    "InstanceMarketOptions": {"MarketType": "spot"},
                }
            }
        ]
    }
    adapter = EC2TradingWorkers(client, "staging", "lt-01234", 1, "subnet-01234")
    with pytest.raises(ValueError, match="on-demand"):
        adapter.create("launch-id")
    client.run_instances.assert_not_called()
    definition.return_value = {
        "LaunchTemplateVersions": [{"LaunchTemplateData": {"ImageId": "ami-01234"}}]
    }
    root = {"DeviceName": "/dev/sda1", "Ebs": {"DeleteOnTermination": False}}
    mappings = [root, {"DeviceName": "/dev/sdb", "VirtualName": "ephemeral0"}]
    client.describe_images.return_value = {
        "Images": [
            {
                "Architecture": "x86_64",
                "RootDeviceName": "/dev/sda1",
                "BlockDeviceMappings": mappings,
            }
        ]
    }
    with pytest.raises(ValueError, match="disks must be deleted"):
        adapter.create("launch-id")
    client.run_instances.assert_not_called()
    root["Ebs"]["DeleteOnTermination"] = True
    mappings.append({"DeviceName": "/dev/sdc", "Ebs": {"DeleteOnTermination": False}})
    with pytest.raises(ValueError, match="disks must be deleted"):
        adapter.create("launch-id")
    client.run_instances.assert_not_called()
    mappings.pop()
    worker = adapter.create("launch-id")
    assert worker.state is WorkerState.STARTING
    assert client.run_instances.call_args.kwargs["ClientToken"] == "launch-id"
    client.describe_instances.return_value = {
        "Reservations": [{"Instances": [{**instance, "Tags": []}]}]
    }
    with pytest.raises(ValueError, match="outside this fleet"):
        adapter.terminate(worker.reference)
    client.terminate_instances.assert_not_called()


def test_pipeline_stages_a_scoped_candidate_and_publishes_catalog_last(monkeypatch):
    from base64 import b64encode
    from hashlib import sha256

    import pandas as pd

    from scripts import download_pipeline

    monkeypatch.setenv("CLOUD_HISTORY_BUCKET", "history")
    monkeypatch.setenv("CLOUD_HISTORY_PIPELINE_BUCKET", "staging")
    uploads = []
    store = MagicMock(scheme="s3")
    store.upload.side_effect = lambda bucket, key, path: uploads.append(
        (bucket, key, path.read_bytes())
    )

    def upload_partition(bucket, key, path):
        store.upload(bucket, key, path)
        return b64encode(sha256(path.read_bytes()).digest()).decode("ascii")

    store.upload_with_sha256.side_effect = upload_partition
    monkeypatch.setattr("infra.history_pipeline.configured_store", lambda: store)

    def download(*, base_path, **kwargs):
        assert kwargs["start_date_obj"] == kwargs["end_date_obj"] == date(2026, 12, 2)
        directory = base_path / "BTCUSDT"
        directory.mkdir(parents=True)
        times = pd.to_datetime(["2026-12-01 23:00", "2026-12-02 01:00"], utc=True)
        pd.DataFrame({"close": [100.0, 120.0]}, index=times).to_parquet(
            directory / "kline_1m.parquet"
        )

    monkeypatch.setattr(download_pipeline, "run_pipeline", download)
    values = {
        "symbols": "btcusdt",
        "data_types": "klines",
        "timeframes": "1m",
        "enrich_only": False,
        "update_only": True,
        "delete_aggtrades": False,
    }
    params = pipeline_request(values, date(2026, 12, 3))
    result = stage_history("job42", params, lambda *_: None)
    assert result["candidate"] == "s3://staging/candidates/job42/"
    assert result["objects"] == 1
    assert uploads[0][1].endswith("/2026-12-02.parquet")
    assert pd.read_parquet(io.BytesIO(uploads[0][2]))["close"].tolist() == [120.0]
    assert uploads[1][:2] == ("staging", "candidates/job42/catalog.json")
    assert uploads[-1][:2] == ("staging", "candidates/job42/candidate.json")
    relative = uploads[0][1].removeprefix("candidates/job42/")
    assert json.loads(uploads[-1][2])["sha256"][relative] == b64encode(
        sha256(uploads[0][2]).digest()
    ).decode("ascii")
