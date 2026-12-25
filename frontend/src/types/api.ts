// src/types/api.ts

// --- Common types ---
export interface ApiResponse<T = unknown> {
	data: T;
	error?: string;
	detail?: string;
}

// --- System types ---
export interface SystemComponent {
	name: string;
	status: string;
	message?: string;
}

export interface SystemStatusData {
	status: string;
	version: string;
	timestamp_utc: string;
	components: SystemComponent[];
	isCentralHub?: boolean;
}

export interface PortfolioData {
	balance: number;
	today_pnl: number;
	is_trading_allowed: boolean;
	consecutive_losses: number;
	timestamp_utc: string;
	market_type?: MarketScope;
	marketType?: MarketScope;
	total_available?: number;
	totalAvailable?: number;
	total_unrealized_pnl?: number;
	totalUnrealizedPnl?: number;
	total_margin_used?: number;
	totalMarginUsed?: number;
	market_breakdown?: MarketBalanceSummary[];
	marketBreakdown?: MarketBalanceSummary[];
}

export type MarketScope = "all" | "futures_usdtm" | "spot";

// --- Types for entities ---
export interface StrategyTemplate {
	name: string;
	description: string;
	default_params: Record<string, unknown>;
}

export interface StrategyData {
	id: string;
	config_id?: string;
	name: string;
	strategy_name: string;
	symbol: string;
	market_type: string;
	status: string;
	pnl: number;
	unrealized_pnl?: number | null;
	realized_pnl?: number | null;
	open_positions: number;
	started_at: string;
	params: Record<string, unknown>;
	mode: "live" | "paper";
	api_key_id?: number | null;
	exchange?: string | null;
	symbol_selection_mode?: "STATIC" | "DYNAMIC";
	symbols?: string[];
	// --- Dashboard/runtime fields returned by the /strategies endpoint ---
	win_rate?: number | null;
	total_pnl?: number | null;
	trades_count?: number;
	total_trades?: number;
	timeframe?: string;
	exchange_id?: string | null;
	apiKeyId?: number;
	// --- Hedge (mirror) attribution for per-leg cards ---
	hedge_group_id?: string | null;
	hedge_leg?: "A" | "B" | string | null;
	hedge_exit_policy?: string | null;
}

// We import types from the editor to ensure their full consistency
import type {
	ActionBlock,
	ConditionBlock,
	ManagementBlock,
	TriggerState,
} from "@/components/strategy-editor/types";

// Overriding important types here for file completeness
export interface StrategyConfigData {
	enabled?: boolean;
	strategy_name: string;
	symbol: string;
	/** Legacy multi-symbol field still returned by the backend for some
	 * configs and read by the Strategies list / launch modal. */
	symbols?: string[];
	signal_source?: "internal" | "tradingview_webhook";
	marketType: "FUTURES" | "SPOT";
	min_foundation_weight_threshold?: number;
	foundation_weights?: Record<string, number> | null;
	filters: ConditionBlock;
	entryTrigger: TriggerState;
	entryConditions: ConditionBlock;
	initialization: ActionBlock;
	positionManagement: ManagementBlock[];
	unsupported_features?: string[];
	oracle_regime?: number | null;
	oracle_confidence?: number;
	use_ml_confirmation?: boolean;
	breakeven_on_regime_change?: boolean;

	// Dynamic Symbol Selection Settings
	natr_settings?: Record<string, unknown> | null;
	oracle_settings?: Record<string, unknown> | null;
	max_concurrent_symbols?: number | null;
}

// Returning and correctly defining StrategyConfig
export interface StrategyConfig {
	id: string;
	name: string;
	description?: string;
	user_id: number;
	config_data: StrategyConfigData;
	symbol_selection_mode: "DYNAMIC" | "STATIC";
	symbols?: string[];
	use_ml_confirmation: boolean;
	created_at: string;
	updated_at: string;
}

// --- NEW TYPE: CombinedStrategy for UI combining Config and Runtime Data ---
export type CombinedStrategy = StrategyConfig &
	Partial<Omit<StrategyData, "id" | "name">>;

export interface TradeData {
	id: number;
	trade_uuid: string;
	timestamp_signal?: number;
	timestamp_entry?: number; // When position was actually opened
	timestamp_close: number;
	symbol: string;
	strategy?: string;
	strategy_config_id?: string;
	api_key_id?: number | null; // Owning API key (subaccount) — for exchange/market scoping
	market_type?: string | null; // "futures_usdtm" | "spot" when provided by backend
	direction: "LONG" | "SHORT";
	entry_price?: number; // Can be null for incomplete records
	exit_price?: number; // Can be null for incomplete records
	pnl?: number;
	commission?: number;
	exit_reason?: string;
	quantity?: number;
	executions?: TradeExecution[];
	trade_mode: "LIVE" | "PAPER";
	tick_size?: number;

	// New fields for grouping partial exits by positions
	position_entry_id?: string; // Entry ID for grouping (e.g.: "x-entry-4286085483cf46")
	exit_type?:
		| "ENTRY"
		| "PARTIAL_TAKE_PROFIT"
		| "FINAL_TAKE_PROFIT"
		| "PARTIAL_STOP_LOSS"
		| "FINAL_STOP_LOSS"
		| "EXIT"
		| "MANUAL";
	is_final_exit?: boolean; // true if this is the last exit from the position

	// Maximum floating profit and loss during the trade (for analytics)
	max_floating_profit?: number; // MFP - Maximum floating profit in USD
	max_floating_loss?: number; // MFL - Maximum floating loss in USD

	// Decision trace for foundation analysis (works for visual and genetic strategies)
	signal_details_json?: Record<string, unknown>;
	exchange?: string;
}
/**
 * Describes data for direct strategy launch.
 * Can be used for test runs or ML strategies.
 */
export interface StrategyRunRequest {
	strategy_name: string;
	symbol: string;
	market_type: string;
	params: Record<string, unknown>;
	mode: "live" | "paper";
}

export interface StrategyConfigCreatePayload {
	name: string;
	description?: string | null;
	config_data: StrategyConfigData;
	symbol_selection_mode: "DYNAMIC" | "STATIC";
	symbols?: string[];
	use_ml_confirmation: boolean;
	foundation_weights: Record<string, number> | null;
	oracle_regime?: number | null;
	oracle_confidence?: number;
}

// --- Other types that you already had ---
export interface TradingViewWebhookInfo {
	url: string;
	user_secret_token_masked: string;
	sample_payload: Record<string, unknown>;
	requires_strategy_id: boolean;
	strategy_id?: string | null;
	symbol?: string | null;
}

export interface TradingViewWebhookStatus {
	config_id: string;
	status: string;
	updated_at: string;
	message?: string | null;
	source?: string | null;
	action?: string | null;
	symbol?: string | null;
	event_id?: string | null;
	api_key_id?: number | null;
	trace?: Record<string, unknown> | null;
}

