"""Pure helpers for live execution and hedge telemetry (market_context v2).

No I/O, no DB changes, and never raises on missing/malformed exchange fields.
All existing top-level keys (session, natr, adx, volume_ratio) are preserved
for backward compatibility with existing HubTelemetryReport consumers.
"""

from __future__ import annotations

from typing import Any, Dict, Mapping, Optional

SCHEMA_VERSION = 2


def _pos_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if parsed <= 0.0 or parsed != parsed or parsed in (float("inf"), float("-inf")):
        return None
    return parsed


def _finite_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if parsed != parsed or parsed in (float("inf"), float("-inf")):
        return None
    return parsed


def compute_spread_bps(best_bid: Any, best_ask: Any) -> Optional[float]:
    bid = _pos_float(best_bid)
    ask = _pos_float(best_ask)
    if bid is None or ask is None or ask < bid:
        return None
    mid = (bid + ask) / 2.0
    if mid <= 0.0:
        return None
    return round(((ask - bid) / mid) * 10_000.0, 4)


def compute_slippage_bps(
    direction: Optional[str],
    reference_price: Any,
    fill_price: Any,
    *,
    is_exit: bool = False,
) -> Optional[float]:
    """Return signed slippage in bps; positive means worse execution than reference."""
    ref = _pos_float(reference_price)
    fill = _pos_float(fill_price)
    if ref is None or fill is None or not direction:
        return None
    norm_dir = str(direction).strip().upper()
    if norm_dir not in ("LONG", "SHORT"):
        return None
    is_buy = (norm_dir == "LONG" and not is_exit) or (norm_dir == "SHORT" and is_exit)
    signed = (fill - ref) / ref if is_buy else (ref - fill) / ref
    return round(signed * 10_000.0, 4)


def compute_latency_ms(start_ts: Any, end_ts: Any) -> Optional[int]:
    start = _finite_float(start_ts)
    end = _finite_float(end_ts)
    if start is None or end is None:
        return None
    delta_ms = int(round((end - start) * 1000.0))
    if delta_ms < 0 or delta_ms > 86_400_000:
        return None
    return delta_ms


