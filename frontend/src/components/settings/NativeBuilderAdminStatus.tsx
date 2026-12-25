import {useState} from "react";
import {feePercent, type FeeProfile} from "./nativeBuilderFee";

type Status = {
	venue: FeeProfile["venue"]; network: FeeProfile["network"]; chain_id?: number;
	configured?: boolean; verified: boolean; recipient: string | null;
	builder_id: string | number | null; slug: string | null;
	max_fee_units?: number; owner: string | null; account: string | null;
};

export default function NativeBuilderAdminStatus({profile, lookup, tr}: {
	profile: FeeProfile; lookup: (path: string) => Promise<Status>;
	tr: (en: string, ru: string) => string;
}) {
	const [result,setResult] = useState<Status>();
	const [busy,setBusy] = useState(false);
	const [error,setError] = useState(false);
	const [owner,setOwner] = useState("");
	const [account,setAccount] = useState("");
	const [slug,setSlug] = useState("");
	const [candidate,setCandidate] = useState(false);
	async function read(findCandidate=false) {
		setBusy(true); setResult(undefined); setError(false); setCandidate(findCandidate);
		try {
			const qs = new URLSearchParams({venue:profile.venue,network:profile.network});
			if(findCandidate) {
				if(profile.venue==="risex"){qs.set("owner",owner.trim());qs.set("slug",slug.trim());}
				else {qs.set("account",account.trim());if(owner.trim())qs.set("owner",owner.trim());}
			}
			const r = await lookup((findCandidate?"/builder-admin-lookup?":"/builder-admin-status?") + qs);
			if (r.venue !== profile.venue || r.network !== profile.network) throw Error("scope");
			setResult(r);
		} catch {setError(true);} finally {setBusy(false);}
	}
	return <details className="rounded-lg border p-3 text-xs space-y-2">
		<summary className="cursor-pointer font-semibold">{tr("Admin: builder recipient verification", "Админ: проверка получателя комиссии")}</summary>
		<p>{tr("The server's configured recipient is authoritative. Register the builder using the official venue flow and configure the correct network-specific recipient on the server, then verify it here. This screen never substitutes a recipient.", "Получатель определяется конфигурацией сервера. Зарегистрируйте билдера официальным способом биржи и настройте на сервере получателя для нужной сети, затем проверьте его здесь. Этот экран не подменяет получателя.")}</p>
		<button type="button" className="border rounded px-2 py-1" disabled={busy} onClick={()=>void read(false)}>
			{tr("Verify configured recipient","Проверить настроенного получателя")}
		</button>
		<div className="border-t pt-2 space-y-1">
			<p>{tr("Look up an existing builder before configuring the server (read-only)","Найти существующего билдера перед настройкой сервера (только чтение)")}</p>
			<label className="block">{tr("Owner address","Адрес владельца")}{profile.venue==="decibel"&&tr(" (optional)"," (необязательно)")}
				<input className="block w-full border rounded bg-transparent p-1" value={owner} disabled={busy} onChange={e=>setOwner(e.target.value)}/>
			</label>
			{profile.venue==="risex" ? <label className="block">Slug<input className="block w-full border rounded bg-transparent p-1" value={slug} disabled={busy} onChange={e=>setSlug(e.target.value)}/></label> :
				<label className="block">{tr("Builder trading subaccount","Торговый субаккаунт билдера")}<input className="block w-full border rounded bg-transparent p-1" value={account} disabled={busy} onChange={e=>setAccount(e.target.value)}/></label>}
			<button type="button" className="border rounded px-2 py-1" disabled={busy||(profile.venue==="risex"? !owner.trim()||!slug.trim():!account.trim())} onClick={()=>void read(true)}>{tr("Verify existing builder","Проверить существующего билдера")}</button>
		</div>
		{error && <p role="alert">{tr("Verification unavailable", "Проверка недоступна")}</p>}
		{result && <div role="status" className="space-y-1 break-all">
			<p>{result.verified ? tr("Verified","Подтверждён") : result.configured ? tr("Configured but not verified","Настроен, но не подтверждён") : tr("Not configured","Не настроен")} · {result.venue} / {result.network} {result.chain_id===undefined?"":"· chain "+result.chain_id}</p>
			{result.recipient && <p>{tr("Recipient","Получатель")}: <code>{result.recipient}</code></p>}
			{result.builder_id !== null && <p>Builder ID: {result.builder_id} {result.slug || ""}</p>}
			{result.owner && <p>{tr("Owner","Владелец")}: <code>{result.owner}</code></p>}
			{result.account && <p>{tr("Account","Аккаунт")}: <code>{result.account}</code></p>}
			{result.max_fee_units!==undefined&&<p>{tr("Server cap","Лимит сервера")}: {feePercent(result.max_fee_units)}</p>}
			{candidate&&result.verified&&result.recipient&&<pre className="whitespace-pre-wrap">{(profile.venue==="risex"?
				["ID="+result.builder_id,"RECIPIENT="+result.recipient,"SLUG="+result.slug]:
				["OWNER="+result.owner,"RECIPIENT="+result.recipient]).map(v=>"DEPTH_"+profile.venue.toUpperCase()+"_"+profile.network.toUpperCase()+"_BUILDER_"+v).join("\n")}</pre>}
		</div>}
	</details>;
}
