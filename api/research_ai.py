"""The Hub retains AI credentials and only serves bounded, owner-scoped steps."""

from datetime import timedelta
import os
from typing import Any, Literal

from fastapi import HTTPException
from pydantic import Field
from sqlalchemy import or_, select

from api import crud, models, schemas
from api.cloud_compute import utc_now
from api.database import AsyncSessionLocal
from api.job_capabilities import seconds_until_deadline
from infra.research_protocol import WireModel

AI_STATE = "_research_ai_state"


class ModelRequest(WireModel):
    system: str = Field(max_length=180_000)
    prompt: str = Field(default="", max_length=300_000)
    messages: list[dict[str, Any]] = Field(default_factory=list, max_length=64)
    image_base64: str | None = Field(default=None, max_length=10 * 1024**2)
    image_mime_type: (
        Literal["image/png", "image/jpeg", "image/webp", "image/gif"] | None
    ) = None
    max_tokens: int = Field(default=8192, ge=1, le=8192)


class MemorySearch(WireModel):
    tags: list[str] | None = Field(default=None, max_length=24)
    symbol: str | None = Field(default=None, max_length=32)
    strategy_type: str | None = Field(default=None, max_length=80)
    outcome: str | None = Field(default=None, max_length=20)


async def ai_snapshot(db, job, name, params):
    from api import ai_assistant
    from api.plans import plans_config

    user = await crud.get_user_by_id(db, job.user_id)
    if user is None or not user.is_active:
        raise HTTPException(403, "This account cannot use AI research")
    operation = params.get("operation") if name == "ai" else "autopilot"
    if (
        operation != "memory_maintenance"
        and "use_ai_assistant"
        not in plans_config.get_plan(user.plan).get("permissions", [])
    ):
        raise HTTPException(403, "This account cannot use the AI assistant")
    if operation == "chat":
        from api.quota_manager import QuotaManager
        from api.redis_client import get_redis_client

        redis = await get_redis_client()
        try:
            if not await QuotaManager(user, redis, db).consume_isolated(
                "use_ai_assistant", job.task_id
            ):
                raise HTTPException(429, "AI usage limit exceeded")
        finally:
            await redis.aclose()
    await ai_assistant.load_ai_settings_from_db(db)
    provider = ai_assistant._get_active_ai_provider()
    output = {
        "provider": provider,
        "model": ai_assistant._get_active_model_name(provider),
        "operation": operation,
        "user": {
            "id": user.id,
            "username": user.username,
            "plan": user.plan,
            "share_community_memories": user.share_community_memories,
        },
    }
    if operation == "chat":
        request = schemas.AIChatRequest.model_validate(params["request"])
        if request.session_id:
            messages = await crud.get_chat_history(db, job.user_id, request.session_id)
            output["history"] = [
                {"role": item.role, "content": item.content} for item in messages
            ]

        # The local workflow saves this message before invoking the assistant.
        if request.session_id and len(output.get("history", [])) < 50:
            output["history"] = [
                *output.get("history", []),
                {"role": "user", "content": request.text_prompt},
            ]
        if request.backtest_id:
            run = await crud.get_backtest_run_by_any_id(
                db, user_id=job.user_id, identity=request.backtest_id
            )
            if run:
                output["backtest"] = {
                    "parameters_json": run.parameters_json,
                    "kpi_results_json": run.kpi_results_json,
                    "analytics_report_json": run.analytics_report_json,
                    "trades": [
                        {
                            "pnl": trade.pnl,
                            "timestamp_exit": trade.timestamp_exit.isoformat(),
                            "exit_reason": trade.exit_reason,
                            "decision_trace_json": trade.decision_trace_json,
                        }
                        for trade in run.trades
                    ],
                }
    if operation == "autopilot":
        owner = models.AgentMemory.user_id == job.user_id
        if user.share_community_memories:
            owner = or_(owner, models.AgentMemory.visibility == "community")
        tags = await db.scalars(
            select(models.AgentMemory.tags)
            .where(owner)
            .order_by(models.AgentMemory.id.desc())
            .limit(500)
        )
        output["memory_tags"] = sorted(
            {
                tag.strip().lower()
                for values in tags
                for tag in (values or [])
                if isinstance(tag, str)
            }
        )[:150]
    return output


def allowed_ai_step(snapshot, name):

    if "ai" not in snapshot:
        raise HTTPException(403, "AI calls are outside this job")
    allowed = {
        "chat": {"json", "text", "market-context"},
        "generate": {
            "json",
            "text",
            "gemini",
            "chat-completion",
            "memory-search",
            "market-context",
        },
        "autopilot": {
            "json",
            "text",
            "gemini",
            "chat-completion",
            "memory-search",
            "memory-research",
            "advisor",
            "tag",
            "memory-write",
            "rules",
            "event",
            "market-context",
        },
        "memory_maintenance": {"rules"},
    }.get(snapshot["ai"]["operation"], set())
    if name not in allowed:
        raise HTTPException(403, "AI step is outside this workflow")


