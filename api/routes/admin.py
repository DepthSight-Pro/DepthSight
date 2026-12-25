import asyncio
import logging
import json
from pathlib import Path
from typing import Optional, List, Literal
from datetime import timedelta, datetime, date
import os
import pandas as pd
from pydantic import BaseModel, Field

import redis.asyncio as redis
from fastapi import APIRouter, Depends, HTTPException, status, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from .. import crud, models, schemas, security
from ..database import get_db
from ..dependencies import require_admin_role
from ..fleet_capacity import (
    get_max_global_live_strategies,
    read_fleet_controllers,
    read_fleet_resources,
    read_fleet_strategies,
)
from ..redis_client import get_redis_client
from ..plans import plans_config
from ..audit_logger import AuditEventType, audit_logger, get_client_ip

from celery.result import AsyncResult
from api.celery_app import celery_app

logger = logging.getLogger(__name__)

# --- Admin Router ---
admin_router = APIRouter(
    prefix="/api/v1/admin", tags=["Admin"], dependencies=[Depends(require_admin_role)]
)


@admin_router.get("/test-admin")
async def test_admin_endpoint():
    return {"message": "Admin endpoint works!"}


@admin_router.get("/cloud-compute")
async def admin_cloud_compute(db: AsyncSession = Depends(get_db)):
    from sqlalchemy import func

    from api.cloud_billing import cached_billing
    from api.cloud_compute import (
        ComputeUnavailable,
        Limits,
        cloud_backtest_enabled,
        budget_settings,
        cloud_budget,
        compute_costs,
        trading_budget_usage,
        uses_cloud_compute,
        utc_now,
    )

    job = models.CloudComputeJob
    try:
        limits = Limits.from_env()
        mode = "fargate" if uses_cloud_compute() else "local"
        if mode == "fargate":
            policy = await budget_settings(db, limits)
            cap, infrastructure, obligations = (
                policy["global_microusd"],
                policy["infrastructure_microusd"],
                policy["trading_reserve_microusd"],
            )
        else:
            policy = None
            cap, infrastructure, obligations = cloud_budget()
    except ComputeUnavailable as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    counts = await db.execute(select(job.state, func.count()).group_by(job.state))
    now = utc_now()
    spent, reserved = await compute_costs(db, now)
    trading_spent, trading_reserved = await trading_budget_usage(db, now)
    return {
        "data": {
            "mode": mode,
            "cloud_backtest_engines": [
                engine
                for engine in ("vector", "kline")
                if cloud_backtest_enabled(engine)
            ],
            "states": dict(counts.all()),
            "monthly_microusd": policy["research_microusd"]
            if policy
            else limits.budget,
            "budget_policy": policy,
            "reserved_and_spent_microusd": spent + reserved,
            "local_cost_control_microusd": {
                "cap": cap,
                "infrastructure_estimate": infrastructure,
                "trading_obligations_reserve": obligations,
                "compute_spent": spent,
                "compute_reserved": reserved,
                "trading_spent": trading_spent,
                "trading_reserved": trading_reserved,
            },
            "provider_billing": await cached_billing(db, now)
            if mode == "fargate"
            else None,
            "max_workers": limits.max_workers,
            "max_pending": limits.max_pending,
            "max_vcpu": limits.max_vcpu,
            "max_memory_mib": limits.max_memory_mib,
            "max_job_microusd": limits.max_job_cost,
        }
    }


class CloudBudgetUpdate(BaseModel):
    revision: int = Field(strict=True, ge=0)
    global_microusd: int = Field(strict=True, ge=0, le=1_000_000_000)
    research_microusd: int = Field(strict=True, ge=0, le=1_000_000_000)
    trading_reserve_microusd: int = Field(strict=True, ge=0, le=1_000_000_000)


@admin_router.put("/cloud-compute/budget")
async def admin_change_cloud_budget(
    values: CloudBudgetUpdate,
    actor: models.User = Depends(require_admin_role),
    db: AsyncSession = Depends(get_db),
):
    from api.cloud_compute import ComputeUnavailable, change_budget_settings

    try:
        updated = await change_budget_settings(db, values.model_dump(), actor.id)
        await db.commit()
    except ComputeUnavailable as exc:
        await db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return {"data": updated}


@admin_router.get("/users", response_model=schemas.PaginatedUsers)
async def admin_get_users(
    skip: int = 0,
    limit: int = 100,
    search: Optional[str] = None,
    plan: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
):
    """
    Get a paginated list of users.
    Admin only.
    """
    users, total_count = await crud.get_users_paginated(
        db, skip=skip, limit=limit, search=search, plan=plan
    )
    return {"users": users, "total": total_count}


