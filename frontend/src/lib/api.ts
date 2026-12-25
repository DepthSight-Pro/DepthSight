// src/lib/api.ts

import {
	keepPreviousData,
	skipToken,
	useMutation,
	useQuery,
	useQueryClient,
} from "@tanstack/react-query";
import { portfolioBacktestStatus, toPortfolioBacktestRun } from "./portfolioBacktest";
import type { PortfolioBacktestTask } from "./portfolioBacktest";
import type {
	AccountStatusData,
	Achievement,
	AddApiKeyPayload,
	AdminBonusPayload,
	AdminUser,
	AdminUserExtendedDetails,
	AdminUserUpdatePayload,
	AffiliateDashboardStats,
	AffiliatePayout,
	AIChatMessage,
	ApiKey,
	AppConfig,
	AvailableBonus,
	BacktestRequest,
	BacktestRunDetailsData,
	BacktestRunListItemData,
	BacktestTrade,
	BEAnalysisStats,
	BEScatterDataResponse,
	BinanceKline,
	DashboardStats,
	DatasetRunCreate,
	DatasetRunResponse,
	FoundationStat,
	FoundStrategyData,
	GeneStatsResponse,
	GeneticSearchRunDetailsData,
	GeneticSearchRunListItemData,
	GeneticSearchRunRequest,
	HistoricalRangeItem,
	HubMiningConfig,
	HubMiningConfigUpdate,
	MiningAnalyticsSummaryResponse,
	MiningAnalyticsTradesResponse,
	ImpersonateToken,
	LogEntry,
	MarketScope,
	MarketSentimentStat,
	ModelTrainingReport,
	OptimizationRequest,
	PaginatedAdminAffiliateCommissions,
	PaginatedAdminAffiliatePayouts,
	PaginatedAdminAffiliateReferrals,
	PaginatedAdminUsers,
	PaginatedAffiliateCommissions,
	PaginatedAffiliatePayouts,
	PaginatedAffiliateReferrals,
	PaginatedPhantomTradesResponse,
	PaperWalletData,
	PayoutDetailsPayload,
	PlanLimits,
	ProcessPayoutRequest,
	PortfolioBacktestRequest,
	PortfolioBacktestRunDetailsData,
	PortfolioBacktestRunListItemData,
	PortfolioData,
	PositionData,
	ShareBacktestPayload,
	ShareBacktestResponse,
	ShareTradePayload,
	ShareTradeResponse,
	SharedTradeData,
	SharedBacktestData,
	StrategyConfig,
	StrategyConfigCreatePayload,
	StrategyConfigData,
	PromoStatusResponse,
	PromoLeaderboardResponse,
	PromoClaimRequest,
	PromoClaimResponse,
	PromoCampaignAdmin,
	PromoCampaignUpsertPayload,
	StrategyData,
	StrategyRunRequest,
	SymbolSelectionConfig,
	SystemMetrics,
	SystemStatusData,
	TaskData,
	TradeData,
	TradingViewTestSignalRequest,
	TradingViewWebhookInfo,
	TradingViewWebhookStatus,
	TrainingRunCreate,
	TrainingRunResponse,
	UserAchievement,
	UserGenesResponse,
	AgentMemory,
	AdminPlansConfig,
	AdminAISettings,
	AdminAISettingsUpdate,
	AdminAITestRequest,
	AdminAITestResponse,
	TotpStatusResponse,
	TotpSetupResponse,
	TotpConfirmResponse,
	TotpDisablePayload,
	TotpRegenerateBackupCodesPayload,
	TotpBackupCodesResponse,
} from "@/types/api";
import type {
	AdminSupportTicket,
	SupportTicket,
	SupportTicketCreate,
	SupportTicketMessage,
	SupportTicketMessageCreate,
	SupportTicketUpdate,
} from "@/types/support";

export type { AIChatMessage };

export interface Plan {
	key: string;
	name: string;
	price_usd: number;
	active: boolean;
	billing_mode?: "monthly" | "lifetime";
	period_label?: "month" | "lifetime";
	slots?: {
		limit: number;
		used: number;
		reserved: number;
		available: number;
	} | null;
	description: string;
	features: string[];
	quotas?: Record<string, number>;
	limits?: PlanLimits;
	permissions?: string[];
	billing?: {
		monthly?: { price_usd: number; period_days: number };
		lifetime?: { enabled: boolean; price_usd: number; slot_limit: number };
	};
}


export interface AIChatRequest {
	text_prompt: string;
	session_id: string;
	backtest_id?: string;
	history?: { role: "user" | "assistant"; content: string }[];
	mode?: "advisor" | "generator" | "analyst";
	strategy_json?: Record<string, unknown>;
	analytics_context?: unknown;
	image_base64?: string;
	image_mime_type?: string;
}

export interface AIChatResponse {
	text_response: string;
	session_id: string;
	strategy_json?: Record<string, unknown>;
	analytics_context?: unknown;
}

export interface BitcartPayment {
	payment_address: string;
	payment_url: string;
	amount: string;
	currency: string;
	payment_method?: string;
}

export interface CreatePaymentResponse {
	invoice_id: string;
	invoice_url: string;
	payment_address: string | null;
	payment_url: string | null;
	amount: string | null;
	currency: string | null;
	price_usd: number;
	expiration_seconds: number;
	status: string;
	payments?: BitcartPayment[];
}

import { useTranslation } from "react-i18next";
import { apiClient } from "./apiClient";
import type { StrategyState } from "@/components/strategy-editor/types";
import { useToast } from "@/components/ui/use-toast";
import { useApiErrorHandler } from "@/hooks/useApiErrorHandler";
import {
	type BlockRestrictionsConfig,
	DEFAULT_BLOCK_RESTRICTIONS,
	normalizeBlockRestrictions,
} from "@/lib/strategyRestrictions";
import { fetchBinanceKlines } from "./binanceApi";
import {
	fetchExchangeKlinesWithFallback,
	normalizeKlineExchange,
	type KlineExchangeSource,
} from "@/services/exchangeKlineService";
import type { Kline, KlineInterval } from "@/services/binanceService";
import { authScopedQueryKey } from "./queryKeys";

/**
 * Defensive payload unwrap for endpoints that may arrive double-wrapped in an
 * extra `{ data: ... }` envelope (some proxy/gateway deployments add one).
 * `apiClient` already strips the top-level `data` field, so well-formed
 * responses are returned untouched; this keeps the historical `res?.data || res`
 * fallback without resorting to `any`.
 */
const unwrapData = <T>(res: T): T => (res as T & { data?: T })?.data || res;

export interface TradeHistoryParams {
	strategy?: string;
	strategyConfigId?: string;
	symbol?: string;
	dateFrom?: string;
	dateTo?: string;
	mode?: "live" | "paper";
	limit?: number;
	skip?: number;
	[key: string]: string | number | undefined;
}

// --- NEW TYPE FOR PASSING DATA TO AI HOOK ---
export interface GenerateStrategyPayload {
	text_prompt: string;
	current_config_json?: Record<string, unknown> | StrategyConfigData;
	user_tier?: string;
}

export const useGetLatestChatSession = () => {
	return useQuery<string | null, Error>({
		queryKey: authScopedQueryKey("latestChatSession"),
		queryFn: () => apiClient<string | null>("/ai/chat/latest-session"),
	});
};

export const useGetChatHistory = (sessionId: string | null) => {
	return useQuery<AIChatMessage[], Error>({
		queryKey: authScopedQueryKey("chatHistory", sessionId),
		queryFn: () => apiClient<AIChatMessage[]>(`/ai/chat/history/${sessionId}`),
		enabled: !!sessionId,
	});
};

export const useGetAgentMemories = () => {
	return useQuery<AgentMemory[], Error>({
		queryKey: authScopedQueryKey("agentMemories"),
		queryFn: () => apiClient<AgentMemory[]>("/ai/memories"),
	});
};

export const useDeleteAgentMemories = () => {
	const queryClient = useQueryClient();
	return useMutation<void, Error, void>({
		mutationFn: () =>
			apiClient<void>("/ai/memories", {
				method: "DELETE",
			}),
		onSuccess: () => {
			void queryClient.invalidateQueries({ queryKey: authScopedQueryKey("agentMemories") });
		},
	});
};

export const useDeleteAgentMemory = () => {
	const queryClient = useQueryClient();
	return useMutation<void, Error, string>({
		mutationFn: (memoryId: string) =>
			apiClient<void>(`/ai/memories/${memoryId}`, {
				method: "DELETE",
			}),
		onSuccess: () => {
			void queryClient.invalidateQueries({ queryKey: authScopedQueryKey("agentMemories") });
		},
	});
};

export const useDeduplicateAgentMemories = () => {
	const queryClient = useQueryClient();
	return useMutation<{ deleted_count: number }, Error, void>({
		mutationFn: () =>
			apiClient<{ deleted_count: number }>("/ai/memories/deduplicate", {
				method: "POST",
			}),
		onSuccess: () => {
			void queryClient.invalidateQueries({ queryKey: authScopedQueryKey("agentMemories") });
		},
	});
};

export const useUpdateCommunityMemorySharing = () => {
	const queryClient = useQueryClient();
	return useMutation<{ share_community_memories: boolean; message: string; promoted_count?: number }, Error, boolean>({
		mutationFn: (enabled: boolean) =>
			apiClient<{ share_community_memories: boolean; message: string; promoted_count?: number }>(
				"/ai/memories/community-sharing",
				{
					method: "PUT",
					body: JSON.stringify({ enabled }),
				}
			),
		onSuccess: () => {
			void queryClient.invalidateQueries({ queryKey: authScopedQueryKey("agentMemories") });
			void queryClient.invalidateQueries({ queryKey: ["currentUser"] });
		},
	});
};

export const useShareAgentMemory = () => {
	const queryClient = useQueryClient();
	return useMutation<{ status: string; community_memory_id: string; message: string }, Error, string>({
		mutationFn: (memoryId: string) =>
			apiClient<{ status: string; community_memory_id: string; message: string }>(
				`/ai/memories/${memoryId}/share`,
				{
					method: "POST",
				}
			),
		onSuccess: () => {
			void queryClient.invalidateQueries({ queryKey: authScopedQueryKey("agentMemories") });
			void queryClient.invalidateQueries({ queryKey: ["currentUser"] });
		},
	});
};

export const usePostChatMessage = () => {
	const { t } = useTranslation("common");
	return useMutation<AIChatResponse, Error, AIChatRequest>({
		mutationFn: async (payload: AIChatRequest) =>
			resolveAiResponse(await apiClient<AIChatResponse | AiTask>("/ai/chat", {
				method: "POST",
				body: JSON.stringify(payload),
			}), (id) => t("cloudAiTaskUnavailable", { id })),
	});
};

type AiTask = { task_id: string };

async function readTaskWithResult<T extends { results?: unknown } = TaskData>(taskId: string, signal?: AbortSignal): Promise<T> {
	const path = `/tasks/${encodeURIComponent(taskId)}`;
	const task = await apiClient<T & { result_url?: string }>(`${path}?signed_result=true`, { signal });
	if (!task.result_url) return task;
	const { result_url } = task;
	delete task.result_url;
	try {
		const response = await fetch(result_url, { credentials: "omit", redirect: "error", signal });
		if (response.ok) {
			task.results = await response.json();
			return task;
		}
	} catch {
		signal?.throwIfAborted();
	}
	return apiClient<T>(path, { signal });
}

async function resolveAiResponse<T extends object>(response: T | AiTask, error: (id: string) => string): Promise<T> {
	if (!("task_id" in response)) return response;
	const taskId = String(response.task_id);
	const deadline = Date.now() + 2 * 60 * 60 * 1000;
	while (Date.now() < deadline) {
		await new Promise((resolve) => setTimeout(resolve, 4000));
		const task = await apiClient<{ status: string; results?: T; error_message?: string }>(`/tasks/${encodeURIComponent(taskId)}`);
		if (task.status === "SUCCESS" && task.results) return task.results;
		if (["FAILURE", "REVOKED"].includes(task.status)) throw new Error(task.error_message || error(taskId));
	}
	throw new Error(error(taskId));
}

export const useDeleteChatSession = () => {
	const queryClient = useQueryClient();
	const { toast } = useToast();
	return useMutation<void, Error, string>({
		mutationFn: (sessionId: string) =>
			apiClient(`/ai/chat/history/${sessionId}`, { method: "DELETE" }),
		onSuccess: (_, sessionId) => {
			queryClient.invalidateQueries({ queryKey: ["chatHistory", sessionId] });
			toast({
				title: "Chat Cleared",
				description: "The chat history has been successfully cleared.",
			});
		},
		onError: (error) => {
			toast({
				variant: "destructive",
				title: "Error",
				description: `Failed to clear chat: ${error.message}`,
			});
		},
	});
};

export interface PaginatedTradesResponse {
	total: number;
	trades: BacktestTrade[];
}

export interface PaginatedLiveTradesResponse {
	total: number;
	trades: TradeData[];
}

// Type for the period to ensure strict typing
export type EquityPeriod = "1d" | "7d" | "mtd";

// --- Function for loading Klines from our backend ---
const fetchBacktestKlines = (
	runId: string,
	interval: string,
	startTime?: number,
	endTime?: number,
): Promise<BinanceKline[]> => {
	const params = new URLSearchParams({ timeframe: interval });
	if (startTime) params.append("start_time", String(startTime));
	if (endTime) params.append("end_time", String(endTime));

	// The returned data type is slightly different (no string values), so a cast might be required
	// Binance API returns [ts, "open", "high", ...], while our backend will return [ts, open, high, ...]
	return apiClient<unknown[]>(
		`/backtests/${runId}/klines?${params.toString()}`,
	) as Promise<BinanceKline[]>;
};

// --- Symbol Selection Settings API ---
export const fetchSymbolSelectionSettings =
	async (): Promise<SymbolSelectionConfig> => {
		return apiClient<SymbolSelectionConfig>("/users/settings/symbol-selection");
	};

export const updateSymbolSelectionSettings = async (
	settings: SymbolSelectionConfig,
): Promise<SymbolSelectionConfig> => {
	return apiClient<SymbolSelectionConfig>("/users/settings/symbol-selection", {
		method: "PUT",
		body: JSON.stringify(settings),
	});
};

// --- NEW HOOK ---
export const useTradingViewWebhookInfo = (
	configId?: string | null,
	apiKeyId?: number | null,
) => {
	const searchParams = new URLSearchParams();
	if (configId) {
		searchParams.set("config_id", configId);
	}
	if (typeof apiKeyId === "number") {
		searchParams.set("api_key_id", String(apiKeyId));
	}
	const path = searchParams.toString()
		? `/webhooks/tv-info?${searchParams.toString()}`
		: "/webhooks/tv-info";

	return useQuery<TradingViewWebhookInfo, Error>({
		queryKey: ["tradingViewWebhookInfo", configId ?? null, apiKeyId ?? null],
		queryFn: () => apiClient<TradingViewWebhookInfo>(path),
	});
};

