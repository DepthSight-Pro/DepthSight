"""The existing Turbo and Precision calculations, independent of Hub state."""

import asyncio
from datetime import date, datetime, timedelta, timezone
import logging
import math
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from api import schemas
from bot_module.backtest_trade_output import emit_vector_trades

logger = logging.getLogger(__name__)
STATS_EXCLUDED_EXIT_REASONS = {"END_OF_DATA"}


def convert_datetimes_to_iso(obj):
    """
    Recursively traverses an object (dict, list) and converts all
    instances of datetime.datetime and datetime.date into ISO format strings.
    """
    if isinstance(obj, dict):
        return {k: convert_datetimes_to_iso(v) for k, v in obj.items()}
    elif isinstance(obj, list):
        return [convert_datetimes_to_iso(elem) for elem in obj]
    # Special handling for equity_point tuple (datetime, number)
    elif isinstance(obj, tuple) and len(obj) == 2 and isinstance(obj[0], datetime):
        return (obj[0].isoformat(), obj[1])
    elif isinstance(obj, (datetime, date)):
        return obj.isoformat()
    elif isinstance(obj, timedelta):
        return obj.total_seconds()
    elif isinstance(obj, np.generic):
        return convert_datetimes_to_iso(obj.item())
    elif isinstance(obj, float) and not math.isfinite(obj):
        return None
    else:
        return obj


def _ensure_utc_datetime(value: Any) -> datetime:
    if hasattr(value, "to_pydatetime"):
        value = value.to_pydatetime()

    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))

    if not isinstance(value, datetime):
        raise ValueError(f"Unsupported datetime value: {value!r}")

    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)

    return value.astimezone(timezone.utc)


def _normalize_exit_reason(value: Any) -> str:
    return str(value or "").upper()


def _trade_is_included_in_stats(trade: Dict[str, Any]) -> bool:
    return (
        _normalize_exit_reason(trade.get("exit_reason"))
        not in STATS_EXCLUDED_EXIT_REASONS
    )


