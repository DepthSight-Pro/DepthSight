"""Only the Hub resolves job inputs to storage keys and commits output records."""

from datetime import date, timedelta
from uuid import UUID, uuid5
import json
import os
import re

from fastapi import HTTPException
from sqlalchemy import select

from api import crud, models, schemas
from api.job_capabilities import object_grant_ttl
from bot_module.cloud_artifacts import artifact_key, bucket_config, owner_prefix
from infra.object_storage import store_for
from infra.history_layout import load_layout
from infra.research_execution import OPTIONS, OUTPUTS
from api.research_ai import AI_STATE
from infra.research_protocol import GeneticCandidate, Result, TradeRecord, Trial

BACKTESTS = {"turbo", "precision"}
SNAPSHOT = "_research_snapshot"
UPLOADS = "_research_uploads"
TRIALS = "_research_trials"
MAX_RESULT = 128 * 1024**2
MAX_INLINE = 4 * 1024**2
MAX_CONTROL_RESULT = 16 * 1024**2
OUTPUT_LIMITS = {
    "result.json": MAX_RESULT,
    "trades.ndjson": MAX_RESULT,
    "manifest.json": 4096,
}
DAILY = re.compile(
    r"binance/(futures|spot)/([A-Z0-9_-]{2,32})/"
    r"(kline_[1-9][0-9]*[mhdw]|klines_1s|open_interest|aggTrade|bookDepth)/"
    r"(\d{4}-\d\d-\d\d)\.parquet"
)
L2 = re.compile(
    r"L2_data/binance/([A-Z0-9_-]{2,32})/(\d{4})/(\d\d)/(\d\d)/(?:[01]\d|2[0-3])-00-00\.bin\.zst"
)
SYMBOL = re.compile(r"[A-Z0-9_-]{2,32}")


def research_store():
    scheme = os.getenv("CLOUD_ARTIFACT_STORAGE_SCHEME") or os.getenv(
        "CLOUD_STORAGE_SCHEME", "s3"
    )
    return store_for(scheme)


def output_uri(job, key):
    bucket, physical = output_key(job, key)
    return f"{research_store().scheme}://{bucket}/{physical}"


def workload(job):
    return job.request[OPTIONS]["workload"]


def public_request(job):
    return {
        key: value
        for key, value in job.request.items()
        if key not in {OPTIONS, SNAPSHOT, UPLOADS, AI_STATE, TRIALS}
    }


def symbol_list(raw):
    if isinstance(raw, str):
        raw = raw.split(",")
    if not isinstance(raw, (list, tuple)):
        return []
    return list(
        dict.fromkeys(
            item.strip().upper()
            for item in raw
            if isinstance(item, str) and SYMBOL.fullmatch(item.strip().upper())
        )
    )


def history_scope(params, name):
    payload = params.get("request", params) if name == "simulation" else params
    if name == "simulation":
        payload = {**payload, **params.get("arguments", {})}
    if "run" in payload:
        payload = payload["run"]
    symbols = symbol_list(
        payload.get("symbols")
        or payload.get("symbol")
        or payload.get("assets")
        or payload.get("asset")
        or payload.get("target_symbols")
        or payload.get("target_symbol")
    )
    contracts = payload.get("contracts") or []
    symbols.extend(
        symbol for item in contracts for symbol in symbol_list(item.get("symbol"))
    )
    if not symbols and name == "genetic":
        symbols = ["BTCUSDT"]
    if not symbols and name in {"ai", "autopilot", "simulation", "inspector"}:
        symbols = symbol_list(payload.get("_allowed_symbols", []))
    start = (
        payload.get("start_date")
        or payload.get("data_start_date")
        or payload.get("date_from")
    )
    stop = (
        payload.get("end_date")
        or payload.get("data_end_date")
        or payload.get("date_to")
    )
    market = "spot" if payload.get("market_type") == "spot" else "futures"
    # Portfolio and visual strategies can consume the benchmark and warm-up candles.
    scope_symbols = sorted(set(symbols) | ({"BTCUSDT"} if symbols else set()))
    return {
        "symbols": scope_symbols,
        "market": market,
        "start": str(start)[:10] if start else None,
        "stop": str(stop)[:10] if stop else None,
        "l2": bool(payload.get("l2_storage_path")),
        "public_catalog": name in {"autopilot", "simulation", "inspector", "ai"},
    }