export const useTradingViewWebhookStatus = (configId?: string | null) => {
	return useQuery<TradingViewWebhookStatus, Error>({
		queryKey: ["tradingViewWebhookStatus", configId ?? null],
		queryFn: () =>
			apiClient<TradingViewWebhookStatus>(`/webhooks/tv-status/${configId}`),
		enabled: Boolean(configId),
		refetchInterval: 5000,
	});
};

export const useSendTradingViewTestSignal = () => {
	return useMutation<
		{ status: string; strategy_id: string; event_id?: string },
		Error,
		TradingViewTestSignalRequest
	>({
		mutationFn: (payload) =>
			apiClient<{ status: string; strategy_id: string; event_id?: string }>(
				"/webhooks/tv-test",
				{
					method: "POST",
					body: JSON.stringify(payload),
				},
			),
	});
};

export const useStopGeneticRun = () => {
	const queryClient = useQueryClient();
	const { toast } = useToast();
	const { t } = useTranslation(["research", "common"]);
	return useMutation<unknown, Error, string>({
		mutationFn: (runId: string) =>
			apiClient(`/discovery/runs/${runId}/stop`, { method: "POST" }),
		onSuccess: (_, runId) => {
			toast({
				title: t("research:geneticRunStopSuccessTitle"),
				description: t("research:geneticRunStopSuccessDescription"),
			});
			queryClient.invalidateQueries({ queryKey: ["geneticRuns"] });
			queryClient.invalidateQueries({ queryKey: ["geneticRunDetails", runId] });
		},
		onError: (error) => {
			toast({
				variant: "destructive",
				title: t("research:geneticRunStopFailedTitle"),
				description: error.message,
			});
		},
	});
};

// --- HOOK FOR GENERATING STRATEGY FROM TEXT ---
export const useGenerateStrategyFromText = () => {
	const { t } = useTranslation("common");
	return useMutation<StrategyConfigData, Error, GenerateStrategyPayload>({
		mutationFn: async (payload: GenerateStrategyPayload) =>
			resolveAiResponse(await apiClient<StrategyConfigData | AiTask>("/strategies/generate-from-text", {
				method: "POST",
				body: JSON.stringify(payload),
			}), (id) => t("cloudAiTaskUnavailable", { id })),
	});
};

export const useBacktestRuns = () =>
	useQuery<BacktestRunListItemData[], Error>({
		queryKey: ["backtestRuns"],
		queryFn: () => apiClient<BacktestRunListItemData[]>("/backtests"),
		refetchInterval: (query) =>
			query.state.data?.some(
				(task) => task.status === "RUNNING" || task.status === "PENDING",
			)
				? 5000
				: false,
	});

// Hook for trades with pagination. It is the only one that should handle polling.
export const usePaginatedTrades = (
	runId: string,
	page: number,
	pageSize: number,
	status: string,
) => {
	return useQuery<PaginatedTradesResponse, Error>({
		queryKey: ["trades", runId, page, pageSize],
		queryFn: () => {
			const skip = (page - 1) * pageSize;
			return apiClient<PaginatedTradesResponse>(
				`/trades?run_id=${runId}&skip=${skip}&limit=${pageSize}`,
			);
		},
		enabled: !!runId,
		placeholderData: keepPreviousData,
		refetchInterval:
			// Update only if it's the first page AND the status is active
			page === 1 && (status === "RUNNING" || status === "PENDING")
				? 5000
				: false,
	});
};

// Hook for basic backtest information.
export const useBacktestRun = (runId: string | null) =>
	useQuery<BacktestRunDetailsData, Error>({
		queryKey: ["backtestRun", runId],
		queryFn: () => apiClient<BacktestRunDetailsData>(`/backtests/${runId}`),
		enabled: !!runId,
		refetchOnWindowFocus: false,
		refetchOnReconnect: false,
	});

export const useSystemStatus = () =>
	useQuery<SystemStatusData, Error>({
		queryKey: ["systemStatus"],
		queryFn: () => apiClient<SystemStatusData>("/status"),
		refetchInterval: 5000,
	});
export const usePortfolioStatus = (params?: {
	mode?: "live" | "paper";
	apiKeyId?: number | "all";
	marketType?: MarketScope;
}) =>
	useQuery<PortfolioData, Error>({
		queryKey: authScopedQueryKey(
			"portfolioStatus",
			params?.mode,
			params?.apiKeyId,
			params?.marketType,
		),
		queryFn: () => {
			const queryParams = new URLSearchParams();
			queryParams.append("mode", params?.mode || "paper");
			if (params?.apiKeyId !== undefined && params?.apiKeyId !== "all") {
				queryParams.append("api_key_id", String(params.apiKeyId));
			}
			if (params?.marketType) {
				queryParams.append("market_type", params.marketType);
			}
			return apiClient<PortfolioData>(`/portfolio?${queryParams.toString()}`);
		},
		// Push-driven via WS snapshots; REST is initial load + fallback.
		staleTime: Infinity,
		refetchOnMount: false,
		refetchOnWindowFocus: false,
	});
export const usePositions = (options?: {
	refetchInterval?: number | false;
	mode?: "live" | "paper";
	apiKeyId?: number | "all";
	marketType?: MarketScope;
}) => {
	// Build query params
	const params = new URLSearchParams();
	params.append("mode", options?.mode || "paper");
	if (options?.apiKeyId !== undefined && options?.apiKeyId !== "all") {
		params.append("api_key_id", String(options.apiKeyId));
	}
	if (options?.marketType) {
		params.append("market_type", options.marketType);
	}

	return useQuery<PositionData[], Error>({
		queryKey: authScopedQueryKey(
			"positions",
			options?.mode,
			options?.apiKeyId,
			options?.marketType,
		),
		queryFn: () => apiClient<PositionData[]>(`/positions?${params.toString()}`),
		// Push-driven via WS snapshots + live marks; REST is initial load + fallback.
		// Pass refetchInterval explicitly (e.g. when WS offline) to re-enable polling.
		staleTime: Infinity,
		refetchOnMount: false,
		refetchOnWindowFocus: false,
		refetchInterval: options?.refetchInterval ?? false,
	});
};
export const useConfig = () =>
	useQuery<AppConfig, Error>({
		queryKey: authScopedQueryKey("config"),
		queryFn: () => apiClient<AppConfig>("/config"),
		staleTime: 15 * 60 * 1000,
		refetchOnWindowFocus: false,
	});

export const useAccountStatus = () => {
	return useQuery<AccountStatusData, Error>({
		queryKey: authScopedQueryKey("accountStatus"),
		queryFn: () => apiClient<AccountStatusData>("/account/status"),
		staleTime: 5 * 60 * 1000, // 5 minutes
	});
};

export const usePaperWallet = () => {
	// The hook now expects an array of PaperWalletData objects
	return useQuery<PaperWalletData[], Error>({
		queryKey: authScopedQueryKey("paperWallet"),
		queryFn: () => apiClient<PaperWalletData[]>("/account/paper"),
	});
};

export const useResetPaperAccount = () => {
	const queryClient = useQueryClient();
	const { toast } = useToast();
	const { t } = useTranslation(["account", "common"]);
	return useMutation<unknown, Error, void>({
		mutationFn: () => apiClient("/account/paper/reset", { method: "POST" }),
		onSuccess: () => {
			toast({
				title: t("account:paperAccountResetSuccessTitle"),
				description: t("account:paperAccountResetSuccessDescription"),
			});
			queryClient.invalidateQueries({ queryKey: ["paperWallet"] });
			queryClient.invalidateQueries({ queryKey: ["portfolioStatus"] });
		},
		onError: (error) => {
			toast({
				variant: "destructive",
				title: t("account:paperAccountResetFailedTitle"),
				description: error.message,
			});
		},
	});
};

export const useDeleteAccount = () => {
	const queryClient = useQueryClient();
	const { toast } = useToast();
	const { t } = useTranslation(["account", "common"]);

	return useMutation<void, Error, void>({
		mutationFn: () => apiClient("/users/me", { method: "DELETE" }),
		onSuccess: () => {
			toast({
				title: t("account:deleteAccountSuccessTitle"),
				description: t("account:deleteAccountSuccessDescription"),
			});
			queryClient.clear();
		},
		onError: (error) => {
			toast({
				variant: "destructive",
				title: t("account:deleteAccountFailedTitle"),
				description: error.message,
			});
		},
	});
};

export const usePlans = (options?: { refetchInterval?: number | false }) => {
	return useQuery<Plan[], Error>({
		queryKey: ["plans"],
		queryFn: () => apiClient<Plan[]>("/payments/plans"),
		staleTime: 5 * 1000, // 5s fresh
		refetchInterval: options?.refetchInterval,
	});
};


export const useCreatePayment = () => {
	const { toast } = useToast();
	const { t } = useTranslation(["common"]);
	return useMutation<
		CreatePaymentResponse,
		Error,
		{ plan_name: string; currency?: string }
	>({
		mutationFn: (payload) =>
			apiClient<CreatePaymentResponse>("/payments/create", {
				method: "POST",
				body: JSON.stringify(payload),
			}),
		onError: (error) => {
			toast({
				variant: "destructive",
				title: t("common:paymentCreationFailedTitle"),
				description: error.message,
			});
		},
	});
};

export const useTelegramBindUrl = () => {
	return useMutation<{ url: string }, Error, void>({
		mutationFn: () =>
			apiClient<{ url: string }>("/notifications/telegram/bind-url"),
	});
};

export const useUpdateConfig = () => {
	const queryClient = useQueryClient();
	const { toast } = useToast();
	return useMutation<AppConfig, Error, Partial<AppConfig>>({
		mutationFn: (updatedConfig) =>
			apiClient<AppConfig>("/config", {
				method: "PUT",
				body: JSON.stringify(updatedConfig),
			}),
		onSuccess: (data) => {
			queryClient.setQueryData(authScopedQueryKey("config"), data);
			toast({
				title: "Success",
				description: "Configuration updated successfully.",
			});
		},
		onError: (error) =>
			toast({
				variant: "destructive",
				title: "Update Failed",
				description: error.message,
			}),
	});
};
export const useRunPortfolioBacktest = () => {
	const { toast } = useToast();
	const queryClient = useQueryClient();
	const { t } = useTranslation(["research", "common"]);
	return useMutation<unknown, Error, PortfolioBacktestRequest>({
		mutationFn: (data) =>
			apiClient<unknown>("/portfolio-backtests", {
				method: "POST",
				body: JSON.stringify(data),
			}),
		onSuccess: () => {
			toast({
				title: t("research:portfolioBacktestQueuedTitle"),
				description: t("research:portfolioBacktestQueuedDescription"),
			});
			queryClient.invalidateQueries({ queryKey: ["portfolioBacktestRuns"] });
			queryClient.invalidateQueries({ queryKey: ["researchTasks"] });
		},
		onError: (error) =>
			toast({
				variant: "destructive",
				title: t("research:portfolioBacktestFailedTitle"),
				description: error.message,
			}),
	});
};
export const usePortfolioBacktestRuns = () =>
	useQuery<PortfolioBacktestRunListItemData[], Error>({
		queryKey: ["portfolioBacktestRuns"],
		queryFn: async ({ signal }) => {
			const rows = await apiClient<Array<
				Omit<PortfolioBacktestRunListItemData, "run_id" | "portfolio_pnl" | "status"> & {
					id: string;
					pnl?: number;
					status: string;
				}
			>>("/portfolio-backtests", { signal });
			return rows.map(({ id, pnl, status, ...run }) => ({
				...run,
				run_id: id,
				portfolio_pnl: pnl,
				status: portfolioBacktestStatus(status),
			}));
		},
		refetchInterval: (query) =>
			query.state.data?.some(
				(task) => task.status === "RUNNING" || task.status === "PENDING",
			)
				? 5000
				: false,
	});
export const usePortfolioBacktestRun = (runId: string | null) =>
	useQuery<PortfolioBacktestRunDetailsData, Error>({
		queryKey: ["portfolioBacktestRun", runId],
		queryFn: runId ? async ({ signal }) =>
			toPortfolioBacktestRun(await readTaskWithResult<PortfolioBacktestTask>(runId, signal)) : skipToken,
		refetchInterval: (query) =>
			query.state.data &&
			(query.state.data.status === "RUNNING" ||
				query.state.data.status === "PENDING")
				? 3000
				: false,
	});
export const useRunGeneticSearch = () => {
	const { toast } = useToast();
	const queryClient = useQueryClient();
	const { t } = useTranslation(["research", "common"]);
	return useMutation<
		GeneticSearchRunDetailsData,
		Error,
		GeneticSearchRunRequest
	>({
		mutationFn: (data: GeneticSearchRunRequest) =>
			apiClient<GeneticSearchRunDetailsData>("/discovery/runs", {
				method: "POST",
				body: JSON.stringify(data),
			}),
		onSuccess: () => {
			queryClient.invalidateQueries({ queryKey: ["geneticRuns"] });
		},
		onError: (error) =>
			toast({
				variant: "destructive",
				title: t("research:geneticSearchFailedTitle"),
				description: error.message,
			}),
	});
};

// System Resources for Genetic Command Center
export interface SystemResourcesData {
	system: {
		cpu_count: number;
		cpu_percent: number;
		ram_total_gb: number;
		ram_used_gb: number;
		ram_available_gb: number;
		ram_percent: number;
	};
	queue: {
		running: number;
		pending: number;
		max_concurrent: number;
		cores_per_run: number;
		total_allocated_cores: number;
	};
	user_position: {
		has_pending: boolean;
		estimated_wait_minutes: number;
	};
}

export const useSystemResources = () =>
	useQuery<SystemResourcesData, Error>({
		queryKey: ["systemResources"],
		queryFn: () =>
			apiClient<SystemResourcesData>("/discovery/system-resources"),
		refetchInterval: 5000, // Refresh every 5 seconds
		staleTime: 2000,
	});

export const useStrategies = (params?: {
	mode?: "live" | "paper";
	apiKeyId?: number | "all";
	refetchInterval?: number | false;
}) => {
	const mode = params?.mode || "paper";
	// Build query params
	const queryParams = new URLSearchParams();
	queryParams.append("mode", mode);
	if (params?.apiKeyId !== undefined && params?.apiKeyId !== "all") {
		queryParams.append("api_key_id", String(params.apiKeyId));
	}

	return useQuery<StrategyData[], Error>({
		queryKey: authScopedQueryKey("strategies", mode, params?.apiKeyId),
		queryFn: () =>
			apiClient<StrategyData[]>(`/strategies?${queryParams.toString()}`),
		// Push-driven via WS snapshots; no polling. REST is initial load + fallback.
		// Pass refetchInterval explicitly (e.g. when WS offline) to re-enable polling.
		staleTime: Infinity,
		refetchOnMount: false,
		refetchOnWindowFocus: false,
		refetchInterval: params?.refetchInterval ?? false,
	});
};
// Retrieves a single strategy configuration. The returned data type has been updated.
export const useGetStrategy = (id: string | null) => {
	return useQuery<StrategyConfig, Error>({
		queryKey: authScopedQueryKey("strategyConfig", id),
		queryFn: () => apiClient<StrategyConfig>(`/strategies/config/${id}`),
		enabled: !!id,
		staleTime: Infinity,
	});
};
export const useStrategyConfigsList = () => {
	return useQuery<StrategyConfig[], Error>({
		queryKey: authScopedQueryKey("strategyConfigsList"),
		queryFn: () => apiClient<StrategyConfig[]>("/strategies/config"),
	});
};
export const useEventLog = () =>
	useQuery<LogEntry[], Error>({
		queryKey: authScopedQueryKey("eventLog"),
		queryFn: async (): Promise<LogEntry[]> => [],
		initialData: [],
		staleTime: Infinity,
	});

