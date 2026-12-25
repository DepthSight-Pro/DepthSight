import { Calculator, CheckCircle2, Flame, Shield, Sparkles, Zap } from "lucide-react";
import React from "react";
import { useTranslation } from "react-i18next";

export interface BuilderFeeTier {
	rate: string;
	rateNum: number;
	units: number;
	multiplier: string;
	titleKey: string;
	badgeKey: string;
	descKey: string;
	icon: React.ComponentType<{ className?: string }>;
	accentColor: string;
	activeBg: string;
	isDefault?: boolean;
}

export const BUILDER_FEE_TIERS: BuilderFeeTier[] = [
	{
		rate: "0.01%",
		rateNum: 0.0001,
		units: 100,
		multiplier: "1x",
		titleKey: "apiKeys.addModal.hyperliquidTier.lowCost.title",
		badgeKey: "apiKeys.addModal.hyperliquidTier.lowCost.badge",
		descKey: "apiKeys.addModal.hyperliquidTier.lowCost.desc",
		icon: Shield,
		accentColor: "text-blue-400",
		activeBg:
			"border-blue-500/50 bg-blue-500/10 shadow-[0_0_15px_-3px_rgba(59,130,246,0.3)]",
	},
	{
		rate: "0.05%",
		rateNum: 0.0005,
		units: 500,
		multiplier: "5x",
		titleKey: "apiKeys.addModal.hyperliquidTier.standard.title",
		badgeKey: "apiKeys.addModal.hyperliquidTier.standard.badge",
		descKey: "apiKeys.addModal.hyperliquidTier.standard.desc",
		icon: Sparkles,
		accentColor: "text-cyan",
		activeBg:
			"border-cyan/60 bg-cyan/10 shadow-[0_0_18px_-3px_rgba(0,212,255,0.35)]",
		isDefault: true,
	},
	{
		rate: "0.10%",
		rateNum: 0.001,
		units: 1000,
		multiplier: "10x",
		titleKey: "apiKeys.addModal.hyperliquidTier.degen.title",
		badgeKey: "apiKeys.addModal.hyperliquidTier.degen.badge",
		descKey: "apiKeys.addModal.hyperliquidTier.degen.desc",
		icon: Flame,
		accentColor: "text-amber-400",
		activeBg:
			"border-amber-500/60 bg-amber-500/10 shadow-[0_0_18px_-3px_rgba(245,158,11,0.35)]",
	},
];

interface BuilderFeeTierSelectorProps {
	selectedRate: string;
	onSelectRate: (rate: string, units: number) => void;
	maxFeeUnits?: number;
	disabled?: boolean;
	recipient?: string | null;
	approvedFeeUnits?: number | null;
	title?: string;
	subtitle?: string;
}

