"""Read-only AWS billing snapshots. All amounts use integer microdollars."""

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_CEILING
import re


def _usd(amount, unit):
    value = Decimal(amount)
    if unit != "USD" or not value.is_finite():
        raise ValueError("Expected a finite AWS billing amount in USD")
    return value


def _micros(value):
    return int(round(value * 1_000_000))


def _category(service, usage):
    service, usage = service.lower(), usage.lower()
    if "publicipv4" in usage:
        return "public_ipv4"
    if any(
        kind in usage for kind in ("datatransfer", "data-transfer", "aws-out-bytes")
    ):
        return "transfer"
    if "lightsail" in service:
        return "lightsail"
    if "fargate" in usage:
        return "fargate"
    if "ebs:" in usage or "elastic block store" in service:
        return "ebs"
    for name, category in (
        ("elastic compute cloud", "ec2"),
        ("ec2 - other", "ec2"),
        ("elastic container registry", "ecr"),
        ("simple storage service", "s3"),
        ("cloudwatch", "cloudwatch"),
        ("elastic container service", "ecs"),
    ):
        if name in service:
            return category
    return "other"


def _group_costs(ce, request, pages):
    totals = defaultdict(Decimal)
    estimated = False
    rows = set()
    args = request.copy()
    for _ in range(pages):
        result = ce.get_cost_and_usage(**args)
        for period in result["ResultsByTime"]:
            estimated |= period.get("Estimated", True)
            for group in period["Groups"]:
                keys = tuple(group["Keys"])
                coordinate = period["TimePeriod"]["Start"], keys
                if coordinate in rows:
                    raise ValueError("Duplicate Cost Explorer rows")
                rows.add(coordinate)
                money = group["Metrics"]["UnblendedCost"]
                totals[keys] += _usd(money["Amount"], money["Unit"])
        token = result.get("NextPageToken")
        if not token:
            return totals, estimated
        if token == args.get("NextPageToken"):
            raise ValueError("Repeated Cost Explorer page token")
        args["NextPageToken"] = token
    raise ValueError("Cost Explorer page limit reached")


def rate_usage_types(cpu, memory, ec2):
    """Isolate on-demand Linux/x86 meters with one unit per usage type."""
    meters = {}
    for name, usage, pattern in (
        ("fargate_cpu", cpu, r"(?:[A-Z0-9]+-)?Fargate-vCPU-Hours:perCPU"),
        ("fargate_memory", memory, r"(?:[A-Z0-9]+-)?Fargate-GB-Hours"),
        ("ec2", ec2, r"(?:[A-Z0-9]+-)?BoxUsage:([a-z0-9]+\.[a-z0-9]+)"),
    ):
        if usage:
            if not re.fullmatch(pattern, usage):
                raise ValueError(f"Invalid on-demand usage type for {name}")
            meters[usage] = name
    if bool(cpu) != bool(memory) or not meters:
        raise ValueError("Specify both Fargate usage types or an EC2 usage type")
    return meters


