import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { apiFetch } from "../services/api";

const api = <T,>(path: string, options?: RequestInit) => apiFetch<T>("/config/native-wallets" + path, options);

type OperatorLimits = {operator:string; max_notional_usd:string; min_ttl_seconds:number; max_ttl_seconds:number; relay_available?:boolean};
type OperatorStatus = {owner:string; operator:string; chain_id:number; active:boolean; live_trading:false;
	expires_at:number; remaining_notional_usd:string; revocation_preview:unknown; approval?:OperatorApproval};
type OperatorDraft = {owner:string; operator:string; chain_id:number; expires_at:number; notional_usd:string;
	preview_only:boolean; live_trading:false; typed_data:unknown; approval_id?:string; sign_by?:number; mode?:string};
type OperatorApproval = {approval_id:string; state:string; observed_remaining_usd:string|null; expires_at:number; live_trading:false};
const RISE_TEST_CHAIN = 11155931;
const RISE_TEST_AUTH = "0x6da86f486b5e6536358f5b122dbe184522ca0ee3";
const RISE_TEST_OPERATOR = "0x03dc3345375fda57b352ebbc7b33fd61daf49a38";

type Profile = {
	venue: "risex" | "decibel";
	network: "mainnet" | "testnet";
	chain_id: number;
	builder: string | null;
	max_fee_units: number;
	operator_hub_preview?: OperatorLimits | null;
};
type Binding = Pick<Profile, "venue" | "network"> & {
	id: string; account: string; owner: string; fee_units: number; expires_at: number;
	runtime_key_id?: number | null;
};
type Status = { profiles: Profile[]; bindings: Binding[] };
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
};
type Evidence = { signature: string } | { tx_hash: string };
type EvmProvider = { request: (args: { method: string; params?: unknown[] }) => Promise<unknown> };
type Response<T> = {status:"Approved"; args:T} | {status:"Rejected"};
type AptosWallet = { name:string; features:{
	"aptos:connect": {connect: (silent?: boolean) => Promise<Response<{address:unknown}>>};
	"aptos:network": {network: () => Promise<{chainId:number; name?: string}>};
	"aptos:account": {account: () => Promise<{address:unknown}>};
	"aptos:signAndSubmitTransaction": {signAndSubmitTransaction: (args: object) => Promise<Response<{hash:string}>>};
} };
type Connection =
	| { kind:"evm"; owner:string; provider:EvmProvider }
	| { kind:"aptos"; owner:string; wallet:AptosWallet };

const profileKey = (p: Profile) => p.venue + ":" + p.network;
function normalized(value: unknown, kind: Connection["kind"]): string {
	const raw = String(value);
	if (!(kind === "evm" ? /^0x[0-9a-f]{40}$/i : /^0x[0-9a-f]{1,64}$/i).test(raw)) {
		throw new Error("Invalid wallet address.");
	}
	return kind === "evm" ? raw.toLowerCase() : "0x" + raw.slice(2).toLowerCase().padStart(64, "0");
}
const fmt = (units: number) => (units / 100).toFixed(2);

function usableWallet(value: unknown): value is AptosWallet {
	if (!value || typeof value !== "object" || !("features" in value) || !("name" in value)) return false;
	const w = value as AptosWallet;
	return typeof w.name === "string" && typeof w.features?.["aptos:connect"]?.connect === "function"
		&& typeof w.features?.["aptos:network"]?.network === "function"
		&& typeof w.features?.["aptos:account"]?.account === "function"
		&& typeof w.features?.["aptos:signAndSubmitTransaction"]?.signAndSubmitTransaction === "function";
}