async def snapshot_job(db, job):
    name, params = workload(job), public_request(job)
    result = {"params": params, "workload": name, "user_id": job.user_id, "inputs": {}}
    if name in BACKTESTS | {"autopilot"}:
        from bot_module import config

        row = (
            await db.execute(
                select(
                    models.AppConfig.risk_management,
                    models.AppConfig.backtest_risk_management,
                ).where(models.AppConfig.user_id == job.user_id)
            )
        ).one_or_none()
        if row is None:
            row = await crud.create_default_app_config(db, job.user_id)
        risk = (
            schemas.RiskManagementSettings.model_validate(row.risk_management)
            if row.risk_management is not None
            else None
        )
        backtest_risk = (
            schemas.BacktestRiskManagementSettings.model_validate(
                row.backtest_risk_management
            )
            if risk and row.backtest_risk_management is not None
            else None
        )
        result["risk"] = (
            risk.model_dump(mode="json")
            if risk
            else {
                "risk_pct_per_trade": 0.01,
                "daily_max_loss_pct": 0.05,
                "max_consecutive_losses": 10,
                "max_stop_distance_pct": 0.05,
            }
        )
        result["backtest_risk"] = (
            backtest_risk.model_dump(mode="json") if backtest_risk else result["risk"]
        )
        result["initial_balance"] = config.BACKTEST_INITIAL_BALANCE
    elif name in {"dataset", "training", "genetic"}:
        getter = {
            "dataset": crud.get_dataset_run,
            "training": crud.get_training_run,
            "genetic": crud.get_genetic_run,
        }[name]
        run = await getter(db, user_id=job.user_id, run_id=params["run_id"])
        if run is None:
            raise HTTPException(409, "The admitted research run no longer exists")
        result["run"] = run.parameters_json if name != "genetic" else run.config_json
        if run.celery_task_id != job.task_id:
            raise HTTPException(409, "The research run belongs to another task")
        run.status = "RUNNING"
        if name == "genetic":
            from api.cloud_compute import utc_now

            run.started_at = utc_now()
            seed = result["run"].get("seed_config") or {}
            sample = min(100, seed.get("top_n", 10))
            if seed.get("mode") == "previous_run" and seed.get("run_id"):
                previous = await crud.get_genetic_run(db, seed["run_id"], job.user_id)
                if previous is None:
                    raise HTTPException(403, "The seed run is outside this job")
                rows = await crud.get_found_strategies_for_run(
                    db, previous.id, limit=sample
                )
                result["seeds"] = [
                    row.strategy_json for row in rows if row.strategy_json
                ]
            elif seed.get("mode") == "upload":
                result["seeds"] = (seed.get("strategies") or [])[:sample]
        if name == "training":
            reference = (
                run.dataset.file_path
                if run.dataset and run.dataset.user_id == job.user_id
                else None
            )
            if not reference:
                raise HTTPException(409, "The admitted training dataset is unavailable")
            try:
                bucket, key = artifact_key(reference, job.user_id)
            except ValueError:
                bucket, key = await archive_legacy_dataset(
                    job, run.dataset.id, reference
                )
                run.dataset.file_path = f"{research_store().scheme}://{bucket}/{key}"
            result["inputs"]["dataset.parquet"] = [bucket, key]
            result["dataset_name"] = run.dataset.name
    result["history"] = history_scope(
        {**params, **({"run": result["run"]} if "run" in result else {})}, name
    )
    result["history_version"] = (job.launch_config or {}).get("historyVersion")
    model_history = result["history_version"]
    if name in {"simulation", "inspector", "precision"} and (
        model_history or ""
    ).startswith("overlay-"):
        import asyncio

        layout = await asyncio.to_thread(
            load_layout,
            research_store(),
            os.environ["CLOUD_HISTORY_BUCKET"],
            os.getenv("CLOUD_HISTORY_PREFIX", "history").strip("/"),
            model_history,
        )
        model_history = layout["base"]
    if name in {"simulation", "inspector"}:
        model = os.getenv("CLOUD_SIMULATION_ORACLE_FILE", "")
        if re.fullmatch(r"[A-Za-z0-9_-]+\.(?:joblib|pkl)", model):
            result["oracle_enabled"] = True
            result["inputs"]["model/oracle"] = [
                os.environ["CLOUD_HISTORY_BUCKET"],
                "/".join(
                    filter(
                        None,
                        (
                            os.getenv("CLOUD_HISTORY_PREFIX", "history").strip("/"),
                            model_history,
                            "models",
                            model,
                        ),
                    )
                ),
            ]
    if name == "precision":
        model = os.getenv("CLOUD_CONFIRMATION_MODEL_FILE", "")
        options = params.get("params") or {}
        if options.get("config", options).get("use_ml_confirmation"):
            if not re.fullmatch(r"[A-Za-z0-9_-]+\.(?:joblib|pkl)", model):
                raise HTTPException(
                    409, "The admitted confirmation model is unavailable"
                )
            result["inputs"]["model/confirmation"] = [
                os.environ["CLOUD_HISTORY_BUCKET"],
                "/".join(
                    filter(
                        None,
                        (
                            os.getenv("CLOUD_HISTORY_PREFIX", "history").strip("/"),
                            model_history,
                            "models",
                            model,
                        ),
                    )
                ),
            ]
    if name in {"ai", "autopilot"}:
        from api.research_ai import ai_snapshot

        result["ai"] = await ai_snapshot(db, job, name, params)
        result["ai"]["task_id"] = job.task_id
    return result


