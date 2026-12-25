"""Refresh the admin billing snapshot with explicitly authorized read-only AWS credentials."""

import argparse
import asyncio
import json
import re


async def refresh(args):
    import boto3
    from botocore.config import Config

    from api.cloud_billing import SNAPSHOT_KEY, reserve_read
    from api.cloud_compute import utc_now
    from api.database import AsyncSessionLocal
    from api.models import SystemSetting
    from infra.aws.billing import read_rate_calibration, read_snapshot

    now = utc_now()
    async with AsyncSessionLocal.begin() as db:
        if not await reserve_read(db, now):
            return {"state": "refresh_limited"}
    session = boto3.Session(profile_name=args.profile)
    config = Config(
        connect_timeout=5, read_timeout=15, retries={"total_max_attempts": 1}
    )

    def client(service):
        return session.client(service, config=config, region_name="us-east-1")

    def read():
        if client("sts").get_caller_identity()["Account"] != args.account:
            raise ValueError("Billing credentials do not match the expected account")
        billing = None
        if "billing" in session.get_available_services():
            candidate = client("billing")
            if hasattr(candidate, "get_credits"):
                billing = candidate
        ce = client("ce")
        snapshot = read_snapshot(
            ce,
            account=args.account,
            observed_at=now,
            pages=args.max_pages,
            billing=billing,
            budgets=client("budgets") if args.budget_name else None,
            budget_name=args.budget_name,
            billing_view=args.billing_view,
        )
        if args.rate_region:
            try:
                snapshot["rate_calibration"] = read_rate_calibration(
                    ce,
                    account=args.account,
                    region=args.rate_region,
                    meters=args.rate_meters,
                    observed_at=now,
                    pages=args.max_pages,
                    billing_view=args.billing_view,
                )
            except Exception as exc:
                snapshot["rate_calibration"] = {
                    "state": "unavailable",
                    "reason": type(exc).__name__,
                }
        return snapshot

    snapshot = await asyncio.to_thread(read)
    async with AsyncSessionLocal.begin() as db:
        await db.merge(SystemSetting(key=SNAPSHOT_KEY, value=snapshot))
    return snapshot


def main():
    from infra.aws.billing import rate_usage_types

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account", required=True)
    parser.add_argument("--profile")
    parser.add_argument("--budget-name")
    parser.add_argument("--billing-view")
    parser.add_argument("--max-pages", type=int, default=5)
    parser.add_argument("--rate-region")
    parser.add_argument("--rate-fargate-cpu-usage")
    parser.add_argument("--rate-fargate-memory-usage")
    parser.add_argument("--rate-ec2-usage")
    parser.add_argument("--allow-metered-reads", action="store_true")
    args = parser.parse_args()
    if not re.fullmatch(r"[0-9]{12}", args.account) or not 1 <= args.max_pages <= 10:
        parser.error("Specify a 12-digit account and a page limit of 1–10")
    if not args.allow_metered_reads:
        parser.error(
            "Cost Explorer requests may incur charges. Pass --allow-metered-reads."
        )
    if args.rate_region or any(
        (
            args.rate_fargate_cpu_usage,
            args.rate_fargate_memory_usage,
            args.rate_ec2_usage,
        )
    ):
        if not args.rate_region or not re.fullmatch(
            r"[a-z]{2}(?:-[a-z0-9]+)+-[0-9]+", args.rate_region
        ):
            parser.error("Specify the region of the billed workers with --rate-region")
        try:
            args.rate_meters = rate_usage_types(
                args.rate_fargate_cpu_usage,
                args.rate_fargate_memory_usage,
                args.rate_ec2_usage,
            )
        except ValueError as exc:
            parser.error(str(exc))
    print(json.dumps(asyncio.run(refresh(args)), indent=2))


if __name__ == "__main__":
    main()