def read_rate_calibration(
    ce, *, account, region, meters, observed_at, pages, billing_view=None
):
    """Estimate a conservative hourly rate from the last complete billing month."""
    end = observed_at.date().replace(day=1)
    start = (end - timedelta(days=1)).replace(day=1)
    period = {"Start": start.isoformat(), "End": end.isoformat()}
    request = {
        "Granularity": "MONTHLY",
        "TimePeriod": period,
        "Metrics": ["UsageQuantity", "UnblendedCost"],
        "Filter": {
            "And": [
                {"Dimensions": {"Key": key, "Values": values}}
                for key, values in (
                    ("LINKED_ACCOUNT", [account]),
                    ("REGION", [region]),
                    ("USAGE_TYPE", sorted(meters)),
                    ("RECORD_TYPE", ["Usage"]),
                )
            ]
        },
        "GroupBy": [
            {"Type": "DIMENSION", "Key": key} for key in ("USAGE_TYPE", "OPERATION")
        ],
    }
    if billing_view:
        request["BillingViewArn"] = billing_view
    rates = {}
    observed = set()
    for _ in range(pages):
        response = ce.get_cost_and_usage(**request)
        for row in response["ResultsByTime"]:
            if row["TimePeriod"] != period or row.get("Estimated", True):
                return {"state": "unsettled"}
            for group in row["Groups"]:
                usage, operation = group["Keys"]
                meter = meters[usage]
                if meter == "ec2" and operation != "RunInstances":
                    continue
                if (usage, operation) in observed:
                    raise ValueError("Duplicate rate calibration usage rows")
                observed.add((usage, operation))
                cost_data, quantity_data = (
                    group["Metrics"][key] for key in ("UnblendedCost", "UsageQuantity")
                )
                cost = _usd(cost_data["Amount"], cost_data["Unit"])
                quantity = Decimal(quantity_data["Amount"])
                if not quantity.is_finite() or quantity < 0 or cost < 0:
                    raise ValueError(
                        "Invalid billed usage or charge for rate calibration"
                    )
                expected_units = {"N/A", "Hrs", "Hours"}
                if meter == "fargate_memory":
                    expected_units |= {"GB-Hrs", "GB-Hours"}
                if quantity_data["Unit"] not in expected_units:
                    raise ValueError("Unexpected unit for hourly rate calibration")
                if quantity >= 1 and cost > 0:
                    padded = int(
                        (cost * 1_150_000 / quantity).to_integral_value(
                            rounding=ROUND_CEILING
                        )
                    )
                    if not 1 <= padded <= 10_000_000:
                        raise ValueError(
                            "Hourly rate calibration exceeds supported bounds"
                        )
                    rates[meter] = max(rates.get(meter, 0), padded)
        token = response.get("NextPageToken")
        if not token:
            break
        if token == request.get("NextPageToken"):
            raise ValueError("Repeated rate calibration page token")
        request["NextPageToken"] = token
    else:
        raise ValueError("Rate calibration page limit reached")
    return {
        "state": "available" if rates else "insufficient_usage",
        "account": account,
        "region": region,
        "period": period,
        "ec2_instance_type": next(
            (
                usage.split(":", 1)[1]
                for usage, meter in meters.items()
                if meter == "ec2"
            ),
            None,
        ),
        "microusd_per_unit_hour": rates,
    }


def _optional_reason(exc):
    response = getattr(exc, "response", {}) or {}
    return response.get("Error", {}).get("Code") or type(exc).__name__


def _credits(billing, account, observed_at):
    if billing is None:
        return {"state": "sdk_unavailable"}
    try:
        result = billing.get_credits(
            accountId=account, startDate=observed_at - timedelta(days=364)
        )
        balance = Decimal(0)
        estimated = Decimal(0)
        estimate_complete = True
        expiries = []
        product_names = set()
        eligibility_complete = True
        for credit in result["credits"]:
            expiry = credit.get("endDate")
            if isinstance(expiry, str):
                expiry = datetime.fromisoformat(expiry.replace("Z", "+00:00"))
            elif expiry is not None and not isinstance(expiry, datetime):
                expiry = datetime.fromtimestamp(expiry, timezone.utc)
            if credit.get("creditStatus") != "ENABLED" or (
                expiry and expiry <= observed_at
            ):
                continue
            amount = credit["remainingAmount"]
            remaining = _usd(amount["currencyAmount"], amount["currencyCode"])
            if remaining <= 0:
                continue
            balance += remaining
            estimate = credit.get("estimatedAmount")
            estimate_complete &= estimate is not None
            if estimate:
                estimated += _usd(estimate["currencyAmount"], estimate["currencyCode"])
            if expiry:
                expiries.append(expiry)
            names = credit.get("applicableProductNames")
            eligibility_complete &= bool(names) and not any(
                name.lower() in {"all", "*", "all products", "all services"}
                for name in names
            )
            product_names.update(name.casefold() for name in names or ())
        return {
            "state": "available",
            "remaining_microusd": _micros(balance),
            "estimated_remaining_microusd": _micros(estimated)
            if estimate_complete
            else None,
            "first_expiry_at": min(expiries).isoformat() if expiries else None,
            "named_products": sorted(product_names) if eligibility_complete else None,
        }
    except Exception as exc:
        return {"state": "unavailable", "reason": _optional_reason(exc)}


