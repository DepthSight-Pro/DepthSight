import {useState} from "react";
import type {FeeProfile} from "./nativeBuilderFee";

type Draft = {
	id:string;kind:"evm";payload:unknown;deadline:number;owner:string;recipient:string;slug:string;name:string;network:string;chain_id:number;
};
type Result = {
	network:string;chain_id?:number;builder_id:number;recipient?:string;fee_recipient?:string;
	slug:string;name?:string;tx_hash?:string;block_number?:number;receipt_verified:boolean;
};
type Signer = {owner:string;sign:(payload:unknown)=>Promise<string>};
type Profile = FeeProfile & {chain_id:number};

export function validateRegistrationDraft(value:Draft,p:Profile,owner:string,slug:string,name:string) {
	const typed=value.payload as {
		domain:{name:string;version:string;chainId:number;verifyingContract:string};
		primaryType:string;types:Record<string,{name:string;type:string}[]>;
		message:{account:string;slug:string;name:string;nonce:string;deadline:number};
	};
	const fields=(s:string,expected:string[])=>Array.isArray(typed?.types?.[s])&&
		typed.types[s].map(v=>v.name+":"+v.type).join("|")===expected.join("|");
	if(value.kind!=="evm" || value.network!==p.network || value.chain_id!==p.chain_id || value.owner.toLowerCase()!==owner || value.recipient.toLowerCase()!==owner ||
		value.slug!==slug || value.name!==name || !/^[0-9a-f]{32}$/.test(value.id) ||
		!Number.isSafeInteger(value.deadline)|| Date.now()>=value.deadline*1000 ||
		typed?.primaryType!=="RegisterBuilder" || typed.domain?.chainId!==p.chain_id ||
		!/^0x[0-9a-f]{40}$/i.test(typed.domain.verifyingContract) ||
		typed.message?.account?.toLowerCase()!==owner || typed.message.slug!==slug ||
		typed.message.name!==name || typed.message.deadline!==value.deadline ||
		typeof typed.message.nonce!=="string" || !/^\d+$/.test(typed.message.nonce) ||
		BigInt(typed.message.nonce)>=2n**256n ||
		!fields("EIP712Domain",["name:string","version:string","chainId:uint256","verifyingContract:address"]) ||
		!fields("RegisterBuilder",["account:address","slug:string","name:string","nonce:uint256","deadline:uint32"]))
		throw Error("Unexpected RISEx register-builder signing request.");
	return value.payload;
}