def extract_quote_snapshot(pair_info: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    if not isinstance(pair_info, Mapping):
        return {}
    best_bid = _pos_float(
        pair_info.get("bestBid")
        or pair_info.get("best_bid")
        or pair_info.get("bidPrice")
        or pair_info.get("bid")
    )
    best_ask = _pos_float(
        pair_info.get("bestAsk")
        or pair_info.get("best_ask")
        or pair_info.get("askPrice")
        or pair_info.get("ask")
    )
    mark_price = _pos_float(
        pair_info.get("markPrice")
        or pair_info.get("mark_price")
        or pair_info.get("lastPrice")
        or pair_info.get("price")
    )
    out: Dict[str, Any] = {}
    if best_bid is not None:
        out["quoted_best_bid"] = best_bid
    if best_ask is not None:
        out["quoted_best_ask"] = best_ask
    if best_bid is not None and best_ask is not None and best_ask >= best_bid:
        out["quoted_mid"] = round((best_bid + best_ask) / 2.0, 10)
        spread = compute_spread_bps(best_bid, best_ask)
        if spread is not None:
            out["spread_entry_bps"] = spread
    if mark_price is not None:
        out["mark_price_entry"] = mark_price
    return out


def extract_funding_snapshot(pair_info: Optional[Mapping[str, Any]]) -> Optional[float]:
    if not isinstance(pair_info, Mapping):
        return None
    for key in ("fundingRate", "funding_rate", "lastFundingRate"):
        val = _finite_float(pair_info.get(key))
        if val is not None:
            return round(val, 8)
    return None


def capture_entry_execution_snapshot(
    *,
    pair_info: Optional[Mapping[str, Any]],
    signal_price: Any,
    order_type: Optional[str],
    send_ts: Optional[float],
    ack_ts: Optional[float],
    response: Optional[Mapping[str, Any]],
) -> Dict[str, Any]:
    """Build compact entry execution metadata stored inside position.signal_details."""
    snap: Dict[str, Any] = extract_quote_snapshot(pair_info)

    sig_p = _pos_float(signal_price)
    if sig_p is not None:
        snap["signal_price"] = sig_p
    if order_type:
        snap["order_type_entry"] = str(order_type).strip().upper()
    if send_ts is not None:
        snap["send_ts"] = round(float(send_ts), 3)
    if ack_ts is not None:
        snap["ack_ts"] = round(float(ack_ts), 3)
    send_to_ack = compute_latency_ms(send_ts, ack_ts)
    if send_to_ack is not None:
        snap["latency_send_to_ack_ms"] = send_to_ack

    funding = extract_funding_snapshot(pair_info)
    if funding is not None:
        snap["funding_rate_entry"] = funding

    if isinstance(response, Mapping):
        fills = response.get("fills")
        if isinstance(fills, list) and fills:
            snap["entry_fills_count"] = len(fills)
        resp_status = response.get("status")
        if resp_status:
            snap["entry_ack_status"] = str(resp_status).strip().upper()
        for key in ("executionAverage", "avgPrice", "price"):
            fill_p = _pos_float(response.get(key))
            if fill_p is not None:
                snap["entry_ack_price"] = fill_p
                break

    return snap


def build_hedge_context(
    strategy_cfg: Optional[Mapping[str, Any]],
    signal_details: Optional[Mapping[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Extract normalized hedge metadata if this trade belongs to a hedge group."""
    hedge_cfg = None
    if isinstance(strategy_cfg, Mapping):
        root = (
            strategy_cfg["config"]
            if isinstance(strategy_cfg.get("config"), Mapping)
            else strategy_cfg
        )
        candidate = root.get("hedge") or root.get("hedge_config")
        if isinstance(candidate, Mapping) and candidate.get("enabled", True):
            hedge_cfg = candidate

    details_hedge = None
    if isinstance(signal_details, Mapping):
        candidate = signal_details.get("hedge")
        if isinstance(candidate, Mapping):
            details_hedge = candidate
        elif signal_details.get("hedge_mirrored") or signal_details.get("is_hedge"):
            details_hedge = {"mirrored": bool(signal_details.get("hedge_mirrored"))}

    if hedge_cfg is None and details_hedge is None:
        return None

    ctx: Dict[str, Any] = {}
    for src in (hedge_cfg or {}, details_hedge or {}):
        for key in (
            "group_id",
            "hedge_pair_id",
            "role",
            "exit_policy",
            "size_mode",
            "partner_exchange",
            "counterparty_venue",
            "spread_exit_threshold_pct",
            "spread_convergence_ratio_pct",
            "entry_spread_bps",
            "exit_spread_bps",
            "basis_entry_bps",
            "basis_exit_bps",
            "match_state",
            "unwind_cost_bps",
            "all_in_cost_bps",
        ):
            val = src.get(key)
            if val is not None and val != "":
                ctx[key] = val
    return ctx or {"enabled": True}


def build_telemetry_market_context(
    *,
    session: Optional[str],
    natr: Any,
    adx: Any,
    volume_ratio: Any,
    direction: Optional[str],
    entry_price: Any,
    exit_price: Any,
    trigger_price: Any = None,
    time_status_open: Any = None,
    entry_commission: Any = None,
    total_commission: Any = None,
    execution_events: Optional[list] = None,
    signal_details: Optional[Mapping[str, Any]] = None,
    strategy_cfg: Optional[Mapping[str, Any]] = None,
    close_reason: Optional[str] = None,
) -> Dict[str, Any]:
    """Build backward-compatible HubTelemetryReport.market_context (schema v2)."""
    base: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "session": session,
        "natr": natr,
        "adx": adx,
        "volume_ratio": volume_ratio,
    }

    details = signal_details if isinstance(signal_details, Mapping) else {}
    snap = details.get("execution_snapshot")
    snap_dict = dict(snap) if isinstance(snap, Mapping) else {}

    execution: Dict[str, Any] = {}
    for key in (
        "signal_price",
        "quoted_best_bid",
        "quoted_best_ask",
        "quoted_mid",
        "mark_price_entry",
        "spread_entry_bps",
        "order_type_entry",
        "entry_ack_status",
        "latency_send_to_ack_ms",
        "funding_rate_entry",
    ):
        if snap_dict.get(key) is not None:
            execution[key] = snap_dict[key]

    ref_entry = (
        snap_dict.get("quoted_mid")
        or snap_dict.get("signal_price")
        or _pos_float(trigger_price)
        or _pos_float(details.get("entry_price"))
    )
    if "signal_price" not in execution:
        sig_fallback = _pos_float(trigger_price) or _pos_float(
            details.get("entry_price")
        )
        if sig_fallback is not None:
            execution["signal_price"] = sig_fallback

    entry_slippage = compute_slippage_bps(
        direction, ref_entry, entry_price, is_exit=False
    )
    if entry_slippage is not None:
        execution["entry_slippage_bps"] = entry_slippage

    ack_to_fill = compute_latency_ms(snap_dict.get("ack_ts"), time_status_open)
    if ack_to_fill is not None:
        execution["latency_ack_to_fill_ms"] = ack_to_fill

    # Count execution fills and maker share if events carry maker flags.
    entry_fills = snap_dict.get("entry_fills_count") or 0
    exit_fills = 0
    maker_flags = []
    if isinstance(execution_events, list):
        ev_entry = 0
        for ev in execution_events:
            if not isinstance(ev, Mapping):
                continue
            ev_type = str(ev.get("type") or "").upper()
            if ev_type == "ENTRY":
                ev_entry += 1
            elif ev_type in ("EXIT", "CLOSE", "TP", "SL"):
                exit_fills += 1
            if isinstance(ev.get("is_maker"), bool):
                maker_flags.append(ev["is_maker"])
            elif isinstance(ev.get("maker"), bool):
                maker_flags.append(ev["maker"])
        if ev_entry > entry_fills:
            entry_fills = ev_entry

    total_fills = int(entry_fills) + int(exit_fills)
    if total_fills > 0:
        execution["fills_count"] = total_fills
    if maker_flags:
        execution["maker_ratio"] = round(
            sum(1 for f in maker_flags if f) / len(maker_flags), 4
        )

    # Exit slippage vs explicit SL/TP/signal exit target when present.
    exit_ref = _pos_float(details.get("exit_reference_price"))
    if exit_ref is not None:
        exit_slip = compute_slippage_bps(direction, exit_ref, exit_price, is_exit=True)
        if exit_slip is not None:
            execution["exit_slippage_bps"] = exit_slip

    e_comm = _finite_float(entry_commission)
    t_comm = _finite_float(total_commission)
    if e_comm is not None and e_comm > 0:
        execution["entry_commission_usd"] = round(e_comm, 6)
    if t_comm is not None and t_comm > 0:
        execution["total_commission_usd"] = round(t_comm, 6)

    if close_reason:
        execution["close_reason"] = str(close_reason)[:64]

    if execution:
        base["execution"] = execution

    hedge_ctx = build_hedge_context(strategy_cfg, details)
    if hedge_ctx is not None:
        base["mode"] = "hedge"
        base["hedge"] = hedge_ctx
    else:
        base["mode"] = "directional"

    return base
