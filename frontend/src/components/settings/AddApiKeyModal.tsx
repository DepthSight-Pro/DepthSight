// src/components/settings/AddApiKeyModal.tsx

import { zodResolver } from "@hookform/resolvers/zod";
import { useQueryClient } from "@tanstack/react-query";
import {
	AlertTriangle,
	Key,
	KeyRound,
	Loader2,
	Wallet,
} from "lucide-react";
import React from "react";
import { useForm, useWatch } from "react-hook-form";
import { useTranslation } from "react-i18next";
import * as z from "zod";
import { ExchangeBadge } from "@/components/layout/AccountSelector";
import { useAuth } from "@/context/AuthContext";
import { authScopedQueryKey } from "@/lib/queryKeys";
import { Button } from "@/components/ui/button";
import {
	Dialog,
	DialogClose,
	DialogContent,
	DialogFooter,
	DialogHeader,
	DialogTitle,
} from "@/components/ui/dialog";
import {
	Form,
	FormControl,
	FormField,
	FormItem,
	FormLabel,
	FormMessage,
} from "@/components/ui/form";
import { Input } from "@/components/ui/input";
import {
	Select,
	SelectContent,
	SelectItem,
	SelectTrigger,
	SelectValue,
} from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import type { AddApiKeyPayload } from "@/types/api";
import {
	BuilderFeeTierSelector,
} from "./BuilderFeeTierSelector";
import { apiClient } from "@/lib/apiClient";
import ManualBuilderApproval from "./ManualBuilderApproval";
import {approvalScope, manualFeeFields, type BuilderApproval, type FeeChoice} from "./nativeBuilderFee";
import NativeWalletPanel, {
	profileKey,
	useNativeWalletStatus,
} from "./NativeWalletPanel";

interface FormValues {
	name: string;
	exchange: string;
	api_key: string;
	api_secret: string;
	api_password?: string;
	builder_fee_rate?: string;
	isTestnet: boolean;
}

interface AddApiKeyModalProps {
	isOpen: boolean;
	onClose: () => void;
	onAdd: (data: AddApiKeyPayload) => void;
	isLoading: boolean;
}

