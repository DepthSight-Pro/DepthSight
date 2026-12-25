"""Finite research worker. Hub state and object grants are capability-scoped."""

import argparse
import asyncio
from contextlib import suppress
import json
import logging
from time import monotonic
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from uuid import UUID, uuid5

from infra.aws.compute import current_execution_ref
from infra.job_worker_client import JobWorkerClient
from infra.research_execution import PURPOSE

logger = logging.getLogger(__name__)


def json_safe(value):
    from api.crud import _sanitize_json_payload
    from bot_module.backtest_execution import convert_datetimes_to_iso

    return convert_datetimes_to_iso(_sanitize_json_payload(value))


class ResearchJob:
    def __init__(self, client, task_id, snapshot, scratch):
        self.client, self.task_id, self.snapshot, self.scratch = (
            client,
            task_id,
            snapshot,
            scratch,
        )
        self.files = []
        self.trials = {}

    def progress(self, meta):
        try:
            self.client.call("progress", meta=json_safe(meta))
        except (HTTPError, OSError):
            logger.warning("Job progress could not be published")

    async def upload(self, key, path):
        await asyncio.to_thread(self.client.write_object, key, path)
        self.files.append(key)

    async def finish(self, result):
        path = self.scratch / "result.json"
        with path.open("w", encoding="utf-8") as stream:
            json.dump(
                json_safe(result),
                stream,
                allow_nan=False,
            )
        await asyncio.to_thread(self.client.write_object, "result.json", path)
        manifest = self.scratch / "manifest.json"
        from infra.research_protocol import ResultManifest

        summary = (
            ResultManifest.bounded_summary(json_safe(result))
            if self.snapshot["workload"] == "portfolio"
            else {}
        )
        manifest.write_text(
            ResultManifest(files=self.files, summary=summary).model_dump_json(),
            encoding="utf-8",
        )
        await asyncio.to_thread(self.client.write_object, "manifest.json", manifest)
        for attempt in range(3):
            try:
                await asyncio.to_thread(self.client.call, "complete")
                return
            except HTTPError as exc:
                if exc.code not in {502, 503, 504} or attempt == 2:
                    raise
            except OSError:
                if attempt == 2:
                    raise
            await asyncio.sleep(1 + attempt)


def setup_process():
    from cryptography.fernet import Fernet
    import secrets

    # Some application imports need these variables even when the engine never
    # connects. Reserve an unusable loopback DSN and process-local import keys.
    for name in (
        "DATABASE_URL",
        "DB_DIRECT_DATABASE_URL",
        "POSTGRES_USER",
        "POSTGRES_PASSWORD",
        "POSTGRES_HOST",
        "POSTGRES_DB",
        "POSTGRES_PORT",
        "REDIS_HOST",
        "REDIS_PASSWORD",
        "REDIS_USERNAME",
        "REDIS_URL",
        "CELERY_BROKER_URL",
        "CELERY_RESULT_BACKEND",
        "API_KEY_SECRET",
        "JWT_SECRET_KEY",
        "API_ENCRYPTION_KEY",
        "CONFIRMATION_SECRET_KEY",
        "OPENAI_API_KEY",
        "OPENROUTER_API_KEY",
        "QWEN_API_KEY",
        "GOOGLE_API_KEY",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "VERTEX_AGENT_BUILDER_CREDENTIALS",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
        "AWS_CONTAINER_CREDENTIALS_FULL_URI",
    ):
        if os.getenv(name):
            raise RuntimeError(
                f"Forbidden credential or shared service supplied to research worker: {name}"
            )
    os.environ.update(
        POSTGRES_USER="isolated",
        POSTGRES_PASSWORD="unusable",
        POSTGRES_HOST="127.0.0.1",
        POSTGRES_DB="isolated",
        POSTGRES_PORT="1",
        REDIS_HOST="127.0.0.1",
        REDIS_PORT="1",
        AWS_EC2_METADATA_DISABLED="true",
        API_KEY_SECRET=secrets.token_urlsafe(48),
        JWT_SECRET_KEY=secrets.token_urlsafe(48),
        CONFIRMATION_SECRET_KEY=secrets.token_urlsafe(48),
        API_ENCRYPTION_KEY=Fernet.generate_key().decode(),
        CLOUD_HISTORY_BUCKET="job-scope",
    )


