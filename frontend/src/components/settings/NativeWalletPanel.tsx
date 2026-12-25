import {
	AlertTriangle,
	CheckCircle2,
	Circle,
	Info,
	KeyRound,
	Loader2,
	RefreshCw,
	ShieldCheck,
	Wallet,
} from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { riseTestnet } from "viem/chains";
import { encodeAbiParameters, keccak256, toHex } from "viem";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { apiClient } from "@/lib/apiClient";
import NativeBindingFeeEditor from "./NativeBindingFeeEditor";
import DecibelGasFunding from "./DecibelGasFunding";
import {NativeFeeTierSelector} from "./BuilderFeeTierSelector";
import {feePercent, minNativeFee, verifiedLimit, type BuilderApproval,accountIdentity} from "./nativeBuilderFee";

const api = <T,>(path: string, options?: RequestInit) =>
	apiClient<T>("/config/native-wallets" + path, options);

type OperatorLimits = {
	operator: string;
	max_notional_usd: string;
	min_ttl_seconds: number;
	max_ttl_seconds: number;
	relay_available?: boolean;
};
type OperatorStatus = {
	owner: string;
	operator: string;
	chain_id: number;
	active: boolean;
	ready?: boolean;
	readiness?:"ready"|"absent_or_expired"|"spent"|"expires_soon"|"pending_finality_or_unverified";
	live_trading: false;
	expires_at: number;
	remaining_notional_usd: string;
	revocation_preview: unknown;
	approval?: OperatorApproval;
};
type OperatorDraft = {
	owner: string;
	operator: string;
	chain_id: number;
	expires_at: number;
	notional_usd: string;
	preview_only: boolean;
	live_trading: false;
	typed_data: unknown;
	approval_id?: string;
	sign_by?: number;
	mode?: string;
};
type OperatorApproval = {
	approval_id: string;
	state: string;
	observed_remaining_usd: string | null;
	expires_at: number;
	live_trading: false;
};
const RISE_TEST_CHAIN = 11155931;
const RISE_TEST_AUTH = "0x6da86f486b5e6536358f5b122dbe184522ca0ee3";
const RISE_TEST_OPERATOR = "0x03dc3345375fda57b352ebbc7b33fd61daf49a38";

export type Profile = {
	venue: "risex" | "decibel";
	network: "mainnet" | "testnet";
	chain_id: number;
	builder: string | null;
	max_fee_units: number;
	builder_id?: number | null;
	builder_slug?: string | null;
	operator_hub_preview?: OperatorLimits | null;
};
export type Binding = Pick<Profile, "venue" | "network"> & {
	id: string;
	account: string;
	owner: string;
	fee_units: number;
	expires_at: number;
	runtime_key_id?: number | null;
	builder?: string | null;
	delegate?: string;
	chain_id?: number;
};
export type PendingDecibelFee = {id:string; venue:"decibel"; network:Profile["network"]; owner:string; account:string; fee_units:number; expires_at:number; challenge_expiry:number; delegate?:string};
type PublicReceipt = Pick<PendingDecibelFee,"id"|"network"|"owner"|"account"|"fee_units"> & {venue:Profile["venue"]; action:"delegate"|"fee"; tx_hash?:string; builder?:string|null; delegate?:string; expires_at?:number};
type Status = { profiles: Profile[]; bindings: Binding[]; pending_decibel_fee?: PendingDecibelFee[] };
const receiptKey=(uid:string)=>"depthsight.native-wallet.public-receipts.v1:"+uid;
function validPublicReceipt(row:PublicReceipt):boolean {
	return !!row && /^[0-9a-f]{32}$/.test(row.id) && ["risex","decibel"].includes(row.venue) &&
		["mainnet","testnet"].includes(row.network) && ["delegate","fee"].includes(row.action) &&
		!!accountIdentity(row.venue,row.owner) && !!accountIdentity(row.venue,row.account) &&
		Number.isSafeInteger(row.fee_units) && row.fee_units>=0 &&
		(row.delegate===undefined||!!accountIdentity(row.venue,row.delegate)) && (row.expires_at===undefined||Number.isSafeInteger(row.expires_at)&&row.expires_at>0) &&
		(row.venue==="risex"?row.tx_hash===undefined:typeof row.tx_hash==="string"&&/^0x[0-9a-f]{64}$/i.test(row.tx_hash));
}
function loadReceipts(uid:string):PublicReceipt[] {
	if(!uid)return [];
	try {
		const rows=JSON.parse(sessionStorage.getItem(receiptKey(uid))||"[]");
		return Array.isArray(rows)?rows.filter(validPublicReceipt).map(r=>({id:r.id,venue:r.venue,network:r.network,owner:r.owner,account:r.account,fee_units:r.fee_units,action:r.action,builder:typeof r.builder==="string"?r.builder:null,delegate:r.delegate,expires_at:r.expires_at,...(r.venue==="decibel"?{tx_hash:r.tx_hash}:{})})):[];
	} catch {return [];}
}
function saveReceipts(uid:string,rows:PublicReceipt[]) {
	if(!uid)return;
	try {sessionStorage.setItem(receiptKey(uid),JSON.stringify(rows.filter(validPublicReceipt)));}catch{/* storage may be unavailable */}
}

const emptyStatus: Status = { profiles: [], bindings: [] };
type Step = {
	id: string;
	action: "delegate" | "fee";
	owner: string;
	account: string;
	chain_id: number;
	builder: string | null;
	fee_units: number;
	kind: "evm" | "aptos";
	payload: unknown;
	deadline: number;
	delegation_expires_at: number;
	delegate?: string;
};
type Evidence = { signature: string } | { tx_hash: string };
type EvmProvider = {
	request: (args: { method: string; params?: unknown[] }) => Promise<unknown>;
};
type DiscoveredEvmWallet = {
	id: string;
	name: string;
	icon?: string;
	rdns?: string;
	provider: EvmProvider;
};
type SubaccountRow = { subaccount_address: string; is_active: boolean };
type WalletResponse<T> = { status: "Approved"; args: T } | { status: "Rejected" };
type AptosWallet = {
	name: string;
	icon?: string;
	features: {
		"aptos:connect": {
			connect: (silent?: boolean) => Promise<WalletResponse<{ address: unknown }>>;
		};
		"aptos:network": { network: () => Promise<{ chainId: number; name?: string }> };
		"aptos:account": { account: () => Promise<{ address: unknown }> };
		"aptos:signAndSubmitTransaction": {
			signAndSubmitTransaction: (
				args: object,
			) => Promise<WalletResponse<{ hash: string }>>;
		};
	};
};
type Connection =
	| { kind: "evm"; owner: string; provider: EvmProvider; label: string }
	| { kind: "aptos"; owner: string; wallet: AptosWallet; label: string };

export const profileKey = (p: Profile) => p.venue + ":" + p.network;
export const profileLabel = (p: Profile) =>
	`${p.venue === "risex" ? "RISEx" : "Decibel"} · ${p.network}`;

export function useNativeWalletStatus(open: boolean) {
	const [data, setData] = useState<Status>(emptyStatus);
	const [status, setStatus] = useState<"loading" | "ready" | "error">("loading");
	const [previousOpen, setPreviousOpen] = useState(open);
	if (open !== previousOpen) {
		setPreviousOpen(open);
		if (open) {
			setData(emptyStatus);
			setStatus("loading");
		}
	}
	useEffect(() => {
		if (!open) return;
		let active = true;
		void api<Status>("")
			.then((result) => {
				if (active) {
					setData(result);
					setStatus("ready");
				}
			})
			.catch(() => {
				if (active) setStatus("error");
			});
		return () => {
			active = false;
		};
	}, [open]);
	return { data, setData, status };
}

async function switchRiseTestnet(provider: EvmProvider) {
	const chainId = `0x${riseTestnet.id.toString(16)}`;
	if (Number(await provider.request({ method: "eth_chainId" })) === riseTestnet.id)
		return;
	const switchChain = () =>
		provider.request({ method: "wallet_switchEthereumChain", params: [{ chainId }] });
	try {
		await switchChain();
	} catch (error) {
		if (typeof error !== "object" || !error || !("code" in error) || error.code !== 4902)
			throw error;
		await provider.request({
			method: "wallet_addEthereumChain",
			params: [
				{
					chainId,
					chainName: riseTestnet.name,
					nativeCurrency: riseTestnet.nativeCurrency,
					rpcUrls: riseTestnet.rpcUrls.default.http,
					blockExplorerUrls: [riseTestnet.blockExplorers.default.url],
				},
			],
		});
		if (Number(await provider.request({ method: "eth_chainId" })) !== riseTestnet.id)
			await switchChain();
	}
}

export function normalized(value: unknown, kind: Connection["kind"]): string {
	// Wallet Standard may return an AccountAddress object rather than a plain string.
	// Canonicalize only an actual hexadecimal address; never interpret a secret as an address.
	const raw = String(value).trim();
	if (
		!(kind === "evm" ? /^0x[0-9a-f]{40}$/i : /^0x[0-9a-f]{1,64}$/i).test(raw)
	) {
		throw new Error("Invalid wallet address.");
	}
	return kind === "evm"
		? raw.toLowerCase()
		: "0x" + raw.slice(2).toLowerCase().padStart(64, "0");
}

const fmtBps = (units: number) => (units / 100).toFixed(2);
const shortenAddr = (addr: string) =>
	addr.length > 14 ? `${addr.slice(0, 8)}…${addr.slice(-6)}` : addr;

// EIP-6963 multi-wallet discovery (MetaMask, Rabby, RISE Wallet / Porto, etc.) with window.ethereum fallback.
function discoverEvmWallets(
	update: (wallets: DiscoveredEvmWallet[]) => void,
): () => void {
	const byId = new Map<string, DiscoveredEvmWallet>();
	const emit = () => {
		const list = [...byId.values()];
		if (list.length === 0) {
			const fallback = (window as Window & { ethereum?: EvmProvider }).ethereum;
			if (fallback) {
				update([
					{
						id: "injected",
						name: "Browser Wallet",
						provider: fallback,
					},
				]);
				return;
			}
		}
		update(list);
	};
	const onAnnounce = (event: Event) => {
		const detail = (
			event as CustomEvent<{
				info?: { uuid?: string; name?: string; icon?: string; rdns?: string };
				provider?: EvmProvider;
			}>
		).detail;
		if (!detail?.provider || typeof detail.provider.request !== "function") return;
		const id = detail.info?.uuid || detail.info?.rdns || detail.info?.name || "evm";
		byId.set(id, {
			id,
			name: detail.info?.name || "EVM Wallet",
			icon: detail.info?.icon,
			rdns: detail.info?.rdns,
			provider: detail.provider,
		});
		emit();
	};
	window.addEventListener("eip6963:announceProvider", onAnnounce);
	window.dispatchEvent(new Event("eip6963:requestProvider"));
	emit();
	return () => {
		window.removeEventListener("eip6963:announceProvider", onAnnounce);
	};
}

function usableWallet(value: unknown): value is AptosWallet {
	if (!value || typeof value !== "object" || !("features" in value) || !("name" in value))
		return false;
	const w = value as AptosWallet;
	return (
		typeof w.name === "string" &&
		typeof w.features?.["aptos:connect"]?.connect === "function" &&
		typeof w.features?.["aptos:network"]?.network === "function" &&
		typeof w.features?.["aptos:account"]?.account === "function" &&
		typeof w.features?.["aptos:signAndSubmitTransaction"]?.signAndSubmitTransaction ===
			"function"
	);
}

