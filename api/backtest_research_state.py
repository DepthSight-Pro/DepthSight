"""Hub-side side effects shared by both backtest execution modes."""

import logging

from sqlalchemy import select

from api import crud, models, schemas
from api.gamification import grant_achievement
from bot_module.backtest_execution import (
    STATS_EXCLUDED_EXIT_REASONS,
    _normalize_exit_reason,
)
from api.analytics_parsers import DecisionTraceParser, StrategyConfigParser

logger = logging.getLogger(__name__)


async def award_backtest_achievements(
    session, user_id, results, start_dt, end_dt, *, grant=grant_achievement
):
    if results and isinstance(results, dict):
        kpis = results.get("kpis", results)
        if kpis:
            trades_count = kpis.get("trades", 0)

            # Grant achievements based on KPIs
            if kpis.get("sharpe_ratio", 0) > 2.0:
                await grant(session, user_id, "alpha_hunter")

            if kpis.get("sharpe_ratio", 0) < -2.0:
                await grant(session, user_id, "underminer")

            if trades_count >= 20 and kpis.get("win_rate", 0) > 0.8:
                await grant(session, user_id, "sniper")

            max_drawdown_pct = kpis.get(
                "max_drawdown_pct", kpis.get("max_drawdown", 100)
            )
            if trades_count >= 50 and max_drawdown_pct < 0.05:
                await grant(session, user_id, "hard_nut")

            if kpis.get("profit_factor", 0) > 3.0:
                await grant(session, user_id, "money_printer")

            if trades_count >= 10 and kpis.get("win_rate", 0) == 1.0:
                await grant(session, user_id, "flawless_victory")

            if kpis.get("max_consecutive_wins", 0) >= 10:
                await grant(session, user_id, "winning_streak")

        # Grant marathon_runner achievement
        if (end_dt - start_dt).days > 365:
            await grant(session, user_id, "marathon_runner")

        # Phoenix achievement logic
        equity_curve = results.get("equity_curve", [])
        if len(equity_curve) > 1:
            max_equity = equity_curve[0][1]
            in_drawdown = False

            for _, equity in equity_curve:
                if equity > max_equity:
                    if in_drawdown:
                        # We have recovered from a drawdown and made a new high
                        await grant(session, user_id, "phoenix")
                        break  # Grant only once per backtest
                    max_equity = equity
                    in_drawdown = False

                drawdown_pct = (max_equity - equity) / max_equity
                if drawdown_pct > 0.10 and not in_drawdown:
                    in_drawdown = True


async def persist_backtest_analytics(session, backtest_run, user_id):
    run_id = backtest_run.id
    strategy_config = None
    strategy_config_id = None
    config_data_for_parser = {}

    if backtest_run.strategy_name:
        result = await session.execute(
            select(models.StrategyConfig).filter_by(
                name=backtest_run.strategy_name, user_id=user_id
            )
        )
        strategy_config = result.scalars().first()

    if strategy_config:
        strategy_config_id = strategy_config.id
        config_data_for_parser = strategy_config.config_data or {}
    else:
        logger.warning(
            f"Could not find a matching StrategyConfig named '{backtest_run.strategy_name}' for user {user_id}. Analytics for filters/management blocks may be incomplete."
        )
        config_data_for_parser = backtest_run.parameters_json or {}

    config_parser = StrategyConfigParser(config_data_for_parser)
    used_filters = config_parser.get_used_filters()
    used_management_blocks = config_parser.get_used_management_blocks()

    for trade in backtest_run.trades:
        if not trade.direction:
            logger.warning(
                f"Skipping analytics for trade {trade.id} in run {run_id} because direction is missing."
            )
            continue
        if _normalize_exit_reason(trade.exit_reason) in STATS_EXCLUDED_EXIT_REASONS:
            continue

        trace_parser = DecisionTraceParser(trade.decision_trace_json or {})
        used_foundations = trace_parser.get_used_foundations()
        pnl = trade.pnl or 0
        win_rate_contribution = 1 if pnl > 0 else -1 if pnl < 0 else 0
        profit_factor_gross_profit = pnl if pnl > 0 else 0
        profit_factor_gross_loss = abs(pnl) if pnl < 0 else 0

        analytics_data = schemas.TradeAnalyticsCreate(
            user_id=user_id,
            source_type="backtest",
            source_trade_id=str(trade.id),
            strategy_config_id=strategy_config_id,
            symbol=backtest_run.symbol,
            direction=trade.direction,
            timestamp_close=trade.timestamp_exit,
            pnl_usd=pnl,
            win_rate_contribution=win_rate_contribution,
            profit_factor_gross_profit=profit_factor_gross_profit,
            profit_factor_gross_loss=profit_factor_gross_loss,
            used_foundations=used_foundations,
            used_filters=used_filters,
            used_management_blocks=used_management_blocks,
        )
        await crud.create_trade_analytics(session, analytics_data)


async def notify_research_run(user_id, run_id, symbol, strategy, discovered):
    """Send existing backtest notifications after the import transaction commits."""
    import asyncio
    import json
    from contextlib import AsyncExitStack
    from api.database import AsyncSessionLocal
    from api.push_sender import send_push_notification
    from api.redis_client import get_redis_client

    try:
        async with AsyncExitStack() as stack:
            db = await stack.enter_async_context(AsyncSessionLocal())
            user = await crud.get_user_by_id(db, user_id)
            if user and user.push_subscription:
                await asyncio.to_thread(
                    send_push_notification,
                    subscription_info=user.push_subscription,
                    title="Backtest completed!",
                    body=f"Your backtest for {symbol} ({strategy}) has completed successfully.",
                    tag=f"backtest-completed-{run_id}",
                )
            if discovered:
                redis = await get_redis_client()
                stack.push_async_callback(redis.aclose)
                for gene_id, source_type in discovered:
                    if gene := await db.get(models.Gene, gene_id):
                        await redis.publish(
                            f"user:{user_id}:notifications",
                            json.dumps(
                                {
                                    "type": "gene_discovered",
                                    "gene": {
                                        "id": gene.id,
                                        "name": gene.name,
                                        "components": gene.components,
                                        "rarity": gene.rarity,
                                        "source_type": source_type,
                                    },
                                }
                            ),
                        )
    except Exception:
        logger.warning(
            "Unable to publish backtest notifications for %s", run_id, exc_info=True
        )
