"""Trade output shared by the existing engines and Hub-side persistence."""

from typing import Any, Protocol


class BacktestTradeOutput(Protocol):
    async def __call__(
        self, trade: dict[str, Any], fills: list[dict[str, Any]], /
    ) -> None: ...


async def emit_vector_trades(output: BacktestTradeOutput, trades):
    for record in trades:
        trade = record.copy()
        fills = trade.pop("executions")
        trade.update(l2_entry_slippage_usd=0.0, l2_exit_slippage_usd=0.0)
        await output(trade, fills)


async def insert_backtest_trade(session, run_id, trade, fills):
    from api import models

    record = models.BacktestTrade(backtest_run_id=run_id, **trade)
    session.add(record)
    await session.flush()
    for fill in fills:
        session.add(
            models.BacktestTradeExecution(
                trade_id=record.id,
                timestamp=fill["timestamp"],
                price=fill["price"],
                quantity=fill["quantity"],
                type=fill["type"],
            )
        )
    return record