def _split_trades_for_stats(
    trades: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    included: List[Dict[str, Any]] = []
    excluded: List[Dict[str, Any]] = []

    for trade in trades:
        if _trade_is_included_in_stats(trade):
            included.append(trade)
        else:
            excluded.append(trade)

    return included, excluded


def _normalize_vector_trade_records(
    raw_trades: List[Dict[str, Any]],
    run_id: str,
    initial_balance: float,
    commission_pct: float,
) -> Tuple[List[Dict[str, Any]], float]:
    normalized_trades: List[Dict[str, Any]] = []
    total_commission = 0.0

    for idx, trade in enumerate(raw_trades):
        if "entry_time" not in trade or "exit_time" not in trade:
            continue

        entry_dt = _ensure_utc_datetime(trade["entry_time"])
        exit_dt = _ensure_utc_datetime(trade["exit_time"])
        entry_price = float(
            trade.get("avg_entry_price", trade.get("entry_price", 0.0)) or 0.0
        )
        exit_price = float(trade.get("exit_price", entry_price) or entry_price)
        quantity = float(
            trade.get("filled_quantity", trade.get("quantity", 0.0)) or 0.0
        )
        trade_balance = float(
            trade.get("current_balance", initial_balance) or initial_balance
        )
        commission = float(
            trade.get(
                "commission_usd",
                trade_balance * commission_pct * max(quantity, 0.0) * 2,
            )
        )
        pnl = float(trade.get("pnl_usd", 0.0) or 0.0)

        direction_raw = trade.get("direction", "LONG")
        direction = (
            direction_raw.name
            if hasattr(direction_raw, "name")
            else str(direction_raw).upper()
        )

        raw_executions = (
            trade.get("executions") if isinstance(trade.get("executions"), list) else []
        )
        normalized_executions: List[Dict[str, Any]] = []
        for execution in raw_executions:
            if not isinstance(execution, dict):
                continue
            try:
                normalized_executions.append(
                    {
                        "timestamp": _ensure_utc_datetime(execution.get("timestamp")),
                        "price": float(execution.get("price")),
                        "quantity": float(execution.get("quantity", quantity) or 0.0),
                        "type": str(execution.get("type", "")).upper(),
                    }
                )
            except (TypeError, ValueError):
                continue

        if not normalized_executions:
            normalized_executions = [
                {
                    "timestamp": entry_dt,
                    "price": entry_price,
                    "quantity": quantity,
                    "type": "ENTRY",
                },
                {
                    "timestamp": exit_dt,
                    "price": exit_price,
                    "quantity": quantity,
                    "type": "EXIT",
                },
            ]

        normalized_executions.sort(
            key=lambda item: (item["timestamp"], 0 if item["type"] == "ENTRY" else 1)
        )

        raw_trace = trade.get("decision_trace_json") or trade.get("decision_trace")
        decision_trace_json = (
            convert_datetimes_to_iso(raw_trace) if isinstance(raw_trace, dict) else None
        )

        normalized_trades.append(
            {
                "client_order_id": f"vector-{run_id}-{idx}",
                "timestamp_entry": entry_dt,
                "timestamp_exit": exit_dt,
                "entry_price": entry_price,
                "exit_price": exit_price,
                "quantity": quantity,
                "pnl": pnl,
                "commission": commission,
                "direction": direction,
                "exit_reason": str(trade.get("exit_reason", "UNKNOWN")),
                "decision_trace_json": decision_trace_json,
                "executions": normalized_executions,
            }
        )
        total_commission += commission

    return normalized_trades, total_commission


def _normalize_vector_results(
    raw_results: Dict[str, Any],
    normalized_trades: List[Dict[str, Any]],
    total_commission: float,
    initial_balance: float,
) -> Dict[str, Any]:
    def _safe_float(
        value: Any,
        default: float = 0.0,
        *,
        pos_inf: Optional[float] = None,
        neg_inf: Optional[float] = None,
    ) -> float:
        try:
            numeric = float(value)
        except (TypeError, ValueError):
            return float(default)

        if math.isnan(numeric):
            return float(default)
        if math.isinf(numeric):
            if numeric > 0 and pos_inf is not None:
                return float(pos_inf)
            if numeric < 0 and neg_inf is not None:
                return float(neg_inf)
            return float(default)
        return numeric

    stat_trades, excluded_trades = _split_trades_for_stats(normalized_trades)
    total_pnl = float(sum(trade["pnl"] for trade in stat_trades))
    wins = sum(1 for trade in stat_trades if trade["pnl"] > 0)
    losses = len(stat_trades) - wins
    gross_profit = sum(trade["pnl"] for trade in stat_trades if trade["pnl"] > 0)
    gross_loss = abs(sum(trade["pnl"] for trade in stat_trades if trade["pnl"] < 0))
    profit_factor = (
        gross_profit / gross_loss
        if gross_loss > 1e-9
        else (99999.0 if gross_profit > 1e-9 else 0.0)
    )
    win_rate = (wins / len(stat_trades) * 100.0) if stat_trades else 0.0
    avg_trade_pnl = (total_pnl / len(stat_trades)) if stat_trades else 0.0

    raw_curve = raw_results.get("equity_curve", [])
    if raw_curve and isinstance(raw_curve[0], (list, tuple)) and len(raw_curve[0]) >= 1:
        equity_start_ts = _ensure_utc_datetime(raw_curve[0][0])
    elif stat_trades:
        equity_start_ts = stat_trades[0]["timestamp_entry"]
    elif normalized_trades:
        equity_start_ts = normalized_trades[0]["timestamp_entry"]
    else:
        equity_start_ts = datetime.now(timezone.utc)

    normalized_equity_curve = [
        (int(equity_start_ts.timestamp() * 1000), float(initial_balance))
    ]
    running_balance = float(initial_balance)
    for trade in stat_trades:
        running_balance += float(trade.get("pnl", 0.0) or 0.0)
        normalized_equity_curve.append(
            (
                int(trade["timestamp_exit"].timestamp() * 1000),
                float(running_balance),
            )
        )

    equity_values = [point[1] for point in normalized_equity_curve]
    peak_equity = equity_values[0] if equity_values else float(initial_balance)
    max_drawdown = 0.0
    for balance in equity_values:
        peak_equity = max(peak_equity, balance)
        if peak_equity > 1e-9:
            max_drawdown = max(
                max_drawdown, (peak_equity - balance) / peak_equity * 100.0
            )

    total_pnl_pct = (
        ((running_balance / initial_balance) - 1.0) * 100.0
        if initial_balance > 1e-9
        else 0.0
    )
    stats_commission = float(
        sum(trade.get("commission", 0.0) or 0.0 for trade in stat_trades)
    )

    return {
        "trades": len(stat_trades),
        "trades_all": len(normalized_trades),
        "excluded_end_of_data_trades": len(excluded_trades),
        "total_pnl": _safe_float(total_pnl),
        "profit_factor": _safe_float(profit_factor, pos_inf=99999.0),
        "max_drawdown": _safe_float(max_drawdown),
        "win_rate": _safe_float(win_rate),
        "total_commission": _safe_float(stats_commission),
        "wins": wins,
        "losses": losses,
        "avg_trade_pnl": _safe_float(avg_trade_pnl),
        "sharpe_ratio": _safe_float(raw_results.get("sharpe_ratio", 0.0)),
        "sortino_ratio": _safe_float(raw_results.get("sortino_ratio", 0.0)),
        "consistency_score": _safe_float(raw_results.get("consistency_score", 0.0)),
        "total_pnl_pct": _safe_float(total_pnl_pct),
        "max_floating_dd": _safe_float(
            raw_results.get("max_floating_dd", max_drawdown)
        ),
        "final_equity": _safe_float(
            raw_results.get(
                "final_equity",
                running_balance
                + sum(float(trade.get("pnl", 0.0) or 0.0) for trade in excluded_trades),
            )
        ),
        "total_return_all": _safe_float(
            raw_results.get(
                "total_return_all",
                (
                    (
                        (
                            running_balance
                            + sum(
                                float(trade.get("pnl", 0.0) or 0.0)
                                for trade in excluded_trades
                            )
                        )
                        / initial_balance
                        - 1.0
                    )
                    * 100.0
                    if initial_balance > 1e-9
                    else 0.0
                ),
            )
        ),
        "equity_curve": normalized_equity_curve,
        "analytics_report": raw_results.get("analytics_report"),
        "sample_trades": [
            {
                "entry_time": str(t.get("timestamp_entry")),
                "exit_time": str(t.get("timestamp_exit")),
                "direction": str(t.get("direction", "")),
                "entry_price": _safe_float(t.get("entry_price", 0.0)),
                "exit_price": _safe_float(t.get("exit_price", 0.0)),
                "pnl": _safe_float(t.get("pnl", 0.0)),
                "commission": _safe_float(t.get("commission", 0.0)),
                "exit_reason": str(t.get("exit_reason", "")),
            }
            for t in (stat_trades[-5:] if len(stat_trades) > 5 else stat_trades)
        ],
    }


# --- 5. Main async logic for backtest ---
async def calculate_backtest(
    run_request_schema,
    *,
    task_id,
    run_id,
    symbol,
    start_dt,
    end_dt,
    trainer,
    historical_data,
    actual_risk_params,
    backtest_risk_params,
    initial_balance,
    progress_callback,
    trade_output,
    db_session=None,
    cloud_job=False,
):
    request_params = run_request_schema.params or {}
    config_payload = request_params.get("config", request_params)
    engine = schemas.normalize_backtest_engine(
        request_params.get("backtest_engine"), default="vector"
    )
    cloud_precision = cloud_job and engine == "kline"
    # Now all parameters are read from a single place - config_payload
    # Use run_request_schema for top-level parameters (symbol, dates), and config_payload for everything else
    min_foundation_weight_threshold = (
        run_request_schema.min_foundation_weight_threshold
        if run_request_schema.min_foundation_weight_threshold is not None
        else config_payload.get("min_foundation_weight_threshold")
    )
    foundation_weights = (
        run_request_schema.foundation_weights
        if run_request_schema.foundation_weights is not None
        else config_payload.get("foundation_weights")
    )
    use_ml_confirmation_flag = config_payload.get("use_ml_confirmation", False)

    # Pre-fetch exchange info for the symbol
    all_exchange_info = trainer._get_exchange_info()
    symbol_exchange_info = all_exchange_info.get(symbol, {})

    if engine == "vector":
        logger.info(
            f"Task {task_id} (Symbol: {symbol}): Initializing FastVectorBacktester..."
        )
        start_date_str = start_dt.isoformat() if start_dt else None
        end_date_str = end_dt.isoformat() if end_dt else None

        from bot_module.fast_vector_backtester import FastVectorBacktester

        backtester = FastVectorBacktester(
            historical_data=historical_data,
            strategy_json=request_params,
            params=request_params,
            use_oracle=request_params.get("use_oracle", False),
            start_date=start_date_str,
            end_date=end_date_str,
            initial_balance=initial_balance,
            risk_params=actual_risk_params,
            backtest_risk_params=backtest_risk_params,
            execution_config=trainer.backtest_execution_config,
            strategy_defaults=trainer.strategy_defaults,
            symbol=symbol,
            strategy_name=run_request_schema.strategy_name,
            market_type=run_request_schema.market_type,
            actual_trading_start_dt=start_dt,
            exchange_info=symbol_exchange_info,
        )
        raw_vector_results = (
            await asyncio.to_thread(backtester.run) if cloud_job else backtester.run()
        )
        normalized_vector_trades, total_vector_commission = (
            _normalize_vector_trade_records(
                raw_vector_results.get("trades", []),
                run_id=run_id,
                initial_balance=initial_balance,
                commission_pct=getattr(backtester, "commission_pct", 0.0),
            )
        )
        results = _normalize_vector_results(
            raw_results=raw_vector_results,
            normalized_trades=normalized_vector_trades,
            total_commission=total_vector_commission,
            initial_balance=initial_balance,
        )
        visible_vector_trades, _ = _split_trades_for_stats(normalized_vector_trades)

        await emit_vector_trades(trade_output, visible_vector_trades)

    else:
        logger.info(
            f"Task {task_id} (Symbol: {symbol}): Initializing DepthSightBacktester..."
        )
        from bot_module.depthsight_backtester import DepthSightBacktester

        precision_options = {}
        if cloud_precision:
            if use_ml_confirmation_flag:
                from bot_module.cloud_history import archived_confirmation_model

                precision_options["ml_confirmation_model_path_override"] = str(
                    await asyncio.to_thread(archived_confirmation_model)
                )
            if run_request_schema.l2_storage_path:
                precision_options["l2_storage_path"] = "L2_data"

        backtester = DepthSightBacktester(
            strategy_name=run_request_schema.strategy_name,
            symbol=symbol,
            params=request_params,
            market_type=run_request_schema.market_type,
            min_foundation_weight_threshold=min_foundation_weight_threshold,
            foundation_weights=foundation_weights,
            enable_ml_confirmation_backtest=use_ml_confirmation_flag,
            historical_data=historical_data,
            initial_balance=initial_balance,
            min_trades_required=0,
            risk_params=actual_risk_params,
            backtest_risk_params=backtest_risk_params,
            execution_config=trainer.backtest_execution_config,
            strategy_defaults=trainer.strategy_defaults,
            actual_trading_start_dt=start_dt,
            run_id=run_id,
            db_session=db_session,
            trade_output=None if db_session is not None else trade_output,
            progress_callback=progress_callback,
            ml_training_config={},
            ml_sim_log_path=None,
            exchange_info=symbol_exchange_info,
            **precision_options,
        )
        if cloud_precision:
            results = await backtester.run_async(cooperative=True)
        else:
            results = await backtester.run_async()

    return backtester, results
