"""Native builder-fee eligibility never inherits the legacy estimated-rebate path."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation


def is_native_mining_exchange(value) -> bool:
    name = str(value or "").strip().lower().split("_", 1)[0]
    return name in {"risex", "decibel"}


NATIVE_REPORT_PREFIX = "native-perp:"
NATIVE_MAINNET_MINING_VENUES = frozenset({"risex", "decibel"})
MINING_PERP_TYPES = frozenset({"futures", "futures_usdc", "futures_usdtm", "perp"})


def native_mainnet_mining_venue(
    exchange_id, market_type, trade_mode, enabled_exchanges
):
    """An exact Mainnet perp allowlist entry is required; no alias fallback."""
    venue = str(exchange_id or "").strip().lower()
    allowed = {str(item).strip().lower() for item in enabled_exchanges or ()}
    if (
        venue in NATIVE_MAINNET_MINING_VENUES
        and venue in allowed
        and str(market_type or "").strip().lower() in MINING_PERP_TYPES
        and str(trade_mode or "").strip().upper() == "LIVE"
    ):
        return venue
    return None


async def native_paid_totals(session, receipt, report_ids):
    """Never let a receipt for one venue finance another venue's report."""
    from sqlalchemy import func, select

    rows = await session.execute(
        select(receipt.report_id, receipt.venue, func.sum(receipt.amount_usdt_equiv))
        .where(
            receipt.report_id.in_(report_ids),
            receipt.network == "mainnet",
            receipt.venue.in_(NATIVE_MAINNET_MINING_VENUES),
            receipt.amount_usdc > 0,
            receipt.amount_usdt_equiv > 0,
        )
        .group_by(receipt.report_id, receipt.venue)
    )
    return {(report_id, venue): amount for report_id, venue, amount in rows.all()}


def constrain_native_epoch_reports(
    reports, proven_totals, *, enabled, enabled_exchanges
):
    eligible = []
    for report in reports:
        if not is_native_mining_exchange(report.exchange_id):
            eligible.append(report)
            continue
        venue = native_mainnet_mining_venue(
            report.exchange_id, report.market_type, report.trade_mode, enabled_exchanges
        )
        if (
            not enabled
            or not venue
            or report.verification_status != "VERIFIED"
            or report.is_verified is not True
            or report.is_mining_eligible is not True
        ):
            continue
        try:
            proven = Decimal(str(proven_totals.get((report.id, venue), "0")))
        except (InvalidOperation, TypeError, ValueError):
            continue
        if not proven.is_finite() or not Decimal(0) < proven < Decimal(10**18):
            continue
        # The ecosystem's legacy settlement field is float/USDT; the separate
        # immutable source ledger retains exact on-chain USDC and the FX proof.
        report.estimated_rebate_usdt = float(proven)
        eligible.append(report)
    return eligible


def legacy_epoch_pending_filter(exchange_column):
    """Unproved native observations never stall an existing mining epoch."""
    from sqlalchemy import and_, func

    ident = func.lower(func.trim(func.coalesce(exchange_column, "")))
    # Use a literal prefix comparison, not LIKE where '_' is a wildcard.
    rules = []
    for native in ("risex", "decibel"):
        rules.extend(
            (ident != native, func.substr(ident, 1, len(native) + 1) != native + "_")
        )
    return and_(*rules)