async def archive_legacy_dataset(job, dataset_id, reference):
    import asyncio
    from pathlib import Path
    from bot_module.config import DATASETS_STORAGE_PATH

    root = Path(DATASETS_STORAGE_PATH).resolve()
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", dataset_id):
        raise HTTPException(409, "Invalid dataset identity")
    source = Path(reference).resolve()
    if source != root / f"{dataset_id}.parquet" or not source.is_file():
        raise HTTPException(409, "The admitted dataset must be archived first")
    if not 0 < source.stat().st_size <= 8 * 1024**3:
        raise HTTPException(413, "Training input exceeds its storage bound")
    # Use the stable URI of the owned DatasetRun, so later runs can reuse it.
    bucket, prefix = bucket_config()
    key = f"{owner_prefix(prefix, job.user_id)}{dataset_id}/dataset.parquet"
    await asyncio.to_thread(research_store().upload, bucket, key, source)
    return bucket, key


def output_key(job, key):
    bucket, prefix = bucket_config()
    return bucket, f"{owner_prefix(prefix, job.user_id)}{job.task_id}/{key}"


def output_limit(job, key):
    if (
        key in {"result.json", "manifest.json"}
        or key == "trades.ndjson"
        and workload(job) in BACKTESTS | {"autopilot"}
    ):
        return OUTPUT_LIMITS[key]
    if key in OUTPUTS.get(workload(job), set()):
        return 2 * 1024**3
    raise HTTPException(403, "Output is outside this job")


def history_object(job, key, store):
    scope = job.request[SNAPSHOT]["history"]
    windows = []
    if workload(job) == "autopilot" and (trials := job.request.get(TRIALS)):
        windows = [
            (trial["symbol"], trial["start_date"][:10], trial["end_date"][:10])
            for trial in trials.values()
        ]
    version = job.request[SNAPSHOT]["history_version"]
    if not version:
        raise HTTPException(409, "History is unavailable for this execution")
    bucket = os.environ["CLOUD_HISTORY_BUCKET"]
    root = os.getenv("CLOUD_HISTORY_PREFIX", "history").strip("/")
    base = version
    if key == "catalog.json" and scope["public_catalog"]:
        pass
    else:
        match, l2 = DAILY.fullmatch(key), L2.fullmatch(key)
        if match:
            market, symbol, series, day = match.groups()
            if market != scope["market"]:
                raise HTTPException(403, "Market is outside this job")
        elif l2 and scope["l2"]:
            symbol, *parts = l2.groups()
            day = "-".join(parts)
        else:
            raise HTTPException(403, "History object is outside this job")
        try:
            partition_date = date.fromisoformat(day)
            if windows:
                allowed = any(
                    symbol in {target, "BTCUSDT"}
                    and date.fromisoformat(start) - timedelta(days=30)
                    <= partition_date
                    <= date.fromisoformat(stop)
                    for target, start, stop in windows
                )
            else:
                allowed = (
                    symbol in scope["symbols"]
                    and (
                        not scope["start"]
                        or date.fromisoformat(scope["start"]) - timedelta(days=30)
                        <= partition_date
                    )
                    and (
                        not scope["stop"]
                        or partition_date <= date.fromisoformat(scope["stop"])
                    )
                )
        except ValueError:
            allowed = False
        if not allowed:
            raise HTTPException(403, "History partition is outside this job")
        layout = load_layout(store, bucket, root, version)
        base = layout["partitions"].get(key, layout["base"])
    return bucket, "/".join(filter(None, (root, base, key)))


