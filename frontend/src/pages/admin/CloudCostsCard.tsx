import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { Button } from "@/components/ui/button";
import {
	Card,
	CardContent,
	CardDescription,
	CardHeader,
	CardTitle,
} from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { apiClient } from "@/lib/apiClient";

interface BudgetPolicy {
	revision: number;
	global_microusd: number;
	research_microusd: number;
	trading_reserve_microusd: number;
	global_ceiling_microusd: number;
	research_ceiling_microusd: number;
	trading_reserve_floor_microusd: number;
}

interface CloudCosts {
	mode: "local" | "fargate";
	budget_policy: BudgetPolicy | null;
	local_cost_control_microusd: {
		cap: number;
		infrastructure_estimate: number;
		trading_obligations_reserve: number;
		compute_spent: number;
		compute_reserved: number;
		trading_spent: number;
		trading_reserved: number;
	};
	provider_billing: {
		state: "unavailable" | "cached" | "stale";
		period?: { Start: string; End: string };
		estimated?: boolean;
		categories_microusd?: Record<string, number>;
		net_microusd?: number;
		credits_applied_microusd?: number;
		refunds_applied_microusd?: number;
		budget_microusd?: {
			limit?: number;
			ActualSpend?: number;
			ForecastedSpend?: number;
		};
		credits?: {
			remaining_microusd?: number;
			estimated_remaining_microusd?: number | null;
			projected_exhaustion_date?: string | null;
			charges_outside_named_products_microusd?: number | null;
		};
	};
}

function CloudBudgetForm({ policy }: { policy: BudgetPolicy }) {
	const { t } = useTranslation("admin");
	const queryClient = useQueryClient();
	const save = useMutation({
		mutationFn: (body: Record<string, number>) => apiClient("/admin/cloud-compute/budget", {
			method: "PUT",
			body: JSON.stringify(body),
		}),
		onSuccess: () => queryClient.invalidateQueries({ queryKey: ["admin", "cloud-compute"] }),
	});
	const fields = [
		["global_microusd", "cap", 0, policy.global_ceiling_microusd],
		["research_microusd", "research_budget", 0, policy.research_ceiling_microusd],
		["trading_reserve_microusd", "trading_obligations_reserve", policy.trading_reserve_floor_microusd, 1_000_000_000],
	] as const;
	return (
		<form className="space-y-3 mt-5" onSubmit={(event) => {
			event.preventDefault();
			const input = new FormData(event.currentTarget);
			const body = Object.fromEntries(fields.map(([name]) => [name, Math.round(Number(input.get(name)) * 1_000_000)]));
			save.mutate({ ...body, revision: policy.revision });
		}}>
			<h3 className="font-medium">{t("cloudCosts.editBudget")}</h3>
			<p className="text-sm text-muted-foreground">{t("cloudCosts.budgetHelp")}</p>
			{fields.map(([name, label, min, max]) => (
				<label key={name} className="block text-sm">
					{t(`cloudCosts.rows.${label}`)} (USD)
					<Input className="mt-1" name={name} type="number" required step="0.000001"
						min={min / 1_000_000} max={max / 1_000_000} defaultValue={policy[name] / 1_000_000} />
				</label>
			))}
			{save.isError && <p role="alert" className="text-sm text-destructive">{t("cloudCosts.budgetError")}</p>}
			<Button type="submit" disabled={save.isPending}>{t("cloudCosts.saveBudget")}</Button>
		</form>
	);
}

export function CloudCostsCard() {
	const { t, i18n } = useTranslation("admin");
	const { data } = useQuery({
		queryKey: ["admin", "cloud-compute"],
		queryFn: () => apiClient<CloudCosts>("/admin/cloud-compute"),
		staleTime: 60_000,
	});
	if (data?.mode !== "fargate") return null;

	const money = new Intl.NumberFormat(i18n.resolvedLanguage, {
		style: "currency",
		currency: "USD",
	});
	const local = data.local_cost_control_microusd;
	const billing = data.provider_billing;
	const rows = Object.entries(local);
	const billRows: Array<[string, number | null | undefined]> = [
		["net", billing.net_microusd],
		["applied_credits", billing.credits_applied_microusd],
		["applied_refunds", billing.refunds_applied_microusd],
		["remaining_credits", billing.credits?.remaining_microusd],
		["estimated_credits", billing.credits?.estimated_remaining_microusd],
		["possibly_uncovered", billing.credits?.charges_outside_named_products_microusd],
		["aws_budget", billing.budget_microusd?.limit],
		["aws_budget_actual", billing.budget_microusd?.ActualSpend],
		["aws_budget_forecast", billing.budget_microusd?.ForecastedSpend],
		...Object.entries(billing.categories_microusd ?? {}).sort((a, b) => b[1] - a[1]),
	];

	return (
		<Card>
			<CardHeader>
				<CardTitle>{t("cloudCosts.title")}</CardTitle>
				<CardDescription>{t("cloudCosts.description")}</CardDescription>
			</CardHeader>
			<CardContent className="grid gap-6 md:grid-cols-2">
				<div>
					<h3 className="mb-2 font-medium">{t("cloudCosts.local")}</h3>
					<dl className="space-y-2 text-sm">
						{rows.map(([key, value]) => (
							<div className="flex justify-between gap-4" key={key}>
								<dt>{t(`cloudCosts.rows.${key}`)}</dt>
								<dd className="tabular-nums">{money.format(value / 1_000_000)}</dd>
							</div>
						))}
					</dl>
					{data.budget_policy && <CloudBudgetForm key={data.budget_policy.revision} policy={data.budget_policy} />}
				</div>
				<div>
					<h3 className="mb-2 font-medium">{t("cloudCosts.provider")}</h3>
					{billing.period ? (
						<>
							<p className="mb-2 text-sm text-muted-foreground">
								{t("cloudCosts.period", { start: billing.period.Start, end: billing.period.End })}
								{billing.estimated && ` · ${t("cloudCosts.estimated")}`}
								{billing.state === "stale" && ` · ${t("cloudCosts.stale")}`}
							</p>
							<dl className="space-y-2 text-sm">
								{billRows.filter((row): row is [string, number] => typeof row[1] === "number")
									.map(([key, value]) => (
										<div className="flex justify-between gap-4" key={key}>
											<dt>{t(`cloudCosts.rows.${key}`)}</dt>
											<dd className="tabular-nums">{money.format(value / 1_000_000)}</dd>
										</div>
									))}
								{billing.credits?.projected_exhaustion_date && (
									<div className="flex justify-between gap-4">
										<dt>{t("cloudCosts.exhaustion")}</dt>
										<dd>{billing.credits.projected_exhaustion_date}</dd>
									</div>
								)}
							</dl>
						</>
					) : (
						<p className="text-sm text-muted-foreground">{t("cloudCosts.unavailable")}</p>
					)}
				</div>
			</CardContent>
		</Card>
	);
}