// Standard app/register handshake (AIP-62), no deprecated window.petra globals.
function discoverAptosWallets(update: (wallets: AptosWallet[]) => void): () => void {
	const values = new Set<AptosWallet>();
	const register = (...wallets: unknown[]) => {
		const added = wallets.filter(usableWallet).filter((w) => !values.has(w));
		added.forEach((w) => values.add(w));
		update([...values]);
		return () => {
			added.forEach((w) => values.delete(w));
			update([...values]);
		};
	};
	const dapp = Object.freeze({ register });
	const onWallet = (event: Event) => {
		const f = (event as CustomEvent<unknown>).detail;
		if (typeof f === "function") f(dapp);
	};
	window.addEventListener("wallet-standard:register-wallet", onWallet);
	window.dispatchEvent(new CustomEvent("wallet-standard:app-ready", { detail: dapp }));
	return () => {
		window.removeEventListener("wallet-standard:register-wallet", onWallet);
	};
}

async function verifyWallet(conn: Connection, p: Profile) {
	if (conn.kind === "evm") {
		const cid = Number(await conn.provider.request({ method: "eth_chainId" }));
		const accounts = await conn.provider.request({ method: "eth_accounts" });
		if (cid !== p.chain_id)
			throw new Error("Switch the EVM wallet to the selected RISEx network.");
		if (!Array.isArray(accounts) || normalized(accounts[0], "evm") !== conn.owner)
			throw new Error("Wallet account changed.");
	} else {
		const n = await conn.wallet.features["aptos:network"].network();
		const account = await conn.wallet.features["aptos:account"].account();
		if (n.chainId !== p.chain_id || (n.name && n.name.toLowerCase() !== p.network))
			throw new Error("Switch the Aptos wallet to the selected network.");
		if (normalized(account.address, "aptos") !== conn.owner)
			throw new Error("Wallet account changed.");
	}
}

async function authorize(
	conn: Connection,
	p: Profile,
	step: Step,
	expectedFee: number,
	account: string,
	smartSigMsg: string,
): Promise<Evidence> {
	await verifyWallet(conn, p);
	if (
		step.kind !== conn.kind ||
		step.chain_id !== p.chain_id ||
		step.owner.toLowerCase() !== conn.owner ||
		step.fee_units !== expectedFee ||
		step.builder !== (step.action==="delegate"&&expectedFee===0?null:p.builder) ||
		step.account !== account ||
		Date.now() >= step.deadline * 1000
	) {
		throw new Error("Wallet approval expired or does not match this selection.");
	}
	if (conn.kind === "evm") {
		const typed = step.payload as {
			primaryType: string;
			domain: { chainId: number };
			message: { account: string; hash?: string; signer?:string; expiration?:number|string };
		};
		if (
			!typed ||
			typed.primaryType !==
				(step.action === "delegate" ? "RegisterSigner" : "VerifyWitness") ||
			typed.domain?.chainId !== p.chain_id ||
			typed.message?.account?.toLowerCase() !== conn.owner
		) {
			throw new Error("Unexpected RISEx signing scope.");
		}
		if(step.action==="delegate" && (!step.delegate || normalized(typed.message.signer,"evm")!==normalized(step.delegate,"evm") || normalized(step.delegate,"evm")===conn.owner || String(typed.message.expiration)!==String(step.delegation_expires_at))) throw Error("Unexpected RISEx delegation signer or expiry.");
		if (step.action === "fee") {
			const id = p.builder_id;
			if (typeof id !== "number" || !Number.isInteger(id) || id<1 || id>65535 ||
				!Number.isInteger(expectedFee) || expectedFee<0 || expectedFee>65535 ||
				typed.message.hash?.toLowerCase() !== keccak256(encodeAbiParameters(
					[{type:"bytes32"},{type:"uint16"},{type:"uint16"}],
					[keccak256(toHex("RISE_APPROVE_BUILDER_FEE_V1")),id,expectedFee]
				))) throw Error("Unexpected RISEx builder fee witness.");
		}
		const sig = await conn.provider.request({
			method: "eth_signTypedData_v4",
			params: [conn.owner, JSON.stringify(step.payload)],
		});
		if (typeof sig !== "string") {
			throw new Error("Wallet did not return an EVM signature.");
		}
		if (!/^0x[0-9a-f]{130}$/i.test(sig)) {
			throw new Error(smartSigMsg);
		}
		return { signature: sig };
	}
	const move = step.payload as {
		function: string;
		type_arguments: unknown[];
		arguments: unknown[];
	};
	const fn =
		step.action === "delegate"
			? "delegate_perp_trading_to_for_subaccount"
			: expectedFee === 0 ? "revoke_max_builder_fee_for_subaccount" : "approve_max_builder_fee_for_subaccount";
	if (
		!move ||
		!new RegExp("^0x[0-9a-f]{64}::dex_accounts_entry::" + fn + "$").test(
			move.function,
		) ||
		!Array.isArray(move.type_arguments) ||
		move.type_arguments.length !== 0 ||
		!Array.isArray(move.arguments) ||
		move.arguments.length !== (step.action === "fee" && expectedFee === 0 ? 2 : 3) ||
		move.arguments[0] !== step.account
	) {
		throw new Error("Unexpected Decibel transaction.");
	}
	const a = [...move.arguments];
	if (step.action === "delegate") {
		const expiry = a[2];
		if (
			!Array.isArray(expiry) ||
			expiry.length !== 1 ||
			String(expiry[0]) !== String(step.delegation_expires_at) ||
			!step.delegate || normalized(a[1],"aptos")!==normalized(step.delegate,"aptos") ||
			normalized(a[1], "aptos") === conn.owner
		) {
			throw new Error("Unexpected Decibel delegation parameters.");
		}
		// Aptos SDK takes the scalar inner value for Option<u64>; on-chain JSON
		// exposes it as a one-element vector. Never pass the raw vector to the wallet.
		a[2] = expiry[0];
	} else if (a[1] !== p.builder || (expectedFee !== 0 && String(a[2]) !== String(expectedFee))) {
		throw new Error("Unexpected Decibel builder fee cap.");
	}
	const signed = await conn.wallet.features[
		"aptos:signAndSubmitTransaction"
	].signAndSubmitTransaction({
		payload: {
			function: move.function,
			typeArguments: move.type_arguments,
			functionArguments: a,
		},
	});
	if (signed.status !== "Approved" || !/^0x[0-9a-f]{64}$/i.test(signed.args.hash))
		throw new Error("Wallet did not approve the Aptos transaction.");
	return { tx_hash: signed.args.hash };
}

function checkOperatorTyped(
	value: unknown,
	owner: string,
	usd: string,
	expires: number,
) {
	const typed = value as {
		primaryType: string;
		domain: {
			name: string;
			version: string;
			chainId: number;
			verifyingContract: string;
		};
		message: {
			account: string;
			operator: string;
			budget: string;
			allowanceExpiry: number;
			nonceAnchor: number;
			nonceBitmap: number;
		};
		types: Record<string, { name: string; type: string }[]>;
	};
	const [whole, fraction = ""] = usd.split(".");
	const budget = (
		BigInt(whole) * 10n ** 18n +
		BigInt(fraction.padEnd(18, "0"))
	).toString();
	const exactFields = (name: string, expected: string[]) =>
		Array.isArray(typed?.types?.[name]) &&
		typed.types[name].map((v) => v.name + ":" + v.type).join("|") ===
			expected.join("|");
	if (
		!typed ||
		typed.primaryType !== "PermitSingle" ||
		typed.domain?.chainId !== RISE_TEST_CHAIN ||
		typed.domain?.verifyingContract !== RISE_TEST_AUTH ||
		typed.domain.name !== "RISEx" ||
		typed.domain.version !== "1" ||
		Object.keys(typed.domain).length !== 4 ||
		Object.keys(typed.types).length !== 2 ||
		Object.keys(typed.message || {}).length !== 6 ||
		!exactFields("EIP712Domain", [
			"name:string",
			"version:string",
			"chainId:uint256",
			"verifyingContract:address",
		]) ||
		!exactFields("PermitSingle", [
			"account:address",
			"operator:address",
			"budget:uint96",
			"allowanceExpiry:uint32",
			"nonceAnchor:uint48",
			"nonceBitmap:uint8",
		]) ||
		typed.message.account !== owner ||
		typed.message.operator !== RISE_TEST_OPERATOR ||
		typed.message.budget !== budget ||
		typed.message.allowanceExpiry !== expires ||
		!Number.isSafeInteger(typed.message.nonceAnchor) ||
		typed.message.nonceAnchor < 0 ||
		typed.message.nonceAnchor >= 2 ** 48 ||
		!Number.isSafeInteger(typed.message.nonceBitmap) ||
		typed.message.nonceBitmap < 0 ||
		typed.message.nonceBitmap > 207
	) {
		throw new Error(
			"The RISEx testnet permit does not match this explicit request.",
		);
	}
	return typed;
}

export function MainnetOperatorStatus({binding,tr}: {
	binding: Binding;
	tr: (en: string, ru: string) => string;
}) {
	const [status,setStatus]=useState<OperatorStatus>();
	const [error,setError]=useState("");
	const [busy,setBusy]=useState(false);
	async function check() {
		setBusy(true);setError("");setStatus(undefined);
		try {
			const r=await api<OperatorStatus>("/"+binding.id+"/mainnet-operator-hub",{cache:"no-store"});
			if(r.owner!==binding.owner||r.chain_id!==4153||r.live_trading!==false)
				throw Error(tr("Unexpected RISEx Mainnet wallet scope.","Получено разрешение не для этого кошелька RISEx Mainnet."));
			setStatus(r);
		} catch(e) {
			setError(e instanceof Error?e.message:tr("Mainnet check unavailable.","Проверка Mainnet недоступна."));
		} finally {setBusy(false);}
	}
	useEffect(()=>{void check();}, [binding.id,binding.owner]);
	return <div className="space-y-2 rounded-md border border-white/10 p-3 text-xs">
		<p className="font-medium">{tr("RISEx Mainnet protection","Защита RISEx Mainnet")}</p>
		<p className="text-white/65">{tr(
			"We check existing trading permission automatically. If no valid grant is found, use the same owner account on RISEx to authorize trading and recheck. No signature is needed when already approved.",
			"Проверяем действующее торговое разрешение автоматически. Если его нет, подтвердите торговлю с того же аккаунта RISEx и повторите проверку. Если оно уже есть, новая подпись не нужна.")}</p>
		<div className="flex flex-wrap items-center gap-2">
			{status && !status.ready && status.readiness!=="pending_finality_or_unverified"&&<a className="underline" href="https://www.rise.trade/en" target="_blank" rel="noopener noreferrer">{tr("Open RISEx Mainnet","Открыть RISEx Mainnet")}</a>}
			<Button type="button" variant="outline" size="sm" disabled={busy} onClick={()=>void check()}>{tr("Check Mainnet permission","Проверить разрешение Mainnet")}</Button>
		</div>
		{error&&<p role="alert" className="text-red-300">{error}</p>}
		{status&&<p role="status" className={status.ready?"text-emerald-300":"text-amber-300"}>{
			status.ready&&status.readiness==="ready"
				?tr("Permission verified on Mainnet.","Разрешение подтверждено в Mainnet.")+" "+status.remaining_notional_usd+" USD · "+new Date(status.expires_at*1000).toLocaleString()
				:status.readiness==="pending_finality_or_unverified"
					?tr("Not independently verified yet. Check again after finality.","Разрешение пока не подтверждено. Проверьте ещё раз после финализации.")
					:tr("No usable permission. Check the limit and expiry on RISEx.","Нет действующего разрешения. Проверьте лимит и срок на RISEx.")
		}</p>}
	</div>;
}