def signed_read(job, key, now):
    store = research_store()
    if key in job.request[SNAPSHOT]["inputs"]:
        bucket, physical = job.request[SNAPSHOT]["inputs"][key]
    else:
        bucket, physical = history_object(job, key, store)
    return store.job_url(
        "read",
        bucket,
        physical,
        object_grant_ttl(job.deadline, now, maximum_seconds=120),
    )


def signed_write(job, key, size, now):
    bucket, physical = output_key(job, key)
    return research_store().job_url(
        "write",
        bucket,
        physical,
        object_grant_ttl(job.deadline, now, maximum_seconds=120),
        size=size,
    )


def checked_output(store, job, key):
    expected = job.request.get(UPLOADS, {}).get(key)
    if not expected or expected > output_limit(job, key):
        raise HTTPException(409, "The result cites an unapproved upload")
    bucket, physical = output_key(job, key)
    if store.size(bucket, physical) != expected:
        raise HTTPException(409, "The result contains an incomplete upload")
    return bucket, physical, expected


def load_result(job):
    from infra.research_protocol import ResultManifest

    store = research_store()
    bucket, key, _ = checked_output(store, job, "manifest.json")
    with store.open(bucket, key) as obj:
        if obj.size > 4096:
            raise HTTPException(413, "Output manifest exceeds its bound")
        manifest = ResultManifest.model_validate_json(obj.stream.read(obj.size + 1))
    if set(manifest.files) & {"result.json", "manifest.json"} or len(
        set(manifest.files)
    ) != len(manifest.files):
        raise HTTPException(422, "Invalid job output list")
    for file in manifest.files:
        checked_output(store, job, file)
    bucket, key, size = checked_output(store, job, "result.json")
    if size > MAX_INLINE and workload(job) in {"portfolio", "optuna", "simulation"}:
        if manifest.files:
            raise HTTPException(422, "Unexpected archived result files")
        # The product reads the large object directly. The Hub only accepts bounded KPI metadata.
        summary = (
            ResultManifest.bounded_summary(manifest.summary)
            if workload(job) == "portfolio"
            else {}
        )
        return Result(data=summary, archived=True)
    # Parsed results share the Hub's memory with API, auth and billing.
    if size > MAX_CONTROL_RESULT:
        raise HTTPException(
            413, "Structured research result exceeds the Hub import bound"
        )
    with store.open(bucket, key) as obj:
        if obj.size != size:
            raise HTTPException(413, "Result exceeds its bound")
        data = json.loads(obj.stream.read(obj.size + 1))
    return Result(data=data, files=manifest.files)


def trial_id(task_id, iteration):
    return uuid5(UUID(task_id), f"autopilot:{iteration}").hex


def read_trial_catalog(job):
    store = research_store()
    bucket, key = history_object(job, "catalog.json", store)
    with store.open(bucket, key) as obj:
        if obj.size > 2 * 1024**2:
            raise HTTPException(422, "Research history catalog exceeds its bound")
        return json.load(obj.stream)


