import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { apiClient } from "@/lib/apiClient";
import { authScopedQueryKey } from "@/lib/queryKeys";
import DecibelGasFunding from "./DecibelGasFunding";
import {MainnetOperatorStatus,OperatorHubPreview,type Profile} from "./NativeWalletPanel";
import {feePercent,minNativeFee} from "./nativeBuilderFee";
import type { ApiKey } from "@/types/api";

type Venue = "risex" | "decibel";
type Network = "mainnet" | "testnet";
type KeyRow = Pick<ApiKey, "id" | "name" | "exchange">;
type Binding = {
    id: string; venue: Venue; network: Network; chain_id: number;
    runtime_key_id: number; owner: string; account: string; delegate: string; expires_at: number; fee_units: number; builder?: string|null;
};
type Inventory = { linked_bindings?: Binding[]; profiles?:Profile[]; };
function scope(exchange: KeyRow["exchange"]): {venue: Venue; network: Network} | null {
    switch (exchange) {
        case "risex": return {venue: "risex", network: "mainnet"};
        case "risex_testnet": return {venue: "risex", network: "testnet"};
        case "decibel": return {venue: "decibel", network: "mainnet"};
        case "decibel_testnet": return {venue: "decibel", network: "testnet"};
        default: return null;
    }
}
function linkedBinding(key: KeyRow, rows: Binding[]): Binding | undefined {
    const target = scope(key.exchange);
    if (!target) return;
    const matches = rows.filter(b => b.runtime_key_id === key.id &&
        b.venue === target.venue && b.network === target.network);
    return matches.length === 1 ? matches[0] : undefined;
}
export default function NativeApiKeyInventory({keys, paused = false}: {keys: KeyRow[]; paused?: boolean}) {
    const { i18n } = useTranslation("settings");
    const [expanded, setExpanded] = useState<number[]>([]);
    const [collapsedRise,setCollapsedRise]=useState<number[]>([]);
    const language = i18n.resolvedLanguage || i18n.language || "en";
    const tr = (en: string, ru: string) => language.startsWith("ru") ? ru : en;
    const nativeKeys = keys.filter(k => scope(k.exchange));
    const [now, setNow] = useState(() => Date.now());
    useEffect(() => {
        if (!nativeKeys.length) return;
        const update = () => setNow(Date.now());
        const timer = window.setInterval(update, 1000);
        window.addEventListener("focus", update);
        return () => {
            window.clearInterval(timer);
            window.removeEventListener("focus", update);
        };
    }, [nativeKeys.length]);
    const inventory = useQuery({
        queryKey: authScopedQueryKey("native-wallet-inventory", nativeKeys.map(k => k.id).sort((a,b)=>a-b)),
        queryFn: () => apiClient<Inventory>("/config/native-wallets", {cache:"no-store"}),
        enabled: nativeKeys.length > 0 && !paused,
        staleTime: 0,
        retry: false,
        refetchOnWindowFocus: true,
    });
    if (!nativeKeys.length) return null;
    const rows = Array.isArray(inventory.data?.linked_bindings) ? inventory.data.linked_bindings : [];
    return <section className="mt-5 space-y-2" aria-label={tr("Native API wallet details","Сведения об API-кошельках")}>
        <h3 className="text-sm font-semibold">{tr("Native API wallet details","Сведения об API-кошельках")}</h3>
        {inventory.isFetching && <p role="status" className="text-xs text-white/60">{tr("Refreshing wallet information…","Обновление сведений о кошельках…")}</p>}
        {inventory.isError && <p role="alert" className="text-xs text-amber-400">{tr("Wallet details unavailable. No expiry or gas balance assumed.","Не удалось получить сведения о кошельках. Срок действия и баланс газа неизвестны.")}</p>}
        <button type="button" className="text-xs underline" disabled={paused || inventory.isFetching} onClick={()=>void inventory.refetch()}>{tr("Refresh wallet details","Обновить сведения")}</button>
        {nativeKeys.map(k=>{
            const target=scope(k.exchange);
            if (!target) return null;
            const b=inventory.isError ? undefined : linkedBinding(k, rows);
            const finiteExpiry=b && Number.isSafeInteger(b.expires_at) && b.expires_at>0 && b.expires_at<=8640000000000;
            const expired=finiteExpiry && b!.expires_at *1000 <= now;
            const expiry = finiteExpiry
                ? new Date(b!.expires_at*1000).toLocaleString(language)
                : b?.venue==="risex" && b.expires_at===0
                    ? tr("Venue status only; no timestamp supplied","По статусу на бирже; точный срок неизвестен")
                    : tr("Unknown","Неизвестен");
            const riseTestnet=target.venue==="risex"&&target.network==="testnet";
            const profiles=(inventory.data?.profiles||[]).filter(p=>p.venue==="risex"&&p.network==="testnet");
            const riseProfile=profiles.length===1?profiles[0]:undefined;
            const mainProfile=(inventory.data?.profiles||[]).find(p=>p.venue===target.venue&&p.network==="mainnet");
            const feeRepair=target.network==="mainnet"&&!!b&&(!mainProfile?.builder||!Number.isSafeInteger(b.fee_units)||b.fee_units<minNativeFee(target)||b.fee_units>mainProfile.max_fee_units||b.builder!==mainProfile.builder);
            return <details key={k.id} open={riseTestnet?!collapsedRise.includes(k.id):undefined} onToggle={e=>{const open=e.currentTarget.open;setExpanded(prior=>open ? [...new Set([...prior,k.id])] : prior.filter(id=>id!==k.id));if(riseTestnet)setCollapsedRise(prior=>open?prior.filter(id=>id!==k.id):[...new Set([...prior,k.id])]);}} className="rounded-lg border border-white/10 p-3 text-xs">
                <summary className="cursor-pointer font-medium break-all">{k.name} · {target.venue} / {target.network} · {tr("Expiry","Срок действия")}: <span className={expired?"text-amber-400":""}>{expired ? tr("Expired","Истёк")+" · " : ""}{expiry}</span>{feeRepair&&<span className="text-amber-300"> · {tr("Fee approval required","Нужно разрешение комиссии")}</span>}</summary>
                {!b ? <p className="mt-2 text-white/60">{tr("No verified linked wallet details are available. An imported API key may have an unknown expiry.","Нет подтверждённых сведений о привязанном кошельке. Срок действия импортированного API-ключа может быть неизвестен.")}</p> : <div className="mt-2 space-y-2">
                    {expired && <p className="text-amber-400" role="status">{tr("This delegation has expired. Do not fund this API wallet until the trading permission has been renewed and verified.","Срок разрешения истёк. Не пополняйте API-кошелёк до продления и проверки торгового разрешения.")}</p>}
                    <p className="break-all">{tr("Trading account","Торговый аккаунт")}: <code>{b.account}</code></p>
                    {target.network==="mainnet"&&Number.isSafeInteger(b.fee_units)&&<p>{tr("Selected builder fee","Выбранная комиссия билдера")}: {feePercent(b.fee_units)}</p>}
                    {feeRepair&&<p role="alert" className="text-amber-300">{tr("New exposure is blocked. Reduce or close existing positions, then update the approval and reconnect this API key (import it again if using the exchange's embedded wallet).","Новые позиции заблокированы. Сократите или закройте существующие позиции, затем обновите разрешение и переподключите API-ключ (повторите ручной импорт, если используете встроенный кошелёк биржи).")}</p>}
                    {target.network==="mainnet"&&target.venue==="risex"&&expanded.includes(k.id)&&!expired&&<MainnetOperatorStatus key={b.id} binding={b} tr={tr}/>}
                    {riseTestnet&&!expired&&(riseProfile?.operator_hub_preview&&b.chain_id===riseProfile.chain_id ? <OperatorHubPreview key={b.id+":"+b.owner} binding={b} profile={riseProfile} limits={riseProfile.operator_hub_preview} tr={tr} disabled={paused}/> : <p role="alert" className="text-amber-300">{tr("RISEx trading permission (OperatorHub) is not configured on this server.", "Разрешение на торговлю RISEx (OperatorHub) не настроено на сервере.")}</p>)}
                    {expanded.includes(k.id) && b.venue==="decibel" && b.chain_id === (b.network==="mainnet"?1:2) && /^0x[0-9a-f]{64}$/i.test(b.delegate) && /^0x[0-9a-f]{64}$/i.test(b.owner) &&
                    <DecibelGasFunding key={b.id+":"+b.network+":"+b.delegate} id={b.id} network={b.network} chainId={b.chain_id} delegate={b.delegate} owner={b.owner} disabled={paused} verified={!!finiteExpiry && !expired}/>}
                </div>}
            </details>;
        })}
    </section>;
}