// Standard app/register handshake (AIP-62), no deprecated window.petra globals.
function discoverWallets(update: (wallets: AptosWallet[]) => void): () => void {
	const values = new Set<AptosWallet>();
	const register = (...wallets: unknown[]) => {
		const added = wallets.filter(usableWallet).filter((w) => !values.has(w));
		added.forEach((w)=>values.add(w));
		update([...values]);
		return () => { added.forEach((w)=>values.delete(w)); update([...values]); };
	};
	const dapp = Object.freeze({register});
	const onWallet = (event: Event) => {
		const f = (event as CustomEvent<unknown>).detail;
		if (typeof f === "function") f(dapp);
	};
	window.addEventListener("wallet-standard:register-wallet",onWallet);
	window.dispatchEvent(new CustomEvent("wallet-standard:app-ready",{detail:dapp}));
	return () => { window.removeEventListener("wallet-standard:register-wallet",onWallet); };
}

async function verifyWallet(conn: Connection, p: Profile) {
	if (conn.kind === "evm") {
		const cid = Number(await conn.provider.request({method:"eth_chainId"}));
		const accounts = await conn.provider.request({method:"eth_accounts"});
		if (cid !== p.chain_id) throw new Error("Switch the EVM wallet to the selected RISEx network.");
		if (!Array.isArray(accounts) || normalized(accounts[0], "evm") !== conn.owner) throw new Error("Wallet account changed.");
	} else {
		const n = await conn.wallet.features["aptos:network"].network();
		const account = await conn.wallet.features["aptos:account"].account();
		if (n.chainId !== p.chain_id || (n.name && n.name.toLowerCase() !== p.network)) throw new Error("Switch the Aptos wallet to the selected network.");
		if (normalized(account.address, "aptos") !== conn.owner) throw new Error("Wallet account changed.");
	}
}

async function authorize(conn: Connection, p: Profile, step: Step, expectedFee:number, account:string): Promise<Evidence> {
	await verifyWallet(conn,p);
	if (step.kind !== conn.kind || step.chain_id !== p.chain_id || step.owner.toLowerCase() !== conn.owner
			|| step.fee_units !== expectedFee || step.builder !== p.builder || step.account !== account
			|| Date.now() >= step.deadline * 1000) throw new Error("Wallet approval expired or does not match this selection.");
	if (conn.kind === "evm") {
		const typed = step.payload as {primaryType:string;domain:{chainId:number};message:{account:string}};
		if (!typed || typed.primaryType !== (step.action === "delegate" ? "RegisterSigner" : "VerifyWitness")
				|| typed.domain?.chainId !== p.chain_id || typed.message?.account?.toLowerCase() !== conn.owner)
			throw new Error("Unexpected RISEx signing scope.");
		const sig = await conn.provider.request({method:"eth_signTypedData_v4",params:[conn.owner,JSON.stringify(step.payload)]});
		if (typeof sig !== "string" || !/^0x[0-9a-f]{130}$/i.test(sig)) throw new Error("Wallet did not return an EVM signature.");
		return {signature:sig};
	}
	const move = step.payload as {function:string;type_arguments:unknown[];arguments:unknown[]};
	const fn = step.action === "delegate" ? "delegate_perp_trading_to_for_subaccount" : "approve_max_builder_fee_for_subaccount";
	if (!move || !new RegExp("^0x[0-9a-f]{64}::dex_accounts_entry::" + fn + "$").test(move.function) ||
		!Array.isArray(move.type_arguments) || move.type_arguments.length !== 0 ||
		!Array.isArray(move.arguments) || move.arguments.length !== 3 || move.arguments[0] !== step.account)
		throw new Error("Unexpected Decibel transaction.");
	const a = [...move.arguments];
	if (step.action === "delegate") {
		const expiry = a[2];
		if (!Array.isArray(expiry) || expiry.length !== 1 || String(expiry[0]) !== String(step.delegation_expires_at)
				|| normalized(a[1],"aptos") === conn.owner) throw new Error("Unexpected Decibel delegation parameters.");
		// Aptos SDK takes the scalar inner value for Option<u64>; on-chain JSON
		// exposes it as a one-element vector. Never pass the raw vector to the wallet.
		a[2] = expiry[0];
	} else if (a[1] !== p.builder || String(a[2]) !== String(expectedFee)) {
		throw new Error("Unexpected Decibel builder fee cap.");
	}
	const signed = await conn.wallet.features["aptos:signAndSubmitTransaction"].signAndSubmitTransaction({
		payload:{function:move.function, typeArguments:move.type_arguments,functionArguments:a},
	});
	if (signed.status !== "Approved" || !/^0x[0-9a-f]{64}$/i.test(signed.args.hash)) throw new Error("Wallet did not approve the Aptos transaction.");
	return {tx_hash:signed.args.hash};
}