async def admit_trial(job, meta):
    import asyncio
    from api.ai_assistant import _validate_generated_strategy_for_user
    from types import SimpleNamespace

    if workload(job) != "autopilot":
        raise HTTPException(403, "Child trials are outside this job")
    trial = Trial.model_validate(meta)
    snapshot = job.request[SNAPSHOT]
    maximum = snapshot["params"]["max_iterations"]
    limit = 30 if maximum == "until_profitable" else int(maximum)
    if trial.iteration > limit:
        raise HTTPException(403, "Trial exceeds the admitted iteration limit")
    payload = schemas.BacktestRunRequest.model_validate(trial.params)
    if (
        payload.strategy_name != "VisualBuilderStrategy"
        or payload.market_type != "futures"
        or payload.l2_storage_path
        or set(payload.params or {}) != {"config", "backtest_engine"}
        or payload.params["backtest_engine"] != "vector"
        or not isinstance(payload.params["config"], dict)
        or not SYMBOL.fullmatch(payload.symbol)
    ):
        raise HTTPException(403, "Trial configuration is outside Autopilot")
    _validate_generated_strategy_for_user(
        payload.params["config"], SimpleNamespace(**snapshot["ai"]["user"])
    )
    try:
        start = date.fromisoformat(payload.start_date[:10])
        end = date.fromisoformat(payload.end_date[:10])
    except ValueError as exc:
        raise HTTPException(422, "Invalid trial date range") from exc
    catalog = await asyncio.to_thread(read_trial_catalog, job)
    preferred = snapshot["params"].get("symbol")
    if (
        preferred
        and preferred.strip().upper() != payload.symbol
        and any(item.get("symbol") == preferred.strip().upper() for item in catalog)
    ):
        raise HTTPException(403, "Trial differs from the admitted target symbol")
    coverage = next(
        (
            item.get("klines_1m", {})
            for item in catalog
            if item.get("symbol") == payload.symbol
        ),
        {},
    )
    base = snapshot["history"]
    if (
        not coverage.get("start_date")
        or not coverage.get("end_date")
        or not coverage["start_date"][:10]
        <= start.isoformat()
        <= end.isoformat()
        <= coverage["end_date"][:10]
        or (base["start"] and start.isoformat() < base["start"])
        or (base["stop"] and end.isoformat() > base["stop"])
        or end - start
        > timedelta(days=int(os.getenv("HUB_RESEARCH_MAX_HISTORY_DAYS", "1096")))
    ):
        raise HTTPException(403, "Trial dates are outside the archived history")
    record = payload.model_dump(mode="json")
    trials = dict(job.request.get(TRIALS, {}))
    key = str(trial.iteration)
    if key in trials:
        if trials[key] != record:
            raise HTTPException(409, "Trial inputs already assigned")
    else:
        if trials and record["symbol"] != next(iter(trials.values()))["symbol"]:
            raise HTTPException(403, "Autopilot cannot change its target symbol")
        trials[key] = record
        job.request = {**job.request, TRIALS: trials}
    return {"id": trial_id(job.task_id, trial.iteration), "params": record}


async def import_backtest(db, job, result, now):
    snapshot = job.request[SNAPSHOT]
    symbols = symbol_list(snapshot["params"].get("symbol"))
    if (
        not isinstance(result.data, dict)
        or set(symbols) != set(result.data)
        or set(result.files) - {"trades.ndjson"}
    ):
        raise HTTPException(422, "Backtest output differs from the admitted symbols")
    rows, output = {}, {}
    for symbol in symbols:
        params = {**snapshot["params"], "symbol": symbol}
        row, output[symbol] = await create_run(
            db, job, job.task_id, params, result.data[symbol], now
        )
        rows[None, symbol] = row
    await import_trades(db, job, rows, result.files)
    await finalize_runs(db, job.user_id, rows.values())
    return output


async def create_run(db, job, task_id, params, data, now):
    snapshot = job.request[SNAPSHOT]
    request = schemas.BacktestRunRequest.model_validate(params)
    if request.market_type == "futures":
        request.market_type = "futures_usdtm"
    row = await crud.create_backtest_run(
        db,
        job.user_id,
        task_id,
        request,
        snapshot["initial_balance"],
    )
    result_data = crud._sanitize_json_payload(data)
    if not isinstance(result_data, dict):
        raise HTTPException(422, "Malformed backtest result")
    weights = result_data.pop("_research_final_weights", None)
    if weights:
        row.parameters_json = {**row.parameters_json, "foundation_weights": weights}
    row.status, row.completed_at = "COMPLETED", now
    row.kpi_results_json = result_data
    row.equity_curve_json = result_data.get("equity_curve")
    row.analytics_report_json = result_data.get("analytics_report")
    await db.flush()
    return row, {**result_data, "run_id": row.id}