export interface TradingViewTestSignalRequest {
	config_id: string;
	action: "buy" | "sell";
	api_key_id?: number | null;
}

export interface PositionData {
	id: string;
	symbol: string;
	strategy: string;
	direction: "LONG" | "SHORT";
	size: number;
	entry_price: number;
	mark_price: number;
	pnl: number;
	pnl_percent: number;
	entry_time: string;
	stop_loss?: number;
	take_profit?: number;
	market_type?: "futures_usdtm" | "spot";
	marketType?: "futures_usdtm" | "spot";
	signal_details_json?: Record<string, unknown>; // Decision trace for foundation analytics
	api_key_id?: number;
	exchange?: string | null;
	mode?: "live" | "paper" | string;
	/** Source strategy config id — the only unambiguous link between a
	 * position and its strategy card (strategy names are class names shared
	 * by many VisualBuilder strategies). */
	config_id?: string | null;
	executions?: TradeExecution[];
	partial_tp_orders?: Array<{
		target_price: number;
		orig_fraction: number;
		quantity: number;
		order_id?: string | number | null;
		client_order_id?: string | null;
		status: string;
		fill_price?: number | null;
		commission?: number | null;
	}>;
	dca_orders?: Array<{
		target_price: number;
		quantity: number;
		order_id?: string | number | null;
		client_order_id?: string | null;
		status: string;
		fill_price?: number | null;
	}>;
}

// --- Types for tasks (backtest/optimization) ---
export interface BacktestRequest {
	name?: string;
	strategy_name: string;
	symbol: string;
	start_date: string;
	end_date: string;
	market_type: "spot" | "futures";
	params?: {
		config?: StrategyConfigData;
		[key: string]: unknown;
	};
	min_foundation_weight_threshold?: number | null;
	foundation_weights?: Record<string, number> | null;
}

export interface StorageKlineInfo {
	start_date: string;
	end_date: string;
	size_mb?: number;
	is_enriched?: boolean;
}

export interface HistoricalRangeItem {
	symbol: string;
	timeframes: string[];
	klines_1m?: StorageKlineInfo | null;
	has_aggtrades?: boolean;
	has_klines_1s?: boolean;
	has_oi?: boolean;
	has_depth?: boolean;
}

export interface OptimizationRequest {
	strategy_name: string;
	symbol: string;
	start_date: string;
	end_date: string;
	optuna_config: Record<string, unknown>;
	market_type: "spot" | "futures";
}

// 1. New type for a single execution (fill)
export interface TradeExecution {
	timestamp: string;
	price: number;
	quantity: number;
	type: "ENTRY" | "EXIT";
}

// --- UPDATE BacktestTrade ---
export interface BacktestTrade {
	id: number;
	direction: "LONG" | "SHORT";
	timestamp_entry: string;
	timestamp_exit: string;
	entry_price: number;
	exit_price: number;
	quantity: number;
	pnl: number;
	commission: number;
	exit_reason: string;
	decision_trace_json: Record<string, unknown> | null;
	executions?: TradeExecution[];
	tick_size?: number;
}

// --- Final KPIs (replaces the old BacktestResultsData) ---
export interface BacktestKpiResults {
	total_pnl: number;
	sharpe_ratio: number;
	win_rate: number;
	max_drawdown: number;
	trades: number;
	total_commission?: number;
}

// --- Updating the task type to match the BacktestRun model ---
export interface BacktestRunListItemData {
	id: string; // run_id
	task_id: string;
	strategy_name: string;
	symbol: string;
	status: "PENDING" | "RUNNING" | "COMPLETED" | "FAILED";
	created_at: string;
	completed_at?: string;
	pnl?: number;
	win_rate?: number;
}

export interface BacktestRunDetailsData {
	id: string;
	task_id: string;
	strategy_name: string;
	symbol: string;
	/** Optional display fields returned by some backend versions. */
	name?: string;
	timeframe?: string;
	status: "PENDING" | "RUNNING" | "COMPLETED" | "FAILED";
	created_at: string;
	completed_at?: string;
	start_date: string;
	end_date: string;
	parameters_json: {
		config?: StrategyConfigData;
		[key: string]: unknown;
	};
	kpi_results_json?: BacktestKpiResults;
	equity_curve_json?: [number, number][];
	analytics_report_json?: Record<string, unknown>;
	trades: BacktestTrade[];
	progress_info?: ProgressInfoData;
	error_message?: string;
	tick_size?: number;
}

// --- Share Backtest Types ---
export interface ShareBacktestPayload {
	runId: string;
	isStrategyNamePublic: boolean;
	areParametersPublic: boolean;
	publishToLeaderboard: boolean;
}

export interface ShareBacktestResponse {
	shareUrl: string;
	publicSlug: string;
}

export interface SharedBacktestData {
	strategyName: string;
	symbol: string;
	period: {
		start: string;
		end: string;
	};
	kpis: BacktestKpiResults;
	equityCurve: [number, number][];
	parameters?: Record<string, unknown>;
	strategyConfig?: StrategyConfigData;
}

export interface ShareTradePayload {
	tradeId: number;
	pnlDisplayMode: "PERCENT" | "USD" | "BOTH";
	isStrategyNamePublic: boolean;
	isQuantityPublic: boolean;
	isPricesPublic: boolean;
}

export interface ShareTradeResponse {
	shareUrl: string;
	publicSlug: string;
	referralCode?: string;
}

export interface SharedTradeData {
	id: number;
	tradeUuid: string;
	symbol: string;
	direction: "LONG" | "SHORT" | "BUY" | "SELL";
	exchange?: string;
	marketType?: string;
	entryPrice?: number;
	exitPrice?: number;
	pnl?: number;
	roiPct?: number;
	quantity?: number;
	timestampEntry?: string;
	timestampClose: string;
	durationSeconds?: number;
	exitReason?: string;
	strategyName?: string;
	pnlDisplayMode: "PERCENT" | "USD" | "BOTH";
	maxFloatingProfit?: number;
	maxFloatingLoss?: number;
	authorUsername?: string;
	referralCode?: string;
	bonusTokens: number;
}

// --- Updating ProgressInfoData to use the new trade type ---
export interface ProgressKpiData {
	progress: number;
	current_date: string;
	balance: number;
	pnl: number;
	trades: number;
	win_rate: number;
	max_drawdown: number;
	equity_curve_live?: [number, number][];
	live_trades: BacktestTrade[];
}
export interface ProgressEventData {
	timestamp: string;
	type: string;
	message: string;
}
export interface ProgressInfoData {
	kpis: ProgressKpiData;
	events: ProgressEventData[];
}