def reserve_model_calls(ledger, workload, units):
    maximum = min(
        256 if workload == "autopilot" else 12,
        int(os.getenv("HUB_RESEARCH_AI_MAX_CALLS", "256")),
    )
    count = ledger.get("model", 0) + units
    if count > maximum:
        raise HTTPException(429, "Isolated AI operation limit exceeded")
    ledger["model"] = count


async def reserve_ai_step(db, job, name, *, snapshot_key):
    snapshot = job.request[snapshot_key]
    allowed_ai_step(snapshot, name)
    counters = dict(job.request.get(AI_STATE, {}))
    key = (
        "model"
        if name
        in {
            "json",
            "text",
            "gemini",
            "chat-completion",
            "memory-research",
            "advisor",
            "tag",
            "rules",
        }
        else name
    )
    defaults = {
        "event": 240,
        "memory-write": 31,
        "memory-search": 12,
        "market-context": 32,
    }
    if key == "model":
        reserve_model_calls(counters, snapshot["workload"], 1)
    else:
        count = counters.get(key, 0) + 1
        if count > defaults.get(key, 1):
            raise HTTPException(429, "Isolated AI operation limit exceeded")
        counters[key] = count
    job.request = {**job.request, AI_STATE: counters}
    job.heartbeat_at = utc_now()
    user_id = job.user_id
    remaining = seconds_until_deadline(job.deadline, utc_now())
    await db.commit()
    return user_id, remaining, snapshot


async def run_ai_step(name, args, user_id, snapshot):
    from api import ai_assistant as assistant

    if name == "event":
        from api.cloud_autopilot import AutopilotEvents
        from api.redis_client import get_redis_client

        event = args.get("event")
        if (
            not isinstance(event, dict)
            or event.get("event") != "autopilot_status"
            or not isinstance(event.get("status"), str)
        ):
            raise HTTPException(422, "Invalid Autopilot event")
        redis = await get_redis_client()
        try:
            await AutopilotEvents(redis, snapshot["ai"]["task_id"]).send_json(event)
        finally:
            await redis.aclose()
        return True
    if name == "market-context":
        prompt = args.get("prompt")
        if not isinstance(prompt, str) or len(prompt) > 100_000:
            raise HTTPException(422, "Invalid market context prompt")
        return await assistant.enrich_market_context_for_ai(prompt)
    await check_provider(snapshot)
    if name in {"json", "text"}:
        request = ModelRequest.model_validate(args)
        image = {
            "image_base64": request.image_base64,
            "image_mime_type": request.image_mime_type,
        }
        if name == "json":
            return await assistant._generate_json_response(
                request.system,
                request.prompt,
                max_output_tokens=request.max_tokens,
                **image,
            )
        return await assistant._generate_text_response(
            request.system, request.messages, **image
        )
    if name == "memory-search":
        from api.mcp_memory_server import MCPMemoryServer

        filters = MemorySearch.model_validate(args["arguments"])
        return await MCPMemoryServer()._search_agent_memory(
            user_id=user_id,
            **filters.model_dump(exclude_none=True, exclude={"outcome"}),
        )
    if name in {"gemini", "chat-completion"}:
        return await provider_turn(name, args, snapshot["ai"])
    return await autopilot_step(name, args, user_id)


