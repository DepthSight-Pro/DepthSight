from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from api.cloud_compute import ATTACHED
from api.job_capabilities import lock_worker_job, object_grant_ttl, reserve_object_grant
from infra.job_capability import accepts_job_token, issue_job_token
from infra.pipeline_execution import token_for


def test_capability_is_bound_to_job_and_workload():
    job_id, other = "a" * 32, "b" * 32
    secret = "1" * 32
    authorization = "Bearer " + token_for(job_id, secret)
    assert accepts_job_token("history-worker", job_id, secret, authorization)
    assert not accepts_job_token("history-worker", other, secret, authorization)
    assert not accepts_job_token("research-worker", job_id, secret, authorization)
    assert not accepts_job_token("history-worker", job_id, "short", authorization)
    assert not accepts_job_token("history-worker", "invalid", secret, authorization)
    assert token_for(job_id, secret) != issue_job_token("ai-worker", job_id, secret)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalid", ["wrong-ref", "cancelled", "expired", "unadmitted", "terminal"]
)
async def test_worker_cannot_write_outside_active_admitted_execution(invalid):
    now = datetime(2026, 12, 10, tzinfo=timezone.utc)
    # A deadline can come from a PostgreSQL timestamp with a timezone offset.
    zone = timezone(timedelta(hours=9))
    job = SimpleNamespace(
        user_id=1,
        state=ATTACHED,
        execution_ref="execution-A",
        cancel_requested=invalid == "cancelled",
        deadline=(
            now + timedelta(seconds=-1 if invalid == "expired" else 1)
        ).astimezone(zone),
    )
    task = SimpleNamespace(status="REVOKED" if invalid == "terminal" else "RUNNING")
    db = SimpleNamespace(scalar=AsyncMock(side_effect=[job, task]))
    with pytest.raises(HTTPException) as failure:
        await lock_worker_job(
            db,
            "a" * 32,
            "execution-B" if invalid == "wrong-ref" else "execution-A",
            workload="example",
            admitted=lambda job: invalid != "unadmitted",
            now=now,
        )
    assert failure.value.status_code == 409
    assert db.scalar.call_count == (2 if invalid == "terminal" else 1)


def test_object_grants_charge_unique_keys_and_refuse_rebinding():
    uploads = {"part-1": 6}
    limit = {"max_objects": 2, "max_bytes": 8}
    assert reserve_object_grant(uploads, "part-1", 6, **limit) == uploads
    assert reserve_object_grant(uploads, "part-2", 2, **limit) == {
        **uploads,
        "part-2": 2,
    }
    for key, size, status in [("part-1", 1, 409), ("part-2", 3, 413)]:
        with pytest.raises(HTTPException) as error:
            reserve_object_grant(uploads, key, size, **limit)
        assert error.value.status_code == status
    assert uploads == {"part-1": 6}


def test_presigned_grant_expires_by_the_job_deadline():
    now = datetime(2026, 12, 10, tzinfo=timezone.utc)
    assert object_grant_ttl(now + timedelta(minutes=3), now, maximum_seconds=120) == 120
    assert object_grant_ttl(now + timedelta(seconds=7), now, maximum_seconds=120) == 7
    with pytest.raises(HTTPException) as error:
        object_grant_ttl(now + timedelta(milliseconds=500), now, maximum_seconds=120)
    assert error.value.status_code == 409