async def backtest(job, *, trial=None, admitted=None):
    from api import schemas
    from bot_module.backtest_execution import calculate_backtest
    from bot_module.trainer import Trainer
    from datetime import datetime

    snapshot = job.snapshot
    params = admitted["params"] if admitted else snapshot["params"]
    task_id = admitted["id"] if admitted else job.task_id
    symbols = list(
        dict.fromkeys(
            symbol.strip().upper()
            for symbol in params["symbol"].split(",")
            if symbol.strip()
        )
    )
    output = {}
    path = job.scratch / "trades.ndjson"
    last_progress = 0.0
    with path.open("ab" if admitted else "wb") as spool:
        start_of_trial = spool.tell()
        try:
            for index, symbol in enumerate(symbols):
                request = schemas.BacktestRunRequest.model_validate(
                    {**params, "symbol": symbol}
                )
                if request.market_type == "futures":
                    request.market_type = "futures_usdtm"
                start = datetime.fromisoformat(request.start_date.rstrip("Z"))
                end = datetime.fromisoformat(request.end_date.rstrip("Z"))
                trainer = Trainer()
                required = trainer.get_data_requirements_for_strategy(
                    request.strategy_name,
                    request.params or {},
                    symbol,
                    request.market_type,
                )
                data = await trainer._load_historical_data(
                    symbol, start, end, required, market_type=request.market_type
                )
                if not data or (
                    snapshot["workload"] == "precision"
                    and any(
                        data.get(kind) is None or data[kind].empty for kind in required
                    )
                ):
                    raise ValueError("The requested backtest history is incomplete")

                async def record(trade, fills):
                    row = {
                        "trial": trial,
                        "symbol": symbol,
                        "trade": trade,
                        "fills": fills,
                    }
                    data = json.dumps(json_safe(row), allow_nan=False).encode()
                    if (
                        len(data) > 1024**2
                        or spool.tell() + len(data) + 1 > 128 * 1024**2
                    ):
                        raise ValueError(
                            "Backtest trade output exceeds the allowed size"
                        )
                    spool.write(data + b"\n")

                async def progress(meta, symbol_index=index):
                    nonlocal last_progress
                    now = monotonic()
                    if not meta or now - last_progress < 1:
                        return
                    last_progress = now
                    kpis = meta.get("kpis")
                    if kpis and not admitted:
                        kpis = dict(kpis)
                        kpis["progress"] = (
                            100 * symbol_index + kpis.get("progress", 0)
                        ) / len(symbols)
                    await asyncio.to_thread(
                        job.progress, {"progress_info": {**meta, "kpis": kpis}}
                    )

                engine, result = await calculate_backtest(
                    request,
                    task_id=task_id,
                    run_id=str(uuid5(UUID(task_id), symbol)),
                    symbol=symbol,
                    start_dt=start,
                    end_dt=end,
                    trainer=trainer,
                    historical_data=data,
                    actual_risk_params=snapshot["risk"],
                    backtest_risk_params=snapshot["backtest_risk"],
                    initial_balance=snapshot["initial_balance"],
                    progress_callback=progress,
                    trade_output=record,
                    cloud_job=True,
                )
                if not isinstance(result, dict) or not result:
                    raise ValueError("The backtester returned no results")
                strategy = getattr(engine, "strategy_instance", None)
                if weights := getattr(strategy, "foundation_weights", None):
                    result["_research_final_weights"] = weights
                output[symbol] = result
        except Exception:
            spool.truncate(start_of_trial)
            raise
    if not admitted and path.stat().st_size:
        await job.upload("trades.ndjson", path)
    return output


async def main(task_id):
    setup_process()
    from bot_module.cloud_history import use_job_archive

    ref = await asyncio.to_thread(current_execution_ref)
    if not ref:
        raise RuntimeError("Research requires a provider execution identity")
    client = JobWorkerClient(
        os.environ["RESEARCH_HUB_ORIGIN"],
        PURPOSE,
        task_id,
        ref,
        os.environ["RESEARCH_JOB_TOKEN"],
    )
    for attempt in range(24):
        try:
            snapshot = await asyncio.to_thread(client.call, "claim")
            break
        except HTTPError as exc:
            if exc.code != 409 or attempt == 23:
                raise
            await asyncio.sleep(3)

    async def heartbeat():
        while True:
            await asyncio.sleep(15)
            with suppress(OSError):
                await asyncio.to_thread(client.call, "heartbeat")

    pulse = asyncio.create_task(heartbeat())
    try:
        with TemporaryDirectory(prefix="depthsight-research-") as folder:
            scratch = Path(folder)
            archive = scratch / "history"
            archive.mkdir()
            use_job_archive(client, archive, 12 * 1024**3)
            job = ResearchJob(client, task_id, snapshot, scratch)
            if snapshot.get("oracle_enabled"):
                os.environ["CLOUD_SIMULATION_ORACLE_FILE"] = "job-scope"
            if snapshot["workload"] in {"turbo", "precision"}:
                result = await backtest(job)
            else:
                from infra.research_adapters import run_on_worker

                result = await asyncio.to_thread(run_on_worker, job)
            await job.finish(result)
    except Exception:
        with suppress(OSError):
            await asyncio.to_thread(client.call, "fail")
        raise
    finally:
        pulse.cancel()
        with suppress(asyncio.CancelledError):
            await pulse


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("task_id")
    asyncio.run(main(UUID(parser.parse_args().task_id).hex))