async def provider_turn(name, args, ai):
    from api import ai_assistant as assistant

    if name == "gemini" and ai["provider"] == "google":
        from google.genai import types
        from infra.research_context import decode_ai_value, encode_ai_value

        config = types.GenerateContentConfig.model_validate(
            decode_ai_value(args["config"])
        )
        if not 1 <= (config.max_output_tokens or 8192) <= 8192:
            raise HTTPException(422, "AI model token limit exceeded")
        # Only function declarations for the in-app memory search are accepted.
        for tool in config.tools or []:
            if set(tool.model_dump(exclude_none=True)) != {
                "function_declarations"
            } or any(
                function.name != "search_agent_memory"
                for function in tool.function_declarations or []
            ):
                raise HTTPException(403, "Unsupported research AI tool")
        if config.tool_config:
            calling = config.tool_config.function_calling_config
            if (
                not calling
                or calling.allowed_function_names != ["search_agent_memory"]
                or set(config.tool_config.model_dump(exclude_none=True))
                != {"function_calling_config"}
            ):
                raise HTTPException(403, "Unsupported research AI tool configuration")
        if set(config.model_dump(exclude_none=True)) - {
            "max_output_tokens",
            "system_instruction",
            "temperature",
            "tools",
            "tool_config",
            "response_mime_type",
        }:
            raise HTTPException(403, "Unsupported research AI configuration")
        content = [
            types.Content.model_validate(item)
            if isinstance(item, dict) and "parts" in item
            else types.Part.model_validate(item)
            if isinstance(item, dict)
            else item
            for item in decode_ai_value(args["contents"])
        ]
        if not 1 <= len(content) <= 80:
            raise HTTPException(422, "AI conversation limit exceeded")
        for item in content:
            parts = item.parts if isinstance(item, types.Content) else [item]
            for part in parts or []:
                if isinstance(part, types.Part) and set(
                    part.model_dump(exclude_none=True)
                ) - {
                    "text",
                    "inline_data",
                    "function_call",
                    "function_response",
                    "thought",
                    "thought_signature",
                }:
                    raise HTTPException(403, "Unsupported research AI input")
        config.max_output_tokens = config.max_output_tokens or 8192
        response = await assistant._get_gemini_client().aio.models.generate_content(
            model=ai["model"], contents=content, config=config
        )
        return encode_ai_value(response)
    if name == "chat-completion" and ai["provider"] in {"qwen", "openrouter"}:
        payload = args["payload"]
        if set(payload) - {
            "model",
            "messages",
            "max_tokens",
            "temperature",
            "tools",
            "tool_choice",
            "response_format",
        }:
            raise HTTPException(403, "Unsupported research AI configuration")
        if (
            type(payload.get("max_tokens")) is not int
            or not 1 <= payload["max_tokens"] <= 8192
        ):
            raise HTTPException(422, "AI model token limit exceeded")
        if (
            not isinstance(payload.get("messages"), list)
            or not 1 <= len(payload["messages"]) <= 80
        ):
            raise HTTPException(422, "AI conversation limit exceeded")
        for message in payload["messages"]:
            if not isinstance(message, dict) or message.get("role") not in {
                "user",
                "assistant",
                "system",
                "tool",
            }:
                raise HTTPException(422, "Invalid AI conversation role")
            if set(message) - {
                "role",
                "content",
                "tool_call_id",
                "tool_calls",
                "reasoning_content",
                "reasoning",
                "reasoning_details",
                "refusal",
                "name",
                "annotations",
            }:
                raise HTTPException(403, "Unsupported research AI message")
            if isinstance(message.get("content"), list):
                for item in message["content"]:
                    kind = item.get("type") if isinstance(item, dict) else None
                    if kind == "text":
                        continue
                    image = item.get("image_url") if kind == "image_url" else None
                    url = image.get("url") if isinstance(image, dict) else None
                    if not isinstance(url, str) or not url.startswith(
                        (
                            "data:image/png;base64,",
                            "data:image/jpeg;base64,",
                            "data:image/webp;base64,",
                            "data:image/gif;base64,",
                        )
                    ):
                        raise HTTPException(
                            403, "Only inline research AI images are permitted"
                        )
        for tool in payload.get("tools", []):
            if (
                tool.get("type") != "function"
                or tool.get("function", {}).get("name") != "search_agent_memory"
            ):
                raise HTTPException(403, "Unsupported research AI tool")
        return await assistant._strategy_chat_completion(
            ai["provider"], {**payload, "model": ai["model"]}
        )
    raise HTTPException(403, "AI provider operation is outside this job")


class Events:
    def __init__(self):
        self.items = []

    async def send_json(self, message):
        if len(self.items) < 6:
            self.items.append(message)


async def autopilot_step(name, args, user_id):
    from api import agent_autopilot as agent

    if name == "tag":
        return await agent.tag_strategy_insight(
            args["strategy"], args["pnl"], args["win_rate"], args["trades"], user_id
        )
    if name == "memory-research":
        events = Events()
        text = await agent.run_memory_researcher_agent(
            user_id,
            args["symbol"],
            args["prompt"],
            events,
            args.get("storage_range_info", ""),
        )
        return {"text": text, "events": events.items}
    if name == "advisor":
        events = Events()
        allowed = {
            "symbol",
            "initial_memory_rules",
            "current_config",
            "current_pnl",
            "current_trades",
            "best_config",
            "best_pnl",
            "best_trades",
            "storage_range_info",
            "current_telemetry",
        }
        text = await agent.run_strategy_advisor_agent(
            user_id=user_id,
            websocket=events,
            **{key: value for key, value in args.items() if key in allowed},
        )
        return {"text": text, "events": events.items}
    raise HTTPException(403, "Unsupported research AI step")


async def check_provider(snapshot):
    from api import ai_assistant as assistant

    # Separate API workers need to see the same configured provider as the worker that issued the claim.
    async with AsyncSessionLocal() as config_db:
        await assistant.load_ai_settings_from_db(config_db)
    ai = snapshot["ai"]
    if ai["provider"] != assistant._get_active_ai_provider() or ai[
        "model"
    ] != assistant._get_active_model_name(ai["provider"]):
        raise HTTPException(409, "The configured AI provider has changed")