export interface BacktestResultsData {
	total_pnl: number;
	sharpe_ratio: number;
	win_rate: number;
	max_drawdown: number;
	trades_count: number;
	equity_curve?: [number, number][];
	trades: TradeData[];
}

export interface OptimizationTrial {
	trial_number: number;
	value: number | null;
	datetime_start: string | null;
	datetime_complete: string | null;
	params: Record<string, number | string | boolean>;
}

// --- Optimization results ---
export interface OptimizationResultsData {
	best_trial: OptimizationTrial | null;
	best_params: Record<string, unknown> | null;
	best_value: number | null;
	trials: OptimizationTrial[];
	parameter_importance: ParameterImportanceData | null;
	metric_name?: string;
}

export interface OptimizationProgressInfo {
	current_trial_number: number;
	total_trials_planned?: number;
	best_trial_so_far?: OptimizationTrial;
	recent_trials?: OptimizationTrial[];
	status_message?: string;
}

export interface TrialData {
	id: number;
	value: number;
	status: string;
	params_json: Record<string, unknown>;
}

export interface ParameterImportanceData {
	[key: string]: number;
}

export interface OptimizationRunDetailsData extends BacktestRunListItemData {
	fitness_metric: string;
	trials: TrialData[];
	best_trial: TrialData | null;
	parameter_importance_json: ParameterImportanceData | null;
	progress?: {
		current_trial: number;
		total_trials: number;
		best_value_so_far: number;
	};
}

export interface TaskData {
	task_id: string;
	status: "pending" | "running" | "completed" | "failed";
	submitted_at: string;
	completed_at?: string;
	error_message?: string;
	request_params?: BacktestRequest | OptimizationRequest;
	results?: BacktestResultsData | OptimizationResultsData;
	progress_info?: ProgressInfoData | OptimizationProgressInfo;
}

// --- Log types ---
export interface LogEntry {
	id: string;
	timestamp: string;
	level: "INFO" | "SUCCESS" | "WARNING" | "ERROR" | "DEBUG";
	component: string;
	message: string;
	strategy_id?: string;
}

// --- Configuration types ---
export interface ApiKey {
	id: number;
	name: string;
	keyPrefix: string;
	createdAt: string;
	lastUsed?: string;
	status?: "active" | "revoked" | "untested" | "valid" | "invalid" | "testing";
	exchange?: string;
	marketType?: string;
	isActive: boolean; // Multi-account support
}

// --- Multi-Account Types ---
export interface AssetBalance {
	asset: string;
	free: number;
	locked: number;
	total: number;
}

export interface AccountBalance {
	apiKeyId: number;
	apiKeyName: string;
	exchange: string;
	marketType: "futures_usdtm" | "spot";
	balance: number;
	availableBalance: number;
	unrealizedPnl: number;
	marginUsed: number;
	totalEquity: number;
	assets: AssetBalance[];
}

export interface MarketBalanceSummary {
	marketType: "futures_usdtm" | "spot";
	totalBalance: number;
	totalAvailable: number;
	totalUnrealizedPnl: number;
	totalMarginUsed: number;
	totalEquity: number;
	accountsCount: number;
}

export interface MultiAccountOverview {
	marketType: MarketScope;
	totalBalance: number;
	totalAvailable: number;
	totalUnrealizedPnl: number;
	totalMarginUsed: number;
	totalEquity: number;
	marketBreakdown: MarketBalanceSummary[];
	accounts: AccountBalance[];
}

// --- Coin blacklist ---
export interface BlacklistedCoin {
	symbol: string;
	until: string | null; // ISO date string or null for permanent
	reason?: string;
	addedAt: string;
}

export type AutoBlacklistDuration =
	| "1h"
	| "4h"
	| "8h"
	| "end_of_day"
	| "permanent";
export type AutoBlacklistWithinPeriod =
	| "15m"
	| "30m"
	| "1h"
	| "2h"
	| "4h"
	| "8h"
	| "24h"
	| null;

export interface AutoBlacklistRule {
	id: string;
	enabled: boolean;
	consecutiveStops: number;
	withinPeriod?: AutoBlacklistWithinPeriod; // null = no time limit
	duration: AutoBlacklistDuration;
}

export interface BlacklistSettings {
	coins: BlacklistedCoin[];
	autoRules?: AutoBlacklistRule[];
}

export interface AddToBlacklistPayload {
	symbol: string;
	duration?: "end_of_day" | "permanent" | "custom";
	customUntil?: string; // ISO date string if duration === 'custom'
	reason?: string;
}

export interface RiskManagementSettings {
	maxDrawdown?: number;
	dailyMaxLossPercent?: number;
	maxConsecutiveLosses?: number;
	maxConcurrentTrades?: number;
	stopLossEnabled: boolean;
	defaultStopLossPercent?: number;
	maxStopDistancePct?: number;

	// --- START: ADD THESE FIELDS ---
	// Ensure that camelCase names match those sent by the API
	strategySymbolAdjustmentEnabled?: boolean;
	strategySymbolWindowSize?: number;
	strategySymbolMinTradesForAssessment?: number;
	strategySymbolPnlThresholdPct?: number;
	strategySymbolWinRateThresholdPct?: number;
	strategySymbolMaxConsecutiveLosses?: number;
	strategySymbolRecoveryConsecutiveWins?: number;
	strategySymbolRecoveryPnlThresholdPct?: number;
	strategySymbolCooldownAfterPenaltySeconds?: number;
	strategySymbolAdjustmentEnabledForBacktest?: boolean;

	// --- Coin blacklist ---
	blacklist?: BlacklistSettings;
}

export interface BacktestRiskManagementSettings {
	maxDrawdown?: number;
	dailyMaxLossPercent?: number;
	maxConsecutiveLosses?: number;
	maxConcurrentTrades?: number;
	stopLossEnabled: boolean;
	defaultStopLossPercent?: number;
	maxStopDistancePct?: number;
	riskPerTradePercent?: number;
	leverage?: number;
	strategySymbolAdjustmentEnabledForBacktest?: boolean;
}

export interface ExchangePlatformSettings {
	enabled: boolean;
	apiKeyName: string;
}

export interface ExchangeSettings {
	binanceFutures: ExchangePlatformSettings;
}

export interface NotificationSettings {
	emailEnabled: boolean;
	telegramEnabled: boolean;
	telegramChatId?: string;
	telegramUsername?: string;
	// Granular Telegram notification settings
	notifyNewPosition?: boolean;
	notifyPositionClosed?: boolean;
	notifyPartialTp?: boolean;
	notifySlMovedToBe?: boolean;
	notifyRiskAlerts?: boolean;
	notifyOrderErrors?: boolean;
	notifyBotErrors?: boolean;
	notifyBlacklistAlerts?: boolean;
	shareTelemetry?: boolean;
}