export const useLogHistory = () => {
	return useQuery<LogEntry[], Error>({
		queryKey: authScopedQueryKey("logHistory"),
		queryFn: () => apiClient<LogEntry[]>("/logs/history"),
		staleTime: Infinity,
		refetchOnWindowFocus: false,
	});
};

export const useAddSymbol = () => {
	const queryClient = useQueryClient();
	const { toast } = useToast();
	return useMutation<unknown, Error, string>({
		mutationFn: (symbol) =>
			apiClient<unknown>("/config/datasources/symbols", {
				method: "POST",
				body: JSON.stringify({ symbol }),
			}),
		onSuccess: (data) => {
			queryClient.setQueryData(authScopedQueryKey("config"), data);
			toast({ title: "Success", description: "Symbol added successfully." });
		},
		onError: (error) =>
			toast({
				variant: "destructive",
				title: "Error adding symbol",
				description: error.message,
			}),
	});
};
export const useDeleteSymbol = () => {
	const queryClient = useQueryClient();
	const { toast } = useToast();
	return useMutation<unknown, Error, string>({
		mutationFn: (symbol) =>
			apiClient<unknown>(
				`/config/datasources/symbols/${encodeURIComponent(symbol)}`,
				{ method: "DELETE" },
			),
		onSuccess: (data) => {
			queryClient.setQueryData(authScopedQueryKey("config"), data);
			toast({ title: "Success", description: "Symbol removed successfully." });
		},
		onError: (error) =>
			toast({
				variant: "destructive",
				title: "Error deleting symbol",
				description: error.message,
			}),
	});
};

// --- Blacklist Hooks ---
import type {
	AddToBlacklistPayload,
	AutoBlacklistRule,
	BlacklistSettings,
} from "@/types/api";

export const useBlacklist = () => {
	return useQuery<BlacklistSettings, Error>({
		queryKey: ["blacklist"],
		queryFn: () => apiClient<BlacklistSettings>("/config/blacklist"),
		staleTime: 30 * 1000, // 30 seconds
	});
};

export const useAddToBlacklist = () => {
	const queryClient = useQueryClient();
	const { toast } = useToast();
	return useMutation<BlacklistSettings, Error, AddToBlacklistPayload>({
		mutationFn: (payload) =>
			apiClient<BlacklistSettings>("/config/blacklist", {
				method: "POST",
				body: JSON.stringify(payload),
			}),
		onSuccess: (data) => {
			queryClient.setQueryData(["blacklist"], data);
			queryClient.invalidateQueries({ queryKey: ["config"] });
			toast({ title: "Success", description: "Coin added to blacklist." });
		},
		onError: (error) => {
			toast({
				variant: "destructive",
				title: "Error",
				description: error.message,
			});
		},
	});
};

export const useRemoveFromBlacklist = () => {
	const queryClient = useQueryClient();
	const { toast } = useToast();
	return useMutation<BlacklistSettings, Error, string>({
		mutationFn: (symbol) =>
			apiClient<BlacklistSettings>(
				`/config/blacklist/${encodeURIComponent(symbol)}`,
				{
					method: "DELETE",
				},
			),
		onSuccess: (data) => {
			queryClient.setQueryData(["blacklist"], data);
			queryClient.invalidateQueries({ queryKey: ["config"] });
			toast({ title: "Success", description: "Coin removed from blacklist." });
		},
		onError: (error) => {
			toast({
				variant: "destructive",
				title: "Error",
				description: error.message,
			});
		},
	});
};

export const useUpdateBlacklistRules = () => {
	const queryClient = useQueryClient();
	const { toast } = useToast();
	return useMutation<BlacklistSettings, Error, AutoBlacklistRule[]>({
		mutationFn: (rules) =>
			apiClient<BlacklistSettings>("/config/blacklist/rules", {
				method: "PUT",
				body: JSON.stringify({ autoRules: rules }),
			}),
		onSuccess: (data) => {
			queryClient.setQueryData(["blacklist"], data);
			queryClient.invalidateQueries({ queryKey: ["config"] });
			toast({ title: "Success", description: "Auto-blacklist rules updated." });
		},
		onError: (error) => {
			toast({
				variant: "destructive",
				title: "Error",
				description: error.message,
			});
		},
	});
};

export const useTestApiKey = () => {
	const queryClient = useQueryClient();
	const { toast } = useToast();
	return useMutation<ApiKey, Error, number>({
		mutationFn: (apiKeyId) =>
			apiClient<ApiKey>(`/config/api-keys/${apiKeyId}/test`, {
				method: "POST",
			}),
		onSuccess: (updatedApiKey, apiKeyId) => {
			queryClient.setQueryData<AppConfig>(authScopedQueryKey("config"), (oldConfig) => {
				if (!oldConfig) return undefined;
				return {
					...oldConfig,
					apiKeys: oldConfig.apiKeys.map((key) =>
						key.id === apiKeyId
							? { ...key, status: updatedApiKey.status }
							: key,
					),
				};
			});
			toast({
				title: "API Key Test",
				description: `Test completed. Status: ${updatedApiKey.status}`,
			});
		},
		onError: (error) => {
			toast({
				variant: "destructive",
				title: "Error testing API Key",
				description: error.message,
			});
			queryClient.invalidateQueries({ queryKey: authScopedQueryKey("config") });
		},
	});
};
// useStrategyTemplates removed - template library is no longer used

// --- The useStartStrategy hook now accepts all necessary parameters for launching ---
export const useStartStrategy = () => {
	const queryClient = useQueryClient();
	const { toast } = useToast();
	const { t } = useTranslation(["common"]);
	// Adding symbol_selection_mode, symbols, params, and apiKeyId
	return useMutation<
		unknown,
		Error,
		{
			configId: string;
			mode: "live" | "paper";
			symbol_selection_mode?: "STATIC" | "DYNAMIC";
			symbols?: string[];
			params?: Record<string, unknown>;
			apiKeyId?: number; // ADDED FIELD for multi-accounts
			hedge?: {
				enabled: boolean;
				leg_b_api_key_id?: number;
				side_mode?: string;
				exit_policy?: string;
				size_mode?: string;
				notional_usd?: number;
				spread_exit_threshold_pct?: number;
				spread_exit_cooldown_sec?: number;
				spread_convergence_ratio_pct?: number;
				spread_convergence_target_pct?: number;
				entry_sync_timeout_sec?: number;
			}; // Hedge (mirror) launch on two exchanges
		}
	>({
		mutationFn: ({
			configId,
			mode,
			symbol_selection_mode,
			symbols,
			params,
			apiKeyId,
			hedge,
		}) => {
			// Explicitly creating an object that matches the `StrategyStartRequest` schema on the backend.
			const requestBody: Record<string, unknown> = {
				config_id: configId,
				mode: mode,
				symbol_selection_mode: symbol_selection_mode,
				symbols: symbols,
				params: params,
			};

			// Adding api_key_id only if it is specified
			if (apiKeyId !== undefined) {
				requestBody.api_key_id = apiKeyId;
			}

			// Hedge (mirror) launch: the backend fans out to two START_STRATEGY commands
			if (hedge !== undefined) {
				requestBody.hedge = hedge;
			}

			// Sending the object converted to a JSON string.
			return apiClient<unknown>("/strategies", {
				method: "POST",
				body: JSON.stringify(requestBody),
			});
		},
		onSuccess: () => {
			queryClient.invalidateQueries({ queryKey: ["strategies"] });
			queryClient.invalidateQueries({ queryKey: ["strategyConfigsList"] });
			toast({
				title: t("common:strategyStartSuccessTitle"),
				description: t("common:strategyStartSuccessDescription"),
			});
		},
		onError: (error) =>
			toast({
				variant: "destructive",
				title: t("common:strategyStartFailedTitle"),
				description: error.message,
			}),
	});
};

// Saves a NEW configuration. Uses the new StrategyConfigCreatePayload type.
export const useSaveStrategyConfig = () => {
	const queryClient = useQueryClient();
	const { toast } = useToast();
	const { t } = useTranslation(["common"]);
	return useMutation<StrategyConfig, Error, StrategyConfigCreatePayload>({
		mutationFn: (newConfigData) => {
			console.log(
				"Saving strategy config:",
				JSON.stringify(newConfigData, null, 2),
			);
			return apiClient<StrategyConfig>("/strategies/config", {
				method: "POST",
				body: JSON.stringify(newConfigData),
			});
		},
		onSuccess: (data) => {
			queryClient.invalidateQueries({ queryKey: ["strategyConfigsList"] });
			queryClient.setQueryData(
				authScopedQueryKey("strategyConfig", data.id),
				data,
			);
			toast({ title: t("common:configurationSavedTitle") });
		},
		onError: (error) => {
			toast({
				variant: "destructive",
				title: t("common:configurationSaveFailedTitle"),
				description: error.message,
			});
		},
	});
};

// Updates the EXISTING configuration.
export const useUpdateStrategyConfig = () => {
	const queryClient = useQueryClient();
	const { toast } = useToast();
	const { t } = useTranslation(["common"]);
	return useMutation<
		StrategyConfig,
		Error,
		{ id: string; payload: StrategyConfigCreatePayload }
	>({
		mutationFn: ({ id, payload }) => {
			console.log(
				`Updating strategy config ${id}:`,
				JSON.stringify(payload, null, 2),
			);
			return apiClient<StrategyConfig>(`/strategies/config/${id}`, {
				method: "PUT",
				body: JSON.stringify(payload),
			});
		},
		onSuccess: (data) => {
			queryClient.invalidateQueries({ queryKey: ["strategyConfigsList"] });
			queryClient.setQueryData(
				authScopedQueryKey("strategyConfig", data.id),
				data,
			);
			toast({
				title: t("common:strategyUpdateSuccessTitle"),
				description: t("common:strategyUpdateSuccessDescription"),
			});
		},
		onError: (error) => {
			toast({
				variant: "destructive",
				title: t("common:strategyUpdateFailedTitle"),
				description: error.message,
			});
		},
	});
};
export const useUpdateStrategy = () => {
	const queryClient = useQueryClient();
	const { toast } = useToast();
	return useMutation<StrategyState, Error, StrategyState>({
		mutationFn: (data) =>
			apiClient<StrategyState>(`/strategies/config/${data.id}`, {
				method: "PUT",
				body: JSON.stringify(data),
			}),
		onSuccess: (data) => {
			queryClient.invalidateQueries({ queryKey: ["strategies"] });
			queryClient.setQueryData(["strategy", data.id], data);
			toast({
				title: "Strategy Saved",
				description: "Your strategy configuration has been updated.",
			});
		},
		onError: (error) =>
			toast({
				variant: "destructive",
				title: "Save Failed",
				description: error.message,
			}),
	});
};
export const useAddApiKey = () => {
	const queryClient = useQueryClient();
	const { toast } = useToast();
	return useMutation<ApiKey, Error, AddApiKeyPayload>({
		mutationFn: (payload) =>
			apiClient<ApiKey>("/config/api-keys", {
				method: "POST",
				body: JSON.stringify(payload),
			}),
		onSuccess: () => {
			queryClient.invalidateQueries({ queryKey: ["config"] });
			toast({ title: "Success", description: "API Key added successfully." });
		},
		onError: (error) =>
			toast({
				variant: "destructive",
				title: "Error adding API Key",
				description: error.message,
			}),
	});
};
export const useDeleteApiKey = () => {
	const queryClient = useQueryClient();
	const { toast } = useToast();
	return useMutation<void, Error, number>({
		// Accepts key ID (number)
		mutationFn: (apiKeyId) =>
			apiClient(`/config/api-keys/${apiKeyId}`, { method: "DELETE" }),
		onSuccess: () => {
			queryClient.invalidateQueries({ queryKey: ["config"] });
			toast({ title: "Success", description: "API Key deleted successfully." });
		},
		onError: (error) => {
			toast({
				variant: "destructive",
				title: "Error deleting API Key",
				description: error.message,
			});
		},
	});
};

// --- Multi-Account API Hooks ---
import type { MultiAccountOverview } from "@/types/api";

export const useToggleApiKeyStatus = () => {
	const queryClient = useQueryClient();
	const { toast } = useToast();
	return useMutation<ApiKey, Error, { keyId: number; isActive: boolean }>({
		mutationFn: ({ keyId, isActive }) =>
			apiClient<ApiKey>(`/config/api-keys/${keyId}/status`, {
				method: "PATCH",
				body: JSON.stringify({ is_active: isActive }),
			}),
		onSuccess: (updatedKey, { keyId, isActive }) => {
			queryClient.setQueryData<AppConfig>(authScopedQueryKey("config"), (oldConfig) => {
				if (!oldConfig) return undefined;
				return {
					...oldConfig,
					apiKeys: oldConfig.apiKeys.map((key) =>
						key.id === (updatedKey?.id ?? keyId)
							? { ...key, isActive: updatedKey?.isActive ?? isActive }
							: key,
					),
				};
			});
			queryClient.invalidateQueries({ queryKey: authScopedQueryKey("config") });
			queryClient.invalidateQueries({ queryKey: ["config"] });
			queryClient.invalidateQueries({ queryKey: ["multiAccountBalances"] });
			toast({
				title: isActive ? "Account Activated" : "Account Deactivated",
				description: `${updatedKey?.name || "API Key"} has been ${isActive ? "activated" : "deactivated"}.`,
			});
		},
		onError: (error) => {
			toast({
				variant: "destructive",
				title: "Error updating API key status",
				description: error.message,
			});
		},
	});
};

export const useMultiAccountBalances = (marketType: MarketScope = "all") => {
	return useQuery<MultiAccountOverview, Error>({
		queryKey: ["multiAccountBalances", marketType],
		queryFn: () =>
			apiClient<MultiAccountOverview>(
				`/config/api-keys/balances?market_type=${marketType}`,
			),
		staleTime: 30 * 1000, // 30 seconds
		refetchInterval: 60 * 1000, // Refresh every minute
	});
};

export const useActiveApiKeys = () => {
	const { data: config } = useConfig();
	return config?.apiKeys?.filter((key) => key.isActive) ?? [];
};