export function OperatorHubPreview({
	binding,
	profile,
	limits,
	tr,
	disabled=false,
	onBusy,
	onReady,
	ownerProvider,
}: {
	binding: Pick<Binding,"id"|"owner"|"venue"|"network"|"expires_at">;
	profile: Profile;
	limits: OperatorLimits;
	tr: (en: string, ru: string) => string;
	disabled?:boolean;
	onBusy?:(busy:boolean)=>void;
	onReady?:()=>Promise<void>;
	ownerProvider?:EvmProvider;
}) {
	const [usd, setUsd] = useState("");
	const [ttl, setTtl] = useState<number|"until">("until");
	const finiteExpiry=Number.isSafeInteger(binding.expires_at)&&binding.expires_at>0;
	const remaining=finiteExpiry?binding.expires_at-Math.ceil(Date.now()/1000):null;
	const untilAvailable=remaining!==null&&remaining>=limits.min_ttl_seconds&&remaining<=limits.max_ttl_seconds;
	const [selectedExpiry,setSelectedExpiry]=useState<number>();
	const [wallets,setWallets]=useState<DiscoveredEvmWallet[]>([]);
	const [walletId,setWalletId]=useState("");
	const chosenProvider=useRef<EvmProvider>();
	useEffect(()=>discoverEvmWallets(setWallets),[]);

	const [consent, setConsent] = useState(false);
	const [busy, setBusy] = useState(false);
	const [error, setError] = useState("");
	const [status, setStatus] = useState<OperatorStatus>();
	const [draft, setDraft] = useState<OperatorDraft>();
	const [approval, setApproval] = useState<OperatorApproval>();
	const [pendingId, setPendingId] = useState("");
	const [revokeConfirmed, setRevokeConfirmed] = useState(false);
	const [revocationHash, setRevocationHash] = useState("");
	const base = "/" + binding.id + "/operator-hub";
	const cents=(v:string)=>/^[0-9]{1,15}(\.[0-9]{1,2})?$/.test(v)
		? BigInt(v.split(".")[0])*100n+BigInt((v.split(".")[1]||"").padEnd(2,"0")) : null;
	const requested=cents(usd), maximum=cents(limits.max_notional_usd);
	const durationOptions=[...new Set([limits.min_ttl_seconds,2592000,7776000,31536000,limits.max_ttl_seconds])]
		.filter(v=>Number.isSafeInteger(v)&&v>=limits.min_ttl_seconds&&v<=limits.max_ttl_seconds&&(remaining===null||v<=remaining)).sort((a,b)=>a-b);
	const valid = requested!==null&&maximum!==null&&requested>0n&&requested<=maximum&&(ttl==="until"?untilAvailable:durationOptions.includes(ttl));
	const unresolved=!!pendingId&&(!approval||!["expired","revoked","verified"].includes(approval.state));
	const canGrant=!!status&&!status.active&&!unresolved&&!!limits.relay_available;
	const completed=useRef(false);
	const reset = () => {
		setStatus(undefined);
		setDraft(undefined);
		setError("");
	};
	const inFlight=useRef(false);
	async function run(action: () => Promise<void>, signing=false) {
		if(inFlight.current||disabled)return;
		inFlight.current=true;
		setBusy(true);
		if(signing)onBusy?.(true);
		setError("");
		try {
			await action();
		} catch (e) {
			setError(
				e instanceof Error
					? e.message
					: tr("Testnet verification unavailable.", "Проверка тестнета недоступна."),
			);
		} finally {
			inFlight.current=false;
			setBusy(false);
			if(signing)onBusy?.(false);
		}
	}
	function verifyReply(result: {
		owner: string;
		operator: string;
		chain_id: number;
		live_trading: false;
	}) {
		if (
			result.owner !== binding.owner ||
			result.operator !== limits.operator ||
			result.chain_id !== profile.chain_id ||
			result.live_trading !== false
		)
			throw new Error(
				tr(
					"Unexpected testnet allowance scope.",
					"Получены данные не того кошелька или тестнета.",
				),
			);
	}
	async function read() {
		reset();
		const r = await api<OperatorStatus>(base,{cache:"no-store"});
		verifyReply(r);
		setStatus(r);
		if (r.approval) {
			setApproval(r.approval);
			setPendingId(r.approval.approval_id);
		}
		if(r.ready===true&&r.readiness==="ready"&&onReady&&!completed.current){
			await onReady();
			completed.current=true;
		}
	}
	useEffect(()=>{if(!disabled)void run(read);},[base,disabled]);
	useEffect(()=>{if(ttl==="until"&&!untilAvailable&&durationOptions.length)setTtl(durationOptions[0]);},[untilAvailable,limits.min_ttl_seconds,limits.max_ttl_seconds]);
	async function ownerWallet() {
		const provider = ownerProvider||wallets.find(w=>w.id===walletId)?.provider||(wallets.length===1?wallets[0].provider:undefined);
		if (!provider)
			throw new Error(
				tr(
					"Open in a browser with the RISEx testnet wallet.",
					"Откройте страницу в браузере с кошельком RISEx testnet.",
				),
			);
		if (
			profile.chain_id !== RISE_TEST_CHAIN ||
			profile.network !== "testnet" ||
			limits.operator !== RISE_TEST_OPERATOR
		)
			throw new Error(
				tr(
					"Only the pinned RISEx testnet is supported.",
					"Разрешён только проверенный тестнет RISEx.",
				),
			);
		const accounts = await provider.request({ method: "eth_requestAccounts" });
		if (
			!Array.isArray(accounts) ||
			normalized(accounts[0], "evm") !== binding.owner
		)
			throw new Error(
				tr(
					"Select the wallet that owns this binding.",
					"Выберите кошелёк, привязанный к этому аккаунту.",
				),
			);
		await verifyWallet(
			{ kind: "evm", provider, owner: binding.owner, label: "EVM" },
			profile,
		);
		return provider;
	}
	async function prepare(allowSignature = false) {
		if (!consent || !valid || (allowSignature && !canGrant))
			throw new Error(
				tr("Confirm the separate limit first.", "Сначала подтвердите отдельный лимит."),
			);
		chosenProvider.current=await ownerWallet();
		const r = await api<OperatorDraft>(
			base + (allowSignature ? "/challenge" : "/preview"),
			{
				method: "POST",
				body: JSON.stringify({
					notional_usd: usd,
					...(ttl==="until"?{until_binding_expiry:true}:{ttl_seconds:ttl}),
					explicit: true,
				}),
			},
		);
		verifyReply(r);
		const localNow = Date.now();
		if (
			r.preview_only !== !allowSignature ||
			cents(r.notional_usd) !== requested ||
			!Number.isSafeInteger(r.expires_at) ||
			r.expires_at * 1000 < localNow ||
			(ttl==="until" ? r.expires_at!==binding.expires_at : Math.abs(r.expires_at*1000-localNow-ttl*1000)>15000) ||
			(finiteExpiry&&r.expires_at>binding.expires_at) ||
			(allowSignature &&
				(r.mode !== "signed-testnet-relay" ||
					!r.approval_id ||
					!/^[0-9a-f]{32}$/.test(r.approval_id) ||
					!r.sign_by ||
					r.sign_by * 1000 <= localNow ||
					r.sign_by * 1000 > localNow + 135000))
		)
			throw new Error(
				tr(
					"The request does not match the requested limit or deadline.",
					"Лимит или срок подготовленного разрешения не совпал.",
				),
			);
		checkOperatorTyped(r.typed_data, binding.owner, usd, r.expires_at);
		setDraft(r);
		setSelectedExpiry(r.expires_at);
		setConsent(false);
		return r;
	}
	async function sign(prepared=draft) {
		const draft=prepared;
		if (
			!limits.relay_available ||
			!draft?.approval_id ||
			draft.preview_only ||
			!draft.sign_by ||
			draft.sign_by * 1000 <= Date.now()
		)
			throw new Error(
				tr(
					"Prepare a fresh explicit testnet approval.",
					"Подготовьте новое разрешение для тестнета.",
				),
			);
		const typed = checkOperatorTyped(
			draft.typed_data,
			binding.owner,
			usd,
			draft.expires_at,
		);
		const provider = chosenProvider.current||await ownerWallet();
		await verifyWallet({kind:"evm",provider,owner:binding.owner,label:"EVM"},profile);
		const signature = await provider.request({
			method: "eth_signTypedData_v4",
			params: [binding.owner, JSON.stringify(typed)],
		});
		if (typeof signature !== "string" || !/^0x[0-9a-f]{130}$/i.test(signature))
			throw new Error("Wallet did not provide the owner signature.");
		await verifyWallet(
			{ kind: "evm", provider, owner: binding.owner, label: "EVM" },
			profile,
		);
		if (draft.sign_by * 1000 <= Date.now())
			throw new Error(
				tr(
					"The request expired before submission.",
					"Срок запроса истёк до отправки.",
				),
			);
		const id = draft.approval_id;
		setPendingId(id);
		setDraft(undefined);
		try {
			const r = await api<OperatorApproval>(base + "/approvals/" + id + "/submit", {
				method: "POST",
				body: JSON.stringify({ signature }),
			});
			if (r.approval_id !== id || r.live_trading !== false)
				throw new Error("Unexpected RISEx approval identity.");
			setApproval(r);
			if(r.state==="verified")await read();
		} catch {
			throw new Error(
				tr(
					"The result is unknown. Check status before doing anything else.",
					"Результат неизвестен. Проверьте статус, не подписывайте и не отправляйте повторно.",
				),
			);
		}
	}
	async function refreshApproval() {
		if (!pendingId) return;
		const r = await api<OperatorApproval>(base + "/approvals/" + pendingId, {
			cache: "no-store",
		});
		if (r.approval_id !== pendingId || r.live_trading !== false)
			throw new Error("Unexpected RISEx approval identity.");
		setApproval(r);
		if(["verified","expired","revoked"].includes(r.state))await read();
	}
	async function revoke() {
		if (
			!limits.relay_available ||
			!revokeConfirmed ||
			!status?.active ||
			revocationHash
		)
			throw new Error(
				tr(
					"Revocation is a separate action.",
					"Отзыв разрешения требует отдельного подтверждения.",
				),
			);
		const tx = status.revocation_preview as {
			chainId: string;
			from: string;
			to: string;
			data: string;
			value: string;
		};
		if (
			!tx ||
			Number(tx.chainId) !== RISE_TEST_CHAIN ||
			tx.from !== binding.owner ||
			tx.to !== RISE_TEST_AUTH ||
			tx.data !== "0x44689341" + RISE_TEST_OPERATOR.slice(2).padStart(64, "0") ||
			tx.value !== "0x0"
		)
			throw new Error("Unexpected testnet revocation target.");
		const provider = await ownerWallet();
		const hash = await provider.request({
			method: "eth_sendTransaction",
			params: [tx],
		});
		if (typeof hash !== "string" || !/^0x[0-9a-f]{64}$/i.test(hash))
			throw new Error(
				"Wallet did not return a transaction hash. Check chain status before retrying.",
			);
		setRevocationHash(hash);
		setRevokeConfirmed(false);
	}
	return (
		<div className="mt-2 rounded-xl border border-white/10 bg-white/[0.03] p-3 space-y-2 text-[11px] text-white/75">
			<p className="font-medium text-white/90">{tr("RISEx Testnet trading permission", "RISEx Testnet · разрешение на торговлю")}</p>
			{!limits.relay_available&&<p role="alert" className="text-amber-300">{tr("Owner approval is not available on this server. Trading requires a verified OperatorHub allowance.", "Подпись владельца недоступна на этом сервере. Для торговли требуется проверенное разрешение OperatorHub.")}</p>}
			<p className="text-white/60 leading-relaxed">
				{tr(
					"Required for protective orders. This is a total order notional limit, not a fee or deposit. It does not activate a bot. Disconnecting does not revoke it.",
					"Необходимо для защитных ордеров. Это суммарный лимит объёма ордеров, а не комиссия или депозит. Разрешение не запускает бота. Отключение кошелька его не отзывает.",
				)}
			</p>
			<p className="font-mono text-[10px] text-white/60 break-all">
				{tr("Owner", "Владелец")}: <code>{binding.owner}</code><br/>
				{tr("Operator", "Оператор")}: <code>{limits.operator}</code> ·{" "}
				{tr("Chain ID", "ID сети")}: {profile.chain_id}
			</p>
			<Button
				type="button"
				size="sm"
				variant="outline"
				className="rounded-lg border-white/10 bg-white/[0.04] text-white/80 hover:bg-white/[0.08]"
				disabled={busy||disabled}
				onClick={() => void run(read)}
			>
				{tr("Check on-chain allowance", "Проверить разрешение в сети")}
			</Button>
			{status && (
				<div className="space-y-2">
					{status.ready===true&&status.readiness==="ready"&&<p role="status" className="text-emerald-300">{tr("Trading permission verified","Разрешение на торговлю подтверждено")}</p>}
					{status.readiness==="spent"&&<p role="alert" className="text-amber-300">{tr("Limit spent; revoke or wait for expiry before granting again.","Лимит исчерпан; отзовите разрешение или дождитесь истечения срока.")}</p>}
					{status.readiness==="expires_soon"&&<p role="alert" className="text-amber-300">{tr("Allowance expires soon; renew before trading.","Срок разрешения скоро истечёт; обновите его перед торговлей.")}</p>}
					{status.readiness==="pending_finality_or_unverified"&&<p role="status" className="text-amber-300">{tr("Waiting for verified on-chain allowance.","Ожидается подтверждённое разрешение в сети.")}</p>}
					{status.active ? (
						<p>
							{tr("Remaining notional", "Остаток лимита")}:{" "}
							{status.remaining_notional_usd} USD · {tr("Expires", "Истекает")}{" "}
							{new Date(status.expires_at * 1000).toLocaleString()}
						</p>
					) : (
						<p>{tr("No active allowance", "Нет активного разрешения")}</p>
					)}
					{status.revocation_preview != null && (
						<details className="space-y-1.5">
							<summary className="cursor-pointer text-white/80">
								{tr(
									"Separate wallet revocation",
									"Отдельный отзыв через кошелёк",
								)}
							</summary>
							<pre className="overflow-x-auto whitespace-pre-wrap rounded-lg bg-black/30 p-2 text-[10px]">
								{JSON.stringify(status.revocation_preview, null, 2)}
							</pre>
							{limits.relay_available && !revocationHash && (
								<>
									<label className="flex items-start gap-2">
										<input
											type="checkbox"
											checked={revokeConfirmed}
											disabled={busy||disabled}
											onChange={(e) => setRevokeConfirmed(e.target.checked)}
										/>
										<span>
											{tr(
												"I have stopped this strategy and verified no open positions or orders remain; revocation can prevent protective orders from triggering.",
												"Я остановил стратегию и убедился, что нет открытых позиций и ордеров; после отзыва защитные ордера могут не сработать.",
											)}
										</span>
									</label>
									<Button
										type="button"
										size="sm"
										variant="outline"
										className="rounded-lg border-rose-500/30 text-rose-300 hover:bg-rose-500/10"
										disabled={busy || disabled || !revokeConfirmed}
										onClick={() => void run(revoke,true)}
									>
										{tr(
											"Revoke in testnet wallet",
											"Отозвать в тестовом кошельке",
										)}
									</Button>
								</>
							)}
						</details>
					)}
					{revocationHash && (
						<p className="font-mono text-[10px] break-all">
							{tr(
								"Sent by wallet; check finalized status",
								"Отправлено кошельком; проверьте подтверждение в сети",
							)}
							: <code>{revocationHash}</code>
						</p>
					)}
				</div>
			)}
			{!status&&<p role="status">{tr("Allowance not yet verified","Разрешение ещё не проверено")}</p>}
			{canGrant&&<>
			{!ownerProvider&&wallets.length>1&&<label className="block">{tr("Owner wallet","Кошелёк владельца")}<select className="h-8 w-full rounded-lg border border-white/10 bg-obsidian px-2 text-xs" value={walletId} onChange={e=>{setWalletId(e.target.value);chosenProvider.current=undefined;setDraft(undefined);setConsent(false);}} disabled={busy||disabled}><option value="">{tr("Select wallet","Выберите кошелёк")}</option>{wallets.map(w=><option key={w.id} value={w.id}>{w.name}</option>)}</select></label>}
			<label className="block space-y-1">
				<span>
					{tr("Total notional cap, USD (max. ", "Лимит объёма, USD (макс. ")}
					{limits.max_notional_usd})
				</span>
				<Input
					className="h-8 rounded-lg bg-white/[0.04] border-white/10 font-mono text-xs"
					inputMode="decimal"
					value={usd}
					maxLength={18}
					onChange={(e) => {
						setUsd(e.target.value);
						setDraft(undefined);
						setConsent(false);
					}}
					disabled={busy||disabled}
				/>
			</label>
			<label className="block space-y-1">
				<span>{tr("Duration", "Срок действия")}</span>
				<select
					className="h-8 w-full rounded-lg border border-white/10 bg-obsidian px-2 text-xs text-white"
					value={ttl}
					onChange={(e) => {
						setTtl(e.target.value==="until"?"until":Number(e.target.value));
						setDraft(undefined);
						setConsent(false);
					}}
					disabled={busy||disabled}
				>
					{untilAvailable&&<option value="until">{tr("Until API key expiry","До истечения API-ключа")} · {new Date(binding.expires_at*1000).toLocaleString()}</option>}
					{ttl==="until"&&!untilAvailable&&<option value="until" disabled>{tr("Select duration","Выберите срок")}</option>}
					{durationOptions.map(v => (
							<option key={v} value={v}>
								{v>=86400? (v/86400)+tr(" days"," дн.") : v>=3600? (v/3600)+tr(" hours"," ч.") : (v/60)+tr(" min"," мин.")}
							</option>
						))}
				</select>
			</label>
			<p className="text-white/60">{tr("Allowance expiry","Срок разрешения")}: {ttl==="until"&&untilAvailable?new Date(binding.expires_at*1000).toLocaleString():typeof ttl==="number"?tr("Approximately ","Примерно ")+new Date((Math.ceil(Date.now()/1000)+ttl)*1000).toLocaleString():tr("Choose duration","Выберите срок")}</p>
			<label className="flex items-start gap-2">
				<input
					type="checkbox"
					checked={consent}
					onChange={(e) => setConsent(e.target.checked)}
					disabled={busy||disabled}
				/>
				<span>
					{tr(
						"I authorize this RISEx Testnet order limit and expiry.",
						"Разрешаю указанный лимит ордеров и срок действия в RISEx Testnet.",
					)}
				</span>
			</label>
			<Button type="button" size="sm" className="rounded-lg bg-gradient-to-r from-azure to-cyan text-white"
				disabled={busy||disabled||!valid||(!consent&&!draft)||(!ownerProvider&&wallets.length>1&&!walletId)}
				onClick={()=>void run(async()=>{const prepared=draft&&draft.sign_by&&draft.sign_by*1000>Date.now()?draft:await prepare(true);await sign(prepared);},true)}>
				{tr("Authorize with owner wallet","Подписать разрешение кошельком владельца")}
			</Button>
			</>}
			{selectedExpiry&&<p role="status">{tr("Prepared allowance expires","Точный срок подготовленного разрешения")}: {new Date(selectedExpiry*1000).toLocaleString()}</p>}
			{pendingId && (
				<Button
					type="button"
					size="sm"
					variant="outline"
					className="rounded-lg border-white/10"
					disabled={busy||disabled}
					onClick={() => void run(refreshApproval)}
				>
					{tr(
						"Check submitted approval without resending",
						"Проверить отправленное разрешение без повтора",
					)}
				</Button>
			)}
			{approval && (
				<p role="status" className="text-emerald-300">
					{approval.state === "verified"
						? tr(
								"Verified on the finalized chain",
								"Подтверждено в финализированной цепочке",
							) +
							" · " +
							approval.observed_remaining_usd +
							" USD"
						: tr(
								"Not verified for use",
								"Не подтверждено для использования",
							) +
							" · " +
							approval.state}
				</p>
			)}
			{error && (
				<p role="alert" className="text-rose-400">
					{error}
				</p>
			)}
		</div>
	);
}