async def write_ai_state(db, job, name, args):
    from api import agent_autopilot as agent
    from api.research_jobs import SNAPSHOT, TRIALS

    snapshot = job.request[SNAPSHOT]
    allowed_ai_step(snapshot, name)
    is_autopilot = snapshot["workload"] == "autopilot"
    request = args if is_autopilot else snapshot["params"]["request"]
    iteration = args.get("iteration")
    if is_autopilot:
        if type(iteration) is not int or str(iteration) not in job.request.get(
            TRIALS, {}
        ):
            raise HTTPException(403, "Research state requires an admitted trial")
        slot = f"{name}:{iteration}:{args.get('kind', '')}"
    else:
        slot = name
    ledger = dict(job.request.get(AI_STATE, {}))
    if slot in ledger:
        return ledger[slot]

    if name == "memory-write":
        record = schemas.AgentMemoryCreate.model_validate(args["record"])
        kind = args.get("kind")
        trial = job.request[TRIALS][str(iteration)]
        if (
            kind not in {"strategy_insight", "optimization"}
            or record.memory_type != kind
            or record.symbol != trial["symbol"]
            or record.expires_at is None
            or record.expires_at > utc_now() + timedelta(days=91)
        ):
            raise HTTPException(422, "Memory record is outside the workflow policy")
        if kind == "optimization" and ledger.get("optimization_written"):
            raise HTTPException(409, "Optimization memory already recorded")
        memory = await crud.create_agent_memory(
            db, user_id=job.user_id, memory_data=record
        )
        response = {"id": memory.id}
        if kind == "optimization":
            ledger["optimization_written"] = True
        if kind == "strategy_insight" and record.outcome == "success":
            user = await crud.get_user_by_id(db, job.user_id)
            if user and user.share_community_memories:
                from tasks import async_maybe_promote_to_community

                await async_maybe_promote_to_community(
                    memory.id, job.user_id, session=db, commit=False
                )
    else:
        await check_provider(snapshot)
        if is_autopilot:
            if (
                args.get("kind") is not None
                or f"memory-write:{iteration}:strategy_insight" not in ledger
            ):
                raise HTTPException(
                    403, "Rule evaluation requires recorded trial memory"
                )
        else:
            source = await db.scalar(
                select(models.AgentMemory.id).where(
                    models.AgentMemory.id == request["memory_id"],
                    models.AgentMemory.user_id == job.user_id,
                    models.AgentMemory.memory_type == "strategy_insight",
                )
            )
            if not source:
                raise HTTPException(403, "The source memory is outside this job")
        strategy_type = request.get("strategy_type")
        if not isinstance(strategy_type, str) or not 1 <= len(strategy_type) <= 80:
            raise HTTPException(422, "Invalid strategy type")
        reserve_model_calls(
            ledger,
            snapshot["workload"],
            2 if request.get("evaluation") is not None else 1,
        )
        await agent.run_rule_synthesis(job.user_id, strategy_type, transaction=db)
        if request.get("evaluation") is not None:
            strategy, pnl = request["evaluation"]
            await agent.evaluate_rule_lifecycle(
                job.user_id, strategy, pnl, strategy_type, transaction=db
            )
        response = {"updated": True}
    ledger[slot] = response
    job.request = {**job.request, AI_STATE: ledger}
    return response


async def import_ai(db, job, data, params):
    from api.gamification import grant_achievement

    operation = params["operation"]
    if operation == "chat":
        request = schemas.AIChatRequest.model_validate(params["request"])
        response = schemas.AIChatResponse.model_validate(data)
        if request.session_id and response.session_id != request.session_id:
            raise HTTPException(422, "Chat result does not belong to this session")
        content = response.text_response
        if request.mode == "generator" and response.strategy_json:
            import json

            content = json.dumps(response.strategy_json, indent=2)
        await crud.create_chat_message(
            db,
            job.user_id,
            schemas.AIChatMessageCreate(
                session_id=response.session_id,
                role="user",
                content=request.text_prompt,
                image_base64=request.image_base64,
                image_mime_type=request.image_mime_type,
            ),
        )
        await crud.create_chat_message(
            db,
            job.user_id,
            schemas.AIChatMessageCreate(
                session_id=response.session_id,
                role="assistant",
                content=content,
            ),
        )
        await grant_achievement(db, job.user_id, "used_ai_assistant")
        return response.model_dump(mode="json")
    if operation == "generate":
        return schemas.StrategyV2ConfigData.model_validate(data).model_dump(mode="json")
    if operation == "memory_maintenance" and job.request.get(AI_STATE, {}).get(
        "rules"
    ) == {"updated": True}:
        return {"updated": True}
    raise HTTPException(422, "AI workflow did not produce an admitted result")