export interface DataSourceStatus {
	name: string;
	connected: boolean;
	lastSync?: string;
	error?: string;
}

export interface AppConfig {
	apiKeys: ApiKey[];
	riskManagement: RiskManagementSettings;
	backtestRiskManagement: BacktestRiskManagementSettings;
	notifications: NotificationSettings;
	dataSources: {
		symbols: string[];
		statuses: DataSourceStatus[];
	};
	logLevel?: "INFO" | "DEBUG" | "WARNING" | "ERROR";
}

// --- Types for external APIs ---
export type BinanceKline = [
	number,
	string,
	string,
	string,
	string,
	string,
	number,
	string,
	number,
	string,
	string,
	string,
];

// --- Types for Portfolio Backtests ---
export interface PortfolioBacktestRequest {
	name?: string;
	start_date: string;
	end_date: string;
	initial_balance: number;
	contracts: Array<{
		strategy_name: string;
		symbol: string;
		params?: Record<string, unknown>;
	}>;
	global_risk_limits?: Record<string, unknown>;
	simulate_market_impact?: boolean;
}

export interface PortfolioBacktestRunListItemData {
	run_id: string;
	name: string;
	status: "PENDING" | "RUNNING" | "COMPLETED" | "FAILED";
	created_at: string;
	completed_at?: string;
	portfolio_pnl?: number;
	sharpe_ratio?: number;
}

export interface PortfolioBacktestRunDetailsData
	extends PortfolioBacktestRunListItemData {
	description?: string;
	start_date: string;
	end_date: string;
	initial_balance: number;
	kpi_results_json?: PortfolioBacktestKpiResults;
	error_message?: string;
	portfolio_equity_curve_json?: [number, number][];
	strategy_performance_breakdown?: StrategyPerformanceData[];
	symbol_performance_breakdown?: SymbolPerformanceData[];
	trades?: PortfolioTrade[];
	progress_info?: ProgressInfoData;
}

export interface PortfolioTrade extends BacktestTrade {
	symbol: string;
	strategy_id: string;
	strategy_name?: string;
}

export interface SymbolPerformanceData {
	symbol: string;
	total_pnl: number;
	win_rate: number;
	total_trades: number;
}

export interface StrategyPerformanceData {
	strategy_id: string;
	strategy_name?: string;
	total_pnl: number;
	win_rate: number;
	total_trades: number;
	sharpe_ratio?: number;
	max_drawdown?: number;
}

export interface PortfolioBacktestKpiResults {
	total_portfolio_pnl: number;
	portfolio_sharpe_ratio: number;
	average_strategy_win_rate?: number;
	portfolio_max_drawdown: number;
	total_trades?: number;
}

export interface User {
	id: number;
	username: string;
	email: string;
	createdAt: string;
	plan: "free" | "standard" | "pro";
	referralCode?: string;
	role: "admin" | "user" | "affiliate";
	xp: number;
	level: number;
	isTotpEnabled?: boolean;
	shareCommunityMemories?: boolean;
	share_community_memories?: boolean;
}

export interface TotpStatusResponse {
	isTotpEnabled: boolean;
	remainingBackupCodesCount: number;
}

export interface TotpSetupResponse {
	secret: string;
	qrCode: string;
	manualEntryKey: string;
	otpauthUrl: string;
}

export interface TotpConfirmResponse {
	success: boolean;
	message: string;
	backupCodes: string[];
}

export interface TotpVerifyLoginPayload {
	tempToken: string;
	code: string;
}

export interface TotpDisablePayload {
	code?: string;
	password?: string;
}

export interface TotpRegenerateBackupCodesPayload {
	code: string;
}

export interface TotpBackupCodesResponse {
	backupCodes: string[];
}

export interface QuotaStatus {
	name: string;
	used: number;
	limit: number; // -1 for unlimited
	period: "day" | "month" | "week";
}

export interface BonusInfo {
	featureName: string;
	/** snake_case alias from the API (kept for robustness) */
	feature_name?: string;
	/** legacy alias */
	feature?: string;
	quantity: number;
	status: string;
}

export interface AccountStatusData {
	planName: string;
	planExpiresAt?: string | null;
	quotas: QuotaStatus[];
	bonuses: BonusInfo[];
	referralProgram?: {
		referrer_bonus: { feature_name: string; quantity: number };
		referred_user_bonus: { feature_name: string; quantity: number };
	};
}

export interface PaperWalletData {
	asset: string;
	balance: number;
}

// --- Types for Genetic Search (Discovery) ---
export interface GeneticSearchRunRequest {
	config_json: Record<string, unknown>;
}

export interface GeneticSearchRunListItemData {
	id: string;
	status:
		| "PENDING"
		| "RUNNING"
		| "COMPLETED"
		| "STOPPED"
		| "FAILED"
		| "EVALUATING_HOF";
	created_at: string;
	progress: {
		current_generation: number | null;
		total_generations: number | null;
		best_fitness_so_far: number | null;
		progress_history?: Array<{
			generation: number;
			best_fitness: number;
			avg_fitness: number;
			best_pnl?: number;
			best_trades?: number;
			best_dd?: number;
		}>;
	} | null;
	config_json: {
		name: string;
		generations?: number;
	};
}

export interface GeneticSearchRunDetailsData
	extends GeneticSearchRunListItemData {
	config_json: Record<string, unknown> & { name: string };
	error_message?: string;
	generation_stats_json?: GenerationStats[];
	run_events?: RunEvent[];
	symbol?: string;
	fitness_metric?: string;
}

export interface GenerationStats {
	generation: number;
	best_fitness: number;
	avg_fitness: number;
	min_fitness?: number;
	max_fitness?: number;
}

export interface RunEvent {
	timestamp: string;
	message: string;
	type: "INFO" | "PROGRESS" | "ERROR" | "WARNING" | "NEW_BEST";
}

export interface FoundStrategyData {
	id: string;
	run_id: string;
	rank: number;
	strategy_json: Record<string, unknown>;
	fitness_score: number;
	kpis_json: Partial<BacktestKpiResults> & {
		status?: "PENDING_EVALUATION" | "EVALUATION_COMPLETED" | "EVALUATION_UNAVAILABLE";
		backtest_task_id?: string;
		backtest_run_id?: string;
	};
}

// --- Types for Strategy Configurations ---
export interface StrategyConfigSummary {
	id: string;
	name: string;
}

export interface AddApiKeyPayload {
	native_builder_fee_units?: number;
	name: string;
	api_key: string;
	api_secret: string;
	exchange: string;
	api_password?: string;
	builder_fee_rate?: string;
}

// Types for creating tasks
export interface DatasetRunCreate {
	name: string;
	symbols: string[];
	start_date: string;
	end_date: string;
	feature_types: string[];
	target_variable: string;
}