// Signed wallet bindings and usable trading API keys are distinct. A fresh read
// before any projection proves the same binding is still verified and unlinked;
// a lost response or concurrent prepare is reconciled by reading the same row.
export async function prepareVerifiedBinding(binding: Binding, profile: Profile, allowTestnet: boolean,
	call: typeof api = api): Promise<Binding> {
	const kind = profile.venue === "risex" ? "evm" : "aptos";
	if (!/^[0-9a-f]{32}$/.test(binding.id) || binding.venue !== profile.venue ||
		binding.network !== profile.network || (binding.network === "testnet" && !allowTestnet))
		throw new Error("Wallet binding does not match the selected network.");
	const account = normalized(binding.account,kind), owner = normalized(binding.owner,kind);
	const read = async () => {
		const status = await call<Status>("", {cache:"no-store"});
		if (!status.profiles.some(p => p.venue===profile.venue && p.network===profile.network))
			throw new Error("Wallet network is unavailable.");
		const row = status.bindings.find(b=>b.id===binding.id && b.venue===profile.venue && b.network===profile.network);
		if (!row || normalized(row.account,kind)!==account || normalized(row.owner,kind)!==owner ||
			row.fee_units!==binding.fee_units || (binding.builder!==undefined && row.builder!==binding.builder) ||
			(binding.delegate!==undefined && (!row.delegate || normalized(row.delegate,kind)!==normalized(binding.delegate,kind))))
			throw new Error("Wallet binding is unavailable or has changed.");
		if (row.runtime_key_id != null && (!Number.isSafeInteger(row.runtime_key_id) || row.runtime_key_id<=0))
			throw new Error("Invalid trading key reference.");
		return row;
	};
	const current = await read();
	if (current.runtime_key_id != null) return current;
	const exchange = profile.venue + (profile.network==="testnet" ? "_testnet" : "");
	try {
		const response = await call<{api_key_id:number;exchange:string;is_active:boolean}>(
			"/"+binding.id+"/prepare-"+profile.network+"-worker",
			{method:"POST",body:JSON.stringify({venue:binding.venue,network:binding.network})});
		if (!Number.isSafeInteger(response.api_key_id) || response.api_key_id<=0 ||
			response.exchange!==exchange || response.is_active!==false)
			throw new Error("Unexpected trading key preparation result.");
		return {...current,runtime_key_id:response.api_key_id};
	} catch (error) {
		// No retry POST here. Only an independently observed exact link can
		// turn a 409/timeout into success; otherwise leave the verified wallet.
		try {
			const observed=await read();
			if(observed.runtime_key_id!=null) return observed;
		} catch { /* preserve the actual preparation error */ }
		throw error;
	}
}