export const BuilderFeeTierSelector: React.FC<BuilderFeeTierSelectorProps> = ({
	selectedRate,
	onSelectRate,
	maxFeeUnits,
	disabled = false,
	recipient,
	approvedFeeUnits,
	title,
	subtitle,
}) => {
	const { t } = useTranslation("settings");
	const [simVolume, setSimVolume] = React.useState<number>(10000);

	const visibleTiers =
		typeof maxFeeUnits === "number"
			? BUILDER_FEE_TIERS.filter((tier) => tier.units <= maxFeeUnits)
			: BUILDER_FEE_TIERS;

	const activeTier =
		visibleTiers.find((tier) => tier.rate === selectedRate) ||
		visibleTiers.find((tier) => tier.isDefault) ||
		visibleTiers[0] ||
		BUILDER_FEE_TIERS[1];

	const simulatedFee = simVolume * activeTier.rateNum;
	const simulatedPoints = simulatedFee;

	const isAlreadyApproved =
		typeof approvedFeeUnits === "number" &&
		approvedFeeUnits > 0 &&
		approvedFeeUnits >= activeTier.units;

	if (typeof maxFeeUnits === "number" && visibleTiers.length === 0) {
		return (
			<div className="rounded-xl border border-white/10 bg-white/[0.02] p-3.5 text-xs text-white/70">
				{t("apiKeys.nativeWallet.feeDisabled")}
			</div>
		);
	}

	return (
		<div className="rounded-xl border border-white/10 bg-white/[0.02] p-3.5 space-y-3.5">
			<div className="flex items-center justify-between gap-2">
				<div className="flex items-center gap-2 min-w-0">
					<Zap className="h-4 w-4 text-cyan shrink-0" />
					<span className="text-xs font-semibold text-white/90 truncate">
						{title || t("apiKeys.addModal.hyperliquidTier.title")}
					</span>
				</div>
				<span className="text-[10px] font-mono uppercase tracking-wider text-cyan bg-cyan/10 border border-cyan/30 px-2 py-0.5 rounded-full shrink-0">
					{activeTier.multiplier} Mining Speed
				</span>
			</div>

			<p className="text-[11px] text-white/60 leading-normal">
				{subtitle || t("apiKeys.addModal.hyperliquidTier.subtitle")}
			</p>

			{/* Tier Selection Cards */}
			<div className="grid grid-cols-3 gap-2">
				{visibleTiers.map((tier) => {
					const isSelected = activeTier.rate === tier.rate;
					const IconComp = tier.icon;
					return (
						<button
							key={tier.rate}
							type="button"
							disabled={disabled}
							onClick={() => onSelectRate(tier.rate, tier.units)}
							className={`flex flex-col items-center justify-between text-center p-2.5 rounded-xl border transition-all text-xs relative disabled:opacity-60 disabled:cursor-not-allowed ${
								isSelected
									? tier.activeBg
									: "border-white/10 bg-white/[0.03] hover:border-white/20 hover:bg-white/[0.05] text-white/70"
							}`}
						>
							<div className="flex items-center gap-1.5 mb-1.5">
								<IconComp className={`h-3.5 w-3.5 ${tier.accentColor}`} />
								<span className="font-bold text-white text-[11px]">
									{t(tier.titleKey)}
								</span>
							</div>
							<div className="text-sm font-extrabold text-white tracking-tight my-0.5">
								{tier.rate}
							</div>
							<div className={`text-[10px] font-medium ${tier.accentColor} mb-1`}>
								{tier.multiplier} Power
							</div>
							<span className="text-[9px] px-1.5 py-0.5 rounded-md bg-white/5 border border-white/10 text-white/60 line-clamp-1">
								{t(tier.badgeKey)}
							</span>
						</button>
					);
				})}
			</div>

			{/* Interactive Simulation Strip */}
			<div className="rounded-lg border border-white/5 bg-white/[0.02] p-2.5 space-y-2">
				<div className="flex items-center justify-between text-[11px]">
					<span className="text-white/60 flex items-center gap-1.5">
						<Calculator className="h-3 w-3 text-white/40" />
						{t("apiKeys.addModal.hyperliquidTier.calculator.volumeLabel")}
					</span>
					<div className="flex items-center gap-1.5">
						{[5000, 10000, 50000].map((v) => (
							<button
								key={v}
								type="button"
								disabled={disabled}
								onClick={() => setSimVolume(v)}
								className={`text-[10px] px-2 py-0.5 rounded font-mono transition-colors ${
									simVolume === v
										? "bg-cyan/20 border border-cyan/40 text-cyan font-bold"
										: "bg-white/5 border border-white/10 text-white/50 hover:text-white"
								}`}
							>
								${(v / 1000).toFixed(0)}k
							</button>
						))}
					</div>
				</div>

				<div className="grid grid-cols-2 gap-2 pt-1 border-t border-white/5 text-[11px]">
					<div>
						<span className="text-white/50 block text-[10px]">
							{t("apiKeys.addModal.hyperliquidTier.calculator.feePaidLabel")}
						</span>
						<span className="font-mono font-semibold text-white/90">
							${simulatedFee.toFixed(2)} USDC
						</span>
					</div>
					<div className="text-right">
						<span className="text-white/50 block text-[10px]">
							{t("apiKeys.addModal.hyperliquidTier.calculator.pointsEarnedLabel")}
						</span>
						<span className={`font-mono font-bold ${activeTier.accentColor}`}>
							+{simulatedPoints.toFixed(2)} pts
						</span>
					</div>
				</div>

				<div className="text-[10px] text-white/40 italic pt-1 border-t border-white/5 flex items-center gap-1">
					<Flame className="h-2.5 w-2.5 text-amber-400 shrink-0" />
					<span>{t("apiKeys.addModal.hyperliquidTier.calculator.burnNotice")}</span>
				</div>
			</div>

			{isAlreadyApproved && (
				<div className="flex items-center gap-1.5 rounded-lg border border-emerald-500/30 bg-emerald-500/10 px-2.5 py-1.5 text-[11px] text-emerald-300">
					<CheckCircle2 className="h-3.5 w-3.5 shrink-0" />
					<span>
						{t("apiKeys.nativeWallet.feeAlreadyApproved", {
							rate: `${(approvedFeeUnits! / 10000).toFixed(2)}%`,
						})}
					</span>
				</div>
			)}

			{recipient && (
				<p className="break-all text-[10px] text-white/45 font-mono">
					{t("apiKeys.nativeWallet.recipient")}: <code className="text-white/70">{recipient}</code>
				</p>
			)}
		</div>
	);
};


