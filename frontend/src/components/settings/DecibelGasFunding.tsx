import {useEffect,useRef,useState} from "react";
import {useTranslation} from "react-i18next";
import {apiClient} from "@/lib/apiClient";
import {accountIdentity,aptToOctas,decibelGasBalance,decibelGasReserve} from "./nativeBuilderFee";

type Scope = {id:string;network:"mainnet"|"testnet";chainId:number;delegate:string;owner:string};
type GasReply = {venue:"decibel";network:Scope["network"];chain_id:number;delegate:string;balance_octas:string|null;balance_apt:string|null;status:"confirmed"|"unavailable";required_reserve_octas?:string|null;gas_unit_price_octas?:string|null;reserve_order_budget?:number|null;reserve_status?:"sufficient"|"insufficient"|"unavailable"};
export type DecibelGasFundingProps = Scope & {
	// The connected owner wallet is verified again immediately before signing.
	onFund?:(owner:string,delegate:string,amountOctas:string)=>Promise<string>;
	disabled?:boolean;
	verified?:boolean;
	onFundingBusy?:(busy:boolean)=>void;
};
export default function DecibelGasFunding({id,network,chainId,delegate,owner,onFund,disabled=false,verified=true,onFundingBusy}:DecibelGasFundingProps) {
	const {i18n}=useTranslation("settings");
	const tr=(en:string,ru:string)=>(i18n.resolvedLanguage||i18n.language||"").startsWith("ru")?ru:en;
	const canonical=accountIdentity("decibel",delegate), ownerAddress=accountIdentity("decibel",owner);
	const [balance,setBalance]=useState<string|null>(null);
	const [reserve,setReserve]=useState<ReturnType<typeof decibelGasReserve>>(null);
	const [status,setStatus]=useState<"loading"|"confirmed"|"unavailable">("loading");
	const [copied,setCopied]=useState(false);
	const [amount,setAmount]=useState("");
	const [fundState,setFundState]=useState<"idle"|"busy"|"submitted"|"unknown">("idle");
	const [hash,setHash]=useState("");
	const generation=useRef(0), funding=useRef(false);
	const octas=aptToOctas(amount);
	const scopeKey=JSON.stringify([id,network,chainId,canonical,ownerAddress]);
	const scopeRef=useRef(scopeKey);scopeRef.current=scopeKey;
	async function refresh(){
		const seq=++generation.current,scope=scopeKey;
		setStatus("loading");setBalance(null);setReserve(null);
		try {
			if(!canonical||!/^[0-9a-f]{32}$/.test(id))throw Error("Invalid delegate scope");
			const qs=new URLSearchParams({venue:"decibel",network});
			const r=await apiClient<GasReply>("/config/native-wallets/"+id+"/delegate-gas?"+qs,{cache:"no-store"});
			if(seq!==generation.current||scope!==scopeRef.current)return;
			const actual=decibelGasBalance({network,chainId,delegate:canonical},r);
			if(actual===null)throw Error("Balance unavailable");
			setBalance(actual);setReserve(decibelGasReserve({network,chainId,delegate:canonical},r));setStatus("confirmed");
		} catch {if(seq===generation.current&&scope===scopeRef.current){setStatus("unavailable");setBalance(null);setReserve(null);}}
	}
	useEffect(()=>{void refresh();return()=>{generation.current++;};},[scopeKey]);
	async function fund(){
		// Synchronous guard prevents double clicks, and ambiguous results are
		// never treated as a reason to request another signature.
		if(!verified||!onFund||!canonical||!ownerAddress||canonical===ownerAddress||!octas||disabled||funding.current||fundState!=="idle")return;
		funding.current=true;setFundState("busy");onFundingBusy?.(true);
		const scope=scopeKey;
		try {
			const tx=await onFund(ownerAddress,canonical,octas);
			if(!/^0x[0-9a-f]{64}$/i.test(tx))throw Error("Unknown transfer result");
			if(scope!==scopeRef.current)return;
			setHash(tx);setFundState("submitted");
			// Read-only refresh; a pending tx may not yet appear, so never claim
			// success based on the wallet's submitted hash.
			void refresh();
		} catch {if(scope===scopeRef.current)setFundState("unknown");}
		finally{funding.current=false;onFundingBusy?.(false);}
	}
	if(!canonical)return null;
	return <div className="rounded-lg border border-white/10 bg-white/[0.02] p-2 text-xs min-w-0 space-y-1.5">
		<div className="flex flex-wrap justify-between items-center gap-1">
			<span className="font-medium">{tr("API wallet gas (APT)","Газ API-кошелька (APT)")}</span>
			<span role="status" className="font-mono">{status==="confirmed" ? balance+" APT" : status==="loading" ? tr("Checking…","Проверка…") : tr("Balance unavailable","Баланс недоступен")}</span>
		</div>
		{status==="confirmed"&&reserve&&<div className="space-y-1">
			<p className="text-white/75">{tr("Estimated minimum gas reserve","Минимальный расчётный запас газа")}: <strong>{reserve.requiredApt} APT</strong> · {reserve.orderBudget} {tr("operations","операций")} ({reserve.gasUnitPriceOctas} {tr("octas per gas unit","окт за единицу газа")})</p>
			{!reserve.sufficient ? <p role="alert" className="text-amber-300">{tr("Gas below the estimated minimum. Top up before starting new trading; opening, protection and closing need APT.","Газа ниже расчётного минимума. Пополните баланс перед новой торговлей: открытие, защитные ордера и закрытие требуют APT.")}</p> : <p className="text-white/60">{tr("Balance covers the baseline estimate, not necessarily the full strategy. DCA/GRID and other orders may need more; strategy preflight checks the actual order budget.","Баланс покрывает базовую оценку, но не обязательно всю стратегию. DCA/GRID и другие ордера могут потребовать больше; перед запуском проверяется фактический бюджет ордеров.")}</p>}
		</div>}
		{status==="confirmed"&&!reserve&&(balance==="0"?<p role="alert" className="text-amber-300">{tr("No APT for gas. Top up before starting new trading; protection and closing also need APT.","Нет APT для газа. Пополните баланс перед новой торговлей: защитные ордера и закрытие тоже требуют APT.")}</p>:<p role="status" className="text-amber-300">{tr("Minimum gas reserve unavailable; this balance alone does not establish trading readiness.","Минимальный запас газа неизвестен; одного значения баланса недостаточно для проверки готовности к торговле.")}</p>)}
		<code className="block break-all select-all text-white/75 text-[10.5px]">{canonical}</code>
		<div className="flex flex-wrap gap-2">
			<button type="button" className="rounded border border-white/15 px-2 py-1" onClick={()=>void navigator.clipboard?.writeText(canonical).then(()=>setCopied(true)).catch(()=>setCopied(false))}>{copied?tr("Copied","Скопировано"):tr("Copy API wallet","Скопировать адрес")}</button>
			<button type="button" className="rounded border border-white/15 px-2 py-1" disabled={status==="loading"||fundState==="busy"} onClick={()=>void refresh()}>{tr("Refresh gas balance","Обновить баланс")}</button>
			{verified&&network==="testnet"&&<a href="https://aptos.dev/network/faucet" target="_blank" rel="noopener noreferrer" className="rounded border border-cyan/30 px-2 py-1 text-cyan">{tr("Testnet APT faucet","Кран Testnet APT")}</a>}
		</div>
		<p className="text-white/60">{tr("The API wallet pays transaction gas in APT; it is separate from the owner and trading subaccount.","API-кошелёк платит газ в APT; он отличается от владельца и торгового субаккаунта.")} {!verified?tr("Wait until this API wallet is verified before funding it.","Дождитесь верификации API-кошелька перед пополнением."):network==="testnet"?tr("Use Testnet APT from the faucet.","Используйте Testnet APT из крана."):tr("Send APT on Aptos Mainnet only.","Отправляйте APT только в Aptos Mainnet.")} {tr("Fund only the gas you need; there is no automatic refund or withdrawal.","Пополняйте только на необходимый газ: автоматического возврата или вывода нет.")}</p>
		{verified&&onFund&&ownerAddress&&ownerAddress!==canonical&&<div className="flex flex-wrap gap-2 items-center">
			<label className="flex gap-1 items-center">{tr("APT amount","Сумма APT")}<input inputMode="decimal" maxLength={30} aria-label={tr("APT amount","Сумма APT")} value={amount} disabled={disabled||fundState!=="idle"} onChange={e=>setAmount(e.target.value)} className="w-20 rounded border bg-transparent p-1" placeholder="0.1"/></label>
			<button type="button" disabled={disabled||!octas||fundState!=="idle"} onClick={()=>void fund()} className="rounded border border-cyan/40 bg-cyan/10 px-2 py-1">{tr("Fund from owner wallet","Пополнить с кошелька владельца")}</button>
		</div>}
		{fundState==="submitted"&&<p role="status" className="break-all text-white/70">{tr("Transfer submitted; verify on-chain or refresh balance before sending again.","Транзакция отправлена; проверьте её или обновите баланс до нового перевода.")} <code>{hash}</code></p>}
		{fundState==="unknown"&&<p role="alert" className="text-amber-300">{tr("Transfer result unavailable or rejected. Check your wallet history and balance before another transfer; no automatic retry.","Результат перевода неизвестен или отклонён. Проверьте историю и баланс перед новым переводом; автоматического повтора нет.")}</p>}
	</div>;
}