async def import_trades(db, job, rows, published):
    from bot_module.backtest_trade_output import insert_backtest_trade

    if published:
        import asyncio
        from tempfile import TemporaryDirectory
        from pathlib import Path
        from infra.object_storage import copy_object

        store = research_store()
        bucket, key, size = checked_output(store, job, "trades.ndjson")
        with TemporaryDirectory(prefix="depthsight-import-") as folder:
            path = Path(folder) / "trades.ndjson"

            def download():
                with store.open(bucket, key) as obj:
                    if obj.size != size:
                        raise HTTPException(409, "Trade output size changed")
                    copy_object(obj, path)

            await asyncio.to_thread(download)
            with path.open("rb") as source:
                while data := source.readline(1024**2 + 1):
                    if len(data) > 1024**2:
                        raise HTTPException(413, "Trade record exceeds the row limit")
                    record = TradeRecord.model_validate_json(data)
                    key = (record.trial, record.symbol)
                    if key not in rows:
                        raise HTTPException(422, "Unexpected symbol in trade output")
                    row = rows[key]
                    trade = record.trade.model_dump()
                    trade["client_order_id"] = f"{row.id}:{trade['client_order_id']}"
                    await insert_backtest_trade(
                        db,
                        row.id,
                        trade,
                        [fill.model_dump() for fill in record.fills],
                    )


async def finalize_runs(db, user_id, rows):
    from api.backtest_research_state import (
        award_backtest_achievements,
        persist_backtest_analytics,
    )
    from api.gamification import grant_achievement
    from api.genome_analyzer import GenomeAnalyzer

    run_ids = [row.id for row in rows]
    if not run_ids:
        return
    await db.flush()
    # These writes use the same transaction as the Task and trade/fill import.
    for run_id in run_ids:
        row = await crud.get_backtest_run_with_trades(
            db, user_id=user_id, run_id=run_id
        )
        if row is None:
            raise ValueError("Imported backtest run could not be read")
        await award_backtest_achievements(
            db, user_id, row.kpi_results_json, row.start_date, row.end_date
        )
        await persist_backtest_analytics(db, row, user_id)
        discoveries = []
        if row.trades:
            discoveries = await GenomeAnalyzer(db).analyze_backtest(
                row, source_type="manual", commit=False
            )
        db.info.setdefault("research_notifications", []).append(
            (
                user_id,
                run_id,
                row.symbol,
                row.strategy_name,
                [(item.gene_id, item.source_type) for item in discoveries],
            )
        )
    prior = await db.scalar(
        select(models.BacktestRun.id)
        .where(
            models.BacktestRun.user_id == user_id, models.BacktestRun.id.not_in(run_ids)
        )
        .limit(1)
    )
    if prior is None:
        await grant_achievement(db, user_id, "first_backtest")


async def import_autopilot(db, job, data, files, now):
    trials = data.pop("_research_trials", {})
    if (
        set(files) - {"trades.ndjson"}
        or not isinstance(trials, dict)
        or data.get("event") != "autopilot_status"
        or data.get("status") not in {"success", "partial_success", "error"}
        or not isinstance(data.get("message"), str)
    ):
        raise HTTPException(422, "Invalid Autopilot result")
    rows, imported = {}, {}
    admitted = job.request.get(TRIALS, {})
    if set(trials) - set(admitted):
        raise HTTPException(422, "Result references an unapproved trial")
    for slot, result in trials.items():
        iteration = int(slot)
        params = admitted[slot]
        symbol = params["symbol"]
        if not isinstance(result, dict) or set(result) != {symbol}:
            raise HTTPException(422, "Trial returned an unapproved symbol")
        task_id = trial_id(job.task_id, iteration)
        task = await crud.create_task(db, job.user_id, task_id, "backtest", params)
        row, output = await create_run(db, job, task_id, params, result[symbol], now)
        rows[iteration, symbol] = row
        task.status, task.completed_at, task.results = (
            "COMPLETED",
            now,
            {symbol: output},
        )
        imported[iteration] = output
    await import_trades(db, job, rows, files)
    await finalize_runs(db, job.user_id, rows.values())
    if data["status"] != "error":
        if type(data.get("iteration")) is not int or data["iteration"] not in imported:
            raise HTTPException(422, "Autopilot best result was not imported")
        kpis = data.get("kpis")
        if not isinstance(kpis, dict):
            raise HTTPException(422, "Autopilot statistics are missing")
        data["kpis"] = {**kpis, "run_id": imported[data["iteration"]]["run_id"]}
    return data


