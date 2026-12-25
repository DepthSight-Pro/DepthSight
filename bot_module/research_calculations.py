"""Shared research calculations. State and transport belong to the callers."""

from datetime import datetime, timedelta
import logging

from api import schemas

logger = logging.getLogger(__name__)


async def calculate_portfolio(celery_task, task_id, request_dict, *, cloud):
    celery_task.update_state(state="PROGRESS", meta={"status": "Parsing request..."})
    try:
        request_data = schemas.PortfolioBacktestRunRequest(**request_dict)
    except Exception as e_parse:
        logger.error(
            f"Task {task_id}: Failed to parse PortfolioBacktestRunRequest: {e_parse}",
            exc_info=True,
        )
        raise ValueError(f"Invalid request data format: {e_parse}")

    start_dt_obj = datetime.fromisoformat(
        request_data.start_date.replace("Z", "+00:00")
        if "Z" in request_data.start_date
        else request_data.start_date
    )
    end_dt_obj = datetime.fromisoformat(
        request_data.end_date.replace("Z", "+00:00")
        if "Z" in request_data.end_date
        else request_data.end_date
    )
    contracts_for_backtester = [
        c.model_dump(exclude_none=True) for c in request_data.contracts
    ]

    celery_task.update_state(
        state="PROGRESS",
        meta={"status": "Initializing PortfolioBacktester..."},
    )
    from bot_module.portfolio_backtester import PortfolioBacktester

    portfolio_backtester = PortfolioBacktester(
        initial_balance=request_data.initial_balance,
        start_date=start_dt_obj,
        end_date=end_dt_obj,
        contracts=contracts_for_backtester,
        global_risk_limits=request_data.global_risk_limits,
        l2_storage_path=(
            "L2_data"
            if cloud and request_data.l2_storage_path
            else request_data.l2_storage_path
        ),
    )

    celery_task.update_state(
        state="PROGRESS", meta={"status": "Running portfolio backtest..."}
    )
    kpis = await portfolio_backtester.run_backtest()

    if not kpis:
        raise ValueError("PortfolioBacktester returned no results.")

    celery_task.update_state(
        state="PROGRESS",
        meta={"status": "Validating and saving portfolio backtest results..."},
    )
    try:
        trade_log = portfolio_backtester.trade_log
        validated_results = schemas.PortfolioBacktestResult(
            portfolio_kpis=kpis,
            sliced_analytics=_portfolio_slices(trade_log),
            trade_log=trade_log,
            equity_curve=[
                (timestamp.isoformat(), balance)
                for timestamp, balance in portfolio_backtester.equity_curve
            ],
        )
        results_to_store = validated_results.model_dump()
    except Exception as e_val:
        logger.error(
            f"Task {task_id}: Failed to validate PortfolioBacktestResult: {e_val}",
            exc_info=True,
        )
        raise ValueError(f"Result validation error: {e_val}")

    return results_to_store


def _portfolio_slices(trade_log):
    slices = {"by_strategy": {}, "by_symbol": {}, "by_strategy_symbol": {}}
    for trade in trade_log:
        strategy = trade["strategy_name"]
        symbol = trade["symbol"]
        pnl = trade["pnl_net_total_trade"]
        for group, key in (
            ("by_strategy", strategy),
            ("by_symbol", symbol),
            ("by_strategy_symbol", f"{strategy}_{symbol}"),
        ):
            entry = slices[group].setdefault(
                key, {"pnl": 0.0, "trades": 0, "win_rate": 0}
            )
            entry["pnl"] += pnl
            entry["trades"] += 1
            entry["win_rate"] += pnl > 0
    for group in slices.values():
        for entry in group.values():
            entry["win_rate"] *= 100 / entry["trades"]
    return slices


