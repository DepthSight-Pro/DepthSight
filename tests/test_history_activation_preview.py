import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts.aws_infra import preview_history_activation


@pytest.mark.parametrize("unrelated_change", [False, True])
def test_history_preview_uses_existing_template_with_single_parameter(unrelated_change):
    stack = {
        "StackId": "synthetic-stack",
        "CreationTime": "2026-12-05T01:00:00Z",
        "StackStatus": "UPDATE_COMPLETE",
        "Parameters": [
            {"ParameterKey": "ComputeImageDigest", "ParameterValue": "pinned"},
            {"ParameterKey": "HistoryVersion", "ParameterValue": "initial"},
        ],
    }
    change_set = {
        "Status": "CREATE_COMPLETE",
        "ExecutionStatus": "AVAILABLE",
        "Changes": [
            {
                "ResourceChange": {
                    "Action": "Modify",
                    "Replacement": "True",
                    "ResourceType": "AWS::ECS::TaskDefinition",
                    "LogicalResourceId": "Unrelated"
                    if unrelated_change
                    else "ComputeDefinition",
                }
            }
        ],
    }
    calls = []

    def call(*args, **kwargs):
        calls.append(args)
        if args[1] == "describe-change-set":
            return None if kwargs else change_set
        if args[1] == "create-change-set":
            return {"Id": "synthetic-change-set"}
        assert args[1] == "wait"

    aws = SimpleNamespace(stack="fixture", describe_stack=lambda: stack, call=call)
    if unrelated_change:
        with pytest.raises(ValueError, match="unrelated"):
            preview_history_activation(aws, stack, "overlay-test")
    else:
        assert preview_history_activation(aws, stack, "overlay-test") == change_set
    submitted = calls[1]
    assert "--use-previous-template" in submitted
    assert json.loads(submitted[-1]) == [
        {"ParameterKey": "ComputeImageDigest", "UsePreviousValue": True},
        {"ParameterKey": "HistoryVersion", "ParameterValue": "overlay-test"},
    ]


@pytest.mark.parametrize("mode", ["preview", "activate", "wrong-version", "retry"])
def test_history_promotion_advances_only_the_reviewed_change_set(monkeypatch, mode):
    from infra.aws import history_promotion
    from scripts import aws_infra

    digest = "a" * 64
    version = f"overlay-{digest[:32]}"
    aws = SimpleNamespace(
        account="000000000000",
        region="us-east-1",
        profile="fixture",
        stack="fixture",
        describe_stack=lambda: {
            "StackStatus": "UPDATE_COMPLETE",
            "Parameters": [
                {
                    "ParameterKey": "HistoryVersion",
                    "ParameterValue": version if mode == "retry" else "base",
                }
            ],
            "Outputs": [
                {"OutputKey": key, "OutputValue": key.lower()}
                for key in ("HistoryBucket", "PipelineBucket")
            ],
        },
    )
    monkeypatch.setattr(aws_infra, "Aws", Mock(return_value=aws))
    monkeypatch.setattr("boto3.Session", Mock())
    promotion = Mock(return_value={"version": version, "published": True})
    inspection = Mock(return_value={"version": version})
    monkeypatch.setattr(history_promotion, "promote", promotion)
    monkeypatch.setattr(history_promotion, "inspect_version", inspection)
    preview = Mock(
        return_value={
            "ChangeSetId": "reviewed",
            "Parameters": [
                {
                    "ParameterKey": "HistoryVersion",
                    "ParameterValue": "foreign" if mode == "wrong-version" else version,
                },
            ],
        }
    )
    apply = Mock(return_value={"ComputeTaskDefinition": "next"})
    monkeypatch.setattr(aws_infra, "preview_history_activation", preview)
    monkeypatch.setattr(aws_infra, "apply", apply)
    args = SimpleNamespace(
        command="history-publish",
        stack="fixture",
        confirm="fixture",
        base="base",
        candidate="0" * 32,
        digest=digest,
        activate=mode != "preview",
        activation_preview=mode == "preview",
    )
    if mode == "wrong-version":
        with pytest.raises(ValueError, match="does not match"):
            aws_infra.run(args)
        apply.assert_not_called()
    elif mode == "retry":
        assert aws_infra.run(args)["activation"]["status"] == "already_active"
        inspection.assert_called_once()
        promotion.assert_not_called()
        apply.assert_not_called()
    else:
        result = aws_infra.run(args)
        assert promotion.call_args.kwargs["apply_digest"] == digest
        if mode == "activate":
            assert result["activation"]["status"] == "active"
            apply.assert_called_once_with(aws, "reviewed")
        else:
            assert result["activation"]["ChangeSetId"] == "reviewed"
            apply.assert_not_called()


