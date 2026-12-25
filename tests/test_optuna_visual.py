# tests/test_optuna_visual.py

import os
import sys
from types import SimpleNamespace

import pandas as pd
import pytest
from optuna.trial import FixedTrial

# Ensure bot_module is in python path
current_dir = os.path.dirname(os.path.abspath(__file__))
project_root = os.path.abspath(os.path.join(current_dir, ".."))
if project_root not in sys.path:
    sys.path.insert(0, project_root)

from bot_module.trainer import (  # noqa: E402
    _scan_strategy_params,
    _inject_params_to_strategy,
    _is_heavy_strategy,
    _optuna_objective_global,
    Trainer,
)


@pytest.mark.parametrize(
    "trade_kpis",
    [
        {"total_trades": 2.0, "trades": [{"pnl": 1}, {"pnl": 2}]},
        {"trades": 2},
    ],
)
def test_objective_accepts_turbo_trade_log_and_precision_trade_count(
    monkeypatch, trade_kpis
):
    from bot_module import trainer
    from bot_module import fast_vector_backtester

    def engine(**kwargs):
        return SimpleNamespace(run=lambda: {"total_pnl": 3.0, **trade_kpis})

    def precision_engine(*, backtest_risk_params, risk_params, **kwargs):
        assert backtest_risk_params == risk_params
        return engine(**kwargs)

    monkeypatch.setattr(
        Trainer,
        "_is_config_based_strategy_params",
        staticmethod(lambda _: "total_trades" in trade_kpis),
    )
    monkeypatch.setattr(
        Trainer,
        "_normalize_strategy_config_for_requirements",
        staticmethod(lambda cfg: cfg),
    )
    monkeypatch.setattr(fast_vector_backtester, "FastVectorBacktester", engine)
    monkeypatch.setattr(trainer, "DepthSightBacktester", precision_engine)

    assert (
        _optuna_objective_global(
            FixedTrial({}, number=1),
            params={},
            strategy_name="fixture",
            symbol="TESTUSDT",
            historical_data={"kline_1m": pd.DataFrame({"close": [100.0]})},
            initial_balance=1000.0,
            base_config={},
            exchange_info_all_symbols={},
            min_trades_required=2,
            backtester_execution_config={},
            strategy_defaults_all={},
            optuna_study_config={"metric_name": "total_pnl"},
            actual_start_dt_for_backtest=None,
        )
        == 3.0
    )


def test_scan_strategy_params():
    strategy_json = {
        "filters": {
            "type": "AND",
            "children": [
                {
                    "type": "time_filter",
                    "params": {
                        "start_hour_utc": 10,
                        "end_hour_utc": 18,
                        "mode": "include",
                    },
                }
            ],
        },
        "entryConditions": {
            "type": "AND",
            "children": [
                {"type": "rsi_condition", "params": {"period": 14, "threshold": 30.5}}
            ],
        },
        "initialization": {"params": {"sl_value": 1.5, "tp_value": 3.0}},
    }

    search_space = _scan_strategy_params(strategy_json, search_width_pct=50.0)

    # Assertions
    assert "filters.children.0.params.start_hour_utc" in search_space
    assert "filters.children.0.params.end_hour_utc" in search_space
    assert "entryConditions.children.0.params.period" in search_space
    assert "entryConditions.children.0.params.threshold" in search_space
    assert "initialization.params.sl_value" in search_space
    assert "initialization.params.tp_value" in search_space

    # Type checks
    assert search_space["entryConditions.children.0.params.period"][0] == "int"
    assert search_space["entryConditions.children.0.params.threshold"][0] == "float"
    assert search_space["initialization.params.sl_value"][0] == "float"


def test_inject_params_to_strategy():
    strategy_template = {
        "entryConditions": {
            "type": "AND",
            "children": [
                {"type": "rsi_condition", "params": {"period": 14, "threshold": 30.5}}
            ],
        }
    }

    suggested = {
        "entryConditions.children.0.params.period": 21,
        "entryConditions.children.0.params.threshold": 45.2,
    }

    injected = _inject_params_to_strategy(strategy_template, suggested)

    # Assertions
    assert injected["entryConditions"]["children"][0]["params"]["period"] == 21
    assert injected["entryConditions"]["children"][0]["params"]["threshold"] == 45.2


def test_is_heavy_strategy():
    # Light strategy
    light_strat = {
        "entryConditions": {
            "type": "AND",
            "children": [{"type": "rsi_condition", "params": {"period": 14}}],
        }
    }
    assert _is_heavy_strategy(light_strat) is False

    # Heavy strategy
    heavy_strat = {
        "entryConditions": {
            "type": "AND",
            "children": [{"type": "l2_microstructure", "params": {"period": 14}}],
        }
    }
    assert _is_heavy_strategy(heavy_strat) is True
