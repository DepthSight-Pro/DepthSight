import assert from "node:assert/strict";
import { test } from "node:test";
import { toPortfolioBacktestRun } from "../src/lib/portfolioBacktest.ts";

const time = "2026-04-25T00:00:00Z";
const task = {
	task_id: "portfolio-task",
	status: "SUCCESS",
	submitted_at: time,
	request_params: { name: "Portfolio", start_date: time, end_date: time, initial_balance: 100 },
	results: {
		portfolio_kpis: { net_pnl_total: 2, sharpe_ratio_simplified: 1, max_drawdown_pct: 5, total_trades: 1 },
		equity_curve: [[time, 102]],
		sliced_analytics: {
			by_strategy: { Example: { pnl: 2, trades: 1, win_rate: 100 } },
			by_symbol: { BTCUSDT: { pnl: 2, trades: 1, win_rate: 100 } },
		},
		trade_log: [{
			contract_id: "example", strategy_name: "Example", symbol: "BTCUSDT", direction: "LONG",
			entry_time: time, exit_time: time, entry_price: 10, exit_price: 13, closed_quantity: 1,
			pnl_net_total_trade: 2, commission_entry: 0.25, commission_exit: 0.75, exit_reason: "TAKE_PROFIT",
		}],
	},
};

test("maps the shared task result to Portfolio details", () => {
	const run = toPortfolioBacktestRun(task);
	assert.equal(run.status, "COMPLETED");
	assert.equal(run.run_id, task.task_id);
	assert.equal(run.kpi_results_json.portfolio_max_drawdown, 0.05);
	assert.deepEqual(run.portfolio_equity_curve_json, [[Date.parse(time), 102]]);
	assert.equal(run.strategy_performance_breakdown[0].win_rate, 1);
	assert.equal(run.symbol_performance_breakdown[0].total_pnl, 2);
	assert.equal(run.trades[0].pnl, 2);
	assert.equal(run.trades[0].commission, 1);
});

test("keeps pending work and terminal errors readable before results are available", () => {
	const running = toPortfolioBacktestRun({ ...task, status: "PROGRESS", results: null });
	assert.equal(running.status, "RUNNING");
	assert.equal(running.trades, undefined);
	const cancelled = toPortfolioBacktestRun({ ...task, status: "REVOKED", results: null, error_message: "Cancelled" });
	assert.equal(cancelled.status, "FAILED");
	assert.equal(cancelled.error_message, "Cancelled");
});
