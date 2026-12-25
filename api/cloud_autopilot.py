"""Relay the existing Autopilot events from the cloud worker to its owner."""

import asyncio
import json

from api import crud
from api.cloud_compute import ComputeUnavailable, submit_workload
from api.database import async_session_factory
from api.redis_client import get_redis_client


def event_key(task_id):
    return f"cloud:autopilot:{task_id}:events"


class AutopilotEvents:
    def __init__(self, redis, task_id):
        self.redis = redis
        self.key = event_key(task_id)
        self.count = 0
        self.result = None

    async def send_json(self, event):
        if event["status"] in {"success", "partial_success", "error"}:
            self.result = event
            return
        payload = json.dumps(event)
        if len(payload.encode()) > 16384:
            payload = json.dumps(
                {
                    key: value
                    for key, value in event.items()
                    if key not in {"analytics_report", "telemetry", "reasoning"}
                }
            )
        if self.count < 240 and len(payload.encode()) <= 16384:
            async with self.redis.pipeline(transaction=True) as batch:
                batch.rpush(self.key, payload)
                batch.expire(self.key, 7200)
                await batch.execute()
            self.count += 1


async def enqueue_autopilot(user_id, params):
    count = params["max_iterations"]
    if count != "until_profitable":
        try:
            count = int(count)
        except (ValueError, TypeError):
            count = 0
        if not 1 <= count <= 30:
            raise ComputeUnavailable(
                "Cloud Autopilot accepts between 1 and 30 iterations.", 422
            )
        params["max_iterations"] = count
    client = await get_redis_client()
    try:
        async with async_session_factory() as db:
            user = await crud.get_user_by_id(db, user_id)
            return await submit_workload(
                db, user, client, "tasks.run_autopilot", params, 9
            )
    finally:
        await client.aclose()


async def relay_autopilot(websocket, user_id, task_id):
    client = await get_redis_client()
    cursor = 0
    try:
        while True:
            async with async_session_factory() as db:
                task = await crud.get_task(db, user_id, task_id)
            if not task or task.task_type != "autopilot":
                await websocket.send_json(
                    {
                        "event": "autopilot_status",
                        "status": "error",
                        "message": "Autopilot run not found.",
                    }
                )
                return
            events = await client.lrange(event_key(task_id), cursor, cursor + 31)
            for payload in events:
                await websocket.send_json(json.loads(payload))
            cursor += len(events)
            if task.status in {"FAILED", "REVOKED", "COMPLETED"} and len(events) < 32:
                await websocket.send_json(
                    task.results
                    if task.status == "COMPLETED"
                    else {
                        "event": "autopilot_status",
                        "status": "error",
                        "message": task.error_message or "Cloud Autopilot stopped.",
                    }
                )
                return
            await asyncio.sleep(1)
    finally:
        await client.aclose()
