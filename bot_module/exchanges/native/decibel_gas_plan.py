"""Plan a bounded native Decibel gas reserve before an initial live entry.

This estimates a count of writes, not costs or guaranteed lifetime solvency.
Each later mutation must still refresh gas evidence and preserve protection
reserve. Repeated trailing/conditional updates and exchange partial fills
are not finitely predictable; for these reserve an initial update horizon.
"""

from decimal import Decimal, InvalidOperation

MAX_FUTURE_OPERATIONS = 512


def _count(value, name, *, minimum=0):
    try:
        if isinstance(value, bool):
            raise ValueError()
        number = Decimal(str(value))
        if not number.is_finite() or number != number.to_integral_value():
            raise ValueError()
        if not minimum <= number <= MAX_FUTURE_OPERATIONS:
            raise ValueError()
        return int(number)
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError(f"Decibel gas plan: invalid {name} count") from None


def future_operations(*, partial_targets, has_final_tp, config_data):
    # Controller can append a final TP to partials; reserve all candidates
    # rather than guessing which fraction will be filtered after entry fill.
    targets = len(partial_targets or ()) + int(bool(has_final_tp))
    if targets > MAX_FUTURE_OPERATIONS:
        raise ValueError("Decibel gas plan: too many TP targets")
    # Keep at least one TP and stop slot even if not currently configured:
    # conditional management can add/modify a protection later.
    protections = 1 + max(1, targets)
    # Initial placement and final cancel of each TP/SL; emergency reduce-only
    # close, plus possible cancel of the initial entry remainder.
    total = 2 * protections + 2
    # After each partial TP, reserve complete cancel+replace of protections.
    total += max(0, targets - 1) * 2 * protections

    def add(count):
        nonlocal total
        total += count
        if total > MAX_FUTURE_OPERATIONS:
            raise ValueError("Decibel gas plan exceeds 512 future operations")

    # Each safety/GRID/scale-in addition can require placement/cancel and
    # a complete protective rewrite (cancel+place per TP/SL).
    addition_cycle = 2 + 2 * protections
    if not isinstance(config_data, dict):
        raise ValueError("Decibel gas plan: malformed management configuration")
    roots = []
    # The controller and strategy support both names; account for either
    # when present, while not charging duplicate mirrored configurations.
    for name in ("management", "positionManagement"):
        root = config_data.get(name)
        if root is not None and root not in roots:
            roots.append(root)

    pending = list(roots)
    seen = 0
    while pending:
        node = pending.pop()
        seen += 1
        if seen > 4096:
            raise ValueError("Decibel gas plan: management configuration too large")
        if isinstance(node, list):
            pending.extend(node)
        elif isinstance(node, dict):
            kind = node.get("type")
            params = node.get("params", {})
            if kind in {"dca_management", "grid_management", "scale_in"}:
                if not isinstance(params, dict):
                    raise ValueError(
                        "Decibel gas plan: malformed management parameters"
                    )
                if kind == "dca_management":
                    count = _count(
                        params.get("max_safety_orders", 0), "DCA safety order"
                    )
                elif kind == "grid_management":
                    count = _count(params.get("levels", 10), "GRID level", minimum=2)
                else:
                    # Controller allows scale-in without a truthy max_entries.
                    # Preserve its semantics with one next-increase horizon;
                    # the gateway must refresh reserve before every increase.
                    maximum = params.get("max_entries")
                    count = max(
                        1, _count(0 if maximum is None else maximum, "scale-in entry")
                    )
                add(count * addition_cycle)
            elif kind in {
                "trailing_stop",
                "move_to_breakeven",
                "modify_stop_loss",
                "modify_take_profit",
            }:
                # A price-driven update can repeat; reserve one initial rewrite.
                add(2 * protections)
            pending.extend(v for v in node.values() if isinstance(v, (dict, list)))
    add(0)  # also enforce bound if no management blocks
    return total


def initial_live_decibel_plan(mode, executor, signal, config_data):
    """Only the actual native Decibel live adapter gets this extra parameter."""
    if mode != "live" or getattr(executor, "exchange_id", None) != "decibel":
        return None
    network = getattr(getattr(executor, "accounts", None), "network", None)
    if getattr(network, "venue", None) != "decibel" or (
        getattr(network, "name", None),
        getattr(network, "chain_id", None),
    ) not in {("testnet", 2), ("mainnet", 1)}:
        raise ValueError("Decibel gas plan: unverified live network")
    return future_operations(
        partial_targets=signal.partial_targets,
        has_final_tp=signal.take_profit is not None,
        config_data=config_data,
    )