async def import_product(db, job, result, now):
    from api.cloud_compute import (
        ComputeUnavailable,
        hold_compute_lock,
        reserve_backtest,
    )
    from bot_module.cloud_artifacts import OBJECT_RESULT_MARKER

    name = workload(job)
    params = public_request(job)
    data = crud._sanitize_json_payload(result.data)
    if isinstance(data, list):
        if (
            name != "simulation"
            or params.get("operation") != "backtest"
            or result.files
        ):
            raise HTTPException(422, "Unexpected list result")
        from api.simulation_router import BacktestResult

        allowed = set(symbol_list(params["request"]["assets"]))
        records = [BacktestResult.model_validate(item) for item in data]
        if any(record.asset.upper() not in allowed for record in records):
            raise HTTPException(
                422, "Simulation result differs from the admitted assets"
            )
        return [record.model_dump(mode="json") for record in records]
    if name == "dataset":
        run = await crud.get_dataset_run(db, job.user_id, params["run_id"])
        if (
            run is None
            or run.celery_task_id != job.task_id
            or result.files != ["dataset.parquet"]
        ):
            raise HTTPException(422, "Dataset output does not belong to this run")
        features = data.get("features")
        if not isinstance(features, list) or any(
            not isinstance(feature, str) for feature in features
        ):
            raise HTTPException(422, "Malformed dataset feature list")
        if any(
            type(data.get(key)) is not int or data[key] < 0 for key in ("rows", "cols")
        ):
            raise HTTPException(422, "Malformed dataset shape")
        run.file_path = output_uri(job, "dataset.parquet")
        run.feature_list = features
        run.dataset_shape = {key: data[key] for key in ("rows", "cols")}
        run.status, run.completed_at = "COMPLETED", now
        return {"status": "Completed", "file_path": run.file_path}
    if name == "training":
        run = await crud.get_training_run(db, job.user_id, params["run_id"])
        if run is None or run.celery_task_id != job.task_id:
            raise HTTPException(422, "Training output does not belong to this run")
        river = "River" in job.request[SNAPSHOT]["run"]["model_type"]
        report = "report.json" if river else "report.csv"
        model = "model.joblib" if river else "model.pkl"
        if (
            report not in result.files
            or set(result.files) - {model, report}
            or river
            and model not in result.files
        ):
            raise HTTPException(422, "Training output is incomplete")
        run.report_path = output_uri(job, report)
        if model in result.files:
            run.model_path = output_uri(job, model)
        else:
            run.model_path = "N/A for sklearn batch"
        from api.gamification import grant_achievement

        run.status, run.completed_at = "COMPLETED", now
        await grant_achievement(db, job.user_id, "the_professor")
        return {
            "status": "Completed",
            "report_path": run.report_path,
            "model_path": run.model_path,
        }
    if name == "genetic":
        run = await crud.get_genetic_run(db, params["run_id"], job.user_id)
        conf = job.request[SNAPSHOT]["run"]
        if run is None or run.celery_task_id != job.task_id:
            raise HTTPException(422, "Genetic output does not belong to this run")
        hall = [GeneticCandidate.model_validate(item) for item in data["hall"]]
        if len(hall) > min(20, conf.get("hof_size_to_save", 10)) or len(
            {item.rank for item in hall}
        ) != len(hall):
            raise HTTPException(422, "Genetic output exceeds the child-task limit")
        await hold_compute_lock(db)
        queued = 0
        for item in hall:
            trial = {
                "strategy_name": "GeneticStrategy",
                "symbol": conf.get("target_symbols", ["BTCUSDT"])[0],
                "start_date": conf.get("data_start_date", "2023-01-01T00:00:00Z"),
                "end_date": conf.get("data_end_date", "2023-12-31T23:59:59Z"),
                "params": {
                    "config": item.strategy_json,
                    "genetic_run_id": run.id,
                    "ga_rank": item.rank,
                    "ga_fitness_score": item.fitness_score,
                },
                "l2_storage_path": conf.get("l2_storage_path"),
            }
            kpis = item.kpis_json
            try:
                child = await reserve_backtest(
                    db,
                    job.user_id,
                    trial,
                    9,
                    engine="vector",
                    parent_task_id=job.task_id,
                )
            except ComputeUnavailable as exc:
                kpis.update(status="EVALUATION_UNAVAILABLE", evaluation_error=str(exc))
            else:
                kpis.update(status="PENDING_EVALUATION", backtest_task_id=child)
                queued += 1
            await crud.create_found_strategy(
                db, run.id, item.rank, item.strategy_json, item.fitness_score, kpis
            )
        run.status, run.completed_at = "COMPLETED", now
        run.progress = {
            **(run.progress or {}),
            "status_message": f"Genetic search complete. Dispatched {queued} final evaluation tasks.",
        }
        return {
            "status": "COMPLETED",
            "run_id": run.id,
            "hall_of_fame_tasks_dispatched": queued,
        }
    if name == "autopilot":
        return await import_autopilot(db, job, data, result.files, now)
    if result.files:
        raise HTTPException(422, "Unexpected research files")
    if name == "ai":
        from api.research_ai import import_ai

        return await import_ai(db, job, data, params)
    if name in {"portfolio", "optuna"}:
        from api.gamification import grant_achievement

        await grant_achievement(
            db,
            job.user_id,
            "diversifier" if name == "portfolio" else "first_optimization",
        )
    if result.archived:
        job.result_artifact = output_uri(job, "result.json")
        return {**data, OBJECT_RESULT_MARKER: True}
    if name == "portfolio":
        data = schemas.PortfolioBacktestResult.model_validate(data).model_dump(
            mode="json"
        )
    return data


