import type { PortfolioBacktestRunDetailsData, ProgressInfoData } from "@/types/api";

interface Slice {
	pnl: number;
	trades: number;
	win_rate?: number | null;
}

export interface PortfolioBacktestTask {
	task_id: string;
	status: string;
	submitted_at: string;
	completed_at?: string;
	error_message?: string;
	request_params: {
		name?: string;
		start_date: string;
		end_date: string;
		initial_balance: number;
	};
	progress_info?: ProgressInfoData;
	results?: {
		portfolio_kpis: {
			net_pnl_total: number;
			sharpe_ratio_simplified: number;
			max_drawdown_pct: number;
			total_trades: number;
		};
		equity_curve: [string, number][];
		sliced_analytics: { by_strategy: Record<string, Slice>; by_symbol: Record<string, Slice> };
		trade_log: {
			contract_id: string;
			strategy_name: string;
			symbol: string;
			direction: "LONG" | "SHORT";
			entry_time: string;
			exit_time: string;
			entry_price: number;
			exit_price: number;
			closed_quantity: number;
			pnl_net_total_trade: number;
			commission_entry: number;
			commission_exit: number;
			exit_reason: string;
		}[];
	};
}

export function portfolioBacktestStatus(status: string): PortfolioBacktestRunDetailsData["status"] {
	switch (status.toUpperCase()) {
		case "SUCCESS":
		case "COMPLETED":
			return "COMPLETED";
		case "FAILURE":
		case "FAILED":
		case "REVOKED":
			return "FAILED";
		case "PROGRESS":
		case "STARTED":
		case "RUNNING":
			return "RUNNING";
		default:
			return "PENDING";
	}
}

export function toPortfolioBacktestRun(task: PortfolioBacktestTask): PortfolioBacktestRunDetailsData {
	const { name, start_date, end_date, initial_balance } = task.request_params;
	const details: PortfolioBacktestRunDetailsData = {
		run_id: task.task_id,
		name: name || task.task_id,
		status: portfolioBacktestStatus(task.status),
		created_at: task.submitted_at,
		completed_at: task.completed_at,
		error_message: task.error_message,
		progress_info: task.progress_info,
		start_date,
		end_date,
		initial_balance,
	};
	const result = task.results;
	if (!result?.portfolio_kpis) return details;

	const kpis = result.portfolio_kpis;
	return {
		...details,
		kpi_results_json: {
			total_portfolio_pnl: kpis.net_pnl_total,
			portfolio_sharpe_ratio: kpis.sharpe_ratio_simplified,
			portfolio_max_drawdown: kpis.max_drawdown_pct / 100,
			total_trades: kpis.total_trades,
		},
		portfolio_equity_curve_json: result.equity_curve.map(([time, balance]) => [Date.parse(time), balance]),
		strategy_performance_breakdown: Object.entries(result.sliced_analytics.by_strategy).map(([name, slice]) => ({
			strategy_id: name,
			strategy_name: name,
			total_pnl: slice.pnl,
			total_trades: slice.trades,
			win_rate: (slice.win_rate ?? 0) / 100,
		})),
		symbol_performance_breakdown: Object.entries(result.sliced_analytics.by_symbol).map(([symbol, slice]) => ({
			symbol,
			total_pnl: slice.pnl,
			total_trades: slice.trades,
			win_rate: (slice.win_rate ?? 0) / 100,
		})),
		trades: result.trade_log.map((trade, index) => ({
			id: index + 1,
			strategy_id: trade.contract_id,
			strategy_name: trade.strategy_name,
			symbol: trade.symbol,
			direction: trade.direction,
			timestamp_entry: trade.entry_time,
			timestamp_exit: trade.exit_time,
			entry_price: trade.entry_price,
			exit_price: trade.exit_price,
			quantity: trade.closed_quantity,
			pnl: trade.pnl_net_total_trade,
			commission: trade.commission_entry + trade.commission_exit,
			exit_reason: trade.exit_reason,
			decision_trace_json: null,
		})),
	};
}
