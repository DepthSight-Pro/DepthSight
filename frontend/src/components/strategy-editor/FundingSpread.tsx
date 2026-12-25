// Live funding in the existing hedge setup. Trading may trigger on either
// side of A; show both projections without changing the strategy.
import { memo, useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { ExchangeBadge } from "@/components/layout/AccountSelector";
import { useFundingRates, fundingKey } from "@/hooks/useFundingRates";
import { exchangeLabels } from "@/lib/exchanges";
import { cn } from "@/lib/utils";
import {
	estimateFundingUsd8h,
	formatCountdown,
	formatFundingPct,
	formatSignedUsd,
	netFunding8h,
} from "@/services/liveMarks/fundingMath";

interface FundingSpreadProps {
	legAExchange: string | null;
	legBExchange: string | null;
	symbol: string;
	notionalUsd: number | null;
}

const rateTone = (rate: number | null) =>
	rate === null
		? "text-muted-foreground dark:text-white/40"
		: rate > 0
			? "text-emerald-600 dark:text-emerald-400"
			: rate < 0
				? "text-rose-500 dark:text-rose-400"
				: "text-foreground dark:text-white";

export const FundingSpread = memo(
	({ legAExchange, legBExchange, symbol, notionalUsd }: FundingSpreadProps) => {
		const { t } = useTranslation(["strategy-editor", "common"]);
		const states = useFundingRates(
			legAExchange && legBExchange ? [
				{ exchange: legAExchange, symbol },
				{ exchange: legBExchange, symbol },
			] : [],
		);

		const [now, setNow] = useState(Date.now);
		useEffect(() => {
			const timer = setInterval(() => setNow(Date.now()), 1000);
			return () => clearInterval(timer);
		}, []);

		if (!legAExchange || !legBExchange || !symbol) return null;

		const legState = (exchange: string) => {
			const state = states[fundingKey(exchange, symbol)];
			if (state?.rate == null || state.ts < now - (state.maxAgeMs ?? 90_000)) return null;
			return state;
		};
		const stateA = legState(legAExchange);
		const stateB = legState(legBExchange);

		const netFor = (direction: "long" | "short") =>
			stateA?.rate != null && stateB?.rate != null
				? netFunding8h(stateA.rate, stateB.rate, stateA.intervalHours, stateB.intervalHours, direction)
				: null;

		const renderLeg = (leg: "A" | "B", exchange: string, state: ReturnType<typeof legState>) => {
			const base = exchange.replace(/_testnet$/, "");
			const label = exchangeLabels[base as keyof typeof exchangeLabels] ?? base;
			const rate = state?.rate ?? null;
			const interval = state?.intervalHours;
			const next = state?.nextFundingMs;
			return (
				<div className="space-y-0.5">
					<div className="flex items-center gap-2">
						<span className="text-[10px] text-muted-foreground">{leg}</span>
						<ExchangeBadge exchange={exchange} size="xs" />
						<span className="text-[11px] text-foreground dark:text-white truncate">
							{label}{exchange.endsWith("_testnet") ? ` · ${t("configPanel.fundingTestnet")}` : ""}
						</span>
						<span className={cn("ml-auto font-mono text-[11px]", rateTone(rate))}>
							{rate === null ? t("configPanel.fundingUnavailable") : formatFundingPct(rate)}
							{rate !== null && interval != null && (
								` / ${state?.intervalAssumed ? "≈" : ""}${Number(interval.toFixed(2))}h`
							)}
						</span>
					</div>
					{next != null && next > now && (
						<div className="flex justify-between gap-2 pl-4 text-[10px] text-muted-foreground">
							<span>
								{t(state?.accrualOnly
									? "configPanel.fundingNextAccrual"
									: "configPanel.fundingNextIn")}
							</span>
							<span className="font-mono">
								{state?.nextFundingEstimated ? "≈ " : ""}{formatCountdown(next - now)}
							</span>
						</div>
					)}
				</div>
			);
		};

		const renderNet = (direction: "long" | "short") => {
			const rate = netFor(direction);
			return (
				<div className="flex items-center gap-2 text-[11px]">
					<span className="text-muted-foreground">
						{t(direction === "long" ? "configPanel.fundingLongA" : "configPanel.fundingShortA")}
					</span>
					<span className={cn("ml-auto font-mono font-semibold", rateTone(rate))}>
						{rate === null ? t("configPanel.fundingUnavailable") : formatFundingPct(rate)}
						{rate !== null && notionalUsd !== null && Number.isFinite(notionalUsd) && notionalUsd > 0 && (
							<span className="ml-1.5 font-normal opacity-80">
								({formatSignedUsd(estimateFundingUsd8h(rate, notionalUsd))})
							</span>
						)}
					</span>
				</div>
			);
		};

		return (
			<div className="rounded-lg border border-border dark:border-white/[0.06] bg-muted/20 dark:bg-white/[0.02] px-2.5 py-2 space-y-1.5">
				<div className="text-[11px] uppercase tracking-wider font-semibold text-muted-foreground dark:text-white/60">
					{t("configPanel.fundingTitle", "Funding spread")}
				</div>
				{renderLeg("A", legAExchange, stateA)}
				{renderLeg("B", legBExchange, stateB)}
				<div className="border-t border-border dark:border-white/[0.06] pt-1.5">
					<div className="text-[11px] font-medium text-foreground dark:text-white">
						{t("configPanel.fundingEstimate8h")}
					</div>
					{renderNet("long")}
					{renderNet("short")}
				</div>
			</div>
		);
	},
);