def read_snapshot(
    ce,
    *,
    account,
    observed_at,
    pages,
    billing=None,
    budgets=None,
    budget_name=None,
    billing_view=None,
):
    end = observed_at.date()
    start = end.replace(day=1)
    if start == end:  # Cost Explorer periods are half-open and must be nonempty.
        start = (end - timedelta(days=1)).replace(day=1)
    scope = {"Dimensions": {"Key": "LINKED_ACCOUNT", "Values": [account]}}
    credits_and_refunds = {
        "Dimensions": {"Key": "RECORD_TYPE", "Values": ["Credit", "Refund"]}
    }
    request = dict(
        TimePeriod={"Start": start.isoformat(), "End": end.isoformat()},
        Granularity="MONTHLY",
        Metrics=["UnblendedCost"],
    )
    if billing_view:
        request["BillingViewArn"] = billing_view
    charges, estimated = _group_costs(
        ce,
        dict(
            request,
            Filter={"And": [scope, {"Not": credits_and_refunds}]},
            GroupBy=[
                {"Type": "DIMENSION", "Key": key} for key in ("SERVICE", "USAGE_TYPE")
            ],
        ),
        pages,
    )
    adjustments, adjustments_estimated = _group_costs(
        ce,
        dict(
            request,
            Filter={"And": [scope, credits_and_refunds]},
            GroupBy=[{"Type": "DIMENSION", "Key": "RECORD_TYPE"}],
        ),
        pages,
    )
    by_category = defaultdict(Decimal)
    for (service, usage), amount in charges.items():
        by_category[_category(service, usage)] += amount
    subtotal = sum(charges.values(), Decimal(0))
    credit_used = -adjustments.get(("Credit",), Decimal(0))
    refunds = -adjustments.get(("Refund",), Decimal(0))
    credit_report = _credits(billing, account, observed_at)
    if credit_report["state"] == "available":
        names = credit_report.pop("named_products")
        elapsed_days = (end - start).days
        remaining = credit_report["estimated_remaining_microusd"]
        days = (
            (remaining * elapsed_days + _micros(credit_used) - 1)
            // _micros(credit_used)
            if remaining is not None
            and elapsed_days >= 7
            and _micros(credit_used) > 0
            and not billing_view
            else None
        )
        credit_report["projected_days_at_period_rate"] = days
        credit_report["projected_exhaustion_date"] = (
            (end + timedelta(days=days)).isoformat()
            if days is not None and days <= 3650
            else None
        )
        credit_report["charges_outside_named_products_microusd"] = (
            _micros(
                sum(
                    amount
                    for (service, _), amount in charges.items()
                    if service.casefold() not in names and amount > 0
                )
            )
            if names and not billing_view
            else None
        )
    budget = {"state": "not_configured"}
    if budget_name and budgets is not None:
        try:
            data = budgets.describe_budget(AccountId=account, BudgetName=budget_name)[
                "Budget"
            ]
            limits = {"limit": data["BudgetLimit"], **data.get("CalculatedSpend", {})}
            budget = {
                "state": "available",
                **{
                    name: _micros(_usd(money["Amount"], money["Unit"]))
                    for name, money in limits.items()
                    if name in {"limit", "ActualSpend", "ForecastedSpend"}
                },
            }
        except Exception as exc:
            budget = {"state": "unavailable", "reason": _optional_reason(exc)}
    return {
        "observed_at": observed_at.isoformat(),
        "period": request["TimePeriod"],
        "scope": "billing_view_and_account" if billing_view else "account",
        "estimated": estimated or adjustments_estimated,
        "categories_microusd": {
            name: _micros(amount) for name, amount in by_category.items()
        },
        "charges_before_credits_and_refunds_microusd": _micros(subtotal),
        "credits_applied_microusd": _micros(credit_used),
        "refunds_applied_microusd": _micros(refunds),
        "net_microusd": _micros(subtotal + sum(adjustments.values(), Decimal(0))),
        "credits": credit_report,
        "budget_microusd": budget,
    }