async def record_progress(db, job, task, meta):
    name = workload(job)
    if name == "inspector" and ("inspector_state" in meta or "inspector_event" in meta):
        from api.celery_app import (
            SIMULATION_INSPECTOR_STATE_TTL_SECONDS,
            _simulation_inspector_events_key,
            _simulation_inspector_state_key,
        )
        from api.redis_client import get_redis_client

        params = job.request[SNAPSHOT]["params"]
        maximum = len(params.get("assets") or []) * len(params.get("variants") or [])
        state = meta.get("inspector_state")
        event = meta.get("inspector_event")
        if event:
            if (
                not isinstance(event, dict)
                or event.get("type") != "result"
                or event.get("asset") not in (params.get("assets") or [])
                or event.get("variant") not in (params.get("variants") or [])
            ):
                raise HTTPException(422, "Inspector event does not belong to this job")
        if state:
            if not isinstance(state, dict) or state.get("total") != maximum:
                raise HTTPException(422, "Invalid inspector progress")
            state = {
                **state,
                "task_id": job.task_id,
                # Only the transactional result import makes the job terminal.
                "status": "PROGRESS",
            }
        redis = await get_redis_client()
        try:
            ttl = SIMULATION_INSPECTOR_STATE_TTL_SECONDS
            if event:
                key = _simulation_inspector_events_key(job.task_id)
                await redis.eval(
                    """
                    if redis.call('LLEN', KEYS[1]) >= tonumber(ARGV[1]) then return 0 end
                    if redis.call('SADD', KEYS[2], ARGV[4]) == 0 then return 0 end
                    redis.call('RPUSH', KEYS[1], ARGV[2])
                    redis.call('EXPIRE', KEYS[1], ARGV[3])
                    redis.call('EXPIRE', KEYS[2], ARGV[3])
                    return 1
                    """,
                    2,
                    key,
                    f"{key}:seen",
                    maximum,
                    json.dumps(event),
                    ttl,
                    json.dumps([event["asset"], event["variant"]]),
                )
            if state:
                await redis.setex(
                    _simulation_inspector_state_key(job.task_id),
                    ttl,
                    json.dumps(state),
                )
        finally:
            await redis.aclose()
        return
    if set(meta) - {"progress_info", "status"}:
        raise HTTPException(422, "Invalid research progress")
    task.results = crud._sanitize_json_payload(meta)
    if name in BACKTESTS and isinstance(meta.get("progress_info"), dict):
        await publish_progress(
            f"backtest-progress:{job.task_id}", task.results["progress_info"]
        )
    if name == "genetic" and "progress_info" in meta:
        params = job.request[SNAPSHOT]["params"]
        run = await crud.get_genetic_run(db, params["run_id"], job.user_id)
        if run and run.celery_task_id == job.task_id:
            progress = schemas.GeneticRunProgress.model_validate(meta["progress_info"])
            run.progress = progress.model_dump(mode="json", exclude_none=True)
            await publish_progress(
                f"genetic-progress:{run.id}",
                {
                    "generation": progress.current_generation,
                    "best_fitness": progress.best_fitness_so_far,
                    "avg_fitness": progress.average_fitness_this_gen,
                    "status_message": progress.status_message,
                },
            )


async def publish_progress(channel, data):
    from api.redis_client import get_redis_client

    redis = await get_redis_client()
    try:
        await redis.publish(channel, json.dumps(data))
    finally:
        await redis.aclose()
