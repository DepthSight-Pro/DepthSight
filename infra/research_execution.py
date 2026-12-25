"""Names and release gates shared by admission, the dispatcher and job workers."""

import os

from infra.job_capability import issue_job_token

PURPOSE = "research-worker"
OPTIONS = "_research_execution"
WORKLOAD_NAMES = {
    "run_portfolio_backtest_task": "portfolio",
    "run_optimization_task": "optuna",
    "run_genetic_search_task": "genetic",
    "tasks.generate_dataset": "dataset",
    "tasks.train_model": "training",
    "run_simulation_inspector_task": "inspector",
    "tasks.run_simulation": "simulation",
    "tasks.run_autopilot": "autopilot",
    "tasks.run_ai_workflow": "ai",
}
OUTPUTS = {
    "dataset": {"dataset.parquet"},
    "training": {"model.pkl", "model.joblib", "report.json", "report.csv"},
}


def workload_for(task_name, params):
    if task_name is None:
        engine = (params.get("params") or {}).get("backtest_engine") or "vector"
        return {"vector": "turbo", "kline": "precision"}.get(engine)
    return WORKLOAD_NAMES.get(task_name)


def accepted(workload, user_id=None):
    # An empty configuration is deliberately valid on a new deployment.
    if not workload:
        return False
    approved = os.getenv("HUB_ISOLATED_RESEARCH_ACCEPTED", "").split(",")
    if workload in {item.strip() for item in approved}:
        return True
    pilot_user = os.getenv("HUB_ISOLATED_RESEARCH_PILOT_USER_ID", "").strip()
    pilot = os.getenv("HUB_ISOLATED_RESEARCH_PILOT_WORKLOADS", "").split(",")
    return bool(
        pilot_user
        and str(user_id) == pilot_user
        and workload in {item.strip() for item in pilot}
    )


def admitted(job):
    scope = (job.request or {}).get(OPTIONS)
    return scope == {
        "version": 1,
        "workload": workload_for(job.task_name, job.request),
    } and accepted(scope["workload"], job.user_id)


def token_for(task_id, secret):
    return issue_job_token(PURPOSE, task_id, secret)
