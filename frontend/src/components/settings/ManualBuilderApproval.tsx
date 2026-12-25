import { useEffect, useRef, useState } from "react";
import {NativeFeeTierSelector} from "./BuilderFeeTierSelector";
import {
	accountIdentity, approvalScope, feePercent, verifiedLimit, minNativeFee,
	type BuilderApproval, type FeeChoice, type FeeProfile,
} from "./nativeBuilderFee";

export default function ManualBuilderApproval({ profile, account, disabled, tr, lookup, onChange, onOwnerWallet }: {
	profile: FeeProfile; account: string; disabled: boolean;
	tr: (en: string, ru: string) => string;
	lookup: (path: string) => Promise<BuilderApproval>;
	onChange: (choice?: FeeChoice) => void;
	onOwnerWallet?: () => void;
}) {
	const scope = approvalScope(profile, account);
	const [approval, setApproval] = useState<BuilderApproval>();
	const [busy, setBusy] = useState(false);
	const [checked, setChecked] = useState(false);
	const [error, setError] = useState(false);
	const minimum = minNativeFee(profile);
	const required = minimum > 0;
	const [units, setUnits] = useState(minimum);
	const [consent, setConsent] = useState(false);
	const requests = useRef(0);
	const limit = verifiedLimit(profile, account, approval);
	const change = (value: number, accepted: boolean) => {
		setUnits(value); setConsent(accepted);
		onChange(approval ? {scope, approval, units: value, consent: accepted} : undefined);
	};
	async function check() {
		const target = accountIdentity(profile.venue, account);
		if (!target) return;
		const request = ++requests.current;
		setBusy(true); setError(false); setChecked(false); setApproval(undefined);
		if (!required) setUnits(0);
		setConsent(false); onChange(undefined);
		try {
			const qs = new URLSearchParams({venue: profile.venue, network: profile.network, account: target});
			const response = await lookup("/builder-status?" + qs);
			if (request === requests.current) { setApproval(response); setChecked(true); }
		} catch {
			if (request === requests.current) setError(true);
		} finally {
			if (request === requests.current) setBusy(false);
		}
	}
	const configured = !!profile.builder && profile.max_fee_units >= Math.max(1,minimum);
	const selectionCovered = limit >= units && units > 0;
	// Only a public account is read, never the API key secret. Automatically
	// reuse a live approval once the account is entered; cancel stale lookups
	// when the caller changes venue/network/account/configuration.
	useEffect(() => {
		if (!configured || !accountIdentity(profile.venue, account)) return;
		const timer = window.setTimeout(() => void check(), 600);
		return () => { window.clearTimeout(timer); requests.current++; };
	}, [scope, configured]);
	return <div className="space-y-2 rounded-xl border border-white/10 bg-white/[0.02] p-3 text-xs">
		{required && profile.venue==="risex" && <RisexExternalFeeGuide profile={profile} units={units} tr={tr}/>}
		{!required&&limit===0 && <div className="flex justify-between items-center gap-2"><span className="font-medium">{tr("Builder fee", "Комиссия билдера")}</span><output className="font-mono text-cyan">0%</output></div>}
		{!configured ? <p role="status" className="text-amber-200/85">{required ? tr("Mainnet requires at least 0.01%. Builder configuration is unavailable; contact your DepthSight administrator.","Mainnet требует комиссию не менее 0.01%. Билдер не настроен; обратитесь к администратору DepthSight.") : tr("Fees are not enabled for this network. Import without a fee or ask your DepthSight administrator to enable them.","Комиссии для этой сети не включены. Подключите ключ без комиссии либо обратитесь к администратору DepthSight.")}</p> : <>
			{!required&&limit===0 && <p className="text-white/60">{tr("Import at 0%, or check the owner's existing approval using the public account address.","Подключите ключ с 0% или проверьте разрешение владельца по публичному адресу.")}</p>}
			{required && <NativeFeeTierSelector units={units} cap={profile.max_fee_units} min={minimum} disabled={disabled||busy} onSelect={value=>change(value,false)} tr={tr}/>}
			<button type="button" className="rounded-lg border border-white/15 bg-white/[0.04] px-3 py-2 hover:border-cyan/50 disabled:opacity-50" disabled={disabled || busy || !accountIdentity(profile.venue, account)} onClick={() => void check()}>
				{busy ? tr("Checking…", "Проверка…") : limit>0 ? tr("Refresh approval","Обновить разрешение") : tr("Check fee approval", "Проверить разрешение")}
			</button>
			{error && <p role="alert" className="text-amber-300">{required ? tr("Approval unavailable. Verify on the exchange, then retry.","Разрешение не подтверждено. Проверьте на бирже и повторите.") : tr("Approval unavailable. Import without fees or retry.", "Разрешение не подтверждено. Подключите без комиссии или повторите.")}</p>}
			{required&&checked&&!selectionCovered && <p role="alert" className="text-amber-300">{tr("The verified cap is too low. Approve at least the selected rate at the exchange and refresh, or choose a rate at or below your verified cap (minimum 0.01%).","Подтверждённый лимит ниже выбранной ставки. Увеличьте лимит на бирже и обновите проверку либо выберите ставку в пределах подтверждённого лимита (минимум 0.01%).")}</p>}
			{required&&checked&&!selectionCovered&&profile.venue==="decibel"&&onOwnerWallet && <button type="button" className="underline text-cyan" onClick={onOwnerWallet}>{tr("Approve with owner wallet","Подтвердить кошельком владельца")}</button>}
			{!required&&checked && limit===0 && <p role="status" className="text-amber-300">{tr("No usable approval. Approve with the owner wallet, then return here. Google login alone does not sign.","Нет разрешения. Подпишите владельцем и вернитесь сюда. Вход через Google не заменяет подпись.")}{onOwnerWallet && <button type="button" className="ml-1 underline text-cyan" disabled={disabled||busy} onClick={onOwnerWallet}>{tr("Connect owner wallet", "Подключить кошелёк")}</button>}</p>}
			{limit>0 && <>
				<p role="status" className="text-emerald-300">{tr("Verified limit", "Подтверждённый лимит")}: {feePercent(limit)}</p>
				{!required&&<NativeFeeTierSelector units={units} cap={limit} disabled={disabled||busy} onSelect={value=>change(value,false)} tr={tr}/>}
				{selectionCovered && <label className="flex gap-2 items-start text-white/75">
					<input type="checkbox" checked={consent} disabled={disabled||busy} onChange={e=>change(units,e.target.checked)} />
					<span>{tr("I agree to this additional trading fee. Rewards depend on verified income and eligibility.", "Согласен на дополнительную комиссию. Награды зависят от подтверждённого дохода и условий майнинга.")}</span>
				</label>}
				<details className="text-white/45"><summary className="cursor-pointer">{tr("Fee recipient","Получатель комиссии")}</summary><code className="break-all">{approval!.recipient}</code></details>
			</>}
		</>}
	</div>;
}

