"""Shared execution of AI requests in the API and isolated compute worker."""

import asyncio
import json
import logging
import os
from datetime import datetime, timezone

from fastapi import HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy import select

from api import ai_assistant, crud, models, schemas
from api.cloud_compute import (
    CLOSED,
    ComputeUnavailable,
    hold_compute_lock,
    reserve_job,
    uses_cloud_compute,
)
from api.cloud_routes import queue_cloud_workload
from api.database import AsyncSessionLocal
from api.plans import plans_config
from api.redis_client import get_redis_client

logger = logging.getLogger(__name__)
TASK_NAME = "tasks.run_ai_workflow"
MEMORY_OPERATION = "memory_maintenance"


async def schedule_memory_maintenance(
    user_id, memory_id, strategy_type, *, evaluation=None
):
    from api.agent_autopilot import evaluate_rule_lifecycle, run_rule_synthesis

    if not uses_cloud_compute():
        asyncio.create_task(run_rule_synthesis(user_id, strategy_type))
        if evaluation is not None:
            asyncio.create_task(
                evaluate_rule_lifecycle(user_id, *evaluation, strategy_type)
            )
        return "scheduled"

    async with AsyncSessionLocal.begin() as db:
        await hold_compute_lock(db)
        memory = models.AgentMemory
        recent = (
            await db.scalars(
                select(memory.memory_type)
                .where(
                    memory.user_id == user_id,
                    memory.strategy_type == strategy_type,
                    memory.memory_type == "strategy_insight",
                )
                .limit(3)
            )
        ).all()
        if len(recent) < 3 and evaluation is None:
            return "insufficient_insights"
        job = models.CloudComputeJob
        jobs = select(job.task_id).where(
            job.user_id == user_id,
            job.task_name == TASK_NAME,
            job.request["operation"].as_string() == MEMORY_OPERATION,
        )
        if await db.scalar(
            jobs.where(
                job.request["request"]["memory_id"].as_string() == memory_id
            ).limit(1)
        ):
            return "already_scheduled"
        if await db.scalar(jobs.where(job.state != CLOSED).limit(1)):
            return "maintenance_running"
        task_id = await reserve_job(
            db,
            user_id,
            {
                "operation": MEMORY_OPERATION,
                "request": {
                    "memory_id": memory_id,
                    "strategy_type": strategy_type,
                    "evaluation": evaluation,
                },
            },
            0,
            task_type="ai_workflow",
            resource_class="medium",
            task_name=TASK_NAME,
        )
    return task_id


async def schedule_ai_workflow(
    db, user, redis_client, operation, request, *, idempotency_key=None
):
    try:
        if not uses_cloud_compute():
            return None
    except ComputeUnavailable as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc
    if operation == "chat" and request.history:
        request = request.model_copy(update={"history": request.history[-20:]})
    owned_client = redis_client is None
    client = await get_redis_client() if owned_client else redis_client
    try:
        task_id = await queue_cloud_workload(
            db,
            user,
            client,
            TASK_NAME,
            {"operation": operation, "request": request.model_dump(mode="json")},
            idempotency_key=idempotency_key,
        )
        return JSONResponse(status_code=202, content={"data": {"task_id": task_id}})
    finally:
        if owned_client:
            await client.aclose()


async def load_worker_settings(db):
    await plans_config.load_from_db(
        db, persist_defaults=os.getenv("HUB_COMPUTE_STRICT_ROLE") != "true"
    )
    await ai_assistant.load_ai_settings_from_db(db)
    if ai_assistant.CACHED_GENERATOR_PROMPT is None:
        ai_assistant.build_and_cache_prompts()