export const AddApiKeyModal: React.FC<AddApiKeyModalProps> = ({
	isOpen,
	onClose,
	onAdd,
	isLoading,
}) => {
	const { t, i18n } = useTranslation("settings");
	const tr = (en: string, ru: string) => (i18n.resolvedLanguage || i18n.language || "").startsWith("ru") ? ru : en;
	const { user } = useAuth();
	const queryClient = useQueryClient();
	// Testnet keys can only be added by admins; regular users trade live only.
	const isAdmin = user?.role === "admin";

	const [manualFee, setManualFee] = React.useState<FeeChoice>();
	const [nativePending,setNativePending]=React.useState(false);
	const [nativeMode, setNativeMode] = React.useState<"wallet" | "manual">("manual");

	// We create the validation schema inside to use 't' for error messages
	const validationSchema = React.useMemo(
		() =>
			z
				.object({
					name: z
						.string()
						.min(1, { message: t("apiKeys.addModal.errors.nameRequired") }),
					exchange: z
						.string()
						.min(1, { message: t("apiKeys.addModal.errors.exchangeRequired") }),
					api_key: z
						.string()
						.min(1, { message: t("apiKeys.addModal.errors.apiKeyRequired") }),
					api_secret: z.string().min(1, {
						message: t("apiKeys.addModal.errors.apiSecretRequired"),
					}),
					api_password: z.string().optional(),
					builder_fee_rate: z.string().optional(),
					isTestnet: z.boolean(),
				})
				.refine(
					(data) => {
						if (
							data.exchange.startsWith("bitget") &&
							(!data.api_password || data.api_password.trim() === "")
						) {
							return false;
						}
						return true;
					},
					{
						message: "Passphrase is required for Bitget",
						path: ["api_password"],
					},
				)
				.refine(
					(data) => {
						if (
							data.exchange.startsWith("gateio") &&
							(!data.api_password || data.api_password.trim() === "")
						) {
							return false;
						}
						return true;
					},
					{
						message: "UID is required for Gate.io futures private streams",
						path: ["api_password"],
					},
				)
				.refine(
					(data) => {
						if (
							data.exchange.startsWith("okx") &&
							(!data.api_password || data.api_password.trim() === "")
						) {
							return false;
						}
						return true;
					},
					{
						message: "Passphrase is required for OKX",
						path: ["api_password"],
					},
				)
				.refine(
					(data) => {
						if (
							data.exchange.startsWith("weex") &&
							(!data.api_password || data.api_password.trim() === "")
						) {
							return false;
						}
						return true;
					},
					{
						message: "Passphrase is required for WEEX",
						path: ["api_password"],
					},
				),
		[t],
	);

	const form = useForm<FormValues>({
		resolver: zodResolver(validationSchema),
		defaultValues: {
			name: "",
			exchange: "binance",
			api_key: "",
			api_secret: "",
			api_password: "",
			builder_fee_rate: "0.05%",
			isTestnet: false,
		},
	});

	const { handleSubmit, control, reset, setValue } = form;
	const selectedExchange = useWatch({ control, name: "exchange" }) || "";
	const native = useNativeWalletStatus(isOpen);
	const selectedNativeVenue =
		selectedExchange === "risex" || selectedExchange === "decibel"
			? selectedExchange
			: null;
	const isNativeVenue = selectedNativeVenue !== null;
	const isTestnetSelected = useWatch({ control, name: "isTestnet" });
	const nativeProfile = native.data.profiles.find(
		(profile) =>
			profile.venue === selectedNativeVenue &&
			profile.network === (isAdmin && isTestnetSelected ? "testnet" : "mainnet"),
	);
	const selectedNativeProfiles = native.data.profiles.filter(
		(profile) => profile.venue === selectedNativeVenue,
	);
	const nativeTestnetAvailable = selectedNativeProfiles.some(
		(profile) => profile.network === "testnet",
	);
	const showNativeWalletPanel = isNativeVenue && nativeMode === "wallet";
	const selectedBindings = nativeProfile ? native.data.bindings.filter(b=>b.venue===nativeProfile.venue&&b.network===nativeProfile.network) : [];
	const hasUnlinkedWallet = selectedBindings.some(b=>b.runtime_key_id==null);
	const hasPendingReceipt = !!nativeProfile && native.data.pending_decibel_fee?.some(r=>r.venue===nativeProfile.venue&&r.network===nativeProfile.network);
	const manualAccount = useWatch({control, name:"api_key"}) || "";
	const manualScope = nativeProfile ? approvalScope(nativeProfile, manualAccount) : "";
	const feeFields = nativeProfile ? manualFeeFields(nativeProfile, manualAccount, manualFee) : null;
	React.useEffect(() => { setManualFee(undefined); }, [manualScope, nativeMode, isOpen]);
	const needsExtraCredential =
		selectedExchange.startsWith("bitget") ||
		selectedExchange.startsWith("gateio") ||
		selectedExchange.startsWith("okx") ||
		selectedExchange.startsWith("weex");
	const isGateioSelected = selectedExchange.startsWith("gateio");
	const isHyperliquidSelected = selectedExchange === "hyperliquid";
	const selectedFeeRate =
		useWatch({ control, name: "builder_fee_rate" }) || "0.05%";

	React.useEffect(() => {
		if (!isNativeVenue) return;
		setNativeMode("manual");
	}, [selectedExchange, isNativeVenue, isTestnetSelected]);

	React.useEffect(() => {
		if (selectedExchange === "weex" || !isAdmin) {
			setValue("isTestnet", false);
		}
	}, [selectedExchange, setValue, isAdmin]);

	function selectVenue(next: string) {
		const selectingNative = next === "risex" || next === "decibel";
		if (!selectingNative && !isNativeVenue) return;
		// Preserve the old Testnet-only installation behavior; dual-network
		// deployments deliberately start new connections on Mainnet.
		const nextProfiles = native.data.profiles.filter(p => p.venue === next);
		setValue("isTestnet", isAdmin
			&& nextProfiles.some(p => p.network === "testnet")
			&& !nextProfiles.some(p => p.network === "mainnet"));
		setValue("api_key", "");
		setValue("api_secret", "");
	}

	const onSubmit = (values: FormValues) => {
		if (showNativeWalletPanel) return;
		if (isNativeVenue && selectedNativeVenue) {
			const isProfileTestnet = isAdmin && values.isTestnet;
			if (!nativeProfile || (values.isTestnet && !isAdmin)) return;
			const fields = manualFeeFields(nativeProfile, values.api_key, manualFee);
			if (!fields) return;
			const payload: AddApiKeyPayload = {
				name: values.name,
				exchange: isProfileTestnet
					? `${selectedNativeVenue}_testnet`
					: selectedNativeVenue,
				api_key: values.api_key.trim(),
				api_secret: values.api_secret.trim(),
				...fields,
				builder_fee_rate: undefined,
			};
			onAdd(payload);
			return;
		}
		if (values.exchange.includes(":")) return;
		const effectiveIsTestnet = isAdmin ? values.isTestnet : false;
		const isHl = values.exchange === "hyperliquid";
		const effectiveFeeRate = isHl
			? values.builder_fee_rate || "0.05%"
			: undefined;
		const payload: AddApiKeyPayload = {
			name: values.name,
			exchange: effectiveIsTestnet
				? `${values.exchange}_testnet`
				: values.exchange,
			api_key: values.api_key,
			api_secret: values.api_secret,
			api_password: isHl ? effectiveFeeRate : values.api_password,
			builder_fee_rate: effectiveFeeRate,
		};
		onAdd(payload);
	};

	React.useEffect(() => {
		if (isOpen) {
			reset({
				name: "",
				exchange: "binance",
				api_key: "",
				api_secret: "",
				api_password: "",
				builder_fee_rate: "0.05%",
				isTestnet: false,
			});
			setNativeMode("manual");
		}
	}, [isOpen, reset]);

	const nativeManualIsTestnet = isAdmin && isTestnetSelected;

	return (
		<Dialog
			open={isOpen}
			onOpenChange={(open) => {
				if (!open && !nativePending) onClose();
			}}
		>
			<DialogContent className="w-[calc(100%_-_1.5rem)] sm:max-w-[520px] max-h-[calc(100dvh_-_1.5rem)] overflow-y-auto overflow-x-hidden bg-obsidian/95 border border-white/10 text-white shadow-2xl backdrop-blur-2xl rounded-2xl p-4 sm:p-6">
				{/* Ambient glow */}
				<div className="pointer-events-none absolute -top-16 -right-16 h-48 w-48 rounded-full bg-cyan/15 blur-3xl" />
				<div className="pointer-events-none absolute -bottom-16 -left-16 h-48 w-48 rounded-full bg-azure/10 blur-3xl" />

				<DialogHeader className="relative pb-1">
					<DialogTitle className="text-lg font-semibold text-white tracking-tight flex items-center gap-2.5">
						<div className="flex h-8 w-8 items-center justify-center rounded-xl bg-cyan/10 border border-cyan/30 text-cyan shadow-sm">
							<Key className="h-4 w-4" />
						</div>
						<span>{t("apiKeys.addModal.title")}</span>
					</DialogTitle>
				</DialogHeader>
				<Form {...form}>
					<form onSubmit={handleSubmit(onSubmit)} className="min-w-0 space-y-2.5 py-1 relative z-10">
						{!showNativeWalletPanel && <FormField
							control={control}
							name="name"
							render={({ field }) => (
								<FormItem>
									<FormLabel className="text-xs font-medium text-white/80">
										{t("apiKeys.addModal.nameLabel")}
									</FormLabel>
									<FormControl>
										<Input
											placeholder={t("apiKeys.addModal.namePlaceholder")}
											{...field}
											value={field.value as string}
											className="rounded-xl bg-white/[0.04] border-white/10 text-white placeholder:text-white/30 focus:border-cyan/50 focus:ring-1 focus:ring-cyan/30 h-10 transition-colors"
										/>
									</FormControl>
									<FormMessage className="text-xs text-rose-400" />
								</FormItem>
							)}
						/>}
						<FormField
							control={control}
							name="exchange"
							render={({ field }) => (
								<FormItem>
									<FormLabel className="text-xs font-medium text-white/80">
										{t("apiKeys.addModal.exchangeLabel")}
									</FormLabel>
									<Select
										disabled={nativePending}
										onValueChange={(next) => { field.onChange(next); selectVenue(next); }}
										defaultValue={field.value as string}
										value={field.value as string}
									>
										<FormControl>
											<SelectTrigger className="rounded-xl bg-white/[0.04] border-white/10 text-white focus:border-cyan/50 focus:ring-1 focus:ring-cyan/30 h-10 transition-colors">
												<SelectValue
													placeholder={t("apiKeys.addModal.selectExchange")}
												/>
											</SelectTrigger>
										</FormControl>
										<SelectContent className="rounded-xl bg-obsidian/95 border border-white/10 text-white backdrop-blur-2xl shadow-2xl p-1">
											<SelectItem value="binance" className="rounded-lg py-2 pl-9 pr-3 text-xs sm:text-sm text-white/90 focus:bg-white/[0.08] focus:text-white cursor-pointer transition-colors">
												<div className="flex items-center gap-2.5">
													<ExchangeBadge exchange="binance" size="sm" />
													<span className="font-medium">Binance</span>
												</div>
											</SelectItem>
											<SelectItem value="bybit" className="rounded-lg py-2 pl-9 pr-3 text-xs sm:text-sm text-white/90 focus:bg-white/[0.08] focus:text-white cursor-pointer transition-colors">
												<div className="flex items-center gap-2.5">
													<ExchangeBadge exchange="bybit" size="sm" />
													<span className="font-medium">Bybit</span>
												</div>
											</SelectItem>
											<SelectItem value="okx" className="rounded-lg py-2 pl-9 pr-3 text-xs sm:text-sm text-white/90 focus:bg-white/[0.08] focus:text-white cursor-pointer transition-colors">
												<div className="flex items-center gap-2.5">
													<ExchangeBadge exchange="okx" size="sm" />
													<span className="font-medium">OKX</span>
												</div>
											</SelectItem>
											<SelectItem value="bitget" className="rounded-lg py-2 pl-9 pr-3 text-xs sm:text-sm text-white/90 focus:bg-white/[0.08] focus:text-white cursor-pointer transition-colors">
												<div className="flex items-center gap-2.5">
													<ExchangeBadge exchange="bitget" size="sm" />
													<span className="font-medium">Bitget</span>
												</div>
											</SelectItem>
											<SelectItem value="weex" className="rounded-lg py-2 pl-9 pr-3 text-xs sm:text-sm text-white/90 focus:bg-white/[0.08] focus:text-white cursor-pointer transition-colors">
												<div className="flex items-center gap-2.5">
													<ExchangeBadge exchange="weex" size="sm" />
													<span className="font-medium">WEEX</span>
												</div>
											</SelectItem>
											<SelectItem value="hyperliquid" className="rounded-lg py-2 pl-9 pr-3 text-xs sm:text-sm text-white/90 focus:bg-white/[0.08] focus:text-white cursor-pointer transition-colors">
												<div className="flex items-center gap-2.5">
													<ExchangeBadge exchange="hyperliquid" size="sm" />
													<span className="font-medium">Hyperliquid</span>
												</div>
											</SelectItem>
											{["risex", "decibel"].map((venue) => (
												<SelectItem key={venue} value={venue} className="rounded-lg py-2 pl-9 pr-3 text-xs sm:text-sm text-white/90 focus:bg-white/[0.08] focus:text-white cursor-pointer transition-colors">
													<div className="flex items-center gap-2.5">
														<ExchangeBadge exchange={venue} size="sm" />
														<span className="font-medium">{venue === "risex" ? "RISEx" : "Decibel"}</span>
													</div>
												</SelectItem>
											))}
											<SelectItem value="gateio" disabled className="rounded-lg py-2 pl-9 pr-3 text-xs sm:text-sm text-white/90 focus:bg-white/[0.08] focus:text-white cursor-pointer transition-colors opacity-50">
												<div className="flex items-center gap-2.5">
													<ExchangeBadge exchange="gateio" size="sm" />
													<span className="font-medium">Gate.io</span>
												</div>
											</SelectItem>
											<SelectItem value="bingx" disabled className="rounded-lg py-2 pl-9 pr-3 text-xs sm:text-sm text-white/90 focus:bg-white/[0.08] focus:text-white cursor-pointer transition-colors opacity-50">
												<div className="flex items-center gap-2.5">
													<ExchangeBadge exchange="bingx" size="sm" />
													<span className="font-medium">BingX</span>
												</div>
											</SelectItem>
										</SelectContent>
									</Select>
									<FormMessage className="text-xs text-rose-400" />
								</FormItem>
							)}
						/>
						{isNativeVenue && isAdmin && nativeTestnetAvailable && (
							<div className="flex items-center justify-between rounded-xl border border-white/10 p-3">
								<label htmlFor="native-network" className="text-xs font-medium">
									{t("apiKeys.nativeModes.network")}: {nativeManualIsTestnet ? "Testnet" : "Mainnet"}
								</label>
								<Switch
									id="native-network"
									aria-label={t("apiKeys.nativeModes.testnetMode")}
									checked={nativeManualIsTestnet}
									disabled={nativePending}
									onCheckedChange={(checked) => {
										setValue("isTestnet", checked);
										setValue("api_key", "");
										setValue("api_secret", "");
									}}
								/>
							</div>
						)}
						{isNativeVenue && !nativeProfile && native.status !== "loading" && (
							<p role="status" className="text-xs text-amber-200">
								{t("apiKeys.nativeModes.networkUnavailable")}
							</p>
						)}
						{native.status === "error" && isNativeVenue && (
							<p role="status" className="text-[11px] text-white/60">
								{t("apiKeys.nativeWallet.loadFailed")}
							</p>
						)}

						{/* Segmented 2-mode switcher for RISEx / Decibel */}
						{isNativeVenue && (
							<div className="grid grid-cols-2 gap-1.5 rounded-xl border border-white/10 bg-white/[0.03] p-1">
								<button
									type="button"
									disabled={nativePending}
									onClick={() => setNativeMode("wallet")}
									className={`flex items-center justify-center gap-1.5 rounded-lg px-2.5 py-2 text-[11px] font-medium transition-all ${
										nativeMode === "wallet"
											? "bg-cyan/15 border border-cyan/40 text-white shadow-[0_0_12px_-4px_rgba(0,212,255,0.45)]"
											: "border border-transparent text-white/55 hover:text-white/85"
									}`}
								>
									<Wallet className="h-3.5 w-3.5 text-cyan shrink-0" />
									<span className="truncate">{tr("Connect owner wallet","Подключить кошелёк")}</span>
								</button>
								<button
									type="button"
									disabled={nativePending}
									onClick={() => setNativeMode("manual")}
									className={`flex items-center justify-center gap-1.5 rounded-lg px-2.5 py-2 text-[11px] font-medium transition-all ${
										nativeMode === "manual"
											? "bg-amber-500/15 border border-amber-500/40 text-white shadow-[0_0_12px_-4px_rgba(245,158,11,0.35)]"
											: "border border-transparent text-white/55 hover:text-white/85"
									}`}
								>
									<KeyRound className="h-3.5 w-3.5 text-amber-400 shrink-0" />
									<span className="truncate">{tr("Existing API key","Готовый API-ключ")}</span>
								</button>
							</div>
						)}

						{isNativeVenue && !showNativeWalletPanel && (selectedBindings.length>0||hasPendingReceipt) && (
							<div className="rounded-xl border border-cyan/30 bg-cyan/5 p-2 text-xs flex flex-wrap gap-2 items-center justify-between">
								<span>{hasPendingReceipt ? tr("An earlier approval can be verified without signing again.","Можно проверить предыдущее подтверждение без новой подписи.") : hasUnlinkedWallet ? tr("A verified wallet has not yet been added as an API key.","Подтверждённый кошелёк ещё не добавлен как API-ключ.") : tr("Connected wallets","Подключённые кошельки")+" ("+selectedBindings.length+")"}</span>
								<Button type="button" size="sm" variant="outline" onClick={()=>setNativeMode("wallet")}>{hasUnlinkedWallet||hasPendingReceipt ? tr("Complete connection","Завершить подключение") : tr("View connected wallets","Подключённые кошельки")}</Button>
							</div>
						)}
						{showNativeWalletPanel ? (
							nativeProfile ? (
								<NativeWalletPanel
									key={profileKey(nativeProfile)}
									profile={nativeProfile}
									allowTestnet={isAdmin}
									userScope={user?.id!=null?String(user.id):""}
									pendingDecibelFee={native.data.pending_decibel_fee}
									bindings={native.data.bindings}
									onSwitchToManualMode={() => setNativeMode("manual")}
									onPendingChange={setNativePending}
									onWorkerPrepared={() => { void queryClient.invalidateQueries({ queryKey: authScopedQueryKey("config") }); }}
									onConnected={(binding) =>
										native.setData((prior) => ({
											...prior,
											bindings: [
												...prior.bindings.filter(
													(item) => item.id !== binding.id,
												),
												binding,
											],
										}))
									}
								/>
							) : (
								<div className="rounded-xl border border-amber-500/30 bg-amber-500/10 p-3.5 text-[11px] text-amber-100/90 space-y-2 leading-relaxed">
									<p className="font-semibold text-amber-300 flex items-center gap-1.5">
										<AlertTriangle className="h-3.5 w-3.5 shrink-0" />
										<span>{t("apiKeys.nativeModes.walletDisabledTitle")}</span>
									</p>
									<p>{t("apiKeys.nativeModes.walletDisabledDesc")}</p>
									<Button
										type="button"
										size="sm"
										variant="outline"
										onClick={() => setNativeMode("manual")}
										className="rounded-lg border-amber-500/40 bg-amber-500/10 text-amber-200 hover:bg-amber-500/20"
									>
										{t("apiKeys.nativeModes.openManualBtn")}
									</Button>
								</div>
							)
						) : (
							<>
								{isAdmin && selectedExchange !== "weex" && !isNativeVenue && (
									<FormField
										control={control}
										name="isTestnet"
										render={({ field }) => (
											<FormItem className="flex flex-row items-center justify-between rounded-xl border border-white/10 bg-white/[0.02] p-3 shadow-sm">
												<div className="space-y-0.5">
													<FormLabel className="text-xs font-medium text-white/90">
														Testnet Mode
													</FormLabel>
													<div className="text-[11px] text-white/40">
														Use testnet environment for this account
													</div>
												</div>
												<FormControl>
													<Switch
														checked={field.value as boolean}
														onCheckedChange={field.onChange}
													/>
												</FormControl>
											</FormItem>
										)}
									/>
								)}
								{isHyperliquidSelected && (
									<div className="rounded-xl border border-emerald-500/30 bg-emerald-500/10 p-3 text-[11px] text-emerald-200/90 leading-relaxed">
										<p className="font-semibold text-emerald-300 mb-1">
											Hyperliquid API Agent Keys{" "}
											{isTestnetSelected ? "(Testnet)" : "(Mainnet)"}
										</p>
										Use your main <strong>Wallet Address</strong> and an{" "}
										<strong>Agent Private Key</strong> (generated on{" "}
										{isTestnetSelected
											? "app.hyperliquid-testnet.xyz"
											: "app.hyperliquid.xyz"}{" "}
										under More → API). Agent keys can only place orders and
										cannot withdraw funds. Never input your primary wallet seed
										phrase or private key.
									</div>
								)}
								{isNativeVenue && (
									<div className="rounded-xl border border-amber-500/30 bg-amber-500/10 p-3 text-[11px] text-amber-100/90 leading-relaxed space-y-1.5">
										<p className="font-semibold text-amber-300 flex items-center gap-1.5">
											<AlertTriangle className="h-3.5 w-3.5 shrink-0" />
											<span>
												{selectedNativeVenue === "risex" ? "RISEx" : "Decibel"}{" "}
												{t("apiKeys.nativeModes.manualBannerTitle")}{" "}
												{nativeManualIsTestnet ? "(Testnet)" : "(Mainnet)"}
											</span>
										</p>
										<p>
											{selectedNativeVenue === "risex"
												? t("apiKeys.nativeModes.risexManualDesc")
												: t("apiKeys.nativeModes.decibelManualDesc")}
										</p>

									</div>
								)}
								<FormField
									control={control}
									name="api_key"
									render={({ field }) => (
										<FormItem>
											<FormLabel className="text-xs font-medium text-white/80">
												{isHyperliquidSelected
													? "Wallet Address (0x...)"
													: selectedNativeVenue === "decibel"
														? t("apiKeys.nativeModes.decibelAccountLabel")
														: selectedNativeVenue === "risex"
															? t("apiKeys.nativeModes.risexAccountLabel")
															: t("apiKeys.addModal.keyLabel")}
											</FormLabel>
											<FormControl>
												<Input
													placeholder={
														isHyperliquidSelected || isNativeVenue
															? "0x..."
															: t("apiKeys.addModal.keyPlaceholder")
													}
													{...field}
													value={field.value as string}
													className="rounded-xl bg-white/[0.04] border-white/10 text-white placeholder:text-white/30 focus:border-cyan/50 focus:ring-1 focus:ring-cyan/30 h-10 transition-colors font-mono text-xs"
												/>
											</FormControl>
											<FormMessage className="text-xs text-rose-400" />
										</FormItem>
									)}
								/>
								<FormField
									control={control}
									name="api_secret"
									render={({ field }) => (
										<FormItem>
											<FormLabel className="text-xs font-medium text-white/80">
												{isHyperliquidSelected
													? "Agent Private Key (0x...)"
													: isNativeVenue
														? t("apiKeys.nativeModes.apiWalletSecretLabel")
														: t("apiKeys.addModal.secretLabel")}
											</FormLabel>
											<FormControl>
												<Input
													type="password"
													placeholder={
														isHyperliquidSelected || isNativeVenue
															? "0x..."
															: t("apiKeys.addModal.secretPlaceholder")
													}
													{...field}
													value={field.value as string}
													className="rounded-xl bg-white/[0.04] border-white/10 text-white placeholder:text-white/30 focus:border-cyan/50 focus:ring-1 focus:ring-cyan/30 h-10 transition-colors font-mono text-xs"
												/>
											</FormControl>
											<FormMessage className="text-xs text-rose-400" />
										</FormItem>
									)}
								/>
								{isNativeVenue && nativeProfile && (
									<ManualBuilderApproval key={manualScope} profile={nativeProfile} account={manualAccount}
										onOwnerWallet={()=>setNativeMode("wallet")}
										disabled={isLoading} tr={tr}
										lookup={path => apiClient<BuilderApproval>("/config/native-wallets" + path, {cache:"no-store"})}
										onChange={setManualFee} />
								)}
								{isHyperliquidSelected && (
									<BuilderFeeTierSelector
										selectedRate={selectedFeeRate}
										onSelectRate={(rate) => setValue("builder_fee_rate", rate)}
									/>
								)}
								{needsExtraCredential && (
									<FormField
										control={control}
										name="api_password"
										render={({ field }) => (
											<FormItem>
												<FormLabel className="text-xs font-medium text-white/80">
													{isGateioSelected
														? "Gate.io UID"
														: "Passphrase (Password)"}
												</FormLabel>
												<FormControl>
													<Input
														type="password"
														placeholder={
															isGateioSelected ? "Numeric UID" : "API Passphrase"
														}
														{...field}
														value={field.value as string}
														className="rounded-xl bg-white/[0.04] border-white/10 text-white placeholder:text-white/30 focus:border-cyan/50 focus:ring-1 focus:ring-cyan/30 h-10 transition-colors font-mono text-xs"
													/>
												</FormControl>
												<FormMessage className="text-xs text-rose-400" />
											</FormItem>
										)}
									/>
								)}
								<DialogFooter className="pt-2 gap-2">
									<DialogClose asChild>
										<Button
											type="button"
											variant="outline"
											onClick={onClose}
											disabled={isLoading}
											className="rounded-xl border-white/10 bg-white/[0.04] text-white/70 hover:bg-white/[0.08] hover:text-white transition-colors"
										>
											{t("apiKeys.addModal.cancelButton")}
										</Button>
									</DialogClose>
									<Button
										type="submit"
										disabled={isLoading || (isNativeVenue && !feeFields)}
										className="rounded-xl bg-gradient-to-r from-azure to-cyan text-white font-semibold shadow-[0_0_20px_-3px_rgba(0,212,255,0.6)] hover:shadow-[0_0_25px_-2px_rgba(0,212,255,0.8)] transition-all"
									>
										{isLoading ? (
											<Loader2 className="mr-2 h-4 w-4 animate-spin" />
										) : null}
										{isLoading
											? t("common:loading")
											: t("apiKeys.addModal.addButton")}
									</Button>
								</DialogFooter>
							</>
						)}
					</form>
				</Form>
			</DialogContent>
		</Dialog>
	);
};
