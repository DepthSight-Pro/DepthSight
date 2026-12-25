"""Unit tests for live execution & hedge telemetry helpers (market_context v2)."""

from api.schemas import TelemetryMarketContext
from bot_module.execution_telemetry import (
    build_telemetry_market_context,
    capture_entry_execution_snapshot,
    compute_latency_ms,
    compute_slippage_bps,
    compute_spread_bps,
)


def test_compute_spread_bps():
    assert compute_spread_bps(100.0, 100.1) == 9.995
    assert compute_spread_bps(100.0, 100.0) == 0.0
    assert compute_spread_bps(101.0, 100.0) is None
    assert compute_spread_bps(0.0, 100.0) is None
    assert compute_spread_bps(None, 100.0) is None


def test_compute_slippage_bps_signs():
    # LONG entry: fill above reference = adverse (+)
    assert compute_slippage_bps("LONG", 100.0, 100.05, is_exit=False) == 5.0
    assert compute_slippage_bps("LONG", 100.0, 99.95, is_exit=False) == -5.0
    # SHORT entry: fill below reference = adverse (+)
    assert compute_slippage_bps("SHORT", 100.0, 99.95, is_exit=False) == 5.0
    # LONG exit (sell): fill below reference = adverse (+)
    assert compute_slippage_bps("LONG", 100.0, 99.90, is_exit=True) == 10.0
    # SHORT exit (buy): fill above reference = adverse (+)
    assert compute_slippage_bps("SHORT", 100.0, 100.10, is_exit=True) == 10.0
    # Invalid inputs fail safely to None
    assert compute_slippage_bps("UNKNOWN", 100.0, 100.1) is None
    assert compute_slippage_bps("LONG", 0.0, 100.1) is None


def test_compute_latency_ms():
    assert compute_latency_ms(100.0, 100.25) == 250
    assert compute_latency_ms(100.5, 100.0) is None
    assert compute_latency_ms(None, 100.0) is None


def test_capture_entry_snapshot_and_directional_context():
    snap = capture_entry_execution_snapshot(
        pair_info={
            "bestBid": 99990.0,
            "bestAsk": 100010.0,
            "markPrice": 100005.0,
            "fundingRate": 0.00012,
        },
        signal_price=100000.0,
        order_type="MARKET",
        send_ts=1700000000.100,
        ack_ts=1700000000.280,
        response={"status": "FILLED", "avgPrice": "100020.0", "fills": [{}, {}]},
    )

    ctx = build_telemetry_market_context(
        session="new_york",
        natr=0.42,
        adx=27.5,
        volume_ratio=1.6,
        direction="LONG",
        entry_price=100020.0,
        exit_price=100500.0,
        trigger_price=100000.0,
        time_status_open=1700000000.530,
        entry_commission=0.5,
        total_commission=1.1,
        execution_events=[
            {"type": "ENTRY", "is_maker": False},
            {"type": "EXIT", "is_maker": True},
        ],
        signal_details={"execution_snapshot": snap, "exit_reference_price": 100510.0},
        strategy_cfg={"timeframe": "5m"},
        close_reason="TP",
    )

    assert ctx["schema_version"] == 2
    assert ctx["mode"] == "directional"
    assert ctx["session"] == "new_york"
    assert ctx["natr"] == 0.42
    assert ctx["adx"] == 27.5
    assert ctx["volume_ratio"] == 1.6
    assert "hedge" not in ctx

    ex = ctx["execution"]
    assert ex["quoted_mid"] == 100000.0
    assert ex["spread_entry_bps"] == 2.0
    assert ex["entry_slippage_bps"] == 2.0
    assert ex["exit_slippage_bps"] == 0.9949
    assert ex["latency_send_to_ack_ms"] == 180
    assert ex["latency_ack_to_fill_ms"] == 250
    assert ex["fills_count"] == 3
    assert ex["maker_ratio"] == 0.5
    assert ex["funding_rate_entry"] == 0.00012
    assert ex["entry_commission_usd"] == 0.5
    assert ex["total_commission_usd"] == 1.1
    assert ex["order_type_entry"] == "MARKET"
    assert ex["close_reason"] == "TP"

    parsed = TelemetryMarketContext.model_validate(ctx)
    assert parsed.model_dump()["execution"]["entry_slippage_bps"] == 2.0


def test_build_context_for_hedge_trade():
    ctx = build_telemetry_market_context(
        session="london",
        natr=0.3,
        adx=15.0,
        volume_ratio=1.1,
        direction="SHORT",
        entry_price=99990.0,
        exit_price=99900.0,
        trigger_price=100000.0,
        signal_details={
            "hedge": {
                "hedge_pair_id": "pair-123",
                "counterparty_venue": "decibel",
                "basis_entry_bps": 4.2,
                "match_state": "MATCHED",
            }
        },
        strategy_cfg={
            "config": {
                "hedge": {
                    "enabled": True,
                    "role": "primary",
                    "exit_policy": "SPREAD_CONVERGENCE_EXIT",
                    "spread_exit_threshold_pct": 0.15,
                }
            }
        },
    )

    assert ctx["schema_version"] == 2
    assert ctx["mode"] == "hedge"
    assert ctx["execution"]["entry_slippage_bps"] == 1.0
    assert ctx["hedge"]["hedge_pair_id"] == "pair-123"
    assert ctx["hedge"]["counterparty_venue"] == "decibel"
    assert ctx["hedge"]["role"] == "primary"
    assert ctx["hedge"]["exit_policy"] == "SPREAD_CONVERGENCE_EXIT"
    assert ctx["hedge"]["basis_entry_bps"] == 4.2
    assert ctx["hedge"]["match_state"] == "MATCHED"

    parsed = TelemetryMarketContext.model_validate(ctx)
    assert parsed.model_dump()["mode"] == "hedge"
