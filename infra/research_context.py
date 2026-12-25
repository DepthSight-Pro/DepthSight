"""Process-local view of the signed job API for existing research code."""

import asyncio
from datetime import datetime
from contextvars import ContextVar
from types import SimpleNamespace

job_context = ContextVar("active_research_job", default=None)


class ScopedAI:
    def __init__(self, job):
        self.job = job
        snapshot = job.snapshot["ai"]
        self.user = SimpleNamespace(**snapshot["user"])
        self.provider = snapshot["provider"]
        self.model = snapshot["model"]
        self.history = [
            SimpleNamespace(**message) for message in snapshot.get("history", [])
        ]
        self.backtest = (
            SimpleNamespace(**snapshot["backtest"])
            if snapshot.get("backtest")
            else None
        )
        if self.backtest:
            self.backtest.trades = [
                SimpleNamespace(
                    **{
                        **trade,
                        "timestamp_exit": datetime.fromisoformat(
                            trade["timestamp_exit"]
                        ),
                    }
                )
                for trade in self.backtest.trades
            ]

    async def call(self, key, **meta):
        from infra.research_worker import json_safe

        return (
            await asyncio.to_thread(
                self.job.client.call, "ai", key=key, meta=json_safe(meta)
            )
        )["result"]

    @property
    def tools(self):
        from api.mcp_memory_server import MCPMemoryServer

        return MCPMemoryServer()._tools

    async def call_tool(self, name, arguments):
        if name != "search_agent_memory":
            raise ValueError("Tool is outside this AI workflow")
        return await self.call(
            "memory-search",
            arguments={key: val for key, val in arguments.items() if key != "user_id"},
        )


def active_ai():
    job = job_context.get()
    return ScopedAI(job) if job is not None and "ai" in job.snapshot else None


def encode_ai_value(value):
    from base64 import b64encode
    from pydantic import BaseModel

    if isinstance(value, BaseModel):
        return encode_ai_value(value.model_dump(exclude_none=True))
    if isinstance(value, bytes):
        return {"_job_b64": b64encode(value).decode("ascii")}
    if isinstance(value, dict):
        return {key: encode_ai_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [encode_ai_value(item) for item in value]
    return value


def decode_ai_value(value):
    from base64 import b64decode

    if isinstance(value, dict):
        if set(value) == {"_job_b64"}:
            return b64decode(value["_job_b64"], validate=True)
        return {key: decode_ai_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [decode_ai_value(item) for item in value]
    return value