function checkOperatorTyped(value:unknown, owner:string, usd:string, expires:number) {
	const typed = value as {primaryType:string; domain:{name:string;version:string;chainId:number;verifyingContract:string};
		message:{account:string;operator:string;budget:string;allowanceExpiry:number;nonceAnchor:number;nonceBitmap:number};
		types:Record<string,{name:string;type:string}[]>};
	const [whole,fraction=""] = usd.split(".");
	const budget = (BigInt(whole)*10n**18n+BigInt(fraction.padEnd(18,"0"))).toString();
	const exactFields = (name:string,expected:string[]) => Array.isArray(typed?.types?.[name])
		&& typed.types[name].map((v)=>v.name+":"+v.type).join("|") === expected.join("|");
	if (!typed || typed.primaryType!=="PermitSingle" || typed.domain?.chainId!==RISE_TEST_CHAIN
		|| typed.domain?.verifyingContract!==RISE_TEST_AUTH || typed.domain.name!=="RiseXAuthorization" || typed.domain.version!=="1"
		|| Object.keys(typed.domain).length!==4 || Object.keys(typed.types).length!==2 || Object.keys(typed.message||{}).length!==6
		|| !exactFields("EIP712Domain",["name:string","version:string","chainId:uint256","verifyingContract:address"])
		|| !exactFields("PermitSingle",["account:address","operator:address","budget:uint96","allowanceExpiry:uint32","nonceAnchor:uint48","nonceBitmap:uint8"])
		|| typed.message.account!==owner || typed.message.operator!==RISE_TEST_OPERATOR || typed.message.budget!==budget
		|| typed.message.allowanceExpiry!==expires || !Number.isSafeInteger(typed.message.nonceAnchor)
		|| typed.message.nonceAnchor<0 || typed.message.nonceAnchor>=2**48
		|| !Number.isSafeInteger(typed.message.nonceBitmap) || typed.message.nonceBitmap<0 || typed.message.nonceBitmap>207) {
		throw new Error("The RISEx testnet permit does not match this explicit request.");
	}
	return typed;
}