export default function NativeWalletPanel({
	profile: p,
	allowTestnet = false,
	userScope = "",
	pendingDecibelFee = [],
	bindings,
	onConnected,
	onWorkerPrepared,
	onSwitchToManualMode,
	onPendingChange,
}: {
	profile: Profile;
	allowTestnet?: boolean;
	userScope?: string;
	pendingDecibelFee?: PendingDecibelFee[];
	bindings: Binding[];
	onConnected: (binding: Binding) => void;
	onWorkerPrepared: () => void;
	onSwitchToManualMode?: () => void;
	onPendingChange?: (pending:boolean) => void;
}) {
	const { i18n, t } = useTranslation("settings");
	const ru = (i18n.resolvedLanguage || i18n.language || "").startsWith("ru");
	const tr = (en: string, ruText: string) => (ru ? ruText : en);

	const [evmWallets, setEvmWallets] = useState<DiscoveredEvmWallet[]>([]);
	const [evmWalletIndex, setEvmWalletIndex] = useState(0);
	const [aptosWallets, setAptosWallets] = useState<AptosWallet[]>([]);
	const [aptosWalletIndex, setAptosWalletIndex] = useState(0);

	const [subaccounts, setSubaccounts] = useState<SubaccountRow[]>([]);
	const [loadingSubs, setLoadingSubs] = useState(false);
	const subaccountRequest = useRef(0);
	const [manualSubInput, setManualSubInput] = useState(false);
	const [account, setAccount] = useState("");

	const minimumFee = minNativeFee(p);
	const feeConfigured = !!p.builder && p.max_fee_units >= Math.max(1,minimumFee);
	const [fee, setFee] = useState(minimumFee);
	const [expiryDays,setExpiryDays]=useState<30|90|365>(90);

	const [approvedFeeUnits, setApprovedFeeUnits] = useState<number | null>(null);
	useEffect(()=>{setFee(minimumFee);setApprovedFeeUnits(null);}, [p.builder,p.max_fee_units,minimumFee]);
	const [busy, setBusy] = useState(false);
	const [error, setError] = useState("");
	const [conn, setConn] = useState<Connection>();
	const [step, setStep] = useState<Step>();
	const [submitted, setSubmitted] = useState<Evidence>();
	// A failed receipt verification must not trap the dialog. Only the actual
	// wallet prompt/network request blocks closing.
	useEffect(() => { onPendingChange?.(busy); return () => onPendingChange?.(false); }, [busy, onPendingChange]);
	const [receipts,setReceipts]=useState<PublicReceipt[]>(()=>loadReceipts(userScope));
	const [resumeId,setResumeId]=useState("");
	const [resolvedReceiptIds,setResolvedReceiptIds]=useState<string[]>([]);
	const [hiddenReceiptIds,setHiddenReceiptIds]=useState<string[]>([]);
	const [resumeHash,setResumeHash]=useState("");
	const updateReceipts=(row?:PublicReceipt,remove?:string)=>{
		const prior=loadReceipts(userScope).filter(r=>r.id!==(row?.id||remove));
		const next=row?[...prior,row]:prior;
		if(row)setResolvedReceiptIds(ids=>ids.filter(id=>id!==row.id));
		else if(remove)setResolvedReceiptIds(ids=>[...ids,remove]);
		saveReceipts(userScope,next);setReceipts(next);
	};
	const scopedReceipts=receipts.filter(r=>r.venue===p.venue&&r.network===p.network&&!hiddenReceiptIds.includes(r.id));
	const scopedPending=pendingDecibelFee.filter(r=>r.venue===p.venue&&r.network===p.network&&!resolvedReceiptIds.includes(r.id)&&!hiddenReceiptIds.includes(r.id));
	const resumeRows:PublicReceipt[]=[...scopedPending.map(r=>({id:r.id,venue:r.venue,network:r.network,owner:r.owner,account:r.account,fee_units:r.fee_units,action:"fee" as const,builder:p.builder,delegate:r.delegate,expires_at:r.expires_at||undefined,
		tx_hash:scopedReceipts.find(x=>x.id===r.id&&x.owner===r.owner&&x.account===r.account&&x.fee_units===r.fee_units&&x.action==="fee"&&(!x.delegate||x.delegate===r.delegate)&&(!x.expires_at||x.expires_at===r.expires_at))?.tx_hash})),
		...scopedReceipts.filter(r=>!scopedPending.some(x=>x.id===r.id))];
	const resumeRow=resumeRows.find(r=>r.id===resumeId)||resumeRows[0];
	const displayedHash=resumeId===resumeRow?.id?resumeHash:(resumeRow?.tx_hash||"");


	const isDecibel = p.venue === "decibel";
	useEffect(() => {
		if (isDecibel) return discoverAptosWallets(setAptosWallets);
		return discoverEvmWallets(setEvmWallets);
	}, [isDecibel]);

	useEffect(() => {
		if (evmWalletIndex >= evmWallets.length) setEvmWalletIndex(0);
	}, [evmWallets.length, evmWalletIndex]);
	useEffect(() => {
		if (aptosWalletIndex >= aptosWallets.length) setAptosWalletIndex(0);
	}, [aptosWallets.length, aptosWalletIndex]);

	// Check current on-chain builder fee status once owner & trading account are known.
	useEffect(() => {
		const owner = conn?.owner;
		const acc = isDecibel ? account.trim() : owner;
		setApprovedFeeUnits(null);
		if (!p.builder || !owner || !acc) {
			setApprovedFeeUnits(null);
			return;
		}
		if (isDecibel && !/^0x[0-9a-f]{1,64}$/i.test(acc)) return;
		let active = true;
		const qs = new URLSearchParams({
			venue: p.venue,
			network: p.network,
			owner,
			...(isDecibel ? { account: normalized(acc, "aptos") } : {}),
		});
		setApprovedFeeUnits(null);
		void api<BuilderApproval>(`/builder-status?${qs.toString()}`, {cache:"no-store"})
			.then((res) => {
				if (active) {
					const scopeMatches = accountIdentity(p.venue,res.owner) === accountIdentity(p.venue,owner);
					setApprovedFeeUnits(scopeMatches ? verifiedLimit(p,acc,res) : 0);
				}
			})
			.catch(() => {
				if (active) setApprovedFeeUnits(null);
			});
		return () => {
			active = false;
		};
	}, [conn?.owner, account, isDecibel, p.builder, p.venue, p.network, p.max_fee_units]);

	const scope = { venue: p.venue, network: p.network };
	const json = (body: object) => ({
		method: "POST",
		body: JSON.stringify(body),
	});
	const wait = async (action: () => Promise<void>) => {
		setBusy(true);
		setError("");
		try {
			await action();
		} catch (e) {
			setError(
				e instanceof Error
					? e.message
					: t("apiKeys.nativeWallet.connectionFailed"),
			);
		} finally {
			setBusy(false);
		}
	};

	async function loadDecibelSubaccounts(ownerAddr: string, freshOwner = false) {
		const request = ++subaccountRequest.current;
		setLoadingSubs(true);
		try {
			const qs = new URLSearchParams({ network: p.network, owner: ownerAddr });
			const res = await api<{ subaccounts: SubaccountRow[] }>(
				`/decibel-subaccounts?${qs.toString()}`,
			);
			if (request !== subaccountRequest.current) return;
			const rows = Array.isArray(res.subaccounts) ? res.subaccounts : [];
			setSubaccounts(rows);
			if (rows.length > 0 && (freshOwner || !account.trim())) {
				setAccount(rows[0].subaccount_address);
				setManualSubInput(false);
			} else if (rows.length === 0) {
				setManualSubInput(true);
			}
		} catch {
			if (request !== subaccountRequest.current) return;
			setSubaccounts([]);
			setManualSubInput(true);
		} finally {
			if (request === subaccountRequest.current) setLoadingSubs(false);
		}
	}

	async function connectWallet(): Promise<Connection> {
		if (!isDecibel) {
			const selected = evmWallets[evmWalletIndex];
			const provider =
				selected?.provider ||
				(window as Window & { ethereum?: EvmProvider }).ethereum;
			if (!provider) {
				throw new Error(t("apiKeys.nativeWallet.noEvmWallet"));
			}
			if (p.network === "testnet" && p.chain_id === riseTestnet.id) {
				await switchRiseTestnet(provider);
			}
			const accounts = await provider.request({ method: "eth_requestAccounts" });
			if (!Array.isArray(accounts))
				throw new Error("EVM wallet account is unavailable.");
			const current: Connection = {
				kind: "evm",
				owner: normalized(accounts[0], "evm"),
				provider,
				label: selected?.name || "EVM Wallet",
			};
			await verifyWallet(current, p);
			setConn(current);
			return current;
		}
		const wallet = aptosWallets[aptosWalletIndex];
		if (!wallet) {
			throw new Error(t("apiKeys.nativeWallet.noAptosWallet"));
		}
		const result = await wallet.features["aptos:connect"].connect(false);
		if (result.status !== "Approved")
			throw new Error("Aptos connection not approved.");
		const current: Connection = {
			kind: "aptos",
			owner: normalized(result.args.address, "aptos"),
			wallet,
			label: wallet.name,
		};
		await verifyWallet(current, p);
		const freshOwner = current.owner !== conn?.owner;
		if (freshOwner) { setAccount(""); setSubaccounts([]); setApprovedFeeUnits(null); setManualSubInput(false); }
		setConn(current);
		await loadDecibelSubaccounts(current.owner, freshOwner);
		return current;
	}

	async function prepare() {
		if (minimumFee && (!feeConfigured||fee<minimumFee)) throw Error(tr("Mainnet requires a verified 0.01% minimum fee", "Mainnet требует подтвержденную комиссию от 0.01%"));
		if (isDecibel && !conn) { await connectWallet(); return; }
		const current = conn || (await connectWallet());
		await verifyWallet(current, p);
		const chosenAccount =
			current.kind === "aptos" ? account.trim() : current.owner;
		if (current.kind === "aptos" && !chosenAccount) {
			throw new Error(t("apiKeys.nativeWallet.selectSubaccountFirst"));
		}
		const newStep = await api<Step>(
			"/begin",
			json({
				...scope,
				owner: current.owner,
				account:
					current.kind === "aptos"
						? normalized(chosenAccount, "aptos")
						: current.owner,
				fee_units: fee,
				expiry_days: expiryDays,
			}),
		);
		if(!newStep.delegate || normalized(newStep.delegate,current.kind)===current.owner || !Number.isSafeInteger(newStep.delegation_expires_at) || Math.abs(newStep.delegation_expires_at-Math.floor(Date.now()/1000)-expiryDays*86400)>300)throw Error(tr("Unexpected wallet authorization expiry","Неожиданный срок разрешения кошелька"));
		setConn(current);
		setStep(newStep);
		setSubmitted(undefined);
	}

	async function confirm() {
		if (!conn || !step) return;
		const expectedAccount =
			conn.kind === "aptos" ? normalized(account.trim(), "aptos") : conn.owner;
		const existing = submitted;
		const evidence =
			existing ||
			(await authorize(
				conn,
				p,
				step,
				fee,
				expectedAccount,
				t("apiKeys.nativeWallet.smartAccountUnsupported"),
			));
		setSubmitted(evidence);
		updateReceipts({id:step.id,venue:p.venue,network:p.network,owner:conn.owner,account:expectedAccount,fee_units:fee,action:step.action,builder:p.builder,delegate:step.delegate,expires_at:step.delegation_expires_at,
			...("tx_hash" in evidence?{tx_hash:evidence.tx_hash}:{})});
		// Retry means read verification for an already relayed RISEx approval,
		// or checking the same Aptos hash. It never prompts to sign again.
		let next:Step|{action:"connected";binding:Binding};
		try {next=await api<Step|{action:"connected";binding:Binding}>("/"+step.id+"/confirm",json({...scope,action:step.action,...evidence}));}
		catch(e){
			const recovered=await recoverBinding({id:step.id,venue:p.venue,network:p.network,owner:conn.owner,account:expectedAccount,fee_units:fee,action:step.action,builder:p.builder,delegate:step.delegate,expires_at:step.delegation_expires_at}).catch(()=>undefined);
			if(!recovered)throw e;
			next={action:"connected",binding:recovered};
		}
		if (next.action === "connected") {
			const binding=next.binding;
			if (!binding || binding.venue!==p.venue || binding.network!==p.network ||
				normalized(binding.owner,conn.kind)!==conn.owner || normalized(binding.account,conn.kind)!==expectedAccount ||
				binding.fee_units!==fee || (fee>0 && binding.builder!==p.builder) ||
				!binding.delegate || !step.delegate || normalized(binding.delegate,conn.kind)!==normalized(step.delegate,conn.kind) || binding.expires_at!==step.delegation_expires_at || !/^[0-9a-f]{32}$/.test(binding.id))
				throw Error("Unexpected verified wallet binding.");
			updateReceipts(undefined,step.id);
			onConnected(binding);
			try { if(binding.venue==="risex"&&binding.network==="mainnet")await prepareBinding(binding); }
			finally { setStep(undefined); setSubmitted(undefined); }
		} else {
			if(next.id!==step.id||next.action!=="fee"||!next.delegate||!step.delegate||normalized(next.delegate,conn.kind)!==normalized(step.delegate,conn.kind)||next.delegation_expires_at!==step.delegation_expires_at)throw Error("Unexpected next wallet approval grant.");
			updateReceipts(undefined,step.id);
			setStep(next);
			setSubmitted(undefined);
		}
	}

	async function recoverBinding(row:PublicReceipt):Promise<Binding|undefined> {
		const kind=row.venue==="risex"?"evm":"aptos";
		const expectedOwner=normalized(row.owner,kind),expectedAccount=normalized(row.account,kind);
		const status=await api<Status>("",{cache:"no-store"});
		const expectedBuilder=row.builder??p.builder;
		const rows=status.bindings.filter(b=>b.venue===row.venue&&b.network===row.network&&
			normalized(b.owner,kind)===expectedOwner&&normalized(b.account,kind)===expectedAccount&&b.fee_units===row.fee_units&&
			(row.fee_units===0 || (!!expectedBuilder && b.builder===expectedBuilder)) &&
			(!row.delegate||!!b.delegate&&normalized(b.delegate,kind)===normalized(row.delegate,kind)) && (row.expires_at===undefined||b.expires_at===row.expires_at));
		return rows.find(b=>b.id===row.id) || (rows.length===1?rows[0]:undefined);
	}

	async function resumeApproval(row:PublicReceipt,hash:string) {
		const kind=p.venue==="risex"?"evm":"aptos";
		const expectedOwner=normalized(row.owner,kind), expectedAccount=normalized(row.account,kind);
		if(row.venue!==p.venue||row.network!==p.network||(!allowTestnet&&row.network==="testnet"))throw Error("Wrong approval network.");
		const matches=(b:Binding)=>b.venue===row.venue&&b.network===row.network&&normalized(b.owner,kind)===expectedOwner&&normalized(b.account,kind)===expectedAccount&&b.fee_units===row.fee_units&&(row.fee_units===0||b.builder===(row.builder??p.builder))&&(!row.delegate||!!b.delegate&&normalized(b.delegate,kind)===normalized(row.delegate,kind))&&(row.expires_at===undefined||b.expires_at===row.expires_at);
		// RISEx evidence is deliberately not persisted. Consult the current
		// authenticated binding status; never ask the wallet to re-sign here.
		const exact=await recoverBinding(row);
		if(exact){updateReceipts(undefined,row.id);onConnected(exact);if(exact.venue==="risex"&&exact.network==="mainnet")await prepareBinding(exact);return;}
		if(row.venue==="decibel"&&!/^0x[0-9a-f]{64}$/i.test(hash))throw Error(tr("Enter the public Aptos transaction hash.","Введите публичный хеш транзакции Aptos."));
		if(row.venue==="decibel")updateReceipts({...row,tx_hash:hash});
		let next:Step|{action:"connected";binding:Binding};
		try {next=await api<Step|{action:"connected";binding:Binding}>("/"+row.id+"/confirm",json({...scope,action:row.action,...(row.venue==="decibel"?{tx_hash:hash}:{})}));}
		catch(e){const recovered=await recoverBinding(row).catch(()=>undefined);if(!recovered)throw e;next={action:"connected",binding:recovered};}
		if(next.action==="connected") {
			if(!matches(next.binding))throw Error("Unexpected verified wallet binding.");
			updateReceipts(undefined,row.id);onConnected(next.binding);if(next.binding.venue==="risex"&&next.binding.network==="mainnet")await prepareBinding(next.binding);
		} else {
			// A recovered delegation may need a separate fee approval. Reconnect
			// the same owner explicitly, then present that next signing step.
			if(next.action!=="fee"||next.id!==row.id||next.owner.toLowerCase()!==expectedOwner||next.account!==expectedAccount||next.fee_units!==row.fee_units||!next.delegate||(row.delegate&&normalized(next.delegate,kind)!==normalized(row.delegate,kind))||(row.expires_at!==undefined&&next.delegation_expires_at!==row.expires_at))
				throw Error("Unexpected next approval step.");
			const connected=conn||await connectWallet();
			if(connected.owner!==expectedOwner)throw Error("Connect the original owner wallet.");
			updateReceipts(undefined,row.id);setAccount(expectedAccount);setFee(row.fee_units);setConn(connected);setStep(next);setSubmitted(undefined);
		}
	}

	const projectionInFlight = useRef(new Set<string>());
	async function prepareBinding(binding: Binding) {
		if (projectionInFlight.current.has(binding.id)) return;
		projectionInFlight.current.add(binding.id);
		try {
			if(binding.venue==="risex"&&binding.network==="testnet"&&!binding.runtime_key_id){
				const current=await api<OperatorStatus>("/"+binding.id+"/operator-hub",{cache:"no-store"});
				if(!p.operator_hub_preview||current.owner!==binding.owner||current.operator!==p.operator_hub_preview.operator||current.chain_id!==p.chain_id||current.live_trading!==false||current.ready!==true||current.readiness!=="ready")throw Error(tr("Verify RISEx trading permission first.","Сначала подтвердите разрешение на торговлю RISEx."));
			}
			const prepared=await prepareVerifiedBinding(binding,p,allowTestnet);
			onConnected(prepared);
			onWorkerPrepared();
		} catch (e) {
			throw Error(tr("Wallet verified, but API key creation failed. Use Complete connection below without signing again. ","Кошелёк подтверждён, но API-ключ не создан. Нажмите «Завершить подключение» ниже без повторной подписи. ") +
				(e instanceof Error?e.message:""));
		} finally { projectionInFlight.current.delete(binding.id); }
	}

	async function fundDecibelDelegate(binding:Binding,owner:string,delegate:string,octas:string):Promise<string> {
		if(p.venue!=="decibel"||binding.venue!==p.venue||binding.network!==p.network||
			(p.network==="testnet"&&!allowTestnet)||!binding.delegate||
			normalized(binding.owner,"aptos")!==owner||normalized(binding.delegate,"aptos")!==delegate||
			!/^\d+$/.test(octas)||BigInt(octas)<=0n||BigInt(octas)>18446744073709551615n)
			throw Error("Invalid delegate funding scope.");
		const fresh=await api<Status>("",{cache:"no-store"});
		if(!fresh.profiles.some(profile=>profile.venue==="decibel"&&profile.network===p.network&&profile.chain_id===p.chain_id))throw Error("Wallet network has changed.");
		const row=fresh.bindings.find(b=>b.id===binding.id&&b.venue==="decibel"&&b.network===p.network);
		if(!row||!row.delegate||(row.chain_id!==undefined&&row.chain_id!==p.chain_id)||normalized(row.owner,"aptos")!==owner||normalized(row.delegate,"aptos")!==delegate||
			normalized(row.account,"aptos")!==normalized(binding.account,"aptos")||row.expires_at<=Math.floor(Date.now()/1000))
			throw Error("Verified delegate is unavailable or expired.");
		const current=conn||await connectWallet();
		if(current.kind!=="aptos"||current.owner!==owner)throw Error("Connect the original Aptos owner wallet.");
		await verifyWallet(current,p);
		// Native APT transfer. Owner approves exact amount and delegate address in
		// Wallet Standard; the app never signs, submits again or spends silently.
		const signed=await current.wallet.features["aptos:signAndSubmitTransaction"].signAndSubmitTransaction({
			payload:{function:"0x1::aptos_account::transfer",typeArguments:[],functionArguments:[delegate,octas]},
		});
		if(signed.status!=="Approved"||!/^0x[0-9a-f]{64}$/i.test(signed.args.hash))
			throw Error("Transfer submission not confirmed.");
		return signed.args.hash;
	}

	const venueTitle = p.venue === "risex" ? "RISEx" : "Decibel";
	const networkTag = p.network === "testnet" ? "(Testnet)" : "(Mainnet)";
	const venueBindings = bindings.filter(
		(b) => b.venue === p.venue && b.network === p.network,
	);
	const needsSubaccountChoice = isDecibel && conn && !account.trim();
	const finalStep = !step&&venueBindings.some(b=>!b.runtime_key_id&&(b.venue==="decibel"||b.network==="testnet"));

	return (
		<section className="min-w-0 space-y-3" aria-label={t("apiKeys.nativeWallet.title")}>
			{!step&&resumeRow&&<div className="rounded-xl border border-amber-500/30 bg-amber-500/5 p-2 text-xs space-y-1.5">
				<p className="font-medium">{tr("Resume previous wallet approval","Продолжить предыдущее подтверждение")}</p>
				{resumeRows.length>1&&<select aria-label={tr("Pending approval","Ожидающее подтверждение")} className="w-full min-w-0 bg-obsidian rounded border border-white/10 p-1" value={resumeRow.id} disabled={busy} onChange={e=>{const selected=resumeRows.find(r=>r.id===e.target.value);setResumeId(e.target.value);setResumeHash(selected?.tx_hash||"");}}>
					{resumeRows.map(r=><option key={r.id} value={r.id}>{shortenAddr(r.account)} · {feePercent(r.fee_units)}</option>)}
				</select>}
				<p className="text-white/60 break-all">{shortenAddr(resumeRow.owner)} · {shortenAddr(resumeRow.account)} · {feePercent(resumeRow.fee_units)}</p>
				{resumeRow.venue==="decibel"&&<Input aria-label={tr("Public transaction hash","Публичный хеш транзакции")} placeholder={tr("Public Aptos transaction hash","Публичный хеш транзакции Aptos")} value={displayedHash} maxLength={66} disabled={busy} onChange={e=>{setResumeId(resumeRow.id);setResumeHash(e.target.value);}} className="h-8 font-mono text-xs min-w-0"/>}
				<Button type="button" size="sm" disabled={busy||(resumeRow.venue==="decibel"&&!/^0x[0-9a-f]{64}$/i.test(displayedHash.trim()))} onClick={()=>void wait(()=>resumeApproval(resumeRow,displayedHash.trim()))}>{tr("Check previous approval","Проверить подтверждение")}</Button>
				<button type="button" disabled={busy} className="ml-2 text-white/60 underline" onClick={()=>setHiddenReceiptIds(ids=>[...ids,resumeRow.id])}>{tr("Hide for now","Скрыть пока")}</button>
				<p className="text-white/50">{tr("Hiding does not cancel or re-sign the earlier transaction. Reopen this dialog to check it again.","Скрытие не отменяет и не подписывает повторно прежнюю транзакцию. Откройте окно снова для проверки.")}</p>
			</div>}
			{finalStep&&<p className="text-xs font-semibold text-cyan">{tr("Finish wallet setup","Завершите настройку кошелька")} · {isDecibel?tr("Optional gas funding","Пополнение газа (необязательно)"):tr("Required trading permission","Обязательное разрешение на торговлю")}</p>}
			{!finalStep&&<>
			{/* Hyperliquid-style info banner */}
			<div className="rounded-xl border border-emerald-500/30 bg-emerald-500/10 p-3 text-[11px] text-emerald-200/90 leading-relaxed space-y-1.5">
				<p className="font-semibold text-emerald-300 flex items-center gap-1.5">
					<ShieldCheck className="h-3.5 w-3.5 shrink-0" />
					<span>
						{venueTitle} {t("apiKeys.nativeWallet.bannerTitle")} {networkTag}
					</span>
				</p>
				<p>
					{isDecibel
						? t("apiKeys.nativeWallet.decibelBannerDesc")
						: t("apiKeys.nativeWallet.risexBannerDesc")}
				</p>
				<div className="pt-1 border-t border-emerald-500/20 flex items-start gap-1.5 text-[10.5px] text-emerald-100/80">
					<Info className="h-3.5 w-3.5 mt-0.5 shrink-0 text-emerald-300" />
					<span>
						{isDecibel
							? t("apiKeys.nativeWallet.googleHintDecibel")
							: t("apiKeys.nativeWallet.googleHintRisex")}{" "}
						{onSwitchToManualMode && (
							<button
								type="button"
								disabled={busy || !!step}
								onClick={onSwitchToManualMode}
								className="underline decoration-emerald-300/60 underline-offset-2 font-medium text-emerald-200 hover:text-white transition-colors"
							>
								{t("apiKeys.nativeWallet.switchToManualLink")}
							</button>
						)}
					</span>
				</div>
			</div>

			{/* Wallet selector card */}
			<div className="rounded-xl border border-white/10 bg-white/[0.02] p-3 space-y-2.5">
				<div className="flex items-center justify-between">
					<span className="text-xs font-medium text-white/85 flex items-center gap-1.5">
						<Wallet className="h-3.5 w-3.5 text-cyan" />
						{isDecibel
							? t("apiKeys.nativeWallet.aptosWalletLabel")
							: t("apiKeys.nativeWallet.evmWalletLabel")}
					</span>
					{conn && (
						<span className="inline-flex items-center gap-1 rounded-full bg-emerald-500/15 border border-emerald-500/30 px-2 py-0.5 text-[10px] font-mono text-emerald-300">
							<CheckCircle2 className="h-3 w-3" />
							{shortenAddr(conn.owner)}
						</span>
					)}
				</div>

				{!isDecibel ? (
					evmWallets.length > 0 ? (
						<div className="flex flex-wrap gap-1.5">
							{evmWallets.map((w, i) => (
								<button
									key={w.id}
									type="button"
									disabled={busy || !!step}
									onClick={() => {
										setEvmWalletIndex(i);
										setConn(undefined);
									}}
									className={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 text-[11px] font-medium transition-all ${
										evmWalletIndex === i
											? "border-cyan/60 bg-cyan/10 text-white shadow-[0_0_12px_-4px_rgba(0,212,255,0.5)]"
											: "border-white/10 bg-white/[0.03] text-white/65 hover:border-white/20 hover:text-white"
									}`}
								>
									{w.icon && (
										<img
											src={w.icon}
											alt=""
											className="h-3.5 w-3.5 rounded-sm object-contain"
										/>
									)}
									<span>{w.name}</span>
								</button>
							))}
						</div>
					) : (
						<p className="text-[11px] text-amber-300/90 flex items-center gap-1.5">
							<AlertTriangle className="h-3.5 w-3.5 shrink-0" />
							{t("apiKeys.nativeWallet.noEvmWallet")}
						</p>
					)
				) : aptosWallets.length > 0 ? (
					<div className="flex flex-wrap gap-1.5">
						{aptosWallets.map((w, i) => (
							<button
								key={w.name + ":" + i}
								type="button"
								disabled={busy || !!step}
								onClick={() => {
									setAptosWalletIndex(i);
									subaccountRequest.current++;
									setLoadingSubs(false);
									setConn(undefined);
									setAccount("");
									setApprovedFeeUnits(null);
									setSubaccounts([]);
								}}
								className={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 text-[11px] font-medium transition-all ${
									aptosWalletIndex === i
										? "border-cyan/60 bg-cyan/10 text-white shadow-[0_0_12px_-4px_rgba(0,212,255,0.5)]"
										: "border-white/10 bg-white/[0.03] text-white/65 hover:border-white/20 hover:text-white"
								}`}
							>
								{w.icon && (
									<img
										src={w.icon}
										alt=""
										className="h-3.5 w-3.5 rounded-sm object-contain"
									/>
								)}
								<span>{w.name}</span>
							</button>
						))}
					</div>
				) : (
					<p className="text-[11px] text-amber-300/90 flex items-center gap-1.5">
						<AlertTriangle className="h-3.5 w-3.5 shrink-0" />
						{t("apiKeys.nativeWallet.noAptosWallet")}
					</p>
				)}

				{/* Decibel trading subaccount picker (auto-loaded after wallet connect, manual fallback) */}
				{isDecibel && (
					<div className="pt-2 border-t border-white/5 space-y-2">
						<div className="flex items-center justify-between gap-2">
							<label className="text-[11px] font-medium text-white/80">
								{t("apiKeys.nativeWallet.subaccountLabel")}
							</label>
							<div className="flex items-center gap-2">
								{conn && (
									<button
										type="button"
										disabled={loadingSubs || busy || !!step}
										onClick={() => void loadDecibelSubaccounts(conn.owner)}
										className="inline-flex items-center gap-1 text-[10px] text-cyan hover:text-cyan/80 transition-colors disabled:opacity-50"
									>
										<RefreshCw
											className={`h-3 w-3 ${loadingSubs ? "animate-spin" : ""}`}
										/>
										{t("apiKeys.nativeWallet.refreshSubaccounts")}
									</button>
								)}
								{subaccounts.length > 0 && (
									<button
										type="button"
										disabled={busy || !!step}
										onClick={() => setManualSubInput((v) => !v)}
										className="text-[10px] text-white/50 hover:text-white underline underline-offset-2"
									>
										{manualSubInput
											? t("apiKeys.nativeWallet.chooseFromList")
											: t("apiKeys.nativeWallet.enterManually")}
									</button>
								)}
							</div>
						</div>

						{!manualSubInput && subaccounts.length > 0 ? (
							<select
								value={account}
								disabled={busy || loadingSubs || !!step}
								onChange={(e) => setAccount(e.target.value)}
								className="h-10 w-full rounded-xl border border-white/10 bg-obsidian px-3 font-mono text-xs text-white focus:border-cyan/50 focus:outline-none focus:ring-1 focus:ring-cyan/30"
							>
								{subaccounts.map((row) => (
									<option
										key={row.subaccount_address}
										value={row.subaccount_address}
									>
										{row.subaccount_address}
									</option>
								))}
							</select>
						) : (
							<Input
								value={account}
								placeholder="0x…"
								autoComplete="off"
								maxLength={66}
								disabled={busy || loadingSubs || !!step}
								onChange={(e) => setAccount(e.target.value)}
								className="rounded-xl bg-white/[0.04] border-white/10 text-white placeholder:text-white/30 focus:border-cyan/50 focus:ring-1 focus:ring-cyan/30 h-10 font-mono text-xs"
							/>
						)}
					</div>
				)}
			</div>

			<div className="rounded-xl border border-white/10 bg-white/[0.02] p-2 text-xs space-y-1.5">
				<div className="flex items-center justify-between gap-2"><span className="font-medium">{tr("API authorization duration","Срок действия API-ключа")}</span>{!step&&<span className="text-white/60">{expiryDays} {tr("days","дн.")}</span>}</div>
				{!step&&<div className="grid grid-cols-3 gap-1.5">{([30,90,365] as const).map(days=><button key={days} type="button" aria-pressed={expiryDays===days}
					disabled={busy||!!step} onClick={()=>setExpiryDays(days)} className={`rounded-lg border py-1.5 text-xs ${expiryDays===days?"border-cyan/60 bg-cyan/15":"border-white/10 text-white/65"}`}>{days} {tr("days","дн.")}</button>)}</div>}
				{step&&<p role="status">{tr("Actual signed expiry","Фактический срок подписи")}: {new Date(step.delegation_expires_at*1000).toLocaleString()}</p>}
				<p className="text-white/50">{tr("The wallet approval prompt itself expires in a few minutes; the selected authorization remains limited to its signed expiry.","Сам запрос подписи действует несколько минут; разрешение ограничено подписанным сроком.")}</p>
			</div>
			{step&&p.venue==="decibel"&&step.delegate&&<DecibelGasFunding key={step.id+":"+step.delegate} id={step.id} network={p.network} chainId={p.chain_id} delegate={step.delegate} owner={step.owner} verified={false} disabled={busy}/>}
			<div className="rounded-xl border border-white/10 bg-white/[0.02] p-3 space-y-2 text-xs">
				{(!feeConfigured && !minimumFee) && <div className="flex justify-between items-center gap-2">
					<span className="font-medium">{tr("Builder fee", "Комиссия билдера")}</span>
					<output className="font-mono text-cyan">0%</output>
				</div>}
				{feeConfigured ? <>
					<NativeFeeTierSelector units={fee} cap={p.max_fee_units} min={minimumFee} disabled={busy||!!step} onSelect={setFee} tr={tr}/>
					{approvedFeeUnits!==null&&<p role="status" className="text-white/60">{tr("Verified available approval","Подтверждённый доступный лимит")}: {feePercent(approvedFeeUnits)}</p>}
					<p className="text-white/65">{fee>0 ? tr("Your wallet must approve this additional per-trade fee. Rewards depend on verified income and eligibility.","Кошелёк должен подтвердить дополнительную комиссию на сделку. Награды зависят от подтверждённого дохода и условий майнинга.") : tr("No builder fee or fee-based rewards.","Без комиссии и связанных с ней наград.")}</p>
					<details className="text-white/45"><summary className="cursor-pointer">{tr("Fee recipient","Получатель комиссии")}</summary><code className="break-all">{p.builder}</code></details>
				</> : <p role="status" className="text-amber-200/85">{minimumFee ? tr("Mainnet requires at least 0.01%. Builder configuration is unavailable; contact the administrator.","Mainnet требует комиссию от 0.01%. Билдер не настроен; обратитесь к администратору.") : tr("Builder fee is not enabled for this network yet. You can connect and trade without it, or ask your DepthSight administrator to enable fees.","Комиссия билдера пока не включена для этой сети. Можно подключить ключ и торговать без неё либо обратиться к администратору DepthSight.")}</p>}
			</div>

			{/* 2-step signing progress */}
			{step && (
				<div className="rounded-xl border border-cyan/25 bg-cyan/[0.06] p-3 space-y-2">
					<div className="flex items-center gap-3 text-[11px]">
						<div
							className={`flex items-center gap-1.5 font-medium ${
								step.action === "delegate"
									? "text-cyan"
									: "text-emerald-300"
							}`}
						>
							{step.action === "delegate" ? (
								busy ? (
									<Loader2 className="h-3.5 w-3.5 animate-spin" />
								) : (
									<Circle className="h-3.5 w-3.5 fill-cyan/20" />
								)
							) : (
								<CheckCircle2 className="h-3.5 w-3.5" />
							)}
							<span>{t("apiKeys.nativeWallet.stepDelegate")}</span>
						</div>
						<span className="h-px flex-1 bg-white/10" />
						<div
							className={`flex items-center gap-1.5 font-medium ${
								step.action === "fee" ? "text-cyan" : "text-white/40"
							}`}
						>
							{step.action === "fee" && busy ? (
								<Loader2 className="h-3.5 w-3.5 animate-spin" />
							) : (
								<Circle className="h-3.5 w-3.5" />
							)}
							<span>{t("apiKeys.nativeWallet.stepFee")}</span>
						</div>
					</div>
					<p className="text-[11px] text-white/65">
						{step.action === "delegate"
							? t("apiKeys.nativeWallet.stepDelegateDesc")
							: t("apiKeys.nativeWallet.stepFeeDesc")}
					</p>
				</div>
			)}

			{error && (
				<p
					role="alert"
					className="rounded-xl border border-rose-500/30 bg-rose-500/10 px-3 py-2 text-xs text-rose-300"
				>
					{error}
				</p>
			)}

			{/* Action buttons styled identically to AddApiKeyModal */}
			<div className="flex flex-wrap items-center justify-end gap-2 pt-1">
				{!step ? (
					isDecibel && !conn ? (
						<Button
							type="button"
							disabled={busy || !!resumeRow || aptosWallets.length === 0}
							onClick={() => void wait(async () => { await connectWallet(); })}
							className="rounded-xl bg-gradient-to-r from-azure to-cyan text-white font-semibold shadow-[0_0_20px_-3px_rgba(0,212,255,0.6)] hover:shadow-[0_0_25px_-2px_rgba(0,212,255,0.8)] transition-all"
						>
							{busy ? (
								<Loader2 className="mr-2 h-4 w-4 animate-spin" />
							) : (
								<Wallet className="mr-2 h-4 w-4" />
							)}
							{t("apiKeys.nativeWallet.connectBtn")}
						</Button>
					) : (
						<Button
							type="button"
							disabled={busy || !!resumeRow || loadingSubs || !!needsSubaccountChoice || (!!minimumFee && (!feeConfigured || fee<minimumFee))}
							onClick={() => void wait(prepare)}
							className="rounded-xl bg-gradient-to-r from-azure to-cyan text-white font-semibold shadow-[0_0_20px_-3px_rgba(0,212,255,0.6)] hover:shadow-[0_0_25px_-2px_rgba(0,212,255,0.8)] transition-all"
						>
							{busy ? (
								<Loader2 className="mr-2 h-4 w-4 animate-spin" />
							) : (
								<KeyRound className="mr-2 h-4 w-4" />
							)}
							{conn
								? t("apiKeys.nativeWallet.prepareBtn")
								: t("apiKeys.nativeWallet.connectAndPrepareBtn")}
						</Button>
					)
				) : (
					<>

						<Button
							type="button"
							disabled={busy}
							onClick={() => void wait(confirm)}
							className="rounded-xl bg-gradient-to-r from-azure to-cyan text-white font-semibold shadow-[0_0_20px_-3px_rgba(0,212,255,0.6)] hover:shadow-[0_0_25px_-2px_rgba(0,212,255,0.8)] transition-all"
						>
							{busy && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}
							{submitted
								? tr("Check approval", "Проверить подтверждение")
								: step.action === "delegate"
									? tr(
											"Approve trading key",
											"Подтвердить торговый ключ",
										)
									: tr(
											"Sign builder fee cap",
											"Подписать лимит комиссии билдера",
										)}
						</Button>
					</>
				)}
			</div>

			</>}
			{/* Active bindings */}
			{venueBindings.length > 0 && (
				<div className="space-y-1.5 pt-2 border-t border-white/10">
					<p className="text-[11px] font-medium text-white/65">{t("apiKeys.nativeWallet.activeBindings")} ({venueBindings.length})</p>
					{venueBindings.map((b) => (
						<div
							key={b.id}
							className="rounded-xl border border-emerald-500/20 bg-emerald-500/[0.05] p-2 text-[11px] break-all space-y-1"
						>
							<div className="flex flex-wrap items-center justify-between gap-2">
								<span className="font-semibold text-emerald-300 flex items-center gap-1.5">
									<CheckCircle2 className="h-3.5 w-3.5" />
									{(b.network === "mainnet" || allowTestnet) && (
								b.runtime_key_id ? (
									<p>{tr("API key added","API-ключ добавлен")} #{b.runtime_key_id}</p>
								) : (
									<p>{tr("Wallet verified · final step","Кошелёк проверен · последний шаг")}</p>
								)
							)}
							{b.venue === "risex" ? "RISEx" : "Decibel"} · {b.network}
								</span>
								<span className="rounded-full bg-cyan/10 border border-cyan/30 px-2 py-0.5 text-[10px] font-mono text-cyan">
									{fmtBps(b.fee_units)} bps
								</span>
							</div>
							<p className="font-mono text-[10.5px] text-white/75 min-w-0 break-all">
								{tr("Trading account","Торговый аккаунт")}: {b.account}
							</p>
							{b.venue==="decibel" && b.delegate && <DecibelGasFunding
								key={b.id+":"+b.delegate} id={b.id} network={b.network} chainId={p.chain_id} delegate={b.delegate} owner={b.owner}
								disabled={busy||!!step} onFundingBusy={setBusy}
								onFund={b.expires_at>Math.floor(Date.now()/1000)?(owner,delegate,octas)=>fundDecibelDelegate(b,owner,delegate,octas):undefined}/>}
							{b.network==="mainnet"&&(!feeConfigured||b.fee_units<minimumFee||b.builder!==p.builder||b.fee_units>p.max_fee_units)&&<p role="alert" className="text-amber-300">{tr("Fee approval needs updating. New exposure is blocked; existing protections and reductions remain available.","Необходимо обновить комиссию. Новые позиции заблокированы; защита и сокращение существующих позиций доступны.")}</p>}
							{!b.runtime_key_id&&(b.venue==="decibel"||b.network==="mainnet")&&<Button type="button" size="sm" disabled={busy||!!step||(b.network==="mainnet"&&(!feeConfigured||b.fee_units<minimumFee||b.builder!==p.builder||b.fee_units>p.max_fee_units))}
								onClick={()=>void wait(()=>prepareBinding(b))}>
								{b.venue==="decibel"?tr("Add API key (gas can be funded later)","Добавить API-ключ (газ можно пополнить позже)"):tr("Complete connection","Завершить подключение")}
							</Button>}


							<p className="text-[10px] text-white/45">
								{b.expires_at === 0
									? tr("Valid while active on RISEx", "Действует, пока ключ активен на RISEx")
									: `${tr("Verified until", "Проверено до")} ${new Date(b.expires_at * 1000).toLocaleString()}`}
							</p>
							{(!finalStep||b.runtime_key_id)&&<NativeBindingFeeEditor<{draft:Step;current:Connection},Evidence,Binding> key={b.id+":"+b.fee_units} profile={p} binding={b} tr={tr}
								disabled={busy || !!step}
								prepare={async units=>{
									let current = p.network==="testnet" ? await connectWallet() : undefined;
									if (current && normalized(b.owner,current.kind)!==current.owner) throw new Error(tr("Connect the binding owner wallet", "Подключите кошелёк владельца привязки"));
									const result = await api<Step|{action:"connected";binding:Binding}>("/"+b.id+"/fee-begin",json({...scope,fee_units:units}));
									if(result.action==="connected") return {binding:result.binding};
									if (result.action!=="fee") throw Error("Unexpected fee approval step.");
									current=current||await connectWallet();
									if (normalized(b.owner,current.kind)!==current.owner) throw new Error(tr("Connect the binding owner wallet", "Подключите кошелёк владельца привязки"));
									return {draft:{draft:result,current}};
								}}
								sign={({draft,current},units)=>authorize(current,p,draft,units,normalized(b.account,current.kind),t("apiKeys.nativeWallet.smartAccountUnsupported"))}
								confirm={async ({draft},evidence)=>{
									const result=await api<{action:"connected";binding:Binding}>("/"+draft.id+"/confirm",json({...scope,action:"fee",...evidence}));
									if(result.action!=="connected" || !result.binding || result.binding.venue!==b.venue || result.binding.network!==b.network) throw Error("Unexpected fee confirmation.");
									return result.binding;
								}}
								onConnected={onConnected}/>}
							{b.venue==="risex"&&b.network==="mainnet"&&p.network==="mainnet"&&<MainnetOperatorStatus key={b.id+":"+b.owner} binding={b} tr={tr}/>}
							{b.venue === "risex" &&
								b.network === "testnet" &&
								p.venue === b.venue &&
								p.network === b.network &&
								(p.operator_hub_preview ? (
									<OperatorHubPreview key={b.id+":"+b.owner}

										binding={b}
										profile={p}
										limits={p.operator_hub_preview}
										tr={tr}
										disabled={busy||!!step}
										onBusy={setBusy}
										onReady={!b.runtime_key_id?()=>prepareBinding(b):undefined}
										ownerProvider={conn?.kind==="evm"&&conn.owner===b.owner?conn.provider:undefined}
									/>
								) : <p role="alert" className="text-amber-300">{tr("RISEx trading permission (OperatorHub) is not configured on this server.", "Разрешение на торговлю RISEx (OperatorHub) не настроено на сервере.")}</p>)}
						</div>
					))}
				</div>
			)}
		</section>
	);
}