// Public screenshots show the venue's own embedded-wallet approval path. No
// extension, owner key export or DepthSight signature is needed for import.
function RisexExternalFeeGuide({profile,units,tr}: {
 profile:FeeProfile;units:number;tr:(en:string,ru:string)=>string;
}) {
 const slug = profile.builder_slug || tr("configured builder code","настроенный код билдера");
 return <details className="rounded-lg border border-cyan/20 p-2 space-y-2" open>
  <summary className="cursor-pointer font-semibold text-cyan">{tr("RISEx API key · Google / embedded wallet","RISEx API-ключ · Google / встроенный кошелёк")}</summary>
  <ol className="list-decimal space-y-1 pl-4 text-white/75">
   <li>{tr("Open RISEx Mainnet and sign in with your existing account. Open More → Builder Codes → Approve fee.","Откройте RISEx Mainnet, войдите в свой аккаунт. Откройте More → Builder Codes → Approve fee.")} <a className="underline text-cyan" href="https://www.rise.trade/en" target="_blank" rel="noopener noreferrer">{tr("Open RISEx","Открыть RISEx")}</a></li>
   <li>{tr("Enter builder code","Введите код билдера")} <code>{slug}</code>; {tr("press Lookup, set the maximum fee to at least","нажмите Lookup, установите максимальную комиссию не ниже")} <strong>{feePercent(units)}</strong> {tr("and approve using the owner wallet in RISEx.","и подтвердите разрешение кошельком владельца в RISEx.")}</li>
   <li>{tr("In More → API enter Name = depthsight, choose Generate, then Authorize API Wallet. Copy your public account (owner) address and the new API wallet private key (not your owner private key or recovery phrase).","В More → API введите Name = depthsight, нажмите Generate, затем Authorize API Wallet. Скопируйте публичный адрес аккаунта (владельца) и приватный ключ нового API-кошелька, не ключ основного кошелька и не seed-фразу.")}</li>
   <li>{tr("Return here, enter those values, check your approval, select a covered fee and confirm. Existing approval is reused; no MetaMask is needed for a RISEx embedded account.","Вернитесь сюда, введите данные, проверьте разрешение, выберите ставку в пределах лимита и подтвердите. Действующее разрешение используется повторно; MetaMask для встроенного кошелька RISEx не нужен.")}</li>
  </ol>
  <details className="text-white/70 space-y-1">
   <summary className="cursor-pointer">{tr("Show where to click","Показать, куда нажать")}</summary>
   <a href="/guides/risex-builder-menu.png" target="_blank" rel="noopener noreferrer"><img className="max-h-44 w-auto max-w-full rounded border border-white/10" loading="lazy" src="/guides/risex-builder-menu.png" alt={tr("More menu: Builder Codes and API","Меню More: Builder Codes и API")}/></a>
   <a href="/guides/risex-approve-fee.png" target="_blank" rel="noopener noreferrer"><img className="max-w-full rounded border border-white/10" loading="lazy" src="/guides/risex-approve-fee.png" alt={tr("Approve fee: enter builder code and press Lookup","Approve fee: введите код билдера и нажмите Lookup")}/></a>
   <a href="/guides/risex-api-wallet.png" target="_blank" rel="noopener noreferrer"><img className="max-w-full rounded border border-white/10" loading="lazy" src="/guides/risex-api-wallet.png" alt={tr("API Wallet: name, Generate and Authorize API Wallet","API Wallet: имя, Generate и Authorize API Wallet")}/></a>
  </details>
 </details>;
}