export interface TrainingRunCreate {
	dataset_id: string;
	model_type: "XGBoost" | "River HOEFFDINGTREE" | "Sklearn RandomForest";
	features_json: Record<string, unknown> | string[];
	hyperparameters_json: Record<string, unknown>;
}

// Types for API responses
export interface DatasetRunResponse {
	id: string;
	name: string;
	user_id: string;
	celery_task_id?: string;
	status: "PENDING" | "RUNNING" | "COMPLETED" | "FAILED";
	created_at: string;
	completed_at?: string;
	file_path?: string;
	error_message?: string;
	parameters_json: {
		symbols: string[];
		start_date: string;
		end_date: string;
		feature_types: string[];
		target_variable: string;
	};
}

export interface TrainingRunResponse {
	id: string;
	dataset_id: string;
	user_id: string;
	celery_task_id?: string;
	status: "PENDING" | "RUNNING" | "COMPLETED" | "FAILED";
	created_at: string;
	completed_at?: string;
	model_path?: string;
	report_path?: string;
	error_message?: string;
	model_type: string;
	live_metrics_json?: Record<string, [number, number][]>;
	parameters_json: {
		features_json: Record<string, unknown> | string[];
		hyperparameters_json: Record<string, unknown>;
	};
}

// Type for the model quality report
export interface ClassificationReportEntry {
	precision: number;
	recall: number;
	"f1-score": number;
	support: number;
}

export interface ModelTrainingReport {
	classification_report: Record<string, ClassificationReportEntry | number>;
	confusion_matrix: number[][];
	feature_importance: Record<string, number>;
	model_type: string;
	dataset_id: string;
}

// Extending the User type for the admin panel to include all fields
export interface AdminUser extends User {
	isActive: boolean;
	role: "admin" | "user" | "affiliate";
	affiliateCommissionRate?: number;
	stats?: {
		referralCount: number;
		payingReferralCount: number;
		totalEarnings: number;
		pendingEarnings: number;
	};
}

export interface PaginatedAdminUsers {
	total: number;
	users: AdminUser[];
}

export interface AdminUserUpdatePayload {
	plan?: string;
	isActive?: boolean;
	role?: "admin" | "user" | "affiliate";
	affiliateCommissionRate?: number | null;
}

export interface AdminBonusPayload {
	featureName: string;
	quantity: number;
}

export interface DashboardStats {
	newUsersLast7Days: number;
	tasksRunLast7Days: number;
	taskCountsByType: Record<string, number>;
	/** Running strategy instances fleet-wide (-1 = gauge unreadable). */
	fleetStrategies: number;
	/** Admission cap (MAX_GLOBAL_LIVE_STRATEGIES); 0 = cap disabled. */
	fleetStrategyCap: number;
	/** Bot controllers, one per user x API key (-1 = gauge unreadable). */
	fleetControllers: number;
	/** Shards currently reporting; 0 means "nobody reports", not "no bots". */
	fleetShardsReporting: number;
}

export interface AdminUserExtendedDetails {
	user: AdminUser;
	recentTasks: TaskData[]; // TaskData[]
	paperWallets: PaperWalletData[];
	bonuses: BonusInfo[]; // BonusData[]
}

export interface ImpersonateToken {
	access_token: string;
	token_type: string;
}

export interface AvailableBonus {
	featureName: string;
	description: string;
	defaultQuantity: number;
}

export interface FoundationStat {
	foundationId: string;
	count: number;
	avgWinRateContribution: number;
	totalGrossProfit: number;
	totalGrossLoss: number;
	profitFactor: number;
}

export interface MarketSentimentStat {
	direction: string;
	totalPnl: number;
}

export interface SystemMetrics {
	average_response_time_ms: number;
	uptime_30_days_percent: number;
	total_requests_24h: number;
	error_rate_24h: number;
}

// --- Types for the Affiliate Program (Admin) ---

// For the commissions list for a single affiliate (admin view)
export interface AdminAffiliateCommission {
	id: string;
	createdAt: string;
	amount: number;
	referralId: number;
	status: "pending" | "paid" | "cancelled";
}

// For the referrals list for a single affiliate (admin view)
export interface AdminAffiliateReferral {
	id: number;
	username: string;
	email: string;
	registeredAt: string;
	plan: string;
}

export interface AffiliateDashboardStats {
	pendingAmount: number;
	availableAmount: number;
	totalPaidOut: number;
	clicks: number;
	registrations: number;
	payingCustomers: number;
	payoutAddress?: string | null;
}

export interface AffiliateCommission {
	id: string;
	createdAt: string;
	amount: number;
	status: "pending" | "available" | "processing" | "paid";
	description: string;
}

export interface PaginatedAffiliateCommissions {
	total: number;
	commissions: AffiliateCommission[];
}

export interface AffiliateReferral {
	id: number;
	username: string;
	registeredAt: string;
	isPaying: boolean;
}

export interface PaginatedAffiliateReferrals {
	total: number;
	referrals: AffiliateReferral[];
}

export interface PaginatedAdminAffiliateCommissions {
	total: number;
	commissions: AdminAffiliateCommission[];
}

export interface PaginatedAdminAffiliateReferrals {
	total: number;
	referrals: AdminAffiliateReferral[];
}

export interface AffiliatePayout {
	id: string;
	createdAt: string;
	amount: number;
	status: "pending" | "paid" | "rejected" | "completed" | "failed";
	payoutAddress?: string;
	transactionId?: string;
	processedAt?: string | null;
}

export interface PaginatedAffiliatePayouts {
	total: number;
	payouts: AffiliatePayout[];
}

export interface AdminAffiliatePayout {
	id: string;
	userId: number;
	username?: string;
	email?: string;
	amount: number;
	status: "pending" | "paid" | "rejected";
	payoutAddress?: string;
	transactionId?: string;
	createdAt: string;
	processedAt?: string | null;
}

export interface PaginatedAdminAffiliatePayouts {
	total: number;
	payouts: AdminAffiliatePayout[];
}

export interface ProcessPayoutRequest {
	status: "paid" | "rejected";
	transactionId?: string;
	notes?: string;
}

export interface PayoutDetailsPayload {
	usdtTrc20Address: string;
}

export interface LeaderboardEntry {
	id: string;
	rank: number;
	score: number;
	user: {
		id: number;
		username: string;
	};
	category: string;
	period: string;
	sharedBacktestSlug: string;
	isConfigPublic: boolean;
	meta_data: {
		pnl: number;
		win_rate: number;
		trades: number;
		symbol: string;
	};
}

// --- Genome Project Types ---

export interface Gene {
	id: string;
	name: string;
	description: string | null;
	components: string[];
	rarity: number;
	discoveredAt: string;
	firstDiscoveredBy: number | null;
	metadata?: {
		win_rate?: number;
		avg_pnl?: number;
		market_regime?: string;
		avg_volatility?: number;
	};
}