export const useKlines = (
	params: {
		symbol: string;
		interval: string;
		startTime?: number;
		endTime?: number;
		limit?: number;
		runId?: string;
		exchange?: string | null;
	},
	options?: { enabled?: boolean },
) => {
	const { symbol, interval, startTime, endTime, limit, runId, exchange } = params;

	// The hook is active only if there is a symbol and an interval (and optionally runId)
	const isHookEnabled = options?.enabled !== false && !!symbol && !!interval;

	const queryResult = useQuery<BinanceKline[], Error>({
		// Add runId and exchange to the request key so that the cache works correctly
		queryKey: [
			"klines",
			{ symbol, interval, startTime, endTime, limit, runId, exchange },
		],

		// --- Data source selection logic ---
		queryFn: () => {
			if (runId) {
				// If there is a runId, request data from our backend
				return fetchBacktestKlines(runId, interval, startTime, endTime);
			} else {
				// Otherwise, fetch from public API (direct client fetch first, backend fallback)
				return fetchBinanceKlines(symbol, interval, startTime, endTime, limit, exchange);
			}
		},
		enabled: isHookEnabled,
		staleTime: 15 * 60 * 1000,
		refetchOnWindowFocus: false,
		retry: 1,
	});
	return queryResult;
};

/**
 * Exchange-aware klines via the unified GET /proxy/klines backend proxy.
 * `exchange` accepts position/apiKey names ("bybit", "okx_futures", "WEEX", ...);
 * unknown values fall back to "binance". On empty native data the service
 * retries Binance automatically. Returns normalized Kline[] (not raw tuples).
 */
export const useExchangeKlines = (
	params: {
		symbol: string;
		interval: string;
		exchange?: string | null;
		startTime?: number;
		endTime?: number;
		limit?: number;
	},
	options?: { enabled?: boolean; staleTime?: number },
) => {
	const { symbol, interval, exchange, startTime, endTime, limit } = params;
	const source: KlineExchangeSource = normalizeKlineExchange(exchange);
	const isHookEnabled =
		options?.enabled !== false && !!symbol && !!interval;

	return useQuery<Kline[], Error>({
		queryKey: [
			"exchangeKlines",
			{ symbol, interval, source, startTime, endTime, limit },
		],
		queryFn: async () => {
			const { klines } = await fetchExchangeKlinesWithFallback({
				symbol,
				interval: interval as KlineInterval,
				exchange: source,
				startTime,
				endTime,
				limit,
			});
			return klines;
		},
		enabled: isHookEnabled,
		staleTime: options?.staleTime ?? 5 * 60 * 1000,
		refetchOnWindowFocus: false,
		retry: 1,
	});
};
export const useStopStrategy = () => {
	const queryClient = useQueryClient();
	const { toast } = useToast();
	const { t } = useTranslation(["common"]);
	return useMutation<unknown, Error, string>({
		mutationFn: (configId: string) =>
			apiClient(`/strategies/${configId}`, { method: "DELETE" }),
		onSuccess: () => {
			queryClient.invalidateQueries({ queryKey: ["strategies"] });
			queryClient.invalidateQueries({ queryKey: ["strategyConfigsList"] });
			toast({
				title: t("common:strategyStopSuccessTitle"),
				description: t("common:strategyStopSuccessDescription"),
			});
		},
		onError: (error) =>
			toast({
				variant: "destructive",
				title: t("common:strategyStopFailedTitle"),
				description: error.message,
			}),
	});
};
export const useDeleteStrategy = () => {
	const queryClient = useQueryClient();
	const { toast } = useToast();
	const { t } = useTranslation(["common"]);
	return useMutation<void, Error, string>({
		mutationFn: (strategyId: string) =>
			apiClient(`/strategies/${strategyId}`, { method: "DELETE" }),
		onSuccess: () => {
			queryClient.invalidateQueries({ queryKey: ["strategies"] });
			toast({
				title: t("common:strategyDeleteSuccessTitle"),
				description: t("common:strategyDeleteSuccessDescription"),
			});
		},
		onError: (error) =>
			toast({
				variant: "destructive",
				title: t("common:strategyDeleteFailedTitle"),
				description: error.message,
			}),
	});
};
export const useUpdatePositionSlTp = () => {
	const queryClient = useQueryClient();
	const { toast } = useToast();
	const { t } = useTranslation(["common"]);
	return useMutation<
		PositionData,
		Error,
		{
			positionId: string;
			stop_loss?: number | null;
			take_profit?: number | null;
		}
	>({
		mutationFn: ({ positionId, stop_loss, take_profit }) =>
			apiClient<PositionData>(`/positions/${positionId}`, {
				method: "PATCH",
				body: JSON.stringify({ stop_loss, take_profit }),
			}),
		onSuccess: (updatedPosition) => {
			queryClient.setQueryData<PositionData[]>(
				["positions"],
				(oldPositions) =>
					oldPositions?.map((p) =>
						p.id === updatedPosition.id ? updatedPosition : p,
					) || [],
			);
			toast({
				title: t("common:slTpUpdateSuccessTitle"),
				description: t("common:slTpUpdateSuccessDescription"),
			});
		},
		onError: (error) =>
			toast({
				variant: "destructive",
				title: t("common:slTpUpdateFailedTitle"),
				description: error.message,
			}),
	});
};
export const useTradeHistory = (
	params: TradeHistoryParams,
	options?: { enabled?: boolean },
) => {
	// Creating a copy of the parameters to avoid mutating the original object
	const queryKeyParams = { ...params };
	const queryResult = useQuery<PaginatedLiveTradesResponse, Error>({
		queryKey: authScopedQueryKey("tradeHistory", queryKeyParams),
		queryFn: async () => {
			const apiParams = new URLSearchParams();
			// Iterate through all parameters and add them to the URL only if they have a value
			// Iterate through all parameters and add them to the URL only if they have a value
			Object.entries(params).forEach(([key, value]) => {
				// Skip special handling keys
				if (key === "apiKeyId") return;

				// Adding the parameter only if it is not undefined, not null, and not an empty string
				if (value !== undefined && value !== null && value !== "") {
					// Manual mapping for date fields
					if (key === "startDate") {
						apiParams.append("date_from", String(value));
					} else if (key === "endDate") {
						apiParams.append("date_to", String(value));
					} else {
						// Default snake_case conversion
						const backendKey = key.replace(
							/[A-Z]/g,
							(letter) => `_${letter.toLowerCase()}`,
						);
						apiParams.append(backendKey, String(value));
					}
				}
			});
			// Add api_key_id parameter if present in queryKeyParams (passed implicitly via params object spread)
			if (params.apiKeyId !== undefined && params.apiKeyId !== "all") {
				apiParams.append("api_key_id", String(params.apiKeyId));
			}
			return apiClient<PaginatedLiveTradesResponse>(
				`/trades?${apiParams.toString()}`,
			);
		},
		enabled: options?.enabled ?? true,
		staleTime: 5 * 60 * 1000,
		refetchOnWindowFocus: false,
	});
	return queryResult;
	};
export const useRunBacktest = () => {
	const { toast } = useToast();
	const queryClient = useQueryClient();
	const { t } = useTranslation(["research", "common"]);
	return useMutation<{ task_id: string }, Error, BacktestRequest>({
		mutationFn: (data: BacktestRequest) =>
			apiClient<{ task_id: string }>("/backtests", {
				method: "POST",
				body: JSON.stringify(data),
			}),
		onSuccess: (data) => {
			toast({
				title: t("research:backtestQueuedTitle"),
				description: t("research:backtestQueuedDescription", {
					taskId: data.task_id,
				}),
			});
			queryClient.invalidateQueries({ queryKey: ["researchTasks"] });
		},
		onError: (error) => {
			toast({
				variant: "destructive",
				title: t("research:backtestFailedTitle"),
				description: error.message,
			});
		},
	});
};

export const useHistoricalRanges = (symbol?: string) => {
	return useQuery<HistoricalRangeItem[]>({
		queryKey: ["historicalRanges", symbol],
		queryFn: () => {
			const query = symbol ? `?symbol=${encodeURIComponent(symbol)}` : "";
			return apiClient<HistoricalRangeItem[]>(`/backtests/historical-ranges${query}`);
		},
		staleTime: 24 * 60 * 60 * 1000, // 24 hours
		gcTime: 24 * 60 * 60 * 1000,
	});
};

export const useEmergencyStop = () => {
	const queryClient = useQueryClient();
	const { toast } = useToast();
	const { t } = useTranslation(["common"]);
	return useMutation<unknown, Error, void>({
		mutationFn: () => apiClient("/portfolio/positions", { method: "DELETE" }),
		onSuccess: () => {
			queryClient.invalidateQueries({ queryKey: ["portfolioStatus"] });
			queryClient.invalidateQueries({ queryKey: ["positions"] });
			queryClient.invalidateQueries({ queryKey: ["strategies"] });
			toast({
				title: t("common:emergencyStopSuccessTitle"),
				description: t("common:emergencyStopSuccessDescription"),
			});
		},
		onError: (error) =>
			toast({
				variant: "destructive",
				title: t("common:emergencyStopFailedTitle"),
				description: error.message,
			}),
	});
};
export const useDeleteBacktestRun = () => {
	const queryClient = useQueryClient();
	const { toast } = useToast();
	const { t } = useTranslation(["research", "common"]);
	return useMutation<void, Error, string>({
		mutationFn: (runId) =>
			apiClient(`/backtests/${runId}`, { method: "DELETE" }),
		onSuccess: () => {
			queryClient.invalidateQueries({ queryKey: ["backtestRuns"] });
			queryClient.invalidateQueries({ queryKey: ["researchTasks"] });
			toast({
				title: t("research:backtestDeleteSuccessTitle"),
				description: t("research:backtestDeleteSuccessDescription"),
			});
		},
		onError: (error) =>
			toast({
				variant: "destructive",
				title: t("research:backtestDeleteFailedTitle"),
				description: error.message,
			}),
	});
};

// --- To get optimization details via the general task endpoint ---
export const useOptimizationRun = (taskId: string | null) => {
	const queryResult = useQuery<TaskData, Error>({
		queryKey: ["taskStatus", taskId, "optimization"], // More specific key
		queryFn: taskId ? ({ signal }) => readTaskWithResult(taskId, signal) : skipToken,
		enabled: !!taskId,
		refetchInterval: (query) => {
			const data = query.state.data;
			return data &&
				(data.status.toUpperCase() === "RUNNING" ||
					data.status.toUpperCase() === "PENDING")
				? 4000
				: false;
		},
	});
	useApiErrorHandler(queryResult.error, `Optimization Run Task ${taskId}`);
	return queryResult;
};

// --- The useRunOptimization hook now uses /optimizations, but still invalidates the general list ---
export const useRunOptimization = () => {
	const queryClient = useQueryClient();
	const { toast } = useToast();
	const { t } = useTranslation(["research", "common"]);
	return useMutation<
		{ task_id: string; status: string },
		Error,
		OptimizationRequest
	>({
		mutationFn: (data: OptimizationRequest) =>
			apiClient<{ task_id: string; status: string }>("/optimizations", {
				method: "POST",
				body: JSON.stringify(data),
			}),
		onSuccess: (data) => {
			toast({
				title: t("research:optimizationQueuedTitle"),
				description: t("research:optimizationQueuedDescription", {
					taskId: data.task_id,
				}),
			});
			// Optimizations are now shown in the general task list
			queryClient.invalidateQueries({ queryKey: ["researchTasks"] });
		},
		onError: (error) => {
			toast({
				variant: "destructive",
				title: t("research:optimizationFailedTitle"),
				description: error.message,
			});
		},
	});
};

export const useGeneticRuns = () => {
	const queryResult = useQuery<GeneticSearchRunListItemData[], Error>({
		queryKey: ["geneticRuns"],
		queryFn: () => apiClient<GeneticSearchRunListItemData[]>("/discovery/runs"),
		refetchInterval: (query) => {
			const hasActiveTasks = query.state.data?.some(
				(run) => run.status === "RUNNING" || run.status === "PENDING",
			);
			return hasActiveTasks ? 7000 : false;
		},
	});
	useApiErrorHandler(queryResult.error, "Genetic Search Runs");
	return queryResult;
};

export const useGeneticRunDetails = (runId: string | null) => {
	const queryResult = useQuery<GeneticSearchRunDetailsData, Error>({
		queryKey: ["geneticRunDetails", runId],
		queryFn: () =>
			apiClient<GeneticSearchRunDetailsData>(`/discovery/runs/${runId}`),
		enabled: !!runId,
		refetchInterval: (query) => {
			const data = query.state.data;
			return data &&
				(data.status === "RUNNING" ||
					data.status === "PENDING" ||
					data.status === "EVALUATING_HOF")
				? 5000
				: false;
		},
	});
	useApiErrorHandler(queryResult.error, `Genetic Search Run ${runId}`);
	return queryResult;
};

export const useFoundStrategies = (
	runId: string | null,
	options?: { enabled?: boolean; refetchInterval?: number | false },
) => {
	const queryResult = useQuery<FoundStrategyData[], Error>({
		queryKey: ["foundStrategies", runId],
		queryFn: () =>
			apiClient<FoundStrategyData[]>(`/discovery/runs/${runId}/results`),
		enabled: !!runId && options?.enabled !== false,
		refetchInterval: (query) =>
			options?.refetchInterval ||
			(query.state.data?.some(
				(result) => result.kpis_json.status === "PENDING_EVALUATION",
			)
				? 10000
				: false),
	});
	useApiErrorHandler(queryResult.error, `Found Strategies for Run ${runId}`);
	return queryResult;
};

export interface PaginatedTasksResponse {
	total: number;
	tasks: TaskData[];
}

export const useResearchTasks = (page: number, pageSize: number) => {
	const queryResult = useQuery<PaginatedTasksResponse, Error>({
		queryKey: ["researchTasks", page, pageSize],
		queryFn: () => {
			const params = new URLSearchParams({
				page: String(page),
				page_size: String(pageSize),
			});
			return apiClient<PaginatedTasksResponse>(
				`/tasks/all?${params.toString()}`,
			);
		},
		placeholderData: keepPreviousData,
		refetchInterval: (query) => {
			// Poll if there is any active task
			return query.state.data?.tasks.some(
				(task) =>
					task.status.toUpperCase() === "RUNNING" ||
					task.status.toUpperCase() === "PENDING",
			)
				? 5000
				: false;
		},
	});
	useApiErrorHandler(queryResult.error, "Research Tasks");
	return queryResult;
};

export const useTaskStatus = (taskId: string) => {
	const queryResult = useQuery<TaskData, Error>({
		queryKey: ["taskStatus", taskId],
		queryFn: ({ signal }) => readTaskWithResult(taskId, signal),
		enabled: !!taskId,
		refetchInterval: 2000,
	});
	useApiErrorHandler(queryResult.error, `Task Status ${taskId}`);
	return queryResult;
};

