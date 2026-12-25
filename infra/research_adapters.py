"""Adapters from the scoped job interface to the existing research executors."""

import asyncio
from types import SimpleNamespace

from infra.compute_context import cloud_task_id


class Reporter:
    def __init__(self, job):
        self.job = job
        self.request = SimpleNamespace(id=job.task_id)

    def update_state(self, *, state, meta):
        if state in {"PENDING", "PROGRESS", "STARTED"}:
            self.job.progress(meta)


async def run_portfolio(job):
    from bot_module.research_calculations import calculate_portfolio

    return await calculate_portfolio(
        Reporter(job), job.task_id, job.snapshot["params"], cloud=True
    )


async def run_optuna(job):
    from bot_module.research_calculations import calculate_optimization

    return await calculate_optimization(
        Reporter(job), job.task_id, job.snapshot["params"]
    )


async def run_genetic(job):
    from bot_module.research_calculations import calculate_genetic
    from api.schemas import GeneticRunProgress

    conf = job.snapshot["run"]
    run_id = job.snapshot["params"]["run_id"]
    symbol = conf.get("target_symbols", ["BTCUSDT"])[0]
    start = conf.get("data_start_date", "2023-01-01T00:00:00Z")
    end = conf.get("data_end_date", "2023-12-31T23:59:59Z")

    def progress(data):
        state = GeneticRunProgress(
            current_generation=data["current_generation"],
            total_generations=data["total_generations"],
            best_fitness_so_far=data["best_fitness_so_far"],
            average_fitness_this_gen=data["average_fitness_this_gen"],
            status_message=f"Generation {data['current_generation']}/{data['total_generations']}: Screening...",
        )
        job.progress({"progress_info": state.model_dump(exclude_none=True)})

    hall = await calculate_genetic(
        job.task_id,
        run_id,
        conf,
        symbol,
        start,
        end,
        job.snapshot.get("seeds", []),
        bool(conf.get("seed_config", {}).get("keep_structure")),
        progress,
    )
    return {"hall": hall[: min(conf.get("hof_size_to_save", 10), 20)]}


async def run_dataset(job):
    from bot_module.dataset_generator import DatasetGenerator

    generator = DatasetGenerator(
        run_params=job.snapshot["run"], user_id=job.snapshot["user_id"]
    )
    dataset, features = await generator.generate()
    if dataset is None:
        raise ValueError("Dataset generator returned no output")
    path = job.scratch / "output.parquet"
    await asyncio.to_thread(dataset.to_parquet, path, index=False)
    await job.upload("dataset.parquet", path)
    return {"features": features, "rows": len(dataset), "cols": len(dataset.columns)}


async def run_training(job):
    from bot_module.research_calculations import train_model
    from infra.object_storage import copy_object

    params = job.snapshot["run"]
    river = "River" in params["model_type"]
    model = job.scratch / ("model.joblib" if river else "model.pkl")
    report = job.scratch / ("report.json" if river else "report.csv")
    dataset = job.scratch / "dataset.parquet"

    def training():
        with job.client.read_object("dataset.parquet") as source:
            if not 0 < source.size <= 8 * 1024**3:
                raise ValueError("Dataset exceeds the job input limit")
            copy_object(source, dataset)
        return train_model(
            params,
            str(dataset),
            model,
            report,
            job.snapshot["dataset_name"],
            scoped=True,
        )

    await asyncio.to_thread(training)
    if not report.is_file():
        raise ValueError("Training returned no report")
    if model.is_file():
        await job.upload(model.name, model)
    await job.upload(report.name, report)
    return {}


async def run_simulation(job):
    from tasks import run_cloud_simulation_task

    return await asyncio.to_thread(
        run_cloud_simulation_task.run, job.snapshot["params"], job.snapshot["user_id"]
    )


async def run_inspector(job):
    from tasks import run_simulation_inspector_task

    return await asyncio.to_thread(
        run_simulation_inspector_task.run.__func__,
        Reporter(job),
        job.snapshot["params"],
    )


async def run_ai(job):
    from api import ai_assistant, schemas
    from infra.research_context import active_ai

    access = active_ai()
    if ai_assistant.CACHED_GENERATOR_PROMPT is None:
        ai_assistant.build_and_cache_prompts()
    params = job.snapshot["params"]
    operation = params["operation"]
    if operation == "chat":
        request = schemas.AIChatRequest.model_validate(params["request"])
        if request.history:
            request.history = request.history[-20:]
        result = await ai_assistant.get_chat_response(request, access.user, None, None)
    elif operation == "generate":
        request = schemas.GenerateStrategyRequest.model_validate(params["request"])
        generated = await ai_assistant.generate_strategy_json_from_prompt(
            request, access.user
        )
        ai_assistant._validate_generated_strategy_for_user(generated, access.user)
        result = schemas.StrategyV2ConfigData.model_validate(generated)
    elif operation == "memory_maintenance":
        return await access.call("rules")
    else:
        raise ValueError("Unknown AI workflow")
    return result.model_dump(mode="json")


async def run_autopilot(job):
    from api.agent_autopilot import run_autopilot_loop
    from infra.research_context import active_ai
    from infra.research_worker import json_safe

    class Events:
        result = None

        async def send_json(self, event):
            if event["status"] in {"success", "partial_success", "error"}:
                self.result = event
            else:
                await active_ai().call("event", event=json_safe(event))

    events = Events()
    await run_autopilot_loop(events, job.snapshot["user_id"], **job.snapshot["params"])
    if not events.result:
        raise ValueError("Autopilot ended without a result")
    if job.trials:
        path = job.scratch / "trades.ndjson"
        if path.is_file() and path.stat().st_size:
            await job.upload(path.name, path)
    return {**events.result, "_research_trials": job.trials}


RUNNERS = {
    "ai": run_ai,
    "autopilot": run_autopilot,
    "portfolio": run_portfolio,
    "optuna": run_optuna,
    "genetic": run_genetic,
    "dataset": run_dataset,
    "training": run_training,
    "simulation": run_simulation,
    "inspector": run_inspector,
}


def run_on_worker(job):
    from infra.research_context import job_context

    token = cloud_task_id.set(job.task_id)
    scope = job_context.set(job)
    try:
        return asyncio.run(RUNNERS[job.snapshot["workload"]](job))
    finally:
        job_context.reset(scope)
        cloud_task_id.reset(token)