export interface UserGene {
	id: number;
	userId: number;
	geneId: string;
	unlockedAt: string;
	sourceStrategyId: string | null;
	sourceType: string | null;
	gene: Gene;
}

export interface UserGenesResponse {
	total: number;
	genes: UserGene[];
}

export interface GeneStatsResponse {
	totalGenesDiscovered: number;
	totalGenesInSystem: number;
	rarityBreakdown: {
		COMMON: number;
		RARE: number;
		EPIC: number;
		LEGENDARY: number;
	};
	recentDiscoveries: UserGene[];
}

export interface Achievement {
	id: string;
	name: string;
	description: string;
	icon: string;
	xp_reward: number;
	rarity: "COMMON" | "RARE" | "EPIC" | "LEGENDARY";
}

export interface UserAchievement {
	id: number;
	user_id: number;
	achievement_id: string;
	unlocked_at: string;
	achievement: Achievement; // Nested object with achievement details
}

export type RarityTier = "COMMON" | "RARE" | "EPIC" | "LEGENDARY";

export interface SymbolSelectionConfig {
	mode: "STATIC" | "DYNAMIC_NATR" | "DYNAMIC_ORACLE";
	min_natr?: number;
	oracle_regime?: 0 | 1 | 2; // 0: Amnesia, 1: Paranoia, 2: Schizophrenia
	oracle_confidence?: number; // 0-100
	max_concurrent_symbols: number;
}

// --- AI Chat History ---

export interface AIChatMessage {
	id: string;
	user_id: number;
	session_id: string;
	role: "user" | "assistant";
	content: string;
	created_at: string;
	image_base64?: string;
	image_mime_type?: string;
}

export interface AgentMemory {
	id: string;
	user_id: number;
	memory_type: string;
	content: string;
	relevance_score: number;
	created_at: string;
	expires_at?: string;
	tags?: string[];
	symbol?: string;
	strategy_type?: string;
	outcome?: string;
	confidence?: number;
	visibility?: "private" | "community";
	source_node_uuid?: string;
	community_confirmations?: number;
}

export interface AIChatRequest {
	text_prompt: string;
	session_id: string;
	backtest_id?: string;
	history?: { role: "user" | "assistant"; content: string }[];
	strategy_json?: Record<string, unknown>;
	mode?: "advisor" | "generator";
	image_base64?: string;
	image_mime_type?: string;
}

export interface AIChatResponse {
	text_response: string;
	strategy_json?: Record<string, unknown>;
}

// --- Phantom Trade Analysis Types ---

export interface PhantomTrade {
	id: number;
	real_trade_id: string;
	user_id: number;
	symbol: string;
	direction: "LONG" | "SHORT";
	entry_price: number;
	entry_time: string;
	initial_stop_loss: number;
	initial_take_profit: number;
	be_trigger_time: string;
	be_exit_price: number;
	real_pnl_pct: number;
	real_pnl_usd?: number;
	strategy_config_id?: string;
	phantom_status: "TRACKING" | "TP_HIT" | "SL_HIT" | "TIMEOUT";
	phantom_exit_time?: string;
	phantom_exit_price?: number;
	phantom_pnl_pct?: number;
	phantom_pnl_usd?: number;
	mfe_after_be?: number;
	mae_after_be?: number;
	mfe_price?: number;
	mae_price?: number;
	candles_to_resolution?: number;
	timeout_candles?: number;
	created_at: string;
}

export interface PaginatedPhantomTradesResponse {
	total: number;
	trades: PhantomTrade[];
}

export interface BEStatsByOutcome {
	count: number;
	avg_phantom_pnl_pct: number;
	total_phantom_pnl_pct: number;
	avg_candles_to_resolution?: number;
}

export interface BEAnalysisStats {
	total_be_trades: number;
	tp_would_hit: number;
	sl_would_hit: number;
	timeout: number;
	be_saved_pct: number;
	be_stolen_pct: number;
	avg_mfe_after_be: number;
	avg_mae_after_be: number;
	avg_phantom_pnl_if_tp: number;
	avg_phantom_pnl_if_sl: number;
	avg_candles_to_resolution: number;
	by_outcome: Record<string, BEStatsByOutcome>;
	recommendation?: string;
}

export interface BEScatterDataPoint {
	trade_id: string;
	symbol: string;
	direction: "LONG" | "SHORT";
	entry_time: string;
	phantom_status: string;
	real_pnl_pct: number;
	phantom_pnl_pct?: number;
	mfe_after_be?: number;
	mae_after_be?: number;
	candles_to_resolution?: number;
}

export interface BEScatterDataResponse {
	points: BEScatterDataPoint[];
	total_points: number;
	avg_mfe: number;
	avg_mae: number;
}

export interface HubMiningConfig {
	isMiningEnabled: boolean;
	eligibleExchanges: string[];
	minTradeDurationSec: number;
	minPriceMovementPercent?: number;
	qualityGateOperator?: "AND" | "OR";
	referralMiningBoost: number;
	dailyEmissionBase?: number;
	rebateRates?: Record<string, number>;
	exchangeMultipliers?: Record<string, number>;
}

export interface HubMiningConfigUpdate {
	isMiningEnabled?: boolean;
	eligibleExchanges?: string[];
	minTradeDurationSec?: number;
	minPriceMovementPercent?: number;
	qualityGateOperator?: "AND" | "OR";
	referralMiningBoost?: number;
	dailyEmissionBase?: number;
	rebateRates?: Record<string, number>;
	exchangeMultipliers?: Record<string, number>;
}

// --- Trade Mining Analytics Types ---
export interface MiningEpochAnalyticsItem {
	epochDate: string;
	status: string;
	dailyEmission: number;
	totalRebatePool: number;
	totalDistributed: number;
	participatingNodes: number;
	processedAt: string | null;
}

export interface MiningExchangeBreakdownItem {
	exchangeId: string;
	tradeCount: number;
	verifiedCount: number;
	pendingCount: number;
	errorCount: number;
	totalVolumeUsdt: number;
	verifiedVolumeUsdt: number;
	estimatedRebateUsdt: number;
	verifiedRebateUsdt: number;
	isNew: boolean;
}

export interface MiningNodeBreakdownItem {
	nodeUuid: string;
	name: string;
	tradeCount: number;
	verifiedCount: number;
	errorCount: number;
	totalVolumeUsdt: number;
	totalMinedDepth: number;
	lastPing: string | null;
	isOnline: boolean;
}

export interface MiningDailyTrendItem {
	date: string;
	totalVolume: number;
	tradeCount: number;
	verifiedCount: number;
	pendingCount: number;
	errorCount: number;
	volumeByExchange: Record<string, number>;
}