// --- Model Lab: Datasets ---
export const useCreateDatasetTask = () => {
	const queryClient = useQueryClient();
	const { toast } = useToast();
	const { t } = useTranslation(["modelLab", "common"]);
	return useMutation<DatasetRunResponse, Error, DatasetRunCreate>({
		mutationFn: (data) =>
			apiClient<DatasetRunResponse>("/model-lab/datasets", {
				method: "POST",
				body: JSON.stringify(data),
			}),
		onSuccess: (data) => {
			toast({
				title: t("modelLab:datasetGenerationStartedTitle"),
				description: t("modelLab:datasetGenerationStartedDescription", {
					name: data.name,
				}),
			});
			queryClient.invalidateQueries({ queryKey: ["datasetRuns"] });
		},
		onError: (error) => {
			toast({
				variant: "destructive",
				title: t("modelLab:datasetTaskFailedTitle"),
				description: error.message,
			});
		},
	});
};

export const useListDatasetRuns = () => {
	return useQuery<DatasetRunResponse[], Error>({
		queryKey: ["datasetRuns"],
		queryFn: () => apiClient<DatasetRunResponse[]>("/model-lab/datasets"),
		refetchInterval: (query) =>
			query.state.data?.some(
				(task) => task.status === "RUNNING" || task.status === "PENDING",
			)
				? 10000
				: false,
	});
};

export const useGetDatasetRunDetails = (runId: string | null) => {
	return useQuery<DatasetRunResponse, Error>({
		queryKey: ["datasetRunDetails", runId],
		queryFn: () =>
			apiClient<DatasetRunResponse>(`/model-lab/datasets/${runId}`),
		enabled: !!runId,
		refetchInterval: (query) =>
			query.state.data &&
			(query.state.data.status === "RUNNING" ||
				query.state.data.status === "PENDING")
				? 5000
				: false,
	});
};

// --- Model Lab: Training ---
export const useCreateModelTrainingTask = () => {
	const queryClient = useQueryClient();
	const { toast } = useToast();
	const { t } = useTranslation(["modelLab", "common"]);
	return useMutation<TrainingRunResponse, Error, TrainingRunCreate>({
		mutationFn: (data) =>
			apiClient<TrainingRunResponse>("/model-lab/train", {
				method: "POST",
				body: JSON.stringify(data),
			}),
		onSuccess: (data) => {
			toast({
				title: t("modelLab:modelTrainingStartedTitle"),
				description: t("modelLab:modelTrainingStartedDescription", {
					model_type: data.model_type,
				}),
			});
			queryClient.invalidateQueries({ queryKey: ["modelLabTasks"] });
			queryClient.invalidateQueries({ queryKey: ["trainingRuns"] });
		},
		onError: (error) => {
			toast({
				variant: "destructive",
				title: t("modelLab:modelTrainingFailedTitle"),
				description: error.message,
			});
		},
	});
};

export const useGetTrainingRunDetails = (runId: string | null) => {
	return useQuery<TrainingRunResponse, Error>({
		queryKey: ["trainingRunDetails", runId],
		queryFn: () => apiClient<TrainingRunResponse>(`/model-lab/train/${runId}`),
		enabled: !!runId,
		refetchInterval: (query) => {
			const data = query.state.data;
			return data && (data.status === "RUNNING" || data.status === "PENDING")
				? 5000
				: false;
		},
	});
};

export const useDeleteTrainingRun = () => {
	const queryClient = useQueryClient();
	const { toast } = useToast();
	const { t } = useTranslation(["modelLab", "common"]);
	return useMutation<void, Error, string>({
		mutationFn: (runId) =>
			apiClient(`/model-lab/train/${runId}`, { method: "DELETE" }),
		onSuccess: () => {
			toast({
				title: t("modelLab:trainingDeleteSuccessTitle"),
				description: t("modelLab:trainingDeleteSuccessDescription"),
			});
			queryClient.invalidateQueries({ queryKey: ["trainingRuns"] });
		},
		onError: (error) => {
			toast({
				variant: "destructive",
				title: t("modelLab:trainingDeleteFailedTitle"),
				description: error.message,
			});
		},
	});
};

export const useGetTrainingRunReport = (
	runId: string | null,
	isCompleted: boolean,
) => {
	return useQuery<ModelTrainingReport, Error>({
		queryKey: ["trainingRunReport", runId],
		queryFn: () =>
			apiClient<ModelTrainingReport>(`/model-lab/train/${runId}/report`),
		enabled: !!runId && isCompleted,
	});
};

// --- Model Lab: Combined Task List ---
export const useModelLabTasks = () => {
	const listDatasetsQuery = useListDatasetRuns();
	// Assuming a similar hook for training runs
	// For now, let's just return datasets for simplicity of the first step
	return {
		data: listDatasetsQuery.data, // TODO: Combine with training runs later
		isLoading: listDatasetsQuery.isLoading,
		isError: listDatasetsQuery.isError,
		error: listDatasetsQuery.error,
	};
};

// --- Model Lab: Datasets ---
export const useDeleteDatasetRun = () => {
	const queryClient = useQueryClient();
	const { toast } = useToast();
	const { t } = useTranslation(["modelLab", "common"]);
	return useMutation<void, Error, string>({
		mutationFn: (runId) =>
			apiClient(`/model-lab/datasets/${runId}`, { method: "DELETE" }),
		onSuccess: () => {
			toast({
				title: t("modelLab:datasetDeleteSuccessTitle"),
				description: t("modelLab:datasetDeleteSuccessDescription"),
			});
			queryClient.invalidateQueries({ queryKey: ["datasetRuns"] });
		},
		onError: (error) => {
			toast({
				variant: "destructive",
				title: t("modelLab:datasetDeleteFailedTitle"),
				description: error.message,
			});
		},
	});
};

export const useListTrainingRuns = () => {
	return useQuery<TrainingRunResponse[], Error>({
		queryKey: ["trainingRuns"],
		queryFn: () => apiClient<TrainingRunResponse[]>("/model-lab/train"),
		refetchInterval: (query) =>
			query.state.data?.some(
				(task) => task.status === "RUNNING" || task.status === "PENDING",
			)
				? 10000
				: false,
	});
};

// Placeholder for future implementation
export const useDeployModel = () => {
	const { toast } = useToast();
	const { t } = useTranslation(["modelLab", "common"]);
	return useMutation<{ success: boolean; message: string }, Error, string>({
		mutationFn: async (modelId: string) => {
			// This would call a backend endpoint like POST /api/v1/models/{model_id}/deploy
			console.log(`Deploying model ${modelId}...`);
			await new Promise((res) => setTimeout(res, 1000)); // Simulate API call
			return { success: true, message: `Model ${modelId} deployed.` };
		},
		onSuccess: (data) => {
			toast({
				title: t("modelLab:deploymentSuccessTitle"),
				description: t("modelLab:deploymentSuccessDescription", {
					modelId: data.message.split(" ")[1],
				}),
			});
		},
		onError: (error) => {
			toast({
				variant: "destructive",
				title: t("modelLab:deploymentFailedTitle"),
				description: error.message,
			});
		},
	});
};

// --- HOOK FOR STARTING ML STRATEGY IN LIVE ---
export const useStartMlStrategy = () => {
	const queryClient = useQueryClient();
	const { toast } = useToast();
	const { t } = useTranslation(["modelLab", "common"]);
	// We reuse the same endpoint and request type as for regular strategies
	return useMutation<unknown, Error, StrategyRunRequest>({
		mutationFn: (data) =>
			apiClient<unknown>("/strategies", {
				method: "POST",
				body: JSON.stringify(data),
			}),
		onSuccess: () => {
			queryClient.invalidateQueries({ queryKey: ["strategies"] });
			toast({
				title: t("modelLab:mlStrategyStartSuccessTitle"),
				description: t("modelLab:mlStrategyStartSuccessDescription"),
			});
		},
		onError: (error) => {
			toast({
				variant: "destructive",
				title: t("modelLab:mlStrategyStartFailedTitle"),
				description: error.message,
			});
		},
	});
};

// --- For DELETING configuration ---
export const useDeleteStrategyConfig = () => {
	const queryClient = useQueryClient();
	const { toast } = useToast();
	const { t } = useTranslation(["common"]);
	return useMutation<void, Error, string>({
		mutationFn: (configId: string) =>
			apiClient(`/strategies/config/${configId}`, { method: "DELETE" }),
		onSuccess: () => {
			queryClient.invalidateQueries({ queryKey: ["strategyConfigsList"] });
			queryClient.invalidateQueries({ queryKey: ["strategies"] });
			toast({
				title: t("common:strategyConfigDeleteSuccessTitle"),
				description: t("common:strategyConfigDeleteSuccessDescription"),
			});
		},
		onError: (error) => {
			toast({
				variant: "destructive",
				title: t("common:strategyConfigDeleteFailedTitle"),
				description: error.message,
			});
		},
	});
};

export const useClosePosition = () => {
	const queryClient = useQueryClient();
	const { toast } = useToast();
	const { t } = useTranslation(["common"]);
	return useMutation<unknown, Error, { symbol: string; apiKeyId?: number }>({
		// Mutation function sends a DELETE request to the /positions/<symbol> endpoint
		mutationFn: ({ symbol, apiKeyId }) => {
			const url = apiKeyId !== undefined ? `/positions/${symbol}?api_key_id=${apiKeyId}` : `/positions/${symbol}`;
			return apiClient(url, { method: "DELETE" });
		},
		onSuccess: (_, { symbol }) => {
			toast({
				title: t("common:closePositionSuccessTitle"),
				description: t("common:closePositionSuccessDescription", { symbol }),
			});
			// Force update the position list after sending the command
			// Give a small delay so the backend has time to process the command
			setTimeout(() => {
				queryClient.invalidateQueries({ queryKey: ["positions"] });
			}, 1500);
		},
		onError: (error) => {
			toast({
				variant: "destructive",
				title: t("common:closePositionFailedTitle"),
				description: error.message,
			});
		},
	});
};

export const useShareBacktest = () => {
	return useMutation<ShareBacktestResponse, Error, ShareBacktestPayload>({
		mutationFn: ({ runId, ...payload }) =>
			apiClient<ShareBacktestResponse>(`/backtests/${runId}/share`, {
				method: "POST",
				body: JSON.stringify(payload),
			}),
	});
};

export const useSharedBacktestData = (publicSlug: string | null) => {
	return useQuery<SharedBacktestData, Error>({
		queryKey: ["sharedBacktest", publicSlug],
		queryFn: () => apiClient<SharedBacktestData>(`/shared/${publicSlug}`),
		enabled: !!publicSlug,
		staleTime: 5 * 60 * 1000, // Cache for 5 minutes
	});
};

export const useShareTrade = () => {
	return useMutation<ShareTradeResponse, Error, ShareTradePayload>({
		mutationFn: ({ tradeId, ...payload }) =>
			apiClient<ShareTradeResponse>(`/trades/${tradeId}/share`, {
				method: "POST",
				body: JSON.stringify(payload),
			}),
	});
};

export const useSharedTradeData = (publicSlug: string | null) => {
	return useQuery<SharedTradeData, Error>({
		queryKey: ["sharedTrade", publicSlug],
		queryFn: () => apiClient<SharedTradeData>(`/shared/trade/${publicSlug}`),
		enabled: !!publicSlug,
		staleTime: 5 * 60 * 1000, // Cache for 5 minutes
	});
};

// --- Admin Panel API Hooks ---

export const useAdminGetUsers = (
	page: number,
	pageSize: number,
	search?: string,
	plan?: string,
) => {
	return useQuery<{ users: AdminUser[]; total: number }, Error>({
		queryKey: ["adminUsers", page, pageSize, search, plan],
		queryFn: () => {
			const params = new URLSearchParams({
				skip: String((page - 1) * pageSize),
				limit: String(pageSize),
			});
			if (search) params.append("search", search);
			if (plan) params.append("plan", plan);
			return apiClient(`/admin/users?${params.toString()}`);
		},
		placeholderData: keepPreviousData,
	});
};

export const useAdminDashboardStats = () => {
	return useQuery<DashboardStats, Error>({
		queryKey: ["adminDashboardStats"],
		queryFn: () => apiClient<DashboardStats>("/admin/dashboard/stats"),
		staleTime: 60000, // Cache for 1 minute
	});
};

export const useAdminErrorLogs = (
	limit: number = 100,
	level: "ERROR" | "WARNING" = "ERROR",
) => {
	return useQuery<LogEntry[], Error>({
		queryKey: ["adminErrorLogs", limit, level],
		queryFn: () =>
			apiClient<LogEntry[]>(`/admin/logs/errors?limit=${limit}&level=${level}`),
		staleTime: 30000, // Cache for 30 seconds
	});
};

export const useAdminUserDetails = (userId: number) => {
	return useQuery<AdminUserExtendedDetails, Error>({
		queryKey: ["adminUserDetails", userId],
		queryFn: () =>
			apiClient<AdminUserExtendedDetails>(`/admin/users/${userId}/details`),
		enabled: !!userId,
	});
};

export const useAdminUpdateUser = () => {
	const queryClient = useQueryClient();
	const { toast } = useToast();
	const { t } = useTranslation(["admin", "common"]);
	return useMutation<
		AdminUser,
		Error,
		{ userId: number; payload: AdminUserUpdatePayload }
	>({
		mutationFn: ({ userId, payload }) =>
			apiClient(`/admin/users/${userId}`, {
				method: "PUT",
				body: JSON.stringify(payload),
			}),
		onSuccess: () => {
			toast({
				title: t("admin:userUpdateSuccessTitle"),
				description: t("admin:userUpdateSuccessDescription"),
			});
			queryClient.invalidateQueries({ queryKey: ["adminUsers"] });
		},
		onError: (error) => {
			toast({
				variant: "destructive",
				title: t("admin:userUpdateFailedTitle"),
				description: error.message,
			});
		},
	});
};

export const useAdminIssueBonus = () => {
	const { toast } = useToast();
	const { t } = useTranslation(["admin", "common"]);
	// Specify that `data` will be an object with a `message` field
	return useMutation<
		{ message: string },
		Error,
		{ userId: number; payload: AdminBonusPayload }
	>({
		mutationFn: ({ userId, payload }) =>
			// apiClient will return { message: string }
			apiClient<{ message: string }>(`/admin/users/${userId}/bonuses`, {
				method: "POST",
				body: JSON.stringify(payload),
			}),
		onSuccess: (data) => {
			toast({
				title: t("admin:bonusIssueSuccessTitle"),
				description: data.message,
			});
		},
		onError: (error) => {
			toast({
				variant: "destructive",
				title: t("admin:bonusIssueFailedTitle"),
				description: error.message,
			});
		},
	});
};

export const useImpersonateUser = () => {
	const { toast } = useToast();
	const { t } = useTranslation(["admin", "common"]);
	return useMutation<ImpersonateToken, Error, number>({
		mutationFn: (userId: number) =>
			apiClient(`/admin/users/${userId}/impersonate`, { method: "POST" }),
		onError: (error) => {
			toast({
				variant: "destructive",
				title: t("admin:impersonationFailedTitle"),
				description: error.message,
			});
		},
	});
};