export default function RisexBuilderRegistration({profile,connect,begin,confirm,tr,disabled}: {
	profile:Profile;connect:()=>Promise<Signer>;
	begin:(owner:string,slug:string,name:string)=>Promise<Draft>;
	confirm:(id:string,signature:string)=>Promise<Result>;
	tr:(en:string,ru:string)=>string;disabled:boolean;
}) {
	const [slug,setSlug]=useState("");const [name,setName]=useState("");
	const [pending,setPending]=useState<{draft:Draft;signer:Signer}>();
	const [signature,setSignature]=useState<string>();
	const [result,setResult]=useState<Result>();
	const [busy,setBusy]=useState(false);const [error,setError]=useState("");
	const run=async(fn:()=>Promise<void>)=>{setBusy(true);setError("");try{await fn();}catch(e){setError(e instanceof Error?e.message:String(e));}finally{setBusy(false);}};
	return <details className="border rounded p-3 text-xs space-y-2">
		<summary className="cursor-pointer font-semibold">{tr("Register RISEx builder (admin)","Зарегистрировать билдера RISEx (админ)")}</summary>
		<p>{tr("Register a recipient controlled by your connected wallet on this network. Registration does not change the configured DepthSight recipient or start trading.","Зарегистрируйте получателя, контролируемого вашим подключённым кошельком, в выбранной сети. Регистрация не меняет получателя DepthSight и не запускает торговлю.")} · {profile.network}</p>
		<label className="block">Slug<input className="block w-full bg-transparent border rounded p-1" value={slug} disabled={disabled||busy||!!pending} onChange={e=>setSlug(e.target.value)}/></label>
		<label className="block">{tr("Builder name","Название билдера")}<input className="block w-full bg-transparent border rounded p-1" value={name} disabled={disabled||busy||!!pending} onChange={e=>setName(e.target.value)}/></label>
		{!pending ? <button type="button" className="border rounded px-2 py-1" disabled={disabled||busy||!/[a-z0-9]+(?:[-_][a-z0-9]+)*/.test(slug.trim())||slug.trim().length<3||slug.trim().length>32||!name.trim()||name.trim().length>50} onClick={()=>void run(async()=>{
			setResult(undefined);const signer=await connect();
			const draft=await begin(signer.owner,slug.trim(),name.trim());
			validateRegistrationDraft(draft,profile,signer.owner,slug.trim(),name.trim());setPending({draft,signer});
		})}>{tr("Connect owner and prepare registration","Подключить владельца и подготовить регистрацию")}</button> :
		<div className="space-y-2">
			<p className="break-all">{tr("Recipient / owner","Получатель / владелец")}: <code>{pending.signer.owner}</code></p>
			<button type="button" className="border rounded px-2 py-1" disabled={disabled||busy} onClick={()=>void run(async()=>{
				const sig=signature??await pending.signer.sign(validateRegistrationDraft(pending.draft,profile,pending.signer.owner,slug.trim(),name.trim()));
				if(!/^0x[0-9a-f]{130}$/i.test(sig))throw Error("Unexpected wallet signature.");
				setSignature(sig);
				const r=await confirm(pending.draft.id,sig);
				if(r.network!==profile.network || (r.chain_id!==undefined&&r.chain_id!==profile.chain_id) ||
					(r.recipient??r.fee_recipient)?.toLowerCase()!==pending.signer.owner ||
					r.slug!==slug.trim() || (r.name!==undefined&&r.name!==name.trim()) || !Number.isSafeInteger(r.builder_id) || r.builder_id<1 || r.builder_id>65535 || typeof r.receipt_verified!=="boolean" || (r.receipt_verified&&(!r.tx_hash||!/^0x[0-9a-f]{64}$/i.test(r.tx_hash)||r.name!==name.trim())))
					throw Error("Unexpected RISEx registration confirmation.");
				setResult(r);setPending(undefined);setSignature(undefined);
			})}>{signature ? tr("Verify submitted registration","Проверить отправленную регистрацию") : tr("Sign builder registration","Подписать регистрацию билдера")}</button>
			{!signature&&<button type="button" className="border rounded px-2 py-1" disabled={busy} onClick={()=>setPending(undefined)}>{tr("Cancel","Отмена")}</button>}
		</div>}
		{result&&<div className="break-all space-y-1" role="status">
			<p>{result.receipt_verified ? tr("Registered and verified on venue","Зарегистрировано и подтверждено биржей") : tr("Active builder verified; new transaction not proven","Активный билдер подтверждён; новая транзакция не доказана")}: {result.slug} · ID {result.builder_id} · {result.network}</p>
			<p>{tr("Recipient","Получатель")}: <code>{result.recipient??result.fee_recipient}</code></p>
			{result.receipt_verified&&<p>Tx: <code>{result.tx_hash}</code></p>}
			<pre className="whitespace-pre-wrap">{["ID="+result.builder_id,"RECIPIENT="+(result.recipient??result.fee_recipient),"SLUG="+result.slug].map(v=>"DEPTH_RISEX_"+profile.network.toUpperCase()+"_BUILDER_"+v).join("\n")}</pre>
			<p>{tr("Configure this verified ID and recipient for the selected network on the server, then verify the configured target above.","Укажите этот подтверждённый ID и получателя выбранной сети на сервере, затем проверьте настройку выше.")}</p>
		</div>}
		{error&&<p role="alert" className="text-red-400">{error}</p>}
	</details>;
}