@pytest.mark.parametrize("component", ["hub", "enterprise"])
def test_history_receipt_changes_only_matching_environment_pins(component):
    from scripts.aws_history_env import history_env_update

    version = "overlay-" + "a" * 32
    family = "arn:aws:ecs:us-east-1:000000000000:task-definition/fixture-compute"
    receipt = {
        "digest": "a" * 64,
        "version": version,
        "activation": {
            "stack": "fixture",
            "region": "us-east-1",
            "account": "000000000000",
            "base": "base",
            "status": "active",
            "outputs": {"ComputeTaskDefinition": f"{family}:2"},
        },
    }
    scope = (
        "HUB_ECS_DEPLOYMENT_ID=fixture\r\nCLOUD_HISTORY_VERSION=base\r\n"
        if component == "hub"
        else "HUB_ENTERPRISE_DEPLOYMENT=fixture\r\n"
    )
    source = f"JWT_SECRET_KEY=local-test-value # preserve\r\nAWS_REGION=us-east-1\r\n{scope}HUB_ECS_TASK_DEFINITION={family}:1\r\n"
    updated, pins = history_env_update(source, receipt, component)
    assert f"HUB_ECS_TASK_DEFINITION={family}:2\r\n" in updated
    assert ("CLOUD_HISTORY_VERSION" in pins) == (component == "hub")
    assert updated.startswith("JWT_SECRET_KEY=local-test-value # preserve\r\n")
    assert history_env_update(updated, receipt, component)[0] == updated
    with pytest.raises(ValueError, match="deployment"):
        history_env_update(source.replace("=fixture", "=other"), receipt, component)
    with pytest.raises(ValueError, match="newer"):
        history_env_update(
            source.replace(f"{family}:1", f"{family}:3"), receipt, component
        )


def test_history_environment_apply_preserves_unrelated_values(
    tmp_path, monkeypatch, capsys
):
    import sys

    from scripts import aws_history_env

    family = "arn:aws:ecs:us-east-1:000000000000:task-definition/fixture-compute"
    initial = f"JWT_SECRET_KEY=local-test-value\nAWS_REGION=us-east-1\nHUB_ENTERPRISE_DEPLOYMENT=fixture\nHUB_ECS_TASK_DEFINITION={family}:1\n"
    environment = tmp_path / "enterprise.runtime.env"
    environment.write_text(initial, encoding="utf-8")
    receipt = tmp_path / "activation.json"
    receipt.write_text(
        json.dumps(
            {
                "digest": "b" * 64,
                "version": "overlay-" + "b" * 32,
                "activation": {
                    "stack": "fixture",
                    "region": "us-east-1",
                    "account": "000000000000",
                    "base": "base",
                    "status": "active",
                    "outputs": {"ComputeTaskDefinition": f"{family}:2"},
                },
            }
        ),
        encoding="utf-8",
    )
    argv = [
        "aws_history_env",
        "--component",
        "enterprise",
        "--env",
        str(environment),
        "--receipt",
        str(receipt),
    ]
    monkeypatch.setattr(sys, "argv", argv)
    aws_history_env.main()
    assert environment.read_text() == initial
    monkeypatch.setattr(sys, "argv", [*argv, "--apply"])
    aws_history_env.main()
    assert environment.read_text() == initial.replace(f"{family}:1", f"{family}:2")
    assert "local-test-value" not in capsys.readouterr().out