export const useAvailableBonuses = () => {
	return useQuery<AvailableBonus[], Error>({
		queryKey: ["availableBonuses"],
		queryFn: () => apiClient<AvailableBonus[]>("/admin/bonuses/available"),
		staleTime: Infinity, // The list of bonuses changes rarely, cache forever
	});
};

export const useAdminFoundationStats = (
	sourceType: "backtest" | "live" | "paper",
) => {
	return useQuery<FoundationStat[], Error>({
		queryKey: ["adminFoundationStats", sourceType],
		queryFn: () =>
			apiClient<FoundationStat[]>(
				`/admin/analytics/foundations?source_type=${sourceType}`,
			),
	});
};

export const useAdminMarketSentiment = (
	sourceType: "backtest" | "live" | "paper",
) => {
	return useQuery<MarketSentimentStat[], Error>({
		queryKey: ["adminMarketSentiment", sourceType],
		queryFn: () =>
			apiClient<MarketSentimentStat[]>(
				`/admin/analytics/market-sentiment?source_type=${sourceType}`,
			),
	});
};

export const useAdminSystemMetrics = () => {
	return useQuery<SystemMetrics, Error>({
		queryKey: ["adminSystemMetrics"],
		queryFn: () => apiClient<SystemMetrics>("/admin/health/metrics"),
		staleTime: 30000, // Cache for 30 seconds
	});
};

// --- Support Management (Admin) ---

export const useAdminTickets = (status?: string, category?: string) => {
	return useQuery<AdminSupportTicket[], Error>({
		queryKey: ["admin", "support", "tickets", status, category],
		queryFn: () => {
			const params = new URLSearchParams();
			if (status) params.append("status", status);
			if (category) params.append("category", category);
			return apiClient<AdminSupportTicket[]>(
				`/admin/support/tickets?${params.toString()}`,
			);
		},
	});
};

export const useAdminUpdateTicket = () => {
	const queryClient = useQueryClient();
	const { toast } = useToast();
	return useMutation<
		SupportTicket,
		Error,
		{ ticketId: string; payload: SupportTicketUpdate }
	>({
		mutationFn: ({ ticketId, payload }) =>
			apiClient<SupportTicket>(`/admin/support/tickets/${ticketId}`, {
				method: "PATCH",
				body: JSON.stringify(payload),
			}),
		onSuccess: () => {
			toast({ title: "Ticket Updated" });
			queryClient.invalidateQueries({
				queryKey: ["admin", "support", "tickets"],
			});
		},
		onError: (error) => {
			toast({
				variant: "destructive",
				title: "Update Failed",
				description: error.message,
			});
		},
	});
};

// --- Affiliate Management (Admin) ---

export const useAdminAffiliates = (page: number, pageSize: number) => {
	return useQuery<PaginatedAdminUsers>({
		queryKey: ["admin", "affiliates", "list", page, pageSize],
		queryFn: () => {
			const skip = (page - 1) * pageSize;
			return apiClient<PaginatedAdminUsers>(
				`/admin/affiliates?skip=${skip}&limit=${pageSize}`,
			);
		},
		placeholderData: keepPreviousData,
	});
};

export const useAdminAffiliateCommissions = (
	userId: number,
	page: number,
	pageSize: number,
) => {
	return useQuery<PaginatedAdminAffiliateCommissions>({
		queryKey: ["admin", "affiliates", "commissions", userId, page, pageSize],
		queryFn: () =>
			apiClient<PaginatedAdminAffiliateCommissions>(
				`/admin/affiliates/${userId}/commissions?page=${page}&page_size=${pageSize}`,
			),
		placeholderData: keepPreviousData,
		enabled: !!userId,
	});
};

export const useAdminAffiliateReferrals = (
	userId: number,
	page: number,
	pageSize: number,
) => {
	return useQuery<PaginatedAdminAffiliateReferrals>({
		queryKey: ["admin", "affiliates", "referrals", userId, page, pageSize],
		queryFn: () =>
			apiClient<PaginatedAdminAffiliateReferrals>(
				`/admin/affiliates/${userId}/referrals?page=${page}&page_size=${pageSize}`,
			),
		placeholderData: keepPreviousData,
		enabled: !!userId,
	});
};

export const useAdminPayouts = (
	page: number,
	pageSize: number,
	status?: string,
) => {
	return useQuery<PaginatedAdminAffiliatePayouts>({
		queryKey: ["admin", "payouts", page, pageSize, status],
		queryFn: () => {
			const skip = (page - 1) * pageSize;
			const statusParam = status && status !== "all" ? `&status=${status}` : "";
			return apiClient<PaginatedAdminAffiliatePayouts>(
				`/admin/payouts?skip=${skip}&limit=${pageSize}${statusParam}`,
			);
		},
		placeholderData: keepPreviousData,
	});
};

export const useAdminAffiliatePayouts = (
	userId: number,
	page: number,
	pageSize: number,
) => {
	return useQuery<PaginatedAffiliatePayouts>({
		queryKey: ["admin", "affiliates", "payouts", userId, page, pageSize],
		queryFn: () => {
			const skip = (page - 1) * pageSize;
			return apiClient<PaginatedAffiliatePayouts>(
				`/admin/affiliates/${userId}/payouts?skip=${skip}&limit=${pageSize}`,
			);
		},
		placeholderData: keepPreviousData,
		enabled: !!userId,
	});
};

export const useProcessAdminPayout = () => {
	const queryClient = useQueryClient();
	const { toast } = useToast();
	return useMutation<
		AffiliatePayout,
		Error,
		{ payoutId: string; payload: ProcessPayoutRequest }
	>({
		mutationFn: ({ payoutId, payload }) =>
			apiClient<AffiliatePayout>(`/admin/payouts/${payoutId}/process`, {
				method: "POST",
				body: JSON.stringify(payload),
			}),
		onSuccess: (data) => {
			toast({
				title: "Payout Processed",
				description: `Payout marked as ${data.status}.`,
			});
			queryClient.invalidateQueries({ queryKey: ["admin", "payouts"] });
			queryClient.invalidateQueries({ queryKey: ["admin", "affiliates"] });
		},
		onError: (error) => {
			toast({
				variant: "destructive",
				title: "Failed to process payout",
				description: error.message,
			});
		},
	});
};

// --- Affiliate Dashboard (Affiliate View) ---

export const useAffiliateDashboardStats = () => {
	return useQuery<AffiliateDashboardStats>({
		queryKey: ["affiliate", "dashboard", "stats"],
		queryFn: () => apiClient<AffiliateDashboardStats>("/affiliate/dashboard"),
	});
};

export const useAffiliateCommissions = (page: number, pageSize: number) => {
	return useQuery<PaginatedAffiliateCommissions>({
		queryKey: ["affiliate", "commissions", page, pageSize],
		queryFn: () =>
			apiClient<PaginatedAffiliateCommissions>(
				`/affiliate/commissions?page=${page}&page_size=${pageSize}`,
			),
		placeholderData: keepPreviousData,
	});
};

export const useAffiliateReferrals = (page: number, pageSize: number) => {
	return useQuery<PaginatedAffiliateReferrals>({
		queryKey: ["affiliate", "referrals", page, pageSize],
		queryFn: () =>
			apiClient<PaginatedAffiliateReferrals>(
				`/affiliate/referrals?page=${page}&page_size=${pageSize}`,
			),
		placeholderData: keepPreviousData,
	});
};

export const useAffiliatePayouts = (page: number, pageSize: number) => {
	return useQuery<PaginatedAffiliatePayouts>({
		queryKey: ["affiliate", "payouts", page, pageSize],
		queryFn: () =>
			apiClient<PaginatedAffiliatePayouts>(
				`/affiliate/payouts?page=${page}&page_size=${pageSize}`,
			),
		placeholderData: keepPreviousData,
	});
};

export const useUpdatePayoutDetails = () => {
	const queryClient = useQueryClient();
	const { toast } = useToast();
	const { t } = useTranslation(["affiliate", "common"]);
	return useMutation<unknown, Error, PayoutDetailsPayload>({
		mutationFn: (payload) =>
			apiClient("/affiliate/payout-details", {
				method: "POST",
				body: JSON.stringify(payload),
			}),
		onSuccess: () => {
			toast({
				title: t("affiliate:payoutDetailsUpdateSuccessTitle"),
				description: t("affiliate:payoutDetailsUpdateSuccessDescription"),
			});
			queryClient.invalidateQueries({
				queryKey: ["affiliate", "dashboard", "stats"],
			}); // Or a more specific query
		},
		onError: (error) => {
			toast({
				variant: "destructive",
				title: t("affiliate:payoutDetailsUpdateFailedTitle"),
				description: error.message,
			});
		},
	});
};

export const useRequestPayout = () => {
	const queryClient = useQueryClient();
	const { toast } = useToast();
	const { t } = useTranslation(["affiliate", "common"]);
	return useMutation<unknown, Error, void>({
		mutationFn: () =>
			apiClient("/affiliate/request-payout", { method: "POST" }),
		onSuccess: () => {
			toast({
				title: t("affiliate:payoutRequestSuccessTitle"),
				description: t("affiliate:payoutRequestSuccessDescription"),
			});
			queryClient.invalidateQueries({
				queryKey: ["affiliate", "dashboard", "stats"],
			});
			queryClient.invalidateQueries({ queryKey: ["affiliate", "payouts"] });
		},
		onError: (error) => {
			toast({
				variant: "destructive",
				title: t("affiliate:payoutRequestFailedTitle"),
				description: error.message,
			});
		},
	});
};

// --- HOOK FOR EQUITY CHART ---
export const usePortfolioEquity = (
	period: EquityPeriod,
	mode: "live" | "paper",
) => {
	return useQuery<[number, number][], Error>({
		queryKey: ["portfolioEquity", period, mode],
		queryFn: () =>
			apiClient<[number, number][]>(
				`/portfolio/equity?period=${period}&mode=${mode}`,
			),
		staleTime: 5 * 60 * 1000,
		refetchOnWindowFocus: false,
		// The hook will be active only if 'mode' is passed
		enabled: !!mode,
	});
};

export const useAchievements = () => {
	return useQuery<Achievement[], Error>({
		queryKey: ["achievements"],
		queryFn: () => apiClient<Achievement[]>("/achievements"),
	});
};

export const useUserAchievements = (userId: number | undefined) => {
	return useQuery<UserAchievement[], Error>({
		queryKey: ["userAchievements", userId],
		queryFn: () =>
			apiClient<UserAchievement[]>(`/users/${userId}/achievements`),
		enabled: !!userId,
	});
};

// === Genome Project API ===

export const useMyGenes = (limit: number = 100, offset: number = 0) => {
	return useQuery<UserGenesResponse, Error>({
		queryKey: ["genes", "my", limit, offset],
		queryFn: () =>
			apiClient<UserGenesResponse>(`/genes/my?limit=${limit}&offset=${offset}`),
	});
};

export const useGeneStats = () => {
	return useQuery<GeneStatsResponse, Error>({
		queryKey: ["genes", "stats"],
		queryFn: () => apiClient<GeneStatsResponse>("/genes/stats"),
	});
};

// === Evolution Tree API ===

export interface RootStrategy {
	id: string;
	name: string;
	generation: number;
	created_at: string;
	descendants_count?: number;
}

export interface StrategyNode {
	id: string;
	name: string;
	generation: number;
	source_mutation?: string;
	created_at?: string;
	is_current: boolean;
}

export interface StrategyEdge {
	from: string;
	to: string;
}

export interface StrategyLineageResponse {
	nodes: StrategyNode[];
	edges: StrategyEdge[];
	root_id: string;
}

export const useStrategyLineages = () => {
	return useQuery<RootStrategy[], Error>({
		queryKey: authScopedQueryKey("strategies", "lineages"),
		queryFn: () => apiClient<RootStrategy[]>("/strategies/lineages"),
	});
};

export const useStrategyLineage = (strategyId: string | null) => {
	return useQuery<StrategyLineageResponse, Error>({
		queryKey: authScopedQueryKey("strategies", "lineage", strategyId),
		queryFn: () =>
			apiClient<StrategyLineageResponse>(`/strategies/lineage/${strategyId}`),
		enabled: !!strategyId,
	});
};

// --- HOOK FOR RETRIEVING THE LIST OF AVAILABLE SYMBOLS ---
export const useGetAvailableSymbols = (
	query: string,
	options?: { enabled?: boolean },
) => {
	return useQuery<string[], Error>({
		queryKey: ["availableSymbols", query],
		queryFn: () => {
			// If there is a search query, add it
			const endpoint = query
				? `/diagnostics/available-symbols?q=${query}`
				: "/diagnostics/available-symbols";
			return apiClient<string[]>(endpoint);
		},
		// The hook will be active if `options.enabled` is explicitly true,
		// or if the user has started entering text.
		enabled: (options?.enabled ?? false) || query.length > 0,
		staleTime: 5 * 60 * 1000,
	});
};

export const useTestTelegramNotification = () => {
	const { toast } = useToast();
	// const { t } = useTranslation(['settings', 'common']); // Translation hook usage inside a custom hook might be tricky if context isn't available, but usually works.
	// To avoid potential issues if this file is just a library, I'll use hardcoded strings or assume t is available if I import it.
	// Ideally, messages should be passed or handled in component.
	// For now, simple toast messages.
	return useMutation<unknown, Error, string>({
		mutationFn: (chatId) =>
			apiClient("/notifications/test", {
				method: "POST",
				body: JSON.stringify({ chat_id: chatId }),
			}),
		onSuccess: () => {
			toast({
				title: "Test Notification Sent",
				description: "Please check your Telegram app.",
			});
		},
		onError: (error) => {
			toast({
				variant: "destructive",
				title: "Test Failed",
				description: error.message,
			});
		},
	});
};

// --- Phantom Trade Analysis Hooks ---

export const usePhantomStats = (params: { days?: number }) => {
	return useQuery<BEAnalysisStats, Error>({
		queryKey: ["phantomStats", params],
		queryFn: () => {
			const queryParams = new URLSearchParams();
			if (params.days) queryParams.append("days", String(params.days));
			return apiClient<BEAnalysisStats>(
				`/analytics/phantom/stats?${queryParams.toString()}`,
			);
		},
		staleTime: 5 * 60 * 1000,
	});
};

export const usePhantomTrades = (params: {
	limit?: number;
	skip?: number;
	symbol?: string;
	strategy?: string;
	status?: string;
}) => {
	return useQuery<PaginatedPhantomTradesResponse, Error>({
		queryKey: ["phantomTrades", params],
		queryFn: () => {
			const queryParams = new URLSearchParams();
			Object.entries(params).forEach(([key, value]) => {
				if (value !== undefined && value !== null && value !== "") {
					queryParams.append(key, String(value));
				}
			});
			return apiClient<PaginatedPhantomTradesResponse>(
				`/analytics/phantom/trades?${queryParams.toString()}`,
			);
		},
		staleTime: 1 * 60 * 1000,
	});
};

