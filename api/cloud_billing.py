"""Cache for explicitly requested billing reads, isolated from job admission."""

from datetime import datetime, timedelta
import os

from sqlalchemy import JSON, text

from api.models import SystemSetting

ATTEMPT_KEY = "cloud_billing_attempt"
SNAPSHOT_KEY = "cloud_billing_snapshot"
MIN_INTERVAL = timedelta(hours=24)


async def reserve_read(db, now):
    if db.get_bind().dialect.name != "postgresql":
        raise ValueError("Billing refresh requires PostgreSQL")
    if not await db.scalar(
        text("SELECT pg_try_advisory_xact_lock(hashtext('depthsight:aws-billing'))")
    ):
        return False
    previous = await db.get(SystemSetting, ATTEMPT_KEY)
    if previous and now - datetime.fromisoformat(previous.value["at"]) < MIN_INTERVAL:
        return False
    await db.merge(SystemSetting(key=ATTEMPT_KEY, value={"at": now.isoformat()}))
    return True


async def cached_billing(db, now):
    cached = await db.get(SystemSetting, SNAPSHOT_KEY)
    if not cached:
        return {"state": "unavailable"}
    expired = (
        now - datetime.fromisoformat(cached.value["observed_at"]) > MIN_INTERVAL * 2
    )
    return {"state": "stale" if expired else "cached", **cached.value}


async def calibrated_rates(db, now):
    """Enable estimates only for explicitly selected and freshly read AWS scopes."""
    account, region = (
        os.getenv("HUB_BILLING_RATE_ACCOUNT"),
        os.getenv("HUB_BILLING_RATE_REGION"),
    )
    if not account or not region:
        return {}
    snapshot = await db.scalar(
        text("SELECT value FROM cloud_billing_rate_snapshot").columns(value=JSON)
    )
    if (
        not snapshot
        or not timedelta(0)
        <= now - datetime.fromisoformat(snapshot["observed_at"])
        <= MIN_INTERVAL * 2
    ):
        return {}
    rates = snapshot.get("rate_calibration") or {}
    if rates.get("state") != "available" or (
        rates.get("account"),
        rates.get("region"),
    ) != (account, region):
        return {}
    values = {
        key: value
        for key, value in rates.get("microusd_per_unit_hour", {}).items()
        if type(value) is int and 1 <= value <= 10_000_000
    }
    instance_type = os.getenv("HUB_BILLING_RATE_EC2_INSTANCE_TYPE")
    if not instance_type or rates.get("ec2_instance_type") != instance_type:
        values.pop("ec2", None)
    return values
