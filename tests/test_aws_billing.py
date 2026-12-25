from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock

import pytest

from infra.aws.billing import rate_usage_types, read_rate_calibration, read_snapshot


OBSERVED = datetime(2026, 11, 12, tzinfo=timezone.utc)


def costs(*items, token=None):
    sample = {
        "ResultsByTime": [
            {
                "TimePeriod": {"Start": "2026-11-01", "End": "2026-11-12"},
                "Estimated": True,
                "Groups": [
                    {
                        "Keys": keys,
                        "Metrics": {"UnblendedCost": {"Amount": amount, "Unit": "USD"}},
                    }
                    for keys, amount in items
                ],
            }
        ],
    }
    if token:
        sample["NextPageToken"] = token
    return sample


def test_snapshot_reconciles_pages_and_credit_adjustments_without_double_counting():
    ce = Mock()
    ce.get_cost_and_usage.side_effect = [
        costs((["Amazon Lightsail", "BundleUsage"], "24"), token="next"),
        costs(
            (
                [
                    "Amazon Elastic Compute Cloud - Compute",
                    "USE1-PublicIPv4:InUseAddress",
                ],
                "1",
            )
        ),
        costs((["Credit"], "-11"), (["Refund"], "-2")),
    ]
    billing = Mock()
    billing.get_credits.return_value = {
        "credits": [
            {
                "creditStatus": "ENABLED",
                "endDate": "2026-12-01T00:00:00Z",
                "remainingAmount": {"currencyAmount": "23", "currencyCode": "USD"},
                "estimatedAmount": {"currencyAmount": "12", "currencyCode": "USD"},
                "applicableProductNames": ["Amazon Lightsail"],
            },
            {"creditStatus": "DISABLED"},
        ]
    }
    result = read_snapshot(
        ce, billing=billing, account="123456789012", observed_at=OBSERVED, pages=2
    )
    assert result["categories_microusd"] == {
        "lightsail": 24_000_000,
        "public_ipv4": 1_000_000,
    }
    assert result["credits_applied_microusd"] == 11_000_000
    assert result["net_microusd"] == 12_000_000
    assert result["credits"]["projected_exhaustion_date"] == "2026-11-24"
    assert result["credits"]["charges_outside_named_products_microusd"] == 1_000_000
    assert ce.get_cost_and_usage.call_args_list[1].kwargs["NextPageToken"] == "next"
    assert "Not" in ce.get_cost_and_usage.call_args_list[0].kwargs["Filter"]["And"][1]


def test_partial_ce_page_set_fails_instead_of_publishing_an_undercount():
    ce = Mock()
    ce.get_cost_and_usage.return_value = costs(token="continues")
    with pytest.raises(ValueError, match="page limit"):
        read_snapshot(ce, account="123456789012", observed_at=OBSERVED, pages=1)
    assert ce.get_cost_and_usage.call_count == 1


@pytest.mark.parametrize("estimated", [False, True])
def test_rate_calibration_uses_separate_verified_meters(estimated):
    cpu = "USE1-Fargate-vCPU-Hours:perCPU"
    memory = "USE1-Fargate-GB-Hours"
    ec2 = "USE1-BoxUsage:t3a.small"
    meters = rate_usage_types(cpu, memory, ec2)
    ce = Mock()
    ce.get_cost_and_usage.return_value = {
        "ResultsByTime": [
            {
                "TimePeriod": {"Start": "2026-10-01", "End": "2026-11-01"},
                "Estimated": estimated,
                "Groups": [
                    {
                        "Keys": [usage, operation],
                        "Metrics": {
                            "UnblendedCost": {"Amount": cost, "Unit": "USD"},
                            "UsageQuantity": {"Amount": "10", "Unit": unit},
                        },
                    }
                    for usage, operation, cost, unit in (
                        (cpu, "FargateTask", "0.4", "Hrs"),
                        (memory, "FargateTask", "0.05", "GB-Hours"),
                        (ec2, "RunInstances", "0.20", "Hrs"),
                        (ec2, "RunInstances:0002", "20", "Hrs"),
                    )
                ],
            }
        ]
    }
    result = read_rate_calibration(
        ce,
        account="000000000000",
        region="us-east-1",
        meters=meters,
        observed_at=OBSERVED,
        pages=1,
    )
    if estimated:
        assert result == {"state": "unsettled"}
    else:
        assert result["microusd_per_unit_hour"] == {
            "fargate_cpu": 46000,
            "fargate_memory": 5750,
            "ec2": 23000,
        }
        assert result["ec2_instance_type"] == "t3a.small"
    dimensions = ce.get_cost_and_usage.call_args.kwargs["Filter"]["And"]
    assert {dim["Dimensions"]["Key"] for dim in dimensions} == {
        "LINKED_ACCOUNT",
        "REGION",
        "USAGE_TYPE",
        "RECORD_TYPE",
    }


@pytest.mark.asyncio
async def test_calibrated_rates_never_reduce_configured_compute_rates(monkeypatch):
    from api.cloud_billing import calibrated_rates
    from api.cloud_compute import Limits, rate_and_timeout

    monkeypatch.setenv("HUB_BILLING_RATE_ACCOUNT", "000000000000")
    monkeypatch.setenv("HUB_BILLING_RATE_REGION", "us-east-1")
    monkeypatch.setenv("HUB_BILLING_RATE_EC2_INSTANCE_TYPE", "t3a.small")
    snapshot = {
        "observed_at": OBSERVED.isoformat(),
        "rate_calibration": {
            "account": "000000000000",
            "region": "us-east-1",
            "state": "available",
            "ec2_instance_type": "t3.small",
            "microusd_per_unit_hour": {
                "fargate_cpu": 90_000,
                "fargate_memory": 5_000,
                "ec2": 20_000,
            },
        },
    }
    db = AsyncMock()
    db.scalar.return_value = snapshot
    rates = await calibrated_rates(db, OBSERVED)
    assert "ec2" not in rates
    limits = Limits.from_env()
    assert rate_and_timeout("small", limits, rates)[0] == max(limits.rate, 100_000)
    assert (
        rate_and_timeout("small", limits, {"fargate_cpu": 1, "fargate_memory": 1})[0]
        == limits.rate
    )
    assert await calibrated_rates(db, OBSERVED + timedelta(days=3)) == {}
    snapshot["rate_calibration"]["region"] = "eu-central-1"
    assert await calibrated_rates(db, OBSERVED) == {}