export const usePhantomScatterData = (params: { days?: number }) => {
	return useQuery<BEScatterDataResponse, Error>({
		queryKey: ["phantomScatterData", params],
		queryFn: () => {
			const queryParams = new URLSearchParams();
			if (params.days) queryParams.append("days", String(params.days));
			return apiClient<BEScatterDataResponse>(
				`/analytics/phantom/scatter-data?${queryParams.toString()}`,
			);
		},
		staleTime: 5 * 60 * 1000,
	});
};

export const useBlockRestrictions = () =>
	useQuery<BlockRestrictionsConfig, Error>({
		queryKey: ["blockRestrictions"],
		queryFn: async () => {
			try {
				const rawRestrictions = await apiClient<unknown>(
					"/config/block-restrictions",
				);
				return normalizeBlockRestrictions(rawRestrictions);
			} catch (error) {
				console.warn(
					"Failed to load block restrictions, using frontend fallback.",
					error,
				);
				return DEFAULT_BLOCK_RESTRICTIONS;
			}
		},
		placeholderData: DEFAULT_BLOCK_RESTRICTIONS,
		staleTime: 0,
		refetchOnWindowFocus: false,
	});

export const useUserTickets = () => {
	return useQuery<SupportTicket[], Error>({
		queryKey: ["userTickets"],
		queryFn: () => apiClient<SupportTicket[]>("/support/tickets"),
	});
};

export const useCreateSupportTicket = () => {
	const queryClient = useQueryClient();
	return useMutation<SupportTicket, Error, SupportTicketCreate>({
		mutationFn: (payload) =>
			apiClient<SupportTicket>("/support/ticket", {
				method: "POST",
				body: JSON.stringify(payload),
			}),
		onSuccess: () => {
			queryClient.invalidateQueries({ queryKey: ["userTickets"] });
		},
	});
};

export const useTicketMessages = (ticketId: string) => {
	return useQuery<SupportTicketMessage[], Error>({
		queryKey: ["ticketMessages", ticketId],
		queryFn: () =>
			apiClient<SupportTicketMessage[]>(
				`/support/tickets/${ticketId}/messages`,
			),
		enabled: !!ticketId,
		refetchInterval: 5000, // Poll every 5s for new messages
	});
};

export const useSendTicketMessage = () => {
	const queryClient = useQueryClient();
	return useMutation<
		SupportTicketMessage,
		Error,
		{ ticketId: string; payload: SupportTicketMessageCreate }
	>({
		mutationFn: ({ ticketId, payload }) =>
			apiClient<SupportTicketMessage>(`/support/tickets/${ticketId}/messages`, {
				method: "POST",
				body: JSON.stringify(payload),
			}),
		onSuccess: (_, variables) => {
			queryClient.invalidateQueries({
				queryKey: ["ticketMessages", variables.ticketId],
			});
			queryClient.invalidateQueries({ queryKey: ["userTickets"] });
			queryClient.invalidateQueries({
				queryKey: ["admin", "support", "tickets"],
			});
		},
	});
};

/**
 * Free-form mining statistics blob returned as `stats` by `/mining/status`.
 * The hub and the local node emit both snake_case and camelCase aliases for the
 * same values, so every known key is declared optional and unknown keys stay
 * `unknown` (they are never read untyped).
 */
export interface LocalMiningStats {
	eligibleExchanges?: string[];
	eligible_exchanges?: string[];
	rebateRates?: Record<string, number>;
	rebate_rates?: Record<string, number>;
	exchangeMultipliers?: Record<string, number>;
	exchange_multipliers?: Record<string, number>;
	dailyEmission?: number;
	daily_emission?: number;
	yourEpochReward?: number;
	your_epoch_reward?: number;
	epochTotalRebates?: number;
	epoch_total_rebates?: number;
	yourCumulativeRebates?: number;
	your_cumulative_rebates?: number;
	userCumulativeRebate?: number;
	user_cumulative_rebate?: number;
	cumulativeRebates?: number;
	totalDistributed?: number;
	serverTotalMined?: number;
	totalNodeMined?: number;
	serverTotalVolume?: number;
	userRatio?: number;
	yourVolumeShare?: number;
	yourDailyVolume?: number;
	serverDailyVolume?: number;
	operatorFeeBalance?: number;
	totalOperatorFeeCollected?: number;
	userMetrics?: Array<{
		username: string;
		userId: string;
		tradeVolume: number;
		estimatedRebate: number;
	}>;
	dailyHistory?: MiningDailyHistoryItem[];
	daily_history?: MiningDailyHistoryItem[];
	[key: string]: unknown;
}

export interface MiningDailyHistoryItem {
	date: string;
	reward: number;
	rebates?: number;
	tradesCount?: number;
	trades_count?: number;
}

export interface LocalMiningStatusResponse {
	isMiningEnabled: boolean;
	nodeUuid?: string;
	node_uuid?: string;
	nodeName?: string;
	registeredOnHub?: boolean;
	nodeReferralCode?: string;
	referrerNodeUuid?: string;
	referrer_node_uuid?: string;
	referrerReferralCode?: string;
	referrer_referral_code?: string;
	hasWelcomeBonus: boolean;
	totalMined: number;
	totalDistributed?: number;
	config?: Record<string, unknown>;
	stats?: LocalMiningStats;
	isGlobalMiningEnabled?: boolean;
	userRewardSharePercent?: number;
	userTradeVolume?: number;
	userEstimatedRebate?: number;
	userCumulativeRebate?: number;
	exchangeMultipliers?: Record<string, number>;
	exchange_multipliers?: Record<string, number>;
	dailyHistory?: MiningDailyHistoryItem[];
	daily_history?: MiningDailyHistoryItem[];
	epochNumber?: number;
	epoch_number?: number;
	launchDate?: string;
	launch_date?: string;
	// Defensive legacy wallet aliases read by the Mining Hub wallet badge
	// (canonical source: GET /node/wallet/status → WalletStatusResponse).
	walletAddress?: string;
	wallet_address?: string;
	payoutAddress?: string;
	nftPassType?: string;
	nft_pass_type?: string;
	nftMultiplierBonus?: number;
	nft_multiplier_bonus?: number;
	nftTokenId?: number;
	nft_token_id?: number;
	nftContractAddress?: string;
	nft_contract_address?: string;
	nftName?: string;
	nft_name?: string;
}

export interface MiningActivatePayload {
	referrerCode?: string;
	referrer_code?: string;
}

export interface NodeMiningConfigUpdate {
	isGlobalMiningEnabled: boolean;
	userRewardSharePercent: number;
}

export const useGetMiningStatus = () => {
	return useQuery<LocalMiningStatusResponse, Error>({
		queryKey: authScopedQueryKey("miningStatus"),
		queryFn: () => apiClient<LocalMiningStatusResponse>("/mining/status"),
	});
};

export const useActivateMining = () => {
	const queryClient = useQueryClient();
	return useMutation<LocalMiningStatusResponse, Error, MiningActivatePayload>({
		mutationFn: (payload) =>
			apiClient<LocalMiningStatusResponse>("/mining/activate", {
				method: "POST",
				body: JSON.stringify(payload),
			}),
		onSuccess: () => {
			queryClient.invalidateQueries({ queryKey: authScopedQueryKey("miningStatus") });
		},
	});
};

export interface WalletNoncePayload {
	address: string;
}

export interface WalletNonceResponse {
	nonce: string;
	message: string;
}

export interface WalletVerifyPayload {
	address: string;
	signature: string;
	nonce: string;
	message?: string;
	referrer_code?: string;
}

export interface WalletVerifyResponse {
	walletAddress: string;
	nodeUuid: string;
	status: string;
}

export interface WalletStatusResponse {
	walletAddress?: string;
	nodeUuid?: string;
	walletConfigured: boolean;
}

export const useWalletNonce = () => {
	return useMutation<WalletNonceResponse, Error, WalletNoncePayload>({
		mutationFn: (payload) =>
			apiClient<WalletNonceResponse>("/node/wallet/nonce", {
				method: "POST",
				body: JSON.stringify(payload),
			}),
	});
};

export const useWalletVerify = () => {
	const queryClient = useQueryClient();
	return useMutation<WalletVerifyResponse, Error, WalletVerifyPayload>({
		mutationFn: (payload) =>
			apiClient<WalletVerifyResponse>("/node/wallet/verify", {
				method: "POST",
				body: JSON.stringify(payload),
			}),
		onSuccess: () => {
			queryClient.invalidateQueries({ queryKey: authScopedQueryKey("miningStatus") });
			queryClient.invalidateQueries({ queryKey: authScopedQueryKey("walletStatus") });
		},
	});
};

export const useWalletStatus = () => {
	return useQuery<WalletStatusResponse, Error>({
		queryKey: authScopedQueryKey("walletStatus"),
		queryFn: () => apiClient<WalletStatusResponse>("/node/wallet/status"),
	});
};

export const useDisconnectWallet = () => {
	const queryClient = useQueryClient();
	return useMutation<{ success: boolean }, Error>({
		mutationFn: () =>
			apiClient<{ success: boolean }>("/node/wallet/disconnect", {
				method: "POST",
			}),
		onSuccess: () => {
			queryClient.invalidateQueries({ queryKey: authScopedQueryKey("miningStatus") });
			queryClient.invalidateQueries({ queryKey: authScopedQueryKey("walletStatus") });
		},
	});
};


export const useDeactivateMining = () => {
	const queryClient = useQueryClient();
	return useMutation<{ success: boolean; message: string }, Error>({
		mutationFn: () =>
			apiClient<{ success: boolean; message: string }>("/mining/deactivate", {
				method: "POST",
			}),
		onSuccess: () => {
			queryClient.invalidateQueries({ queryKey: authScopedQueryKey("miningStatus") });
		},
	});
};

export const useGetNodeMiningConfig = () => {
	return useQuery<NodeMiningConfigUpdate, Error>({
		queryKey: authScopedQueryKey("nodeMiningConfig"),
		queryFn: () => apiClient<NodeMiningConfigUpdate>("/mining/node-config"),
	});
};

export const useUpdateNodeMiningConfig = () => {
	const queryClient = useQueryClient();
	return useMutation<NodeMiningConfigUpdate, Error, NodeMiningConfigUpdate>({
		mutationFn: (payload) =>
			apiClient<NodeMiningConfigUpdate>("/mining/node-config", {
				method: "PUT",
				body: JSON.stringify(payload),
			}),
		onSuccess: () => {
			queryClient.invalidateQueries({ queryKey: authScopedQueryKey("nodeMiningConfig") });
			queryClient.invalidateQueries({ queryKey: authScopedQueryKey("miningStatus") });
		},
	});
};

/** Acknowledgement returned by the hub admin maintenance endpoints
 *  (`POST /hub/mining/config`, `POST /hub/mining/process-epoch`). */
export interface HubAdminActionResult {
	status: string;
	message: string;
}

export const useGetHubMiningConfig = (enabled: boolean = true) => {
	return useQuery<HubMiningConfig, Error>({
		queryKey: authScopedQueryKey("hubMiningConfig"),
		queryFn: () => apiClient<HubMiningConfig>("/hub/mining/config"),
		enabled,
	});
};

export const useUpdateHubMiningConfig = () => {
	const queryClient = useQueryClient();
	return useMutation<HubAdminActionResult, Error, HubMiningConfigUpdate>({
		mutationFn: (payload) =>
			apiClient<HubAdminActionResult>("/hub/mining/config", {
				method: "POST",
				body: JSON.stringify(payload),
			}),
		onSuccess: () => {
			queryClient.invalidateQueries({ queryKey: authScopedQueryKey("hubMiningConfig") });
			queryClient.invalidateQueries({ queryKey: authScopedQueryKey("miningStatus") });
		},
	});
};

export interface MiningAnalyticsParams {
	dateFrom?: string;
	dateTo?: string;
}

export const useGetMiningAnalytics = (
	params?: MiningAnalyticsParams,
	enabled: boolean = true,
) => {
	const searchParams = new URLSearchParams();
	if (params?.dateFrom) searchParams.set("date_from", params.dateFrom);
	if (params?.dateTo) searchParams.set("date_to", params.dateTo);
	const queryStr = searchParams.toString() ? `?${searchParams.toString()}` : "";

	return useQuery<MiningAnalyticsSummaryResponse, Error>({
		queryKey: authScopedQueryKey("miningAnalytics", params?.dateFrom, params?.dateTo),
		queryFn: () => apiClient<MiningAnalyticsSummaryResponse>(`/hub/mining/analytics${queryStr}`),
		enabled,
		staleTime: 30000,
	});
};

export interface MiningAnalyticsTradesParams {
	page?: number;
	limit?: number;
	dateFrom?: string;
	dateTo?: string;
	exchange?: string;
	statusFilter?: string;
	search?: string;
	nodeUuid?: string;
}

export const useGetMiningAnalyticsTrades = (
	params: MiningAnalyticsTradesParams,
	enabled: boolean = true,
) => {
	const searchParams = new URLSearchParams();
	if (params.page) searchParams.set("page", String(params.page));
	if (params.limit) searchParams.set("limit", String(params.limit));
	if (params.dateFrom) searchParams.set("date_from", params.dateFrom);
	if (params.dateTo) searchParams.set("date_to", params.dateTo);
	if (params.exchange && params.exchange !== "ALL") searchParams.set("exchange", params.exchange);
	if (params.statusFilter && params.statusFilter !== "ALL") searchParams.set("status_filter", params.statusFilter);
	if (params.search?.trim()) searchParams.set("search", params.search.trim());
	if (params.nodeUuid) searchParams.set("node_uuid", params.nodeUuid);
	const queryStr = searchParams.toString() ? `?${searchParams.toString()}` : "";

	return useQuery<MiningAnalyticsTradesResponse, Error>({
		queryKey: authScopedQueryKey("miningAnalyticsTrades", params),
		queryFn: () => apiClient<MiningAnalyticsTradesResponse>(`/hub/mining/analytics/trades${queryStr}`),
		enabled,
		placeholderData: keepPreviousData,
	});
};


export interface MiningReferralItem {
	id: string;
	name: string;
	createdAt: string;
	tradeVolumeUsdt: number;
	totalMinedDepth: number;
	referralBonusEarned: number;
	hasWelcomeBonus: boolean;
	status: "active" | "idle";
}

export interface MiningReferralsResponse {
	totalInvited: number;
	activeReferrals: number;
	totalReferralRewardsDepth: number;
	totalReferralVolumeUsdt: number;
	referrals: MiningReferralItem[];
}

export const useGetMiningReferrals = (enabled: boolean = true) => {
	return useQuery<MiningReferralsResponse, Error>({
		queryKey: authScopedQueryKey("miningReferrals"),
		queryFn: () => apiClient<MiningReferralsResponse>("/mining/referrals"),
		enabled,
	});
};