function OperatorHubPreview({
	binding, profile, limits, tr,
}: {
	binding:Binding; profile:Profile; limits:OperatorLimits; tr:(en:string,ru:string)=>string;
}) {
	const [usd,setUsd] = useState("");
	const [ttl,setTtl] = useState(limits.relay_available ? limits.max_ttl_seconds : limits.min_ttl_seconds);
	const [consent,setConsent] = useState(false);
	const [busy,setBusy] = useState(false);
	const [error,setError] = useState("");
	const [status,setStatus] = useState<OperatorStatus>();
	const [draft,setDraft] = useState<OperatorDraft>();
	const [approval,setApproval] = useState<OperatorApproval>();
	const [pendingId,setPendingId] = useState("");
	const [revokeConfirmed,setRevokeConfirmed] = useState(false);
	const [revocationHash,setRevocationHash] = useState("");
	const base = "/" + binding.id + "/operator-hub";
	const valid = /^([0-9]{1,4})(\.[0-9]{1,2})?$/.test(usd) && Number(usd)>0 && Number(usd)<=Number(limits.max_notional_usd);
	const reset = () => {setStatus(undefined);setDraft(undefined);setError("");};
	async function run(action:()=>Promise<void>) {
		setBusy(true); setError("");
		try {await action();}
		catch (e) {setError(e instanceof Error ? e.message : tr("Testnet verification unavailable.","Проверка тестнета недоступна."));}
		finally {setBusy(false);}
	}
	function verifyReply(result: {owner:string;operator:string;chain_id:number;live_trading:false}) {
		if (result.owner !== binding.owner || result.operator !== limits.operator
				|| result.chain_id !== profile.chain_id || result.live_trading !== false)
			throw new Error(tr("Unexpected testnet allowance scope.","Получены данные не того кошелька или тестнета."));
	}
	async function read() {
		reset();
		const r = await api<OperatorStatus>(base);
		verifyReply(r); setStatus(r);
		if (r.approval) {setApproval(r.approval);setPendingId(r.approval.approval_id);}
	}
	async function ownerWallet() {
		const provider = (window as Window & {ethereum?:EvmProvider}).ethereum;
		if (!provider) throw new Error(tr("Open in a browser with the RISEx testnet wallet.","Откройте страницу в браузере с кошельком RISEx testnet."));
		if (profile.chain_id!==RISE_TEST_CHAIN || profile.network!=="testnet" || limits.operator!==RISE_TEST_OPERATOR)
			throw new Error(tr("Only the pinned RISEx testnet is supported.","Разрешён только проверенный тестнет RISEx."));
		const accounts = await provider.request({method:"eth_requestAccounts"});
		if (!Array.isArray(accounts) || normalized(accounts[0],"evm") !== binding.owner)
			throw new Error(tr("Select the wallet that owns this binding.","Выберите кошелёк, привязанный к этому аккаунту."));
		await verifyWallet({kind:"evm",provider,owner:binding.owner},profile);
		return provider;
	}
	async function prepare(allowSignature=false) {
		reset();
		if (!consent || !valid || (allowSignature && !limits.relay_available))
			throw new Error(tr("Confirm the separate limit first.","Сначала подтвердите отдельный лимит."));
		await ownerWallet();
		const r = await api<OperatorDraft>(base + (allowSignature ? "/challenge" : "/preview"),{method:"POST",
			body:JSON.stringify({notional_usd:usd,ttl_seconds:ttl,explicit:true})});
		verifyReply(r);
		const localNow = Date.now();
		if (r.preview_only !== !allowSignature || Number(r.notional_usd)!==Number(usd) || !Number.isSafeInteger(r.expires_at)
			|| r.expires_at * 1000 < localNow || r.expires_at*1000 > localNow+(ttl+15)*1000
			|| (allowSignature && (r.mode!=="signed-testnet-relay" || !r.approval_id || !/^[0-9a-f]{32}$/.test(r.approval_id)
			    || !r.sign_by || r.sign_by*1000<=localNow || r.sign_by*1000>localNow+135000)))
			throw new Error(tr("The request does not match the requested limit or deadline.","Лимит или срок подготовленного разрешения не совпал."));
		checkOperatorTyped(r.typed_data,binding.owner,usd,r.expires_at);
		setDraft(r); setConsent(false);
	}
	async function sign() {
		if (!limits.relay_available || !draft?.approval_id || draft.preview_only || !draft.sign_by || draft.sign_by*1000<=Date.now())
			throw new Error(tr("Prepare a fresh explicit testnet approval.","Подготовьте новое разрешение для тестнета."));
		const typed = checkOperatorTyped(draft.typed_data,binding.owner,usd,draft.expires_at);
		const provider = await ownerWallet();
		const signature = await provider.request({method:"eth_signTypedData_v4",params:[binding.owner,JSON.stringify(typed)]});
		if (typeof signature!=="string" || !/^0x[0-9a-f]{130}$/i.test(signature)) throw new Error("Wallet did not provide the owner signature.");
		await verifyWallet({kind:"evm",provider,owner:binding.owner},profile);
		if (draft.sign_by*1000<=Date.now()) throw new Error(tr("The request expired before submission.","Срок запроса истёк до отправки."));
		const id = draft.approval_id;
		setPendingId(id);setDraft(undefined);
		try {
			const r = await api<OperatorApproval>(base+"/approvals/"+id+"/submit",{method:"POST",body:JSON.stringify({signature})});
			if (r.approval_id!==id || r.live_trading!==false) throw new Error("Unexpected RISEx approval identity.");
			setApproval(r);
		} catch {
			throw new Error(tr("The result is unknown. Check status before doing anything else.",
				"Результат неизвестен. Проверьте статус, не подписывайте и не отправляйте повторно."));
		}
	}
	async function refreshApproval() {
		if (!pendingId) return;
		const r = await api<OperatorApproval>(base+"/approvals/"+pendingId,{cache:"no-store"});
		if (r.approval_id!==pendingId || r.live_trading!==false) throw new Error("Unexpected RISEx approval identity.");
		setApproval(r);
	}
	async function revoke() {
		if (!limits.relay_available || !revokeConfirmed || !status?.active || revocationHash)
			throw new Error(tr("Revocation is a separate action.","Отзыв разрешения требует отдельного подтверждения."));
		const tx = status.revocation_preview as {chainId:string;from:string;to:string;data:string;value:string};
		if (!tx || Number(tx.chainId)!==RISE_TEST_CHAIN || tx.from!==binding.owner || tx.to!==RISE_TEST_AUTH
				|| tx.data!=="0x44689341"+RISE_TEST_OPERATOR.slice(2).padStart(64,"0") || tx.value!=="0x0")
			throw new Error("Unexpected testnet revocation target.");
		const provider = await ownerWallet();
		const hash = await provider.request({method:"eth_sendTransaction",params:[tx]});
		if (typeof hash!=="string" || !/^0x[0-9a-f]{64}$/i.test(hash)) throw new Error("Wallet did not return a transaction hash. Check chain status before retrying.");
		setRevocationHash(hash);setRevokeConfirmed(false);
	}
	return <details className="border rounded p-3 space-y-2">
		<summary className="font-medium">{tr("RISEx testnet · separate OperatorHub allowance","RISEx testnet · отдельное разрешение OperatorHub")}</summary>
		<p>{tr("This is the operator’s total order notional limit, not a fee or a deposit. It never activates a bot or live hedge. Disconnecting the wallet does not revoke the allowance.",
			"Это лимит совокупного объёма ордеров оператора, а не комиссия или депозит. Само разрешение не включает бота или боевой хедж. Отключение кошелька не отзывает разрешение.")}</p>
		<p>{tr("Operator","Оператор")}: <code>{limits.operator}</code> · {tr("Chain ID","ID сети")}: {profile.chain_id}</p>
		<button type="button" className="border rounded px-2 py-1" disabled={busy} onClick={()=>void run(read)}>
			{tr("Check on-chain allowance","Проверить разрешение в сети")}
		</button>
		{status && <div>
			{status.active ? <p>{tr("Remaining notional","Остаток лимита")}: {status.remaining_notional_usd} USD ·
				{tr("Expires","Истекает")} {new Date(status.expires_at*1000).toLocaleString()}</p> :
				<p>{tr("No active allowance","Нет активного разрешения")}</p>}
			{status.revocation_preview != null && <details>
				<summary>{tr("Separate wallet revocation","Отдельный отзыв через кошелёк")}</summary>
				<pre className="overflow-x-auto whitespace-pre-wrap">{JSON.stringify(status.revocation_preview,null,2)}</pre>
				{limits.relay_available && !revocationHash && <>
					<label className="block"><input type="checkbox" checked={revokeConfirmed} disabled={busy}
						onChange={(e)=>setRevokeConfirmed(e.target.checked)}/>{" "}
						{tr("I understand revoking can prevent remaining RISEx protective orders from triggering.",
						    "Понимаю, что после отзыва оставшиеся защитные ордера RISEx могут не сработать.")}
					</label>
					<button type="button" className="border rounded px-2 py-1" disabled={busy || !revokeConfirmed}
						onClick={()=>void run(revoke)}>{tr("Revoke in testnet wallet","Отозвать в тестовом кошельке")}</button>
				</>}
			</details>}
			{revocationHash && <p>{tr("Sent by wallet; check finalized status","Отправлено кошельком; проверьте подтверждение в сети")}: <code>{revocationHash}</code></p>}
		</div>}
		<label className="block">{tr("Total notional cap, USD (max. ","Лимит объёма, USD (макс. ")}{limits.max_notional_usd})
			<input className="block border rounded px-2 bg-transparent" inputMode="decimal" value={usd} maxLength={7}
				onChange={(e)=>{setUsd(e.target.value);setDraft(undefined);setConsent(false);}} disabled={busy} />
		</label>
		<label className="block">{tr("Duration, minutes","Срок, минут")}{" "}
			<select className="border rounded px-2 bg-background" value={ttl} onChange={(e)=>{setTtl(Number(e.target.value));
				setDraft(undefined);setConsent(false);}} disabled={busy}>
				{[600,900,1800,2700,3600].filter((v)=>v>=limits.min_ttl_seconds && v<=limits.max_ttl_seconds)
					.map((v)=><option key={v} value={v}>{v/60}</option>)}
			</select>
		</label>
		<label className="block"><input type="checkbox" checked={consent} onChange={(e)=>setConsent(e.target.checked)} disabled={busy}/>{" "}
			{tr("I want to review this separate testnet permission.","Хочу посмотреть это отдельное разрешение для тестнета.")}
		</label>
		<button type="button" className="border rounded px-2 py-1" disabled={busy || !consent || !valid} onClick={()=>void run(()=>prepare(false))}>
			{tr("Preview approval (no signature)","Посмотреть разрешение (без подписи)")}
		</button>
		{limits.relay_available && <button type="button" className="border rounded px-2 py-1" disabled={busy || !consent || !valid}
			onClick={()=>void run(()=>prepare(true))}>{tr("Prepare owner signature (testnet)","Подготовить подпись владельца (тестнет)")}</button>}
		{draft && <details open>
			<summary>{tr("Unsigned approval","Неподписанный черновик")}: {draft.notional_usd} USD ·
				{new Date(draft.expires_at*1000).toLocaleString()}</summary>
			<pre className="overflow-x-auto whitespace-pre-wrap">{JSON.stringify(draft.typed_data,null,2)}</pre>
			{!draft.preview_only && <button type="button" className="border rounded px-2 py-1" disabled={busy}
				onClick={()=>void run(sign)}>{tr("Sign and relay this testnet allowance","Подписать и отправить именно это тестовое разрешение")}</button>}
		</details>}
		{pendingId && <button type="button" className="border rounded px-2 py-1" disabled={busy}
			onClick={()=>void run(refreshApproval)}>{tr("Check submitted approval without resending","Проверить отправленное разрешение без повтора")}</button>}
		{approval && <p role="status">{approval.state==="verified" ?
			tr("Verified on the finalized chain","Подтверждено в финализированной цепочке")+" · "+approval.observed_remaining_usd+" USD" :
			tr("Not verified for use","Не подтверждено для использования")+" · "+approval.state}</p>}
		{error && <p role="alert" className="text-red-500">{error}</p>}
	</details>;
}