export interface MiningEpochTrendItem {
	epochDate: string;
	dailyEmission: number;
	totalDistributed: number;
	participatingNodes: number;
	totalRebatePool: number;
}

export interface MiningAnalyticsSummaryResponse {
	totalUsers: number;
	totalNodes: number;
	activeExchanges: string[];
	isMiningEnabled: boolean;
	totalTrades: number;
	verifiedCount: number;
	pendingCount: number;
	errorCount: number;
	gatedCount: number;
	verificationRate: number;
	totalVerifiedVolumeUsdt: number;
	totalDistributedDepth: number;
	epochs: MiningEpochAnalyticsItem[];
	exchangeBreakdown: MiningExchangeBreakdownItem[];
	nodeBreakdown: MiningNodeBreakdownItem[];
	dailyTrends: MiningDailyTrendItem[];
	epochTrends: MiningEpochTrendItem[];
}

export interface StrategyBlockInfo {
	type: string;
	params?: Record<string, unknown>;
}

export interface ExecutionTelemetryInfo {
	signal_price?: number | null;
	quoted_best_bid?: number | null;
	quoted_best_ask?: number | null;
	quoted_mid?: number | null;
	mark_price_entry?: number | null;
	spread_entry_bps?: number | null;
	entry_slippage_bps?: number | null;
	exit_slippage_bps?: number | null;
	order_type_entry?: string | null;
	entry_ack_status?: string | null;
	latency_send_to_ack_ms?: number | null;
	latency_ack_to_fill_ms?: number | null;
	fills_count?: number | null;
	maker_ratio?: number | null;
	funding_rate_entry?: number | null;
	entry_commission_usd?: number | null;
	total_commission_usd?: number | null;
	close_reason?: string | null;
	[key: string]: unknown;
}

export interface HedgeTelemetryInfo {
	group_id?: string | null;
	hedge_pair_id?: string | null;
	role?: string | null;
	exit_policy?: string | null;
	size_mode?: string | null;
	partner_exchange?: string | null;
	counterparty_venue?: string | null;
	spread_exit_threshold_pct?: number | null;
	spread_convergence_ratio_pct?: number | null;
	entry_spread_bps?: number | null;
	exit_spread_bps?: number | null;
	basis_entry_bps?: number | null;
	basis_exit_bps?: number | null;
	match_state?: string | null;
	unwind_cost_bps?: number | null;
	all_in_cost_bps?: number | null;
	[key: string]: unknown;
}

export interface MarketContextInfo {
	schema_version?: number | null;
	mode?: "directional" | "hedge" | string | null;
	session?: string | null;
	natr?: number | null;
	adx?: number | null;
	volume_ratio?: number | null;
	execution?: ExecutionTelemetryInfo | null;
	hedge?: HedgeTelemetryInfo | null;
	[key: string]: unknown;
}

export interface MiningAnalyticsTradeItem {
	id: string;
	symbol: string;
	direction: string;
	entryPrice: number;
	exitPrice: number;
	pnlPercent: number | null;
	tradeDurationSec: number | null;
	exitReason: string | null;
	tradeMode: string;
	timeframe: string | null;
	maxFloatingProfit: number | null;
	maxFloatingLoss: number | null;
	strategyBlocks: StrategyBlockInfo[];
	marketContext: MarketContextInfo;
	createdAt: string;
	nodeUuid: string | null;
	nodeName: string | null;
	sourceNodeUuid: string | null;
	exchangeId: string | null;
	marketType: string | null;
	brokerTradeId: string | null;
	closeBrokerTradeIds: unknown;
	entryBrokerTradeIds: unknown;
	tradeVolumeUsdt: number | null;
	estimatedRebateUsdt: number | null;
	score: number | null;
	isVerified: boolean;
	verificationStatus: string;
	verifiedAt: string | null;
	verifiedVolumeUsdt: number | null;
	verificationError: string | null;
	isMiningEligible: boolean;
	miningMultiplier: number;
	nftPassType?: string;
	nftMultiplierBonus?: number;
	rewardTokens: number;
	epochDate: string | null;
}

export interface MiningAnalyticsTradesResponse {
	total: number;
	page: number;
	limit: number;
	totalPages: number;
	items: MiningAnalyticsTradeItem[];
}


// --- Admin Plans & AI Configuration Types ---

export interface PlanBillingOption {
	monthly?: {
		price_usd: number;
		period_days: number;
	};
	lifetime?: {
		enabled: boolean;
		price_usd: number;
		slot_limit: number;
	};
}

export interface PlanQuotas {
	run_vector_backtest_per_day?: number;
	run_kline_backtest_per_day?: number;
	use_ai_assistant_per_day?: number;
	run_portfolio_backtest_per_day?: number;
	run_optimization_per_month?: number;
	run_genetic_search_per_month?: number;
	generate_dataset_per_month?: number;
	train_model_per_month?: number;
	[key: string]: number | undefined;
}

export interface PlanLimits {
	allow_real_trading?: boolean;
	max_live_strategies?: number;
	allow_intracandle_triggers?: boolean;
	max_backtest_duration_days?: number;
	celery_task_priority?: number;
	max_concurrent_tasks?: number;
	allow_free_bybit_trading?: boolean;
	max_free_bybit_live_strategies?: number;
	allow_free_weex_trading?: boolean;
	max_free_weex_live_strategies?: number;
	allow_free_okx_trading?: boolean;
	max_free_okx_live_strategies?: number;
	allow_free_bitget_trading?: boolean;
	max_free_bitget_live_strategies?: number;
	[key: string]: boolean | number | string | undefined;
}

export interface AdminPlanItem {
	name: string;
	price_usd: number;
	active: boolean;
	description?: string;
	features?: string[];
	permissions?: string[];
	allowed_symbols?: string[];
	quotas?: PlanQuotas;
	limits?: PlanLimits;
	billing?: PlanBillingOption;
}

export interface AdminPlansConfig {
	registration_trial?: {
		enabled: boolean;
		plan: string;
		days: number;
	};
	block_restrictions?: {
		pro_only?: string[];
		kline_only?: string[];
	};
	billing?: {
		mode: "monthly" | "lifetime";
		lifetime?: {
			reservation_ttl_seconds: number;
		};
	};
	plans: Record<string, AdminPlanItem>;
	referral_program?: {
		referrer_bonus?: {
			feature_name: string;
			quantity: number;
			description?: string;
		};
		referred_user_bonus?: {
			feature_name: string;
			quantity: number;
			description?: string;
		};
	};
	affiliate_program?: {
		default_commission_rate: number;
		commission_hold_period_days: number;
	};
}