async def run_workflow(task_id, params, user_id):
    async with AsyncSessionLocal() as db:
        await load_worker_settings(db)
        user = await crud.get_user_by_id(db, user_id)
        operation = params["operation"]
        if not user or not user.is_active:
            raise ValueError("This account cannot use the AI assistant.")
        if (
            operation != MEMORY_OPERATION
            and "use_ai_assistant"
            not in plans_config.get_plan(user.plan).get("permissions", [])
        ):
            raise ValueError("This account cannot use the AI assistant.")
        if operation == "chat":
            request = schemas.AIChatRequest.model_validate(params["request"])
            client = await get_redis_client()
            try:
                async with AsyncSessionLocal() as quota_db:
                    response = await get_chat_and_save(
                        request,
                        user,
                        db,
                        client,
                        quota_db=quota_db,
                    )
            finally:
                await client.aclose()
        elif operation == "generate":
            request = schemas.GenerateStrategyRequest.model_validate(params["request"])
            generated = await ai_assistant.generate_strategy_json_from_prompt(
                request, user
            )
            ai_assistant._validate_generated_strategy_for_user(generated, user)
            response = schemas.StrategyV2ConfigData.model_validate(generated)
        elif operation == MEMORY_OPERATION:
            from api.agent_autopilot import evaluate_rule_lifecycle, run_rule_synthesis

            request = params["request"]
            source = await db.scalar(
                select(models.AgentMemory.id).where(
                    models.AgentMemory.id == request["memory_id"],
                    models.AgentMemory.user_id == user.id,
                    models.AgentMemory.memory_type == "strategy_insight",
                )
            )
            if not source:
                raise ValueError("The source memory is no longer available.")
            await run_rule_synthesis(user_id, request["strategy_type"], transaction=db)
            if request["evaluation"] is not None:
                strategy, pnl = request["evaluation"]
                await evaluate_rule_lifecycle(
                    user_id, strategy, pnl, request["strategy_type"], transaction=db
                )
            response = None
        else:
            raise ValueError("Unknown cloud AI operation.")
        result = (
            response.model_dump(mode="json")
            if response is not None
            else {"updated": True}
        )
        job = await db.scalar(
            select(models.CloudComputeJob)
            .where(
                models.CloudComputeJob.task_id == task_id,
                models.CloudComputeJob.user_id == user_id,
            )
            .with_for_update()
        )
        if (
            not job
            or job.cancel_requested
            or job.deadline <= datetime.now(timezone.utc)
        ):
            raise ValueError(
                "AI workflow was stopped before the response could be saved."
            )
        task = await db.scalar(
            select(models.Task)
            .where(
                models.Task.task_id == task_id,
                models.Task.user_id == user_id,
            )
            .with_for_update()
        )
        if not task or task.status in {"REVOKED", "FAILED", "COMPLETED"}:
            raise ValueError("AI workflow no longer accepts a result.")
        task.status = "COMPLETED"
        task.results = result
        task.completed_at = datetime.now(timezone.utc)
        await db.commit()
        return result


async def get_chat_and_save(request, current_user, db, redis_client, *, quota_db=None):
    user_message_data = schemas.AIChatMessageCreate(
        session_id=request.session_id,
        role="user",
        content=request.text_prompt,
        image_base64=request.image_base64,
        image_mime_type=request.image_mime_type,
    )
    await crud.create_chat_message(
        db, user_id=current_user.id, message_data=user_message_data
    )

    if request.history:
        request.history = request.history[-20:]

    try:
        ai_response = await ai_assistant.get_chat_response(
            request=request,
            user=current_user,
            db=db,
            redis_client=redis_client,
            quota_db=quota_db,
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "Error getting AI response for user %s: %s",
            current_user.id,
            e,
            exc_info=True,
        )
        error_message_data = schemas.AIChatMessageCreate(
            session_id=request.session_id,
            role="assistant",
            content=f"Sorry, an error occurred: {e}",
        )
        await crud.create_chat_message(
            db, user_id=current_user.id, message_data=error_message_data
        )
        if quota_db is None:
            await db.commit()
        raise HTTPException(status_code=500, detail="Error processing AI request.")

    assistant_content = ai_response.text_response
    if request.mode == "generator" and ai_response.strategy_json:
        assistant_content = json.dumps(ai_response.strategy_json, indent=2)

    assistant_message_data = schemas.AIChatMessageCreate(
        session_id=request.session_id,
        role="assistant",
        content=assistant_content,
    )
    await crud.create_chat_message(
        db, user_id=current_user.id, message_data=assistant_message_data
    )

    if quota_db is None:
        await db.commit()
    return ai_response
