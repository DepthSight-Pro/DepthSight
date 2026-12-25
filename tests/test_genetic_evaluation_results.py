from datetime import datetime, timezone

import pytest

from api import models
from api.routes.discovery import get_genetic_run_results


@pytest.mark.parametrize(
    ("task_status", "other_owner", "expected"),
    [
        ("SUCCESS", False, "EVALUATION_COMPLETED"),
        ("COMPLETED", False, "EVALUATION_COMPLETED"),
        ("STARTED", False, "PENDING_EVALUATION"),
        ("FAILED", False, "EVALUATION_UNAVAILABLE"),
        ("SUCCESS", True, "PENDING_EVALUATION"),
    ],
)
async def test_saved_genetic_evaluation(
    db_session, test_user, free_user, task_status, other_owner, expected
):
    run = models.GeneticRun(user_id=test_user.id, config_json={}, status="COMPLETED")
    db_session.add(run)
    await db_session.flush()
    kpis = {
        "status": "PENDING_EVALUATION",
        "backtest_task_id": "child",
        "total_trades": 119,
    }
    candidate = models.FoundStrategy(
        run_id=run.id, rank=1, fitness_score=-1.97, strategy_json={}, kpis_json=kpis
    )
    owner = free_user if other_owner else test_user
    task = models.Task(
        user_id=owner.id, task_id="child", task_type="backtest", status=task_status
    )
    db_session.add_all([candidate, task])
    await db_session.flush()
    now = datetime.now(timezone.utc)
    backtest = models.BacktestRun(
        user_id=owner.id,
        task_id=task.task_id,
        strategy_name="GeneticStrategy",
        symbol="0GUSDT",
        start_date=now,
        end_date=now,
        initial_balance=10000,
        parameters_json={},
        status="COMPLETED",
    )
    db_session.add(backtest)
    await db_session.flush()

    (result,) = await get_genetic_run_results(run.id, 10, test_user, db_session)

    assert result.kpis_json["status"] == expected
    assert result.kpis_json["total_trades"] == 119
    assert result.kpis_json.get("backtest_run_id") == (
        backtest.id if expected == "EVALUATION_COMPLETED" else None
    )
    assert candidate.kpis_json == kpis
