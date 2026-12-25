"""Focused pure-helper + real controller-stanza tests; no exchange I/O."""

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest
from bot_module.exchanges.native.decibel_gas_plan import (
    future_operations,
    initial_live_decibel_plan,
)


def block(kind, **params):
    return {"type": kind, "params": params}


def signal(*, partial=0, final=True):
    return SimpleNamespace(
        partial_targets=[object()] * partial,
        take_profit=100 if final else None,
        symbol="BTCUSDT",
        strategy_name="test",
    )


def executor(venue="decibel", name="testnet", chain=2):
    return SimpleNamespace(
        exchange_id=venue,
        accounts=SimpleNamespace(
            network=SimpleNamespace(venue=venue, name=name, chain_id=chain)
        ),
    )


def test_initial_and_selected_partial_tp_plan():
    assert future_operations(partial_targets=[], has_final_tp=True, config_data={}) == 6
    # 2 partials + possible final TP + stop: 4 protections -> 10
    # initial/cleanup/close + two partial-trigger rewrites (16).
    assert (
        future_operations(partial_targets=[1, 2], has_final_tp=True, config_data={})
        == 26
    )


def test_ladders_scalein_and_management_aliases():
    config = {
        "management": [
            block("dca_management", max_safety_orders=2),
            block("scale_in", max_entries=3),
        ],
        "positionManagement": [
            block("grid_management", levels=4),
            {
                "type": "conditional_management",
                "then_actions": [block("modify_stop_loss")],
            },
        ],
    }
    # 6 base + 9 additions * 6 writes + one protection rewrite *4
    assert (
        future_operations(partial_targets=[], has_final_tp=True, config_data=config)
        == 64
    )
    assert (
        future_operations(
            partial_targets=[],
            has_final_tp=True,
            config_data={
                "management": config["management"],
                "positionManagement": config["management"],
            },
        )
        == 36
    )


def test_unbounded_strategy_keeps_next_mutation_horizon():
    for params in ({}, {"max_entries": None}, {"max_entries": 0}):
        assert (
            future_operations(
                partial_targets=[],
                has_final_tp=True,
                config_data={
                    "management": [block("scale_in", **params), block("trailing_stop")]
                },
            )
            == 16
        )


@pytest.mark.parametrize(
    "bad",
    [
        block("dca_management", max_safety_orders=-1),
        block("grid_management", levels=1),
        block("scale_in", max_entries=True),
        block("scale_in", max_entries=512),
        block("grid_management", levels=1.5),
        block("dca_management", max_safety_orders=200),
    ],
)
def test_invalid_or_oversize_plan_fails_before_send(bad):
    with pytest.raises(ValueError):
        future_operations(
            partial_targets=[], has_final_tp=True, config_data={"management": [bad]}
        )


def test_exact_live_only_boundary():
    assert initial_live_decibel_plan("live", executor(), signal(), {}) == 6
    assert (
        initial_live_decibel_plan(
            "live", executor(name="mainnet", chain=1), signal(), {}
        )
        == 6
    )
    for venue in ("risex", "hyperliquid", "binance"):
        assert initial_live_decibel_plan("live", executor(venue), signal(), {}) is None
    assert initial_live_decibel_plan("paper", executor(), signal(), {}) is None
    with pytest.raises(ValueError):
        initial_live_decibel_plan("live", executor(chain=1), signal(), {})


def test_controller_stanza_executes_only_live_decibel_and_stops_invalid_plan():
    source = Path(__file__).resolve().parents[1] / "bot_module" / "controller.py"
    txt = source.read_text()
    tree = ast.parse(txt)
    # Locate exact if via assignment and import, ignoring enclosing ifs.
    candidates = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.If)
        and node.body
        and isinstance(node.body[0], ast.ImportFrom)
        and node.body[0].module == "bot_module.exchanges.native.decibel_gas_plan"
    ]
    assert len(candidates) == 1
    node = candidates[0]
    assert node.lineno < next(
        i
        for i, line in enumerate(txt.splitlines(), 1)
        if i > node.lineno and "# Create position BEFORE placing the order" in line
    )
    assert node.end_lineno < next(
        i
        for i, line in enumerate(txt.splitlines(), 1)
        if i > node.end_lineno
        and "entry_order_response = await executor.place_order" in line
    )
    # Execute actual extracted controller stanza in a wrapper; mock only
    # external controller objects (logging), no imitation of plan logic.
    fn = ast.parse(
        "def run(mode,executor,signal,config_data_for_signal,entry_order_params,self,logger,log_prefix):\n    pass\n    return True"
    )
    fn.body[0].body[0] = node
    namespace = {}
    exec(compile(ast.fix_missing_locations(fn), str(source), "exec"), namespace)
    events = []
    owner = SimpleNamespace(
        trade_logger=SimpleNamespace(log_event=lambda **k: events.append(k))
    )
    logger = SimpleNamespace(warning=lambda *a: None)
    run = namespace["run"]
    params = {}
    assert run("live", executor(), signal(), {}, params, owner, logger, "test")
    assert params["native_gas_future_operations"] == 6
    for venue, mode in (("risex", "live"), ("binance", "live"), ("decibel", "paper")):
        params = {}
        assert run(mode, executor(venue), signal(), {}, params, owner, logger, "test")
        assert params == {}
    params = {}
    assert (
        run(
            "live",
            executor(),
            signal(),
            {"management": [block("grid_management", levels=512)]},
            params,
            owner,
            logger,
            "test",
        )
        is None
    )
    assert params == {} and events[-1]["event_type"] == "SIGNAL_REJECTED"