export default function NativeWalletPanel() {
	const {i18n} = useTranslation();
	const ru = (i18n.resolvedLanguage || i18n.language || "").startsWith("ru");
	const tr = (en: string, ruText: string) => ru ? ruText : en;
	const [data,setData] = useState<Status>({profiles:[],bindings:[]});
	const [selection,setSelection] = useState("");
	const [wallets,setWallets] = useState<AptosWallet[]>([]);
	const [walletIndex,setWalletIndex] = useState(0);
	const [account,setAccount] = useState("");
	const [fee,setFee] = useState(0);
	const [busy,setBusy] = useState(false);
	const [error,setError] = useState("");
	const [conn,setConn] = useState<Connection>();
	const [step,setStep] = useState<Step>();
	const [submitted,setSubmitted] = useState<Evidence>();
	const profile = data.profiles.find((p)=>profileKey(p)===selection) ?? data.profiles[0];

	useEffect(()=>{
		let active=true;
		void api<Status>("").then((result)=>{if(active) setData(result);}).catch(()=>{});
		return ()=>{active=false;};
	},[]);
	const discover = profile?.venue === "decibel";
	useEffect(()=>discover ? discoverWallets(setWallets) : undefined,[discover]);

	if (!profile) return null;
	const p = profile;
	const scope = {venue:p.venue,network:p.network};
	const json = (body: object) => ({method:"POST",body:JSON.stringify(body)});
	const wait = async (action:()=>Promise<void>) => {
		setBusy(true); setError("");
		try { await action(); }
		catch (e) { setError(e instanceof Error ? e.message : tr("Wallet connection failed.","Не удалось подключить кошелёк.")); }
		finally { setBusy(false); }
	};

	async function prepare() {
		let current: Connection;
		if (p.venue === "risex") {
			const provider = (window as Window & {ethereum?:EvmProvider}).ethereum;
			if (!provider) throw new Error(tr("Open this page in a browser with an EVM wallet.","Откройте страницу в браузере с EVM-кошельком."));
			const accounts = await provider.request({method:"eth_requestAccounts"});
			if (!Array.isArray(accounts)) throw new Error("EVM wallet account is unavailable.");
			current = {kind:"evm",owner:normalized(accounts[0],"evm"),provider};
		} else {
			const wallet = wallets[walletIndex];
			if (!wallet) throw new Error(tr("Open this page in a browser with an Aptos Wallet Standard provider.","Откройте страницу в браузере с кошельком Aptos Wallet Standard."));
			const result = await wallet.features["aptos:connect"].connect(false);
			if (result.status !== "Approved") throw new Error("Aptos connection not approved.");
			current = {kind:"aptos",owner:normalized(result.args.address,"aptos"),wallet};
		}
		await verifyWallet(current,p);
		const newStep = await api<Step>("/begin",json({...scope,owner:current.owner,
			account:current.kind==="aptos" ? normalized(account.trim(),"aptos") : current.owner,fee_units:fee}));
		setConn(current); setStep(newStep); setSubmitted(undefined);
	}

	async function confirm() {
		if (!conn || !step) return;
		const expectedAccount = conn.kind==="aptos" ? normalized(account.trim(),"aptos") : conn.owner;
		const existing = submitted;
		const evidence = existing || await authorize(conn,p,step,fee,expectedAccount);
		setSubmitted(evidence);
		// Retry means read verification for an already relayed RISEx approval,
		// or checking the same Aptos hash. It never prompts to sign again.
		const next = await api<Step|{action:"connected";binding:Binding}>("/"+step.id+"/confirm",
			json({...scope,action:step.action,...evidence}));
		if (next.action === "connected") {
			setData((prior)=>({...prior,bindings:[...prior.bindings.filter((b)=>b.id!==next.binding.id), next.binding]}));
			setStep(undefined); setConn(undefined);
		} else setStep(next);
		setSubmitted(undefined);
	}

	async function prepareMainnetBinding(binding: Binding) {
		const response = await api<{api_key_id: number}>("/" + binding.id + "/prepare-mainnet-worker",
			json({venue:binding.venue,network:"mainnet"}));
		setData(prior=>({...prior,bindings:prior.bindings.map(b=>b.id===binding.id
			? {...b,runtime_key_id:response.api_key_id} : b)}));
	}

	return (
		<section className="space-y-3 rounded-lg border p-4 my-4" aria-label={tr("DEX wallets","Кошельки DEX")}>
			<h3 className="font-semibold">{tr("DEX wallets · USDC perpetuals","Кошельки DEX · бессрочные фьючерсы USDC")}</h3>
			<p className="text-sm opacity-80">{tr("Wallet verification does not start live bots or enable Trade Mining. No seed phrase or owner private key is needed.","Верификация кошелька не запускает боевых ботов и не включает Trade Mining. Сид-фраза и приватный ключ владельца не нужны.")}</p>
			<label className="block">
				{tr("Venue and network","Биржа и сеть")}{" "}
				<select className="bg-background border rounded px-2" value={profileKey(p)} disabled={busy || !!step}
					onChange={(e)=>{setSelection(e.target.value); setFee(0); setAccount(""); setError("");}}>
					{data.profiles.map((item)=><option key={profileKey(item)} value={profileKey(item)}>{item.venue === "risex" ? "RISEx" : "Decibel"} · {item.network}</option>)}
				</select>
			</label>
			{p.venue === "decibel" && <>
				{wallets.length > 1 && <label className="block">
					{tr("Wallet","Кошелёк")}{" "}
					<select className="bg-background border rounded px-2" value={walletIndex} disabled={busy || !!step}
						onChange={(e)=>setWalletIndex(Number(e.target.value))}>
						{wallets.map((w,i)=><option key={w.name+":"+i} value={i}>{w.name}</option>)}
					</select>
				</label>}
				<label className="block">{tr("Existing Decibel trading subaccount","Адрес существующего торгового субаккаунта Decibel")}
					<input className="block w-full bg-transparent border rounded px-2" value={account} placeholder="0x…"
						autoComplete="off" maxLength={66} disabled={busy || !!step} onChange={(e)=>setAccount(e.target.value)} />
				</label>
			</>}
			<label className="block">{tr("Maximum builder fee per trade","Макс. комиссия билдера на сделку")}: <output>{fmt(fee)} bps ({(fee/10000).toFixed(4)}%)</output>
				<input className="block w-full" type="range" min={0} max={Math.max(1,p.max_fee_units)} step={1}
					value={fee} disabled={busy || !!step || p.max_fee_units === 0} onChange={(e)=>setFee(Number(e.target.value))}/>
			</label>
			{p.builder && <p className="text-xs break-all">{tr("Builder fee recipient","Получатель комиссии билдера")}: <code>{p.builder}</code></p>}
			{error && <p role="alert" className="text-sm text-red-500">{error}</p>}
			{!step ? <button className="border rounded px-3 py-2" disabled={busy || (p.venue==="decibel"&&!account.trim())} onClick={()=>void wait(prepare)}>
				{tr("Connect wallet","Подключить кошелёк")}
			</button> : <div className="flex flex-wrap gap-2">
				<button className="border rounded px-3 py-2" disabled={busy} onClick={()=>void wait(confirm)}>
					{submitted ? tr("Check approval","Проверить подтверждение") : step.action==="delegate" ?
						tr("Approve trading delegate (up to 24h)","Подтвердить торговый ключ (до 24 ч)") :
						tr("Sign builder fee cap","Подписать лимит комиссии билдера")}
				</button>
				<button className="border rounded px-3 py-2" disabled={busy} onClick={()=>{setStep(undefined);setSubmitted(undefined);setConn(undefined);setError("");}}>
					{tr("Cancel setup","Отменить настройку")}
				</button>
			</div>}
			{data.bindings.filter(b=>b.venue===p.venue&&b.network===p.network).map((b)=><div className="text-xs break-all" key={b.id}>
				{b.venue} · {b.network} · <code>{b.account}</code> · {fmt(b.fee_units)} bps · {tr("Verified until","Проверено до")} {new Date(b.expires_at * 1000).toLocaleString()}
				{b.network==="mainnet" && (b.runtime_key_id ?
					<p>{tr("Key added. Activate it before trading.","Ключ добавлен. Активируйте его перед торговлей.")}</p> :
					<button type="button" disabled={busy} className="block border rounded px-2 py-1"
						onClick={()=>void wait(()=>prepareMainnetBinding(b))}>
						{tr("Add verified trading key","Добавить проверенный торговый ключ")}
					</button>)}
				{b.venue==="risex" && b.network==="testnet" && p.venue===b.venue && p.network===b.network
					&& p.operator_hub_preview && <OperatorHubPreview binding={b} profile={p} limits={p.operator_hub_preview} tr={tr} />}
			</div>)}
		</section>
	);
}
