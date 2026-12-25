import {useState} from "react";
import {feePercent, minNativeFee, type FeeProfile} from "./nativeBuilderFee";

type BindingRef = {
	id: string; owner: string; account: string; fee_units: number; runtime_key_id?: number | null;
};
export default function NativeBindingFeeEditor<P,E,B extends BindingRef>({profile,binding,tr,disabled,prepare,sign,confirm,onConnected}: {
	profile: FeeProfile; binding:B; tr:(en:string,ru:string)=>string; disabled:boolean;
	prepare:(units:number)=>Promise<{draft:P}|{binding:B}>; sign:(draft:P,units:number)=>Promise<E>;
	confirm:(draft:P,evidence:E)=>Promise<B>; onConnected:(updated:B)=>void;
}) {
	const minimum = minNativeFee(profile);
	const [units,setUnits] = useState(Math.max(minimum,Math.min(binding.fee_units,profile.max_fee_units)));
	const [consent,setConsent] = useState(false);
	const [draft,setDraft] = useState<P>();
	const [submitted,setSubmitted] = useState<E>();
	const [busy,setBusy] = useState(false);
	const [error,setError] = useState("");
	const canEdit = !!profile.builder && profile.max_fee_units >= Math.max(1,minimum) && !binding.runtime_key_id;
	const run = async (fn:()=>Promise<void>) => {
		setBusy(true); setError("");
		try {await fn();}
		catch(e) {setError(e instanceof Error ? e.message : tr("Fee approval failed","Не удалось изменить разрешение"));}
		finally{setBusy(false);}
	};
	const clear = () => {setDraft(undefined); setSubmitted(undefined);setConsent(false);};
	return <details className="rounded-lg border border-white/10 bg-white/[0.02] p-2 space-y-2">
		<summary className="cursor-pointer">{minimum ? tr("Change builder fee","Изменить комиссию билдера") : tr("Change or revoke builder fee","Изменить или отозвать комиссию билдера")}</summary>
		{!canEdit ? <p>{tr("Stop trading and remove the linked API key before changing the builder approval. The recipient must remain configured.","Остановите торговлю и удалите связанный API-ключ перед изменением разрешения. Получатель должен оставаться настроенным.")}</p> : <>
			<p>{minimum ? tr("Mainnet minimum is 0.01%. Existing approval is reused if it covers the selection; otherwise the owner must approve. You can revoke permission on the exchange, but new exposure will be blocked.","Минимум Mainnet — 0.01%. Если действующего разрешения хватает, оно используется повторно; иначе нужна подпись владельца. Отозвать разрешение можно на бирже, но открытие новых позиций будет заблокировано.") : tr("This changes the owner's approved fee cap for the configured recipient. Zero revokes permission. No automatic signature or fee increase.","Это изменяет разрешённый владельцем лимит комиссии для настроенного получателя. Ноль отзывает разрешение. Нет автоматической подписи или повышения комиссии.")}</p>
			<p className="break-all">{profile.venue} / {profile.network} · <code>{binding.account}</code> · {tr("Recipient","Получатель")}: <code>{profile.builder}</code></p>
			<label className="block">{tr("New cap","Новый лимит")}: <output>{feePercent(units)}</output>
				<input className="block w-full accent-cyan-400" type="range" min={minimum} max={profile.max_fee_units} step={1} disabled={disabled||busy||draft!==undefined} value={units} onChange={e=>{setUnits(Number(e.target.value));setConsent(false);}}/>
			</label>
			<label className="flex gap-2"><input type="checkbox" checked={consent} disabled={disabled||busy||draft!==undefined} onChange={e=>setConsent(e.target.checked)}/><span>{tr("I consent to this fee cap change; the actual owner's wallet must authorize it.","Согласен на изменение лимита; разрешение должен подписать настоящий кошелёк владельца.")}</span></label>
			{draft===undefined ? <button type="button" className="border rounded px-2 py-1" disabled={disabled||busy||!consent||units===binding.fee_units} onClick={()=>void run(async()=>{
				const result=await prepare(units);
				if ("binding" in result) {
					const b=result.binding;
					if(b.id!==binding.id||b.owner!==binding.owner||b.account!==binding.account||b.fee_units!==units) throw Error(tr("Unexpected updated binding","Неожиданное обновление привязки"));
					onConnected(b);clear();
				} else setDraft(result.draft);
			})}>
				{tr("Prepare owner approval","Подготовить подпись владельца")}
			</button> : <div className="flex flex-wrap gap-2">
				<button type="button" className="border rounded px-2 py-1" disabled={disabled||busy} onClick={()=>void run(async()=>{
					const evidence=submitted ?? await sign(draft,units); setSubmitted(evidence);
					const result=await confirm(draft,evidence);
					if(result.id!==binding.id || result.owner!==binding.owner || result.account!==binding.account || result.fee_units!==units) throw Error(tr("Unexpected binding confirmation","Неожиданное подтверждение привязки"));
					onConnected(result); clear();
				})}>{submitted!==undefined ? tr("Check existing signature","Проверить отправленную подпись") : units===0 ? tr("Sign revocation","Подписать отзыв") : tr("Sign new cap","Подписать новый лимит")}</button>
				{submitted===undefined && <button type="button" className="border rounded px-2 py-1" disabled={busy} onClick={clear}>{tr("Cancel","Отмена")}</button>}
			</div>}
			{error && <p className="text-red-400" role="alert">{error}</p>}
		</>}
	</details>;
}