async def calculate_optimization(celery_task, task_id, optimization_params):
    def optuna_progress_callback(study, trial):
        best_trial_data = None
        if study.best_trial:
            best_trial_data = schemas.OptimizationTrial(
                trial_number=study.best_trial.number,
                params=study.best_trial.params,
                value=study.best_trial.value,
                datetime_start=study.best_trial.datetime_start,
                datetime_complete=study.best_trial.datetime_complete,
            )
        current_trial_data = schemas.OptimizationTrial(
            trial_number=trial.number,
            params=trial.params,
            value=trial.value,
            datetime_start=trial.datetime_start,
            datetime_complete=trial.datetime_complete,
        )
        progress_payload = schemas.OptimizationProgressInfo(
            current_trial_number=trial.number,
            total_trials_planned=study.n_trials
            if hasattr(study, "n_trials") and study.n_trials
            else None,
            best_trial_so_far=best_trial_data,
            recent_trials=[current_trial_data],
            status_message=f"Completed trial {trial.number + 1}.",
        )
        celery_task.update_state(
            state="PROGRESS",
            meta={"progress_info": progress_payload.model_dump(exclude_none=True)},
        )
        logger.info(
            f"Optimization Task {task_id}: Updated progress for trial {trial.number}"
        )

    from bot_module.trainer import Trainer

    trainer = Trainer()
    celery_task.update_state(
        state="PROGRESS",
        meta={
            "progress_info": schemas.OptimizationProgressInfo(
                current_trial_number=0, status_message="Starting optimization..."
            ).model_dump()
        },
    )
    result = await trainer.run_single_optimization(
        strategy_name=optimization_params["strategy_name"],
        symbol=optimization_params["symbol"],
        start_dt=datetime.fromisoformat(optimization_params["start_date"].rstrip("Z")),
        end_dt=datetime.fromisoformat(optimization_params["end_date"].rstrip("Z")),
        optuna_config=optimization_params.get("optuna_config") or {},
        progress_callback=optuna_progress_callback,
    )
    if not result:
        raise ValueError("Optimization returned no results.")
    from bot_module.backtest_execution import convert_datetimes_to_iso

    return convert_datetimes_to_iso(result)


async def calculate_genetic(
    task_id,
    run_id,
    run_config,
    target_symbol,
    data_start_date_iso,
    data_end_date_iso,
    seed_population,
    keep_structure,
    progress_callback,
):
    from bot_module.data_loader import download_klines

    # === PHASE 2: Load data (outside of session context) ===
    total_start_dt = datetime.fromisoformat(data_start_date_iso.replace("Z", "+00:00"))
    total_end_dt = datetime.fromisoformat(data_end_date_iso.replace("Z", "+00:00"))
    screening_duration_days = (total_end_dt - total_start_dt).days * 0.3
    screening_end_dt = total_start_dt + timedelta(
        days=max(1, int(screening_duration_days))
    )

    # Always load 1m data for resampling to higher timeframes
    logger.info(
        f"Task {task_id}: Loading 1m data for {target_symbol} from {total_start_dt} to {screening_end_dt}"
    )
    screening_df_1m = await download_klines(
        target_symbol, "1m", total_start_dt, screening_end_dt
    )

    if screening_df_1m is None or screening_df_1m.empty:
        raise ValueError(f"Failed to load screening data for {target_symbol}")

    # Resample 1m data to multiple timeframes (5m, 15m, 1h, 4h)
    logger.info(
        f"Task {task_id}: Resampling 1m data to multiple timeframes for MTF support..."
    )
    from bot_module.genetic_strategy_finder import (
        GeneticStrategyFinder,
        resample_to_timeframes,
    )

    mtf_data = resample_to_timeframes(screening_df_1m, ["1m", "5m", "15m", "1h", "4h"])
    logger.info(
        f"Task {task_id}: Created MTF data with timeframes: {list(mtf_data.keys())}"
    )
    for tf, df in mtf_data.items():
        logger.info(f"  - {tf}: {len(df)} bars")

    # === PHASE 3: Run genetic algorithm (CPU-bound, no DB needed) ===
    # GeneticStrategyFinder expects training_data as Dict[symbol, Dict[timeframe, DataFrame]]
    training_data = {target_symbol: mtf_data}

    gs_finder = GeneticStrategyFinder(
        training_data=training_data,
        run_config=run_config,
        run_id=run_id,
        seed_population=seed_population if seed_population else None,
        keep_structure=keep_structure,
    )

    return gs_finder.run(map_function=map, progress_callback=progress_callback)


def train_model(
    params, dataset, model_output, report_output, feature_set_name, *, scoped=False
):
    model_type = params.get("model_type")
    options = {
        "data_file": dataset,
        "model_out": str(model_output),
        "report_out": str(report_output),
        "model_type": model_type,
        "feature_set_name": feature_set_name,
        "use_all_numeric_features": True,
        **(params.get("hyperparameters") or {}),
    }
    if scoped:
        options.update(
            data_file=dataset,
            model_out=str(model_output),
            report_out=str(report_output),
        )
    if "River" in model_type:
        if model_type.casefold() == "river hoeffdingtree":
            options["model_type"] = "hoeffding"
        from bot_module.train_offline_model import (
            run_river_training_from_config as train,
        )
    else:
        from bot_module.train_sklearn_batch import (
            run_sklearn_training_from_config as train,
        )
    return train(options)