export interface AdminAIProviderConfig {
	api_key?: string;
	api_key_masked?: string;
	is_configured?: boolean;
	model?: string;
	api_url?: string;
	timeout_seconds?: number;
	use_vertex?: boolean;
	gcp_project_id?: string;
	gcp_location?: string;
	gcp_key_path?: string;
	http_referer?: string;
	app_title?: string;
	agent_id?: string;
	endpoint?: string;
	[key: string]: unknown;
}

export interface AdminAISettings {
	active_provider: string;
	supported_providers: string[];
	providers: Record<string, AdminAIProviderConfig>;
}

export interface AdminAISettingsUpdate {
	active_provider?: string;
	providers?: Record<string, AdminAIProviderConfig>;
}

export interface AdminAITestRequest {
	provider: string;
	config?: AdminAIProviderConfig;
}

export interface AdminAITestResponse {
	success: boolean;
	provider: string;
	model?: string;
	latency_ms: number;
	response?: string;
	error?: string;
}

// --- Universal Promo Campaign & Quests Types ---
export interface PromoQuestProgress {
	questType: "api_volume" | "node_runner" | string;
	title: string;
	description: string;
	reward: number;
	totalSlots: number;
	claimedSlots: number;
	remainingSlots: number;
	isClaimed: boolean;
	requirements: {
		hasExchangeKey?: boolean;
		exchangeUid?: string | null;
		isMasterAccount?: boolean;
		verifiedVolume?: number;
		volumeThreshold?: number;
		totalVolume?: number;
		currentVolume?: number;
		isVolumeVerifying?: boolean;
		isVolumeVerified?: boolean;
		isPhysicalNode?: boolean;
		isOnlineNow?: boolean;
		nodeAgeDays?: number;
		minNodeAgeDays?: number;
		tradeWindowDays?: number;
		hasWallet?: boolean;
		hasActiveMining?: boolean;
		[key: string]: unknown;
	};
	allRequirementsMet: boolean;
	rewardType?: "token" | "nft";
	nftContractAddress?: string;
	nftChainId?: number;
	nftTokenId?: number;
	nftName?: string;
	nftImageUrl?: string;
	nftMultiplier?: string;
	nftNominal?: number;
	nftMaxSupply?: number;
	nftColorTheme?: string;
	nft_color_theme?: string;
}

export interface PromoStatusResponse {
	hasActiveCampaign: boolean;
	campaignId?: string;
	campaignName?: string;
	description?: string;
	exchangeId?: string;
	isActive?: boolean;
	isAdminPreview?: boolean;
	isPenalty?: boolean;
	totalPool?: number;
	maxReward?: number;
	distributed?: number;
	remainingPool?: number;
	/** Promo rebate multiplier for the active exchange (not yet returned by
	 * the backend; typed optional so the MiningHub fallback reads cleanly). */
	rebateMultiplier?: number;
	quests?: PromoQuestProgress[];
	uiConfig?: Record<string, unknown>;
}

export interface PromoClaimRequest {
	campaign_id: string;
	quest_type: string;
}

export interface PromoClaimResponse {
	success: boolean;
	message: string;
	rewardAmount: number;
	questType: string;
	claimedAt: string;
	rewardType?: "token" | "nft";
	nftTokenId?: number;
}

export interface PromoLeaderboardEntry {
	rank: number;
	walletAddress: string;
	volumeUsdt: number;
	rewardSharePct: number;
	estimatedRewardUsdt: number;
	isCurrentUser?: boolean;
}

export interface PromoLeaderboardResponse {
	top: PromoLeaderboardEntry[];
	totalParticipants: number;
	unlockedPoolUsdt: number;
	totalVolumeUsdt: number;
	tierReached: number;
	minVolumeThreshold: number;
	myEntry?: PromoLeaderboardEntry | null;
	volumeToTop20?: number | null;
	updatedAt: string;
}


export interface PromoCampaignAdmin {
	id: string;
	name: string;
	description?: string;
	exchangeId: string;
	totalPool: number;
	distributed: number;
	adminOnly: boolean;
	isActive: boolean;
	quests: Array<{
		quest_type: string;
		title: string;
		description?: string;
		reward: number;
		total_slots: number;
		volume_threshold?: number;
		min_node_age_days?: number;
		trade_window_days?: number;
		[key: string]: unknown;
	}>;
	uiConfig?: Record<string, unknown>;
	createdAt: string;
	updatedAt?: string;
}

/** Per-quest toggles and values edited in the admin promo form
 *  (`PromoCampaignCreateOrUpdate.config.quests.<quest>`). */
export interface PromoCampaignQuestConfig {
	enabled?: boolean;
	title?: string;
	description?: string;
	reward?: number;
	total_slots?: number;
	min_volume_usd?: number;
	min_node_age_days?: number;
	trade_window_days?: number;
	reward_type?: "token" | "nft";
	nft_contract_address?: string;
	nft_chain_id?: number;
	nft_token_id?: number;
	nft_name?: string;
	nft_image_url?: string;
	nft_multiplier?: string;
	nft_nominal?: number;
	nft_max_supply?: number;
	nft_color_theme?: string;
}

/** `config.quests` of the admin promo form — one entry per backend quest id. */
export interface PromoCampaignQuestsConfig {
	api_pioneer?: PromoCampaignQuestConfig;
	node_runner?: PromoCampaignQuestConfig;
	telemetry_pass?: PromoCampaignQuestConfig;
	[key: string]: PromoCampaignQuestConfig | undefined;
}

export interface PromoCampaignCreateOrUpdate {
	campaign_id: string;
	campaign_name: string;
	target_exchange: string;
	total_pool: number;
	admin_only: boolean;
	is_active: boolean;
	start_date?: string | null;
	end_date?: string | null;
	config?: {
		quests?: PromoCampaignQuestsConfig;
		[key: string]: unknown;
	};
}

/** Request body of `POST /hub/promo/admin/campaigns` — mirrors the backend
 *  `schemas.PromoCampaignCreateOrUpdate` model (snake_case field names). The
 *  admin page maps its form state into this payload before calling
 *  `useCreateOrUpdatePromoCampaign`. */
export interface PromoCampaignUpsertPayload {
	id: string;
	name: string;
	description?: string | null;
	exchange_id: string;
	total_pool: number;
	admin_only: boolean;
	is_active: boolean;
	quests: Array<{
		quest_type: string;
		title: string;
		description?: string;
		reward: number;
		total_slots: number;
		volume_threshold: number;
		min_node_age_days?: number;
		trade_window_days?: number;
		reward_type?: "token" | "nft";
		nft_contract_address?: string;
		nft_chain_id?: number;
		nft_token_id?: number;
		nft_name?: string;
		nft_image_url?: string;
		nft_multiplier?: string;
		nft_nominal?: number;
		nft_max_supply?: number;
		nft_color_theme?: string;
	}>;
	ui_config?: Record<string, unknown> | null;
}