// Keep the Hyperliquid tier cards, but native fees are bounded by the venue's
// verified cap and do not imply a fixed mining multiplier or token entitlement.
export function NativeFeeTierSelector({units, cap, min=0, disabled, onSelect, tr}: {
	units:number; cap:number; min?:number; disabled:boolean; onSelect:(units:number)=>void;
	tr:(en:string,ru:string)=>string;
}) {
	const {t}=useTranslation("settings");
	const [volume,setVolume]=React.useState(10000);
	const selectedRate=(units / 10000).toFixed(4)+"%";
	return <div className="space-y-2.5 min-w-0">
		<div className="flex items-center justify-between gap-2">
			<div className="flex items-center gap-1.5"><Zap className="h-4 w-4 text-cyan"/><span className="text-xs font-semibold">{tr("Builder fee","Комиссия билдера")}</span></div>
			{min===0 ? <button type="button" disabled={disabled} onClick={()=>onSelect(0)} aria-pressed={units===0}
				className={`rounded-lg px-2 py-1 border text-xs ${units===0?"border-cyan/60 bg-cyan/15":"border-white/10 text-white/65"}`}>0%</button> : <span className="text-[10px] text-white/60">{tr("Minimum 0.01%", "Минимум 0.01%")}</span>}
		</div>
		<div className="grid grid-cols-3 gap-1.5">
			{BUILDER_FEE_TIERS.map(tier=>{
				const Icon=tier.icon;
				const available=tier.units>=min&&tier.units<=cap;
				return <button type="button" key={tier.units} aria-pressed={units===tier.units}
					disabled={disabled||!available} onClick={()=>onSelect(tier.units)}
					className={`min-w-0 flex flex-col items-center text-center p-2 rounded-xl border text-xs disabled:opacity-40 disabled:cursor-not-allowed ${units===tier.units?tier.activeBg:"border-white/10 bg-white/[0.03] hover:border-white/20"}`}>
					<Icon className={`h-4 w-4 ${tier.accentColor}`}/>
					<span className="text-[10px] font-bold mt-1">{t(tier.titleKey)}</span>
					<span className="font-extrabold text-sm">{tier.rate}</span>
					{!available && <span className="text-[9px]">{tr("Above cap","Выше лимита")}</span>}
				</button>;
			})}
		</div>
		<label className="block text-[11px] text-white/65">{tr("Custom rate","Своя ставка")}: <output className="font-mono text-cyan">{selectedRate}</output>
			<input aria-label={tr("Custom builder fee","Своя комиссия билдера")} type="range" className="block w-full accent-cyan-400" min={min} max={cap} step={1} value={units} disabled={disabled} onChange={e=>onSelect(Number(e.target.value))}/>
		</label>
		<div className="rounded-lg border border-white/5 bg-white/[0.02] p-2.5 space-y-1.5 text-[11px]">
			<div className="flex items-center justify-between flex-wrap gap-1">
				<span className="text-white/60 flex gap-1"><Calculator className="h-3 w-3"/>{t("apiKeys.addModal.hyperliquidTier.calculator.volumeLabel")}</span>
				<div className="flex gap-1">{[5000,10000,50000].map(v=><button type="button" disabled={disabled} key={v} aria-pressed={volume===v} onClick={()=>setVolume(v)} className={`px-2 py-0.5 rounded border font-mono text-[10px] ${volume===v?"border-cyan/40 bg-cyan/15 text-cyan":"border-white/10 text-white/60"}`}> ${v/1000}k</button>)}</div>
			</div>
			<div className="flex items-center justify-between border-t border-white/5 pt-1"><span className="text-white/50">{tr("Estimated additional fee","Пример дополнительной комиссии")}</span><span className="font-mono font-semibold"> ${(volume*units/1000000).toFixed(2)} USDC</span></div>
		</div>
	</div>;
}