export interface MiningTradeItem {
	id: string;
	userId?: number;
	username?: string;
	nodeUuid: string;
	symbol: string;
	direction: string;
	exchangeId?: string;
	marketType?: string;
	tradeVolumeUsdt: number;
	verificationStatus: string;
	verificationError?: string;
	verifiedVolumeUsdt?: number;
	isMiningEligible?: boolean;
	isOwnTrade?: boolean;
	score?: number;
	rewardTokens: number;
	miningMultiplier?: number;
	nftPassType?: string;
	nftMultiplierBonus?: number;
	createdAt: string;
}

export interface NftRefreshResponse {
	success: boolean;
	wallet?: string;
	has_nft?: boolean;
	token_id?: number | null;
	tier?: string | null;
	name?: string | null;
	bonus_multiplier?: number;
	message?: string;
}

export const useRefreshNftStatus = () => {
	const queryClient = useQueryClient();
	return useMutation<NftRefreshResponse, Error, void>({
		mutationFn: () =>
			apiClient<NftRefreshResponse>("/mining/nft/refresh", {
				method: "POST",
			}),
		onSuccess: () => {
			queryClient.invalidateQueries({ queryKey: authScopedQueryKey("miningStatus") });
			queryClient.invalidateQueries({ queryKey: authScopedQueryKey("miningTrades") });
		},
	});
};

export interface MiningTradesResponse {
	total: number;
	page: number;
	limit: number;
	totalPages: number;
	items: MiningTradeItem[];
}

export interface MiningTradesParams {
	page?: number;
	limit?: number;
	userId?: number;
	status?: string;
	exchange?: string;
	search?: string;
	scope?: "all" | "my" | "referrals";
}

export const useGetMiningTrades = (params: MiningTradesParams = {}, enabled: boolean = true) => {
	const searchParams = new URLSearchParams();
	if (params.page) searchParams.set("page", params.page.toString());
	if (params.limit) searchParams.set("limit", params.limit.toString());
	if (params.userId) searchParams.set("user_id", params.userId.toString());
	if (params.status && params.status !== "ALL") searchParams.set("status", params.status);
	if (params.exchange && params.exchange !== "all") searchParams.set("exchange", params.exchange);
	if (params.search) searchParams.set("search", params.search);
	if (params.scope && params.scope !== "all") searchParams.set("scope", params.scope);

	const queryString = searchParams.toString();
	const path = `/mining/trades${queryString ? `?${queryString}` : ""}`;

	return useQuery<MiningTradesResponse, Error>({
		queryKey: authScopedQueryKey("miningTrades", params),
		queryFn: () => apiClient<MiningTradesResponse>(path),
		enabled,
	});
};

export const useTriggerMiningEpoch = () => {
	const queryClient = useQueryClient();
	return useMutation<HubAdminActionResult, Error, string | undefined>({
		mutationFn: (epochDate) =>
			apiClient<HubAdminActionResult>("/hub/mining/process-epoch", {
				method: "POST",
				body: epochDate ? JSON.stringify({ epoch_date: epochDate }) : undefined,
			}),
		onSuccess: () => {
			queryClient.invalidateQueries({ queryKey: authScopedQueryKey("hubMiningConfig") });
			queryClient.invalidateQueries({ queryKey: authScopedQueryKey("miningStatus") });
		},
	});
};

export interface ImportBybitXlsxResult {
	success: boolean;
	stats: {
		total_rows: number;
		matched_nodes: number;
		verified_reports: number;
		skipped_gated_reports: number;
		total_rebate_distributed: number;
		dates_processed: string[];
	};
	message: string;
}

export const useImportBybitXlsx = () => {
	const queryClient = useQueryClient();
	return useMutation<
		ImportBybitXlsxResult,
		Error,
		{ file: File; dryRun?: boolean }
	>({
		mutationFn: async ({ file, dryRun = false }) => {
			const formData = new FormData();
			formData.append("file", file);
			formData.append("dry_run", String(dryRun));
			return apiClient<ImportBybitXlsxResult>("/mining/admin/import-bybit-xlsx", {
				method: "POST",
				body: formData,
			});
		},
		onSuccess: () => {
			queryClient.invalidateQueries({ queryKey: authScopedQueryKey("miningStatus") });
			queryClient.invalidateQueries({ queryKey: authScopedQueryKey("miningTrades") });
			queryClient.invalidateQueries({ queryKey: authScopedQueryKey("hubMiningConfig") });
		},
	});
};

export interface ImportWeexXlsxResult {
	success: boolean;
	stats: {
		total_groups: number;
		matched_groups: number;
		unmatched_groups: { uid: string; symbol: string; date: string; reason: string }[];
		verified_reports: number;
		skipped_gated_reports: number;
		total_volume_verified: number;
		total_rebate_distributed: number;
		dates_processed: string[];
	};
	message: string;
}

export const useImportWeexXlsx = () => {
	const queryClient = useQueryClient();
	return useMutation<
		ImportWeexXlsxResult,
		Error,
		{ file: File; dryRun?: boolean; marketType?: string }
	>({
		mutationFn: async ({ file, dryRun = false, marketType = "futures" }) => {
			const formData = new FormData();
			formData.append("file", file);
			formData.append("dry_run", String(dryRun));
			formData.append("market_type", marketType);
			return apiClient<ImportWeexXlsxResult>("/mining/admin/import-weex-xlsx", {
				method: "POST",
				body: formData,
			});
		},
		onSuccess: () => {
			queryClient.invalidateQueries({ queryKey: authScopedQueryKey("miningStatus") });
			queryClient.invalidateQueries({ queryKey: authScopedQueryKey("miningTrades") });
			queryClient.invalidateQueries({ queryKey: authScopedQueryKey("hubMiningConfig") });
		},
	});
};

// --- Admin Plans & AI Configuration API Hooks ---

export const useAdminPlansConfig = () => {
	return useQuery<AdminPlansConfig, Error>({
		queryKey: authScopedQueryKey("adminPlansConfig"),
		queryFn: () => apiClient<AdminPlansConfig>("/admin/plans/config"),
	});
};

export const useAdminUpdatePlansConfig = () => {
	const queryClient = useQueryClient();
	const { toast } = useToast();
	return useMutation<AdminPlansConfig, Error, AdminPlansConfig>({
		mutationFn: (payload) =>
			apiClient<AdminPlansConfig>("/admin/plans/config", {
				method: "PUT",
				body: JSON.stringify(payload),
			}),
		onSuccess: () => {
			toast({
				title: "Plans Updated",
				description: "Subscription plans and billing configuration successfully saved.",
			});
			queryClient.invalidateQueries({ queryKey: authScopedQueryKey("adminPlansConfig") });
			queryClient.invalidateQueries({ queryKey: ["plans"] });
		},
		onError: (error) => {
			toast({
				variant: "destructive",
				title: "Error Saving Plans",
				description: error.message,
			});
		},
	});
};

export const useAdminResetPlansConfig = () => {
	const queryClient = useQueryClient();
	const { toast } = useToast();
	return useMutation<AdminPlansConfig, Error, void>({
		mutationFn: () =>
			apiClient<AdminPlansConfig>("/admin/plans/reset-defaults", {
				method: "POST",
			}),
		onSuccess: () => {
			toast({
				title: "Reset Successful",
				description: "Plans configuration reset to baseline YAML defaults.",
			});
			queryClient.invalidateQueries({ queryKey: authScopedQueryKey("adminPlansConfig") });
			queryClient.invalidateQueries({ queryKey: ["plans"] });
		},
		onError: (error) => {
			toast({
				variant: "destructive",
				title: "Reset Failed",
				description: error.message,
			});
		},
	});
};

export const useAdminAISettings = () => {
	return useQuery<AdminAISettings, Error>({
		queryKey: authScopedQueryKey("adminAISettings"),
		queryFn: () => apiClient<AdminAISettings>("/admin/ai/settings"),
	});
};

export const useAdminUpdateAISettings = () => {
	const queryClient = useQueryClient();
	const { toast } = useToast();
	return useMutation<AdminAISettings, Error, AdminAISettingsUpdate>({
		mutationFn: (payload) =>
			apiClient<AdminAISettings>("/admin/ai/settings", {
				method: "PUT",
				body: JSON.stringify(payload),
			}),
		onSuccess: () => {
			toast({
				title: "AI Settings Saved",
				description: "AI provider, model, and endpoint configuration successfully updated.",
			});
			queryClient.invalidateQueries({ queryKey: authScopedQueryKey("adminAISettings") });
		},
		onError: (error) => {
			toast({
				variant: "destructive",
				title: "Error Saving AI Settings",
				description: error.message,
			});
		},
	});
};


export const useAdminTestAIConnection = () => {
	return useMutation<AdminAITestResponse, Error, AdminAITestRequest>({
		mutationFn: (payload) =>
			apiClient<AdminAITestResponse>("/admin/ai/test", {
				method: "POST",
				body: JSON.stringify(payload),
			}),
	});
};

// =========================================================================
// Two-Factor Authentication (2FA) Hooks
// =========================================================================

export const useTotpStatus = () => {
	return useQuery<TotpStatusResponse, Error>({
		queryKey: authScopedQueryKey("totpStatus"),
		queryFn: async () => {
			const res = await apiClient<TotpStatusResponse>("/auth/2fa/status");
			return unwrapData(res);
		},
	});
};

export const useSetupTotp = () => {
	return useMutation<TotpSetupResponse, Error>({
		mutationFn: async () => {
			const res = await apiClient<TotpSetupResponse>("/auth/2fa/setup", {
				method: "POST",
			});
			return unwrapData(res);
		},
	});
};

export const useConfirmTotp = () => {
	const queryClient = useQueryClient();
	return useMutation<TotpConfirmResponse, Error, { secret: string; code: string }>({
		mutationFn: async (payload) => {
			const res = await apiClient<TotpConfirmResponse>("/auth/2fa/confirm", {
				method: "POST",
				body: JSON.stringify(payload),
			});
			return unwrapData(res);
		},
		onSuccess: () => {
			queryClient.invalidateQueries({ queryKey: authScopedQueryKey("totpStatus") });
			queryClient.invalidateQueries({ queryKey: ["user"] });
		},
	});
};

export const useDisableTotp = () => {
	const queryClient = useQueryClient();
	return useMutation<{ message: string }, Error, TotpDisablePayload>({
		mutationFn: async (payload) => {
			const res = await apiClient<{ message: string }>("/auth/2fa/disable", {
				method: "POST",
				body: JSON.stringify(payload),
			});
			return unwrapData(res);
		},
		onSuccess: () => {
			queryClient.invalidateQueries({ queryKey: authScopedQueryKey("totpStatus") });
			queryClient.invalidateQueries({ queryKey: ["user"] });
		},
	});
};

export const useRegenerateBackupCodes = () => {
	const queryClient = useQueryClient();
	return useMutation<TotpBackupCodesResponse, Error, TotpRegenerateBackupCodesPayload>({
		mutationFn: async (payload) => {
			const res = await apiClient<TotpBackupCodesResponse>("/auth/2fa/regenerate-backup-codes", {
				method: "POST",
				body: JSON.stringify(payload),
			});
			return unwrapData(res);
		},
		onSuccess: () => {
			queryClient.invalidateQueries({ queryKey: authScopedQueryKey("totpStatus") });
		},
	});
};

// --- Universal Promo Campaign & Quests Hooks ---
export const useGetPromoStatus = (options?: { refetchInterval?: number; nodeUuid?: string }) => {
	return useQuery<PromoStatusResponse, Error>({
		queryKey: authScopedQueryKey("promoStatus", options?.nodeUuid || ""),
		queryFn: async () => {
			const query = options?.nodeUuid ? `?node_uuid=${encodeURIComponent(options.nodeUuid)}` : "";
			const res = await apiClient<PromoStatusResponse>(`/hub/promo/status${query}`);
			return unwrapData(res);
		},
		refetchInterval: options?.refetchInterval ?? 15000,
	});
};

export const useGetPromoLeaderboard = (options?: { refetchInterval?: number; nodeUuid?: string }) => {
	return useQuery<PromoLeaderboardResponse, Error>({
		queryKey: authScopedQueryKey("promoLeaderboard", options?.nodeUuid || ""),
		queryFn: async () => {
			const query = options?.nodeUuid ? `?node_uuid=${encodeURIComponent(options.nodeUuid)}` : "";
			const res = await apiClient<PromoLeaderboardResponse>(`/hub/promo/leaderboard${query}`);
			return unwrapData(res);
		},
		refetchInterval: options?.refetchInterval ?? 30000,
	});
};


export const useClaimPromoQuest = () => {
	const queryClient = useQueryClient();
	return useMutation<PromoClaimResponse, Error, PromoClaimRequest>({
		mutationFn: async (payload) => {
			const res = await apiClient<PromoClaimResponse>("/hub/promo/claim", {
				method: "POST",
				body: JSON.stringify(payload),
			});
			return unwrapData(res);
		},
		onSuccess: () => {
			queryClient.invalidateQueries({ queryKey: authScopedQueryKey("promoStatus") });
			queryClient.invalidateQueries({ queryKey: authScopedQueryKey("miningStatus") });
		},
	});
};

export const useGetAdminPromoCampaigns = (enabled: boolean = true) => {
	return useQuery<PromoCampaignAdmin[], Error>({
		queryKey: authScopedQueryKey("adminPromoCampaigns"),
		queryFn: async () => {
			const res = await apiClient<PromoCampaignAdmin[]>("/hub/promo/admin/campaigns");
			return unwrapData(res);
		},
		enabled,
	});
};

export const useCreateOrUpdatePromoCampaign = () => {
	const queryClient = useQueryClient();
	return useMutation<PromoCampaignAdmin, Error, PromoCampaignUpsertPayload>({
		mutationFn: async (payload) => {
			const res = await apiClient<PromoCampaignAdmin>("/hub/promo/admin/campaigns", {
				method: "POST",
				body: JSON.stringify(payload),
			});
			return unwrapData(res);
		},
		onSuccess: () => {
			queryClient.invalidateQueries({ queryKey: authScopedQueryKey("adminPromoCampaigns") });
			queryClient.invalidateQueries({ queryKey: authScopedQueryKey("promoStatus") });
		},
	});
};

export const useDeletePromoCampaign = () => {
	const queryClient = useQueryClient();
	return useMutation<{ success: boolean; message: string }, Error, string>({
		mutationFn: async (campaignId: string) => {
			const res = await apiClient<{ success: boolean; message: string }>(
				`/hub/promo/admin/campaigns/${encodeURIComponent(campaignId)}`,
				{
					method: "DELETE",
				},
			);
			return unwrapData(res);
		},
		onSuccess: () => {
			queryClient.invalidateQueries({ queryKey: authScopedQueryKey("adminPromoCampaigns") });
			queryClient.invalidateQueries({ queryKey: authScopedQueryKey("promoStatus") });
		},
	});
};



