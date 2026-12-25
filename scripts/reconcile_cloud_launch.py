"""Record reviewed provider evidence for an ambiguous cloud launch."""

import argparse
import asyncio
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re


@dataclass(frozen=True)
class Receipt:
    kind: str
    request_id: str
    scope: str
    outcome: str
    reference: str | None
    checked_at: str
    evidence_sha256: str

    def validate(self, at):
        checked = datetime.fromisoformat(self.checked_at)
        if (
            self.kind not in {"compute", "worker"}
            or not re.fullmatch(r"[0-9a-f]{32}", self.request_id)
            or not self.scope
            or self.outcome not in {"never-created", "terminal"}
            or bool(self.reference) != (self.outcome == "terminal")
            or not re.fullmatch(r"[0-9a-f]{64}", self.evidence_sha256)
            or checked.tzinfo is None
            or not at - timedelta(hours=1) <= checked <= at
        ):
            raise ValueError("Invalid or expired provider evidence receipt")
        return checked


async def reconcile_hub(receipt, sessions, at):
    from sqlalchemy import or_, select

    from api.models import (
        CloudComputeJob,
        SystemSetting,
        TradingAccountOwner,
        TradingFleetInstance,
    )
    from api.cloud_compute import CLOSED, hold_compute_lock
    from infra.cloud_execution import Execution
    from infra.compute_dispatcher import as_utc, close_job

    checked = receipt.validate(at)
    key = f"launch_evidence:{receipt.kind}:{receipt.request_id}"
    async with sessions.begin() as db:
        await hold_compute_lock(db)
        if old := await db.get(SystemSetting, key):
            if old.value != asdict(receipt):
                raise ValueError("Launch already resolved with different evidence")
            return
        if receipt.kind == "compute":
            job = await db.get(
                CloudComputeJob, receipt.request_id, with_for_update=True
            )
            if (
                job is None
                or job.state == CLOSED
                or not job.attempts
                or not job.deadline
                or checked < as_utc(job.deadline) + timedelta(minutes=10)
                or compute_scope(job.launch_config) != receipt.scope
                or (job.execution_ref and job.execution_ref != receipt.reference)
                or (job.claimed_at and receipt.outcome == "never-created")
            ):
                raise ValueError(
                    "Evidence is not applicable to this compute reservation"
                )
            if receipt.reference:
                job.execution_ref = receipt.reference
            await close_job(
                db,
                job,
                "Cloud launch was closed following provider reconciliation.",
                execution=Execution(receipt.reference, stopped=True)
                if receipt.reference
                else None,
            )
        else:
            row = await db.get(
                TradingFleetInstance, receipt.request_id, with_for_update=True
            )
            if (
                row is None
                or row.closed_at
                or row.provider_config != receipt.scope
                or checked < as_utc(row.last_action_at) + timedelta(minutes=10)
                or (row.reference and row.reference != receipt.reference)
            ):
                raise ValueError("Evidence is not applicable to this VM reservation")
            if receipt.reference and await db.scalar(
                select(TradingAccountOwner.api_key_id)
                .where(
                    or_(
                        TradingAccountOwner.worker == receipt.reference,
                        TradingAccountOwner.requested_worker == receipt.reference,
                    )
                )
                .limit(1)
            ):
                raise ValueError(
                    "Resolve the VM's trading assignments before closing its reservation"
                )
            row.reference = receipt.reference
            row.state = "closed"
            row.closed_at = checked if receipt.reference else row.created_at
        db.add(SystemSetting(key=key, value=asdict(receipt)))


def compute_scope(config):
    if not config:
        return None
    if config.get("provider") == "enterprise-v1":
        return f"enterprise-v1:{config.get('deployment')}"
    return f"aws:{config.get('region')}:{config.get('cluster')}"


def reconcile_enterprise(receipt, journal, at):
    checked = receipt.validate(at)
    if receipt.scope != f"enterprise-v1:{journal.deployment}":
        raise ValueError("Provider evidence belongs to another Enterprise deployment")
    journal.record_reviewed_launch(
        receipt.kind,
        receipt.request_id,
        receipt.reference,
        checked.timestamp(),
        asdict(receipt),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--receipt", type=Path, required=True)
    parser.add_argument("--enterprise-journal", type=Path)
    parser.add_argument("--deployment")
    parser.add_argument("--confirm", choices=["provider-evidence-reviewed"])
    options = parser.parse_args()
    receipt = Receipt(**json.loads(options.receipt.read_text(encoding="utf-8")))
    at = datetime.now(timezone.utc)
    receipt.validate(at)
    if not options.confirm:
        print(f"Preview: {receipt.kind} {receipt.request_id} -> {receipt.outcome}")
        return
    if options.enterprise_journal:
        from enterprise_service.journal import Journal

        if not options.enterprise_journal.is_file() or not options.deployment:
            parser.error("Use an existing Enterprise journal with its deployment name")
        reconcile_enterprise(
            receipt, Journal(options.enterprise_journal, options.deployment), at
        )
    else:
        from api.database import AsyncSessionLocal

        asyncio.run(reconcile_hub(receipt, AsyncSessionLocal, at))
    print(f"Recorded provider evidence for {receipt.kind} {receipt.request_id}")


if __name__ == "__main__":
    main()