@admin_router.get("/users/{user_id}", response_model=schemas.User)
async def admin_get_user(user_id: int, db: AsyncSession = Depends(get_db)):
    """
    Get details for a specific user.
    Admin only.
    """
    user = await crud.admin_get_user_details(db, user_id=user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    return user


@admin_router.get(
    "/users/{user_id}/details", response_model=schemas.AdminUserExtendedDetails
)
async def admin_get_user_extended(user_id: int, db: AsyncSession = Depends(get_db)):
    """
    Get extended details for a specific user including tasks, wallet and bonuses.
    Admin only.
    """
    details = await crud.admin_get_user_extended_details(db, user_id=user_id)
    if details is None:
        raise HTTPException(status_code=404, detail="User not found")
    # Explicitly convert to schema using model_validate
    return schemas.AdminUserExtendedDetails.model_validate(details)


@admin_router.get("/dashboard/stats", response_model=schemas.DashboardStats)
async def get_dashboard_stats(
    db: AsyncSession = Depends(get_db),
    redis_client: redis.Redis = Depends(get_redis_client),
):
    """
    Get key metrics for the admin dashboard, including the live fleet gauges.

    Gauges come from Redis (bot shards publish every 60s) rather than the DB:
    they reflect what the workers run right now, which is what the capacity
    cap and the launch-day watch depend on.

    "No shard reporting" is reported as unknown (-1), not as zero: right after
    a bot restart the dashboard would otherwise show an idle platform while
    every worker is still coming up.
    """
    stats = await crud.get_dashboard_stats(db)
    strategies, shards_reporting = await read_fleet_strategies(redis_client)
    controllers, _ = await read_fleet_controllers(redis_client)

    unknown = strategies < 0 or controllers < 0 or shards_reporting == 0
    stats.fleet_strategies = -1 if unknown else strategies
    stats.fleet_controllers = -1 if unknown else controllers
    stats.fleet_shards_reporting = shards_reporting
    stats.fleet_strategy_cap = get_max_global_live_strategies()
    return stats


@admin_router.get("/trading-fleet/resources")
async def trading_fleet_resources(
    redis_client: redis.Redis = Depends(get_redis_client),
):
    import os
    import time

    from api.fleet_capacity import fleet_capacity_preview

    samples = await read_fleet_resources(redis_client)
    try:
        target = int(os.getenv("HUB_TRADING_STRATEGIES_PER_HOST", "0"))
    except ValueError:
        target = 0
    return {
        "data": samples,
        "capacity_preview": fleet_capacity_preview(samples, time.time(), target),
    }


@admin_router.put("/users/{user_id}", response_model=schemas.User)
async def admin_update_user(
    user_id: int,
    update_data: schemas.AdminUserUpdate,
    db: AsyncSession = Depends(get_db),
    redis_client: redis.Redis = Depends(get_redis_client),
):
    """
    Update a user's plan or active status.
    Admin only.
    """
    existing_user = await crud.admin_get_user_details(db, user_id=user_id)
    if not existing_user:
        raise HTTPException(status_code=404, detail="User not found")

    previous_plan = existing_user.plan
    updated_user = await crud.admin_update_user(
        db, user_id=user_id, update_data=update_data
    )
    if not updated_user:
        raise HTTPException(status_code=404, detail="User not found")

    await db.commit()
    await db.refresh(updated_user)

    if update_data.plan is not None and update_data.plan != previous_plan:
        try:
            from ..depthsight_api import _sync_live_runtime_for_plan_change

            await _sync_live_runtime_for_plan_change(
                redis_client=redis_client,
                db=db,
                user_id=updated_user.id,
                previous_plan=previous_plan,
                new_plan=updated_user.plan,
            )
        except Exception as exc:
            logger.error(
                "Failed to sync live runtime after admin plan update for user_id=%s: %s",
                updated_user.id,
                exc,
                exc_info=True,
            )

    return updated_user


@admin_router.post(
    "/users/{user_id}/bonuses",
    response_model=schemas.ApiResponse,
    status_code=status.HTTP_201_CREATED,
)
async def admin_issue_bonus(
    user_id: int,
    bonus_data: schemas.AdminBonusCreate,
    db: AsyncSession = Depends(get_db),
):
    """
    Manually issue an active bonus to a user.
    Admin only.
    """
    # Check that user exists
    user = await crud.admin_get_user_details(db, user_id=user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    await crud.admin_create_bonus(db, user_id=user_id, bonus_data=bonus_data)
    await db.commit()
    return {
        "data": {
            "message": f"Bonus '{bonus_data.feature_name}' issued successfully to user {user_id}."
        }
    }


@admin_router.post("/users/{user_id}/impersonate", response_model=schemas.Token)
async def admin_impersonate_user(
    user_id: int,
    request: Request,  # To get IP
    db: AsyncSession = Depends(get_db),
    admin_user: models.User = Depends(require_admin_role),
):
    """
    Generate a short-lived token to log in as another user.
    Admin only.
    """
    target_user = await crud.admin_get_user_details(db, user_id=user_id)
    if not target_user:
        raise HTTPException(status_code=404, detail="User to impersonate not found")

    if not target_user.is_active:
        raise HTTPException(
            status_code=403, detail="Cannot impersonate an inactive user."
        )

    # Log impersonation - critical security event
    audit_logger.admin_impersonation(
        admin_user_id=admin_user.id,
        admin_username=admin_user.username,
        target_user_id=target_user.id,
        target_username=target_user.username,
        ip_address=get_client_ip(request),
    )

    # Create short-lived token (e.g. for 5 minutes)
    impersonation_token_expires = timedelta(minutes=5)
    access_token = security.create_access_token(
        data={
            "sub": target_user.username,
            "imp": admin_user.id,  # Add claim for auditing
        },
        expires_delta=impersonation_token_expires,
    )
    return schemas.Token(access_token=access_token, token_type="bearer")


@admin_router.get("/bonuses/available", response_model=List[schemas.AvailableBonus])
async def get_available_bonuses():
    """
    Get a list of all bonuses that can be manually issued from the plans config.
    Admin only.
    """
    try:
        # plans_config is already imported at the top of the file
        bonus_config = plans_config.get_referral_bonus_config()
        # Assuming there might be another section for bonuses
        # For simplicity, take bonuses from referral program for now

        available_bonuses = []

        # Extract bonuses from config. This code can be expanded
        # if a separate 'issuable_bonuses' section appears in YML.
        referrer_bonus = bonus_config.get("referrer_bonus")
        referred_bonus = bonus_config.get("referred_user_bonus")

        if referrer_bonus:
            available_bonuses.append(
                schemas.AvailableBonus(
                    feature_name=referrer_bonus["feature_name"],
                    description=referrer_bonus.get(
                        "description",
                        f"Bonus for referrer: +{referrer_bonus['quantity']} {referrer_bonus['feature_name']}",
                    ),
                    default_quantity=referrer_bonus["quantity"],
                )
            )

        if referred_bonus:
            available_bonuses.append(
                schemas.AvailableBonus(
                    feature_name=referred_bonus["feature_name"],
                    description=referred_bonus.get(
                        "description",
                        f"Bonus for new user: +{referred_bonus['quantity']} {referred_bonus['feature_name']}",
                    ),
                    default_quantity=referred_bonus["quantity"],
                )
            )

        # Remove duplicates if feature_name is identical
        unique_bonuses = {b.feature_name: b for b in available_bonuses}

        return list(unique_bonuses.values())

    except Exception as e:
        # There is already error logging in plans.py, but let's add it here too
        logger.error(
            f"Failed to load available bonuses from config: {e}", exc_info=True
        )
        raise HTTPException(
            status_code=500, detail="Could not load available bonuses configuration."
        )


@admin_router.get("/analytics/foundations", response_model=List[schemas.FoundationStat])
async def get_foundation_stats(
    source_type: Literal["backtest", "live", "paper"] = Query(...),
    db: AsyncSession = Depends(get_db),
):
    """
    Get foundation effectiveness statistics.
    Admin only.
    """
    stats = await crud.get_foundation_effectiveness_stats(db, source_type=source_type)
    return stats


@admin_router.get(
    "/analytics/market-sentiment", response_model=List[schemas.MarketSentimentStat]
)
async def get_market_sentiment_stats(
    source_type: Literal["backtest", "live", "paper"] = Query(...),
    db: AsyncSession = Depends(get_db),
):
    """
    Get market sentiment statistics.
    Admin only.
    """
    stats = await crud.get_market_sentiment(db, source_type=source_type)
    return stats


@admin_router.get("/health/tasks")
async def get_problematic_tasks(db: AsyncSession = Depends(get_db)):
    """
    Get list of problematic tasks (failed in last 24h or stuck running > 60 min).
    Admin only.
    """
    tasks = await crud.get_problematic_tasks(db)
    return {"data": tasks}


@admin_router.get("/health/metrics", response_model=schemas.SystemMetrics)
async def get_system_metrics(
    redis_client: redis.Redis = Depends(get_redis_client),
    db: AsyncSession = Depends(get_db),
):
    """
    Get system-wide performance and health metrics.
    Admin only.
    """
    # TODO: Replace with real metric gathering logic
    return {
        "average_response_time_ms": 22.0,
        "uptime_30_days_percent": 99.98,
        "total_requests_24h": 1234567,
        "error_rate_24h": 0.02,
    }


@admin_router.post("/system/update")
async def trigger_system_update(
    request: Request,
    current_user: models.User = Depends(require_admin_role),
):
    """
    Creates .update_trigger file inside the shared data volume to trigger
    a host-side git pull and docker rebuild (host cron polls every minute).
    Admin only. Idempotent: returns already_updating if one is in progress.
    """
    # Absolute path inside the container (/app/data); fall back to relative
    # path for local dev / tests where /app does not exist.
    data_dir = Path("/app/data") if Path("/app/data").is_dir() else Path("data")
    trigger_file = data_dir / ".update_trigger"
    running_file = data_dir / ".update_running"
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        if trigger_file.exists() or running_file.exists():
            return {
                "status": "already_updating",
                "message": "Update already in progress. The system will restart shortly.",
            }
        # Remove stale outcome markers so the new run starts from a clean state
        for stale in (data_dir / ".update_done", data_dir / ".update_failed"):
            try:
                stale.unlink()
            except FileNotFoundError:
                pass
        trigger_file.touch(exist_ok=True)
    except OSError as e:
        logger.error(f"Failed to create update trigger file: {e}", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail="Could not trigger update (data volume not writable).",
        )
    audit_logger.log_event(
        event_type=AuditEventType.SYSTEM_UPDATE_TRIGGERED,
        user_id=current_user.id,
        username=current_user.username,
        ip_address=get_client_ip(request),
        success=True,
        severity="WARNING",
    )
    return {
        "status": "updating",
        "message": "Update triggered. The system will restart in a few seconds.",
    }


@admin_router.get("/system/update/status")
async def get_system_update_status():
    """
    Pollable update status for the admin UI. Reads marker files from the
    shared data volume (written by the host-side update.sh):
    pending (.update_trigger) -> running (.update_running) ->
    done (.update_done) / failed (.update_failed).
    Admin only.
    """
    data_dir = Path("/app/data") if Path("/app/data").is_dir() else Path("data")

    def _marker(name: str) -> Optional[dict]:
        p = data_dir / name
        try:
            st = p.stat()
        except OSError:
            return None
        try:
            content = p.read_text(encoding="utf-8", errors="replace").strip() or None
        except OSError:
            content = None
        return {
            "updated_at": datetime.fromtimestamp(st.st_mtime).isoformat(),
            "detail": content,
        }

    running = _marker(".update_running")
    if running is not None:
        return {"state": "running", **running}
    pending = _marker(".update_trigger")
    if pending is not None:
        # Trigger seen by cron within a minute; treat as pending
        return {"state": "pending", **pending}
    failed = _marker(".update_failed")
    if failed is not None:
        return {"state": "failed", **failed}
    done = _marker(".update_done")
    if done is not None:
        return {"state": "done", **done}
    return {"state": "idle", "updated_at": None, "detail": None}


@admin_router.get("/logs/errors")
async def get_all_error_logs(
    limit: int = Query(100, ge=1, le=500),
    level: Literal["ERROR", "WARNING"] = Query("ERROR"),
    db: AsyncSession = Depends(get_db),
    redis_client: redis.Redis = Depends(get_redis_client),
):
    """
    Get recent error/warning logs from all users.
    Scans all user log histories in Redis and returns errors/warnings.
    Admin only.
    """
    try:
        # Get all user IDs from database
        result = await db.execute(select(models.User.id))
        user_ids = [row[0] for row in result.all()]

        error_logs = []

        # Scan each user's log history
        for user_id in user_ids:
            history_key = f"log_history:{user_id}"
            log_entries_json = await redis_client.lrange(history_key, 0, 99)

            for entry_json in log_entries_json:
                try:
                    log_entry = json.loads(entry_json)
                    # Filter by level (ERROR or WARNING)
                    if (
                        log_entry.get("level") in [level, "ERROR"]
                        if level == "ERROR"
                        else [level]
                    ):
                        log_entry["user_id"] = user_id  # Add user_id to log entry
                        error_logs.append(log_entry)
                except json.JSONDecodeError:
                    continue

        # Sort by timestamp (most recent first)
        error_logs.sort(key=lambda x: x.get("timestamp", ""), reverse=True)

        # Limit results
        error_logs = error_logs[:limit]

        return {"data": error_logs}
    except Exception as e:
        logger.error(f"Failed to retrieve error logs: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Could not retrieve error logs.")


# --- Affiliate Program Admin Endpoints ---


@admin_router.get(
    "/affiliates",
    response_model=schemas.PaginatedAdminUsers,
    summary="Get all affiliates with their statistics",
)
async def admin_get_affiliates(
    skip: int = 0, limit: int = 10, db: AsyncSession = Depends(get_db)
):
    """
    Retrieves a paginated list of all users with the 'affiliate' role,
    along with their referral and commission statistics.
    Admin only.
    """
    affiliates, total = await crud.get_affiliates_with_stats(db, skip=skip, limit=limit)

    # Pydantic's from_attributes=True will handle the attached 'stats' attribute
    # when validating against AffiliateWithStats schema.

    return {"total": total, "users": affiliates}


@admin_router.get(
    "/affiliates/{user_id}/commissions",
    response_model=schemas.PaginatedCommissions,
    summary="Get commissions for a specific affiliate",
)
async def admin_get_affiliate_commissions(
    user_id: int, skip: int = 0, limit: int = 100, db: AsyncSession = Depends(get_db)
):
    """
    Retrieves a paginated list of commissions for a specific affiliate.
    Admin only.
    """
    # First, check if the user exists
    user = await crud.admin_get_user_details(db, user_id=user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    commissions, total = await crud.get_commissions_for_affiliate(
        db, affiliate_user_id=user_id, skip=skip, limit=limit
    )
    return {"total": total, "commissions": commissions}


@admin_router.get(
    "/affiliates/{user_id}/referrals",
    response_model=schemas.PaginatedAdminAffiliateReferrals,
    summary="Get referrals for a specific affiliate",
)
async def admin_get_affiliate_referrals(
    user_id: int, skip: int = 0, limit: int = 100, db: AsyncSession = Depends(get_db)
):
    """
    Retrieves a paginated list of referred users for a specific affiliate.
    Admin only.
    """
    # First, check if the user exists
    user = await crud.admin_get_user_details(db, user_id=user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    users, total = await crud.get_referrals_for_affiliate(
        db, affiliate_user_id=user_id, skip=skip, limit=limit
    )
    return {"total": total, "referrals": users}


@admin_router.get(
    "/payouts",
    response_model=schemas.PaginatedAdminAffiliatePayouts,
    summary="Get all affiliate payout requests",
)
async def admin_get_payouts(
    status: Optional[str] = Query(
        None, description="Filter by status: pending, paid, rejected, all"
    ),
    skip: int = Query(0, ge=0),
    limit: int = Query(10, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
):
    """
    Retrieves a paginated list of all payout requests across partners.
    Admin only.
    """
    payouts, total = await crud.admin_get_payouts(
        db, status=status, skip=skip, limit=limit
    )
    return {"total": total, "payouts": payouts}


@admin_router.post(
    "/payouts/{payout_id}/process",
    response_model=schemas.AffiliatePayout,
    summary="Process an affiliate payout request",
)
async def admin_process_payout(
    payout_id: str,
    payload: schemas.ProcessPayoutRequest,
    db: AsyncSession = Depends(get_db),
):
    """
    Approves (mark as 'paid' with transactionId) or rejects an affiliate payout.
    If rejected, funds revert back to the affiliate's available balance.
    Admin only.
    """
    try:
        payout = await crud.admin_process_payout(
            db,
            payout_id=payout_id,
            status=payload.status,
            transaction_id=payload.transaction_id,
            notes=payload.notes,
        )
        return payout
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@admin_router.get(
    "/affiliates/{user_id}/payouts",
    response_model=schemas.PaginatedAffiliatePayouts,
    summary="Get payout requests for a specific affiliate",
)
async def admin_get_affiliate_payouts(
    user_id: int,
    skip: int = Query(0, ge=0),
    limit: int = Query(10, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
):
    """
    Retrieves a paginated list of payout requests for a specific affiliate.
    Admin only.
    """
    user = await crud.admin_get_user_details(db, user_id=user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    payouts, total = await crud.get_payouts_for_user(
        db, user_id=user_id, skip=skip, limit=limit
    )
    return {"total": total, "payouts": payouts}


PIPELINE_LOG_FILE = Path("logs") / "download_pipeline.log"


class PipelineStartRequest(BaseModel):
    symbols: str
    data_types: str
    start_date: str = ""
    end_date: str = ""
    timeframes: str = "1m"
    update_only: bool = False
    enrich_only: bool = False
    delete_aggtrades: bool = False


class CatchUpRequest(BaseModel):
    delete_aggtrades: bool = True


def _uses_cloud_pipeline():
    from api.cloud_compute import ComputeUnavailable, uses_cloud_compute

    try:
        return uses_cloud_compute()
    except ComputeUnavailable as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


async def _start_cloud_pipeline(req, db, admin_user, *, catch_up=False, commit=True):
    from datetime import timezone

    from api.cloud_compute import ComputeUnavailable
    from api.cloud_history_pipeline import archive_retry_state, queue_history_candidate
    from infra.history_pipeline import (
        MAX_CATCH_UP_SYMBOLS,
        MAX_PIPELINE_SYMBOLS,
        pipeline_request,
        staging_bucket,
    )

    try:
        staging_bucket()
    except ValueError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    try:
        params = pipeline_request(
            req.model_dump(),
            datetime.now(timezone.utc).date(),
            max_symbols=MAX_CATCH_UP_SYMBOLS if catch_up else MAX_PIPELINE_SYMBOLS,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if params["enrich_only"]:
        from botocore.exceptions import BotoCoreError, ClientError
        from infra.history_layout import active_history_version

        try:
            source_version = await asyncio.to_thread(active_history_version)
        except (BotoCoreError, ClientError, KeyError, ValueError) as exc:
            raise HTTPException(
                503, "The active history version is unavailable."
            ) from exc
        if not source_version:
            raise HTTPException(
                status_code=503, detail="Configure the active history version first."
            )
        params["source_version"] = source_version
    elif req.update_only or catch_up:
        from datetime import date

        from botocore.exceptions import BotoCoreError, ClientError
        from infra.history_incremental import ALLOW_ARCHIVE_GAPS, plan_incremental

        try:
            window = (
                {"first": date.fromisoformat(params["start_date"])} if catch_up else {}
            )
            auto_publish = catch_up and os.getenv("HUB_HISTORY_AUTO_PUBLISH") == "true"
            if (
                auto_publish
                and os.getenv("HUB_PIPELINE_ISOLATED", "false").lower() == "true"
            ):
                params[ALLOW_ARCHIVE_GAPS] = True
                window.update(await archive_retry_state(db, datetime.now(timezone.utc)))
            params = await asyncio.to_thread(
                plan_incremental,
                params,
                date.fromisoformat(params["end_date"]),
                **window,
            )
        except (BotoCoreError, ClientError, KeyError, ValueError) as exc:
            raise HTTPException(
                status_code=503, detail="The approved history could not be inventoried."
            ) from exc
        if not params["missing_partitions"]:
            deferred = len(params.get("deferred_partitions", []))
            return {
                "message": (
                    "Available history is current; missing archives are waiting for retry."
                    if deferred
                    else "The approved history already covers the selected dates."
                ),
                "task_id": None,
                "deferred_partitions_count": deferred,
            }
        if auto_publish:
            params["auto_publish"] = True
    try:
        task_id = await queue_history_candidate(
            db, admin_user.id, params, operator=True
        )
        if commit:
            await db.commit()
    except ComputeUnavailable as exc:
        await db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return {"message": "Cloud pipeline queued.", "task_id": task_id}


@admin_router.post("/data-pipeline/start")
async def start_data_pipeline(
    req: PipelineStartRequest,
    redis_client: redis.Redis = Depends(get_redis_client),
    db: AsyncSession = Depends(get_db),
    admin_user: models.User = Depends(require_admin_role),
):
    if _uses_cloud_pipeline():
        return await _start_cloud_pipeline(req, db, admin_user)
    task_id = await redis_client.get("depthsight:data-pipeline:task_id")
    status_val = await redis_client.get("depthsight:data-pipeline:status")

    is_running = status_val == "running"
    if is_running and task_id:
        res = AsyncResult(task_id, app=celery_app)
        if res.state in ["SUCCESS", "FAILURE", "REVOKED"]:
            is_running = False

    if is_running:
        raise HTTPException(status_code=400, detail="Pipeline is already running.")

    cmd_args = []
    cmd_args.extend(["--symbols", req.symbols])
    cmd_args.extend(["--data-types", req.data_types])
    cmd_args.extend(["--timeframes", req.timeframes])

    if req.update_only:
        cmd_args.append("--update")
    else:
        if not req.start_date or not req.end_date:
            raise HTTPException(
                status_code=400,
                detail="Start and end dates are required unless update_only is true.",
            )
        cmd_args.extend(["--start-date", req.start_date])
        cmd_args.extend(["--end-date", req.end_date])

    if req.enrich_only:
        cmd_args.append("--enrich-only")
    if req.delete_aggtrades:
        cmd_args.append("--delete-aggtrades")

    try:
        # Clear log file before starting
        PIPELINE_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(PIPELINE_LOG_FILE, "w", encoding="utf-8") as f:
            f.write("Starting pipeline via Celery worker...\n")

        task = celery_app.send_task("run_data_pipeline_task", args=[cmd_args])
        await redis_client.set("depthsight:data-pipeline:task_id", task.id)
        await redis_client.set("depthsight:data-pipeline:status", "running")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    return {"message": "Pipeline started successfully."}


@admin_router.get("/data-pipeline/status")
async def get_data_pipeline_status(
    redis_client: redis.Redis = Depends(get_redis_client),
    db: AsyncSession = Depends(get_db),
):
    if _uses_cloud_pipeline():
        from api.cloud_compute import CLOSED
        from infra.history_pipeline import TASK_NAME

        job = models.CloudComputeJob
        task = models.Task
        row = (
            await db.execute(
                select(job, task)
                .join(task, task.task_id == job.task_id)
                .where(job.task_name == TASK_NAME)
                .order_by(job.created_at.desc())
                .limit(1)
            )
        ).first()
        if row is None:
            return {"is_running": False, "logs": "", "progress": 0, "current_task": ""}
        job, task = row
        running = job.state != CLOSED
        progress = (
            100
            if task.status == "COMPLETED"
            else (task.results or {}).get("progress", 0)
        )
        label = task.error_message or task.status
        outcome = task.results or {}
        publication = outcome.get("publication")
        gaps = len(outcome.get("archive_gaps", {})) + outcome.get(
            "deferred_partitions_count", 0
        )
        if publication == "pending":
            label = "Publishing history catalogue"
        elif publication == "active":
            label = f"Active catalogue: {outcome['history_version']}"
            if gaps:
                label += f" ({gaps} scoped partitions still pending)"
        elif publication == "deferred":
            label = f"No new files published ({gaps} scoped partitions still pending)"
        elif publication == "failed":
            label = task.results["publication_error"]
        if running and job.claimed_at and not job.cancel_requested:
            try:
                meta = await asyncio.to_thread(
                    celery_app.backend.get_task_meta, task.task_id
                )
                if meta["status"] == "PROGRESS" and isinstance(meta["result"], dict):
                    progress = meta["result"].get("progress", progress)
                    label = meta["result"].get("message", label)
            except Exception:
                pass  # The durable task state is still available.
        if running and job.cancel_requested:
            label = "Cancelling"
        return {
            "is_running": running,
            "logs": (task.results or {}).get("candidate", ""),
            "progress": progress,
            "current_task": label,
            "task_id": task.task_id,
            "result": task.results,
        }
    task_id = await redis_client.get("depthsight:data-pipeline:task_id")
    status_val = await redis_client.get("depthsight:data-pipeline:status")

    is_running = status_val == "running"

    if is_running and task_id:
        res = AsyncResult(task_id, app=celery_app)
        if res.state in ["SUCCESS", "FAILURE", "REVOKED"]:
            is_running = False
            new_status = (
                "completed"
                if res.state == "SUCCESS"
                else ("stopped" if res.state == "REVOKED" else "failed")
            )
            await redis_client.set("depthsight:data-pipeline:status", new_status)

    logs = ""
    progress = 0.0
    current_task = ""

    if PIPELINE_LOG_FILE.exists():
        try:
            with open(PIPELINE_LOG_FILE, "r", encoding="utf-8") as f:
                lines = f.readlines()
                logs = "".join(lines[-100:])

                # Parse progress: look for [PROGRESS]: XX.X% | Msg
                import re

                for line in reversed(lines):
                    match = re.search(r"\[PROGRESS\]:\s+(\d+\.\d+)%\s+\|\s+(.*)", line)
                    if match:
                        progress = float(match.group(1))
                        current_task = match.group(2).strip()
                        break
        except Exception:
            pass

    return {
        "is_running": is_running,
        "logs": logs,
        "progress": progress,
        "current_task": current_task,
    }


@admin_router.post("/data-pipeline/stop")
async def stop_data_pipeline(
    redis_client: redis.Redis = Depends(get_redis_client),
    db: AsyncSession = Depends(get_db),
):
    if _uses_cloud_pipeline():
        from api.cloud_compute import CLOSED
        from infra.history_pipeline import TASK_NAME

        job = models.CloudComputeJob
        active = await db.scalar(
            select(job)
            .where(job.task_name == TASK_NAME, job.state != CLOSED)
            .order_by(job.created_at.desc())
            .limit(1)
            .with_for_update()
        )
        if active is None:
            raise HTTPException(status_code=400, detail="Pipeline is not running.")
        active.cancel_requested = True
        await db.commit()
        return {"message": "Cloud pipeline cancellation requested."}
    task_id = await redis_client.get("depthsight:data-pipeline:task_id")
    status_val = await redis_client.get("depthsight:data-pipeline:status")

    if status_val != "running" or not task_id:
        raise HTTPException(status_code=400, detail="Pipeline is not running.")

    try:
        celery_app.control.revoke(task_id, terminate=True, signal="SIGTERM")
        await redis_client.set("depthsight:data-pipeline:status", "stopped")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    return {"message": "Pipeline stopped."}


def _get_kline_1m_info(f: Path, pfile) -> Optional[dict]:
    import json

    size_mb = round(f.stat().st_size / (1024 * 1024), 2)
    is_enriched = "tape_total_count_5s" in pfile.schema.names

    idx_col = None
    if pfile.schema_arrow.pandas_metadata:
        try:
            pm = json.loads(pfile.schema_arrow.pandas_metadata)
            index_cols = pm.get("index_columns", [])
            if (
                index_cols
                and isinstance(index_cols[0], str)
                and index_cols[0] in pfile.schema.names
            ):
                idx_col = index_cols[0]
        except Exception:
            pass

    if not idx_col:
        for candidate in (
            "__index_level_0__",
            "open_time",
            "timestamp",
            "time",
            "date",
            "datetime",
        ):
            if candidate in pfile.schema.names:
                idx_col = candidate
                break

    s_date, e_date = None, None

    if idx_col:
        try:
            first_batch = next(pfile.iter_batches(batch_size=1, columns=[idx_col]))
            d0_val = first_batch.column(0)[0].as_py()

            last_rg_idx = pfile.num_row_groups - 1
            last_rg = pfile.read_row_group(last_rg_idx, columns=[idx_col])
            d1_val = last_rg.column(0)[-1].as_py()

            if hasattr(d0_val, "date"):
                s_date = d0_val.date().isoformat()
            else:
                s_date = str(pd.to_datetime(d0_val, utc=True).date())

            if hasattr(d1_val, "date"):
                e_date = d1_val.date().isoformat()
            else:
                e_date = str(pd.to_datetime(d1_val, utc=True).date())
        except Exception as e:
            logger.warning(f"Fast index read failed for {f}: {e}")

    if not s_date or not e_date:
        try:
            df_head = pd.read_parquet(
                f, columns=[] if not idx_col else [idx_col], engine="pyarrow"
            ).head(1)
            df_tail = pd.read_parquet(
                f, columns=[] if not idx_col else [idx_col], engine="pyarrow"
            ).tail(1)
            if not df_head.empty and not df_tail.empty:
                d0 = df_head.index[0]
                d1 = df_tail.index[-1]
                s_date = (
                    d0.date().isoformat()
                    if hasattr(d0, "date")
                    else str(pd.to_datetime(d0, utc=True).date())
                )
                e_date = (
                    d1.date().isoformat()
                    if hasattr(d1, "date")
                    else str(pd.to_datetime(d1, utc=True).date())
                )
        except Exception as e:
            logger.error(f"Fallback read failed for {f}: {e}")

    if s_date and e_date:
        return {
            "start_date": s_date,
            "end_date": e_date,
            "size_mb": size_mb,
            "is_enriched": is_enriched,
        }
    return {
        "start_date": "N/A",
        "end_date": "N/A",
        "size_mb": size_mb,
        "is_enriched": is_enriched,
    }


def _scan_storage_sync(base_path: Path) -> list:
    import pyarrow.parquet as pq

    symbols_data = []
    if not base_path.exists():
        return symbols_data

    try:
        for symbol_dir in base_path.iterdir():
            if not symbol_dir.is_dir():
                continue
            symbol = symbol_dir.name.upper()

            timeframes = []
            klines_1m_info = None
            for f in symbol_dir.glob("kline_*.parquet"):
                tf = f.name.replace("kline_", "").replace(".parquet", "")
                timeframes.append(tf)

                if tf == "1m":
                    try:
                        pfile = pq.ParquetFile(f)
                        klines_1m_info = _get_kline_1m_info(f, pfile)
                    except Exception as e:
                        logger.error(f"Error inspecting {f}: {e}")

            info = {
                "symbol": symbol,
                "timeframes": sorted(timeframes),
                "klines_1m": klines_1m_info,
                "has_aggtrades": (symbol_dir / "aggTrade").exists(),
                "has_klines_1s": (symbol_dir / "klines_1s").exists(),
                "has_oi": (symbol_dir / "open_interest.parquet").exists(),
                "has_depth": (symbol_dir / "bookDepth").exists(),
            }
            symbols_data.append(info)
    except Exception as scan_err:
        logger.error(f"Error scanning storage directory {base_path}: {scan_err}")

    symbols_data.sort(key=lambda x: x["symbol"])
    return symbols_data


@admin_router.get("/data-pipeline/storage-info")
async def get_data_pipeline_storage_info(
    force_refresh: bool = Query(False, description="Force disk rescan"),
    redis_client: redis.Redis = Depends(get_redis_client),
):
    if _uses_cloud_pipeline():
        import asyncio

        from bot_module.cloud_history import cloud_history_catalog

        try:
            symbols = await asyncio.to_thread(cloud_history_catalog)
        except Exception as exc:
            raise HTTPException(
                status_code=503, detail="Cloud history catalogue unavailable."
            ) from exc
        return {"data": {"symbols": symbols or []}, "symbols": symbols or []}
    from api.mcp.tools import get_storage_symbols_info

    symbols_data = await get_storage_symbols_info(
        redis_client=redis_client, force_refresh=force_refresh
    )
    return {"data": {"symbols": symbols_data}, "symbols": symbols_data}


@admin_router.post("/data-pipeline/catch-up")
async def catch_up_data_pipeline(
    req_params: CatchUpRequest,
    redis_client: redis.Redis = Depends(get_redis_client),
    db: AsyncSession = Depends(get_db),
    admin_user: models.User = Depends(require_admin_role),
):
    return await catch_up_history(req_params, redis_client, db, admin_user)


async def catch_up_history(
    req_params, redis_client, db, admin_user, *, commit=True, daily=False
):
    info = await get_data_pipeline_storage_info(
        force_refresh=False, redis_client=redis_client
    )

    # We'll determine data types based on what's already there
    # or just use the full suite for symbols that have at least some data
    target_symbols = [s["symbol"] for s in info["symbols"] if s.get("klines_1m")]

    if not target_symbols:
        raise HTTPException(
            status_code=400, detail="No symbols with existing history found."
        )

    # Find global min end_date to decide start point
    min_end_date = None
    for s in info["symbols"]:
        if s.get("klines_1m"):
            ed = date.fromisoformat(s["klines_1m"]["end_date"][:10])
            if min_end_date is None or ed < min_end_date:
                min_end_date = ed

    cloud = _uses_cloud_pipeline()
    start = min_end_date + timedelta(days=1)
    end = datetime.utcnow().date() - timedelta(days=1)
    if cloud and os.getenv("HUB_HISTORY_AUTO_PUBLISH") == "true":
        start = min(start, end - timedelta(days=13))
        if daily and os.getenv("HUB_PIPELINE_ISOLATED", "false").lower() == "true":
            # A stale catalogue frontier must not lock the daily scan in the past.
            start = max(start, end - timedelta(days=30))
        else:
            end = min(end, start + timedelta(days=30))
    start_date, end_date = start.isoformat(), end.isoformat()

    if start_date > end_date:
        return {"message": "Data is already up to date."}

    req = PipelineStartRequest(
        symbols=",".join(target_symbols),
        data_types="klines,aggTrades,open_interest,bookDepth",
        start_date=start_date,
        end_date=end_date,
        timeframes="1m,5m,15m,1h,4h,1d",
        delete_aggtrades=req_params.delete_aggtrades,
    )
    if cloud:
        return await _start_cloud_pipeline(
            req, db, admin_user, catch_up=True, commit=commit
        )
    return await start_data_pipeline(
        req, redis_client=redis_client, db=db, admin_user=admin_user
    )


# --- Plans Management Endpoints ---


@admin_router.get("/plans/config", response_model=schemas.AdminPlansConfigResponse)
async def admin_get_plans_config(db: AsyncSession = Depends(get_db)):
    """
    Get the full plans, billing, restrictions, and program configuration.
    Admin only.
    """
    await plans_config.load_from_db(db)
    return plans_config.get_full_config()


@admin_router.put("/plans/config", response_model=schemas.AdminPlansConfigResponse)
async def admin_update_plans_config(
    payload: schemas.AdminPlansConfigUpdate,
    db: AsyncSession = Depends(get_db),
    admin_user: models.User = Depends(require_admin_role),
):
    """
    Update the full plans, billing, restrictions, and bonus configuration.
    Persists to DB system_settings and synchronizes plans_config.yml.
    Admin only.
    """
    if not payload.plans:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="At least one plan must be defined.",
        )

    config_dict = payload.model_dump(exclude_unset=True)
    await plans_config.save_to_db(db, config_dict, user_id=admin_user.id)
    return plans_config.get_full_config()


@admin_router.post(
    "/plans/reset-defaults", response_model=schemas.AdminPlansConfigResponse
)
async def admin_reset_plans_config(
    db: AsyncSession = Depends(get_db),
    admin_user: models.User = Depends(require_admin_role),
):
    """
    Reloads plans configuration from the disk YAML file into the DB.
    Admin only.
    """
    plans_config._has_db_override = False
    plans_config._load_config(force=True)
    config_dict = plans_config.get_full_config()
    await plans_config.save_to_db(db, config_dict, user_id=admin_user.id)
    return config_dict


# --- AI / LLM Settings Endpoints ---


@admin_router.get("/ai/settings", response_model=schemas.AdminAISettingsResponse)
async def admin_get_ai_settings(db: AsyncSession = Depends(get_db)):
    """
    Get the dynamic AI provider settings and masked API keys.
    Admin only.
    """
    from ..ai_assistant import get_ai_settings_for_admin, load_ai_settings_from_db

    await load_ai_settings_from_db(db)
    return get_ai_settings_for_admin()


@admin_router.put("/ai/settings", response_model=schemas.AdminAISettingsResponse)
async def admin_update_ai_settings(
    payload: schemas.AdminAISettingsUpdate,
    db: AsyncSession = Depends(get_db),
    admin_user: models.User = Depends(require_admin_role),
):
    """
    Update the active AI provider, models, endpoints, and API keys.
    Encrypts secret keys and persists to system_settings DB table.
    Admin only.
    """
    from ..ai_assistant import save_ai_settings_from_admin

    return await save_ai_settings_from_admin(
        db, update_data=payload, user_id=admin_user.id
    )


@admin_router.post("/ai/test", response_model=schemas.AdminAITestResponse)
async def admin_test_ai_connection(
    payload: schemas.AdminAITestRequest,
):
    """
    Test connectivity to a specific AI provider with real latency metrics.
    Admin only.
    """
    from ..ai_assistant import test_ai_provider_connection

    return await test_ai_provider_connection(
        provider=payload.provider, config=payload.config
    )
