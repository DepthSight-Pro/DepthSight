// Native fee units are hundredths of a basis point (500 = 5 bps = 0.05%).
export type FeeProfile = {
	venue: "risex" | "decibel";
	network: "mainnet" | "testnet";
	builder: string | null;
	max_fee_units: number;
	builder_slug?: string | null;
};
export type BuilderApproval = {
	venue: FeeProfile["venue"];
	network: FeeProfile["network"];
	owner: string;
	account: string;
	configured: boolean;
	approved: boolean;
	approved_fee_units: number;
	max_fee_units: number;
	usable_fee_units: number;
	recipient: string | null;
};
export type FeeChoice = { scope: string; approval: BuilderApproval; units: number; consent: boolean };

export function accountIdentity(venue: FeeProfile["venue"], account: string): string | null {
	if (typeof account !== "string") return null;
	const v = account.trim().toLowerCase();
	if (venue === "risex") return /^0x[0-9a-f]{40}$/.test(v) ? v : null;
	return /^0x[0-9a-f]{1,64}$/.test(v) ? "0x" + v.slice(2).padStart(64, "0") : null;
}
export function approvalScope(profile: FeeProfile, account: string): string {
	return JSON.stringify([profile.venue, profile.network, profile.builder, profile.max_fee_units, profile.builder_slug,
		accountIdentity(profile.venue, account)]);
}
export function verifiedLimit(profile: FeeProfile, account: string, approval?: BuilderApproval): number {
	const normalized = accountIdentity(profile.venue, account);
	if (!approval || !normalized || !profile.builder ||
		approval.venue !== profile.venue || approval.network !== profile.network ||
		accountIdentity(profile.venue, approval.account) !== normalized ||
		!approval.owner || (profile.venue === "risex" && accountIdentity("risex",approval.owner) !== normalized) || !approval.configured || !approval.approved ||
		typeof approval.recipient !== "string" ||
		approval.recipient.toLowerCase() !== profile.builder.toLowerCase()) return 0;
	const caps = [profile.max_fee_units, approval.approved_fee_units, approval.max_fee_units,
		approval.usable_fee_units];
	return caps.every(v => Number.isSafeInteger(v) && v > 0) ? Math.min(...caps) : 0;
}
export function minNativeFee(profile: Pick<FeeProfile,"network">): number { return profile.network === "mainnet" ? 100 : 0; }

export function manualFeeFields(profile: FeeProfile, account: string, choice?: FeeChoice) {
	if (!choice || choice.units === 0) return minNativeFee(profile) ? null : { api_password: "manual_api_wallet_no_builder_fee" };
	if (!choice.consent || choice.scope !== approvalScope(profile, account) ||
		!Number.isSafeInteger(choice.units) || choice.units < Math.max(1,minNativeFee(profile)) ||
		choice.units > verifiedLimit(profile, account, choice.approval)) return null;
	return { api_password: "manual_api_wallet_verified_builder_fee", native_builder_fee_units: choice.units };
}
export function feePercent(units: number) { return (units / 10000).toFixed(4) + "%"; }

export function aptToOctas(amount:string):string|null {
	if(!/^\d+(?:\.\d{1,8})?$/.test(amount.trim()))return null;
	const [whole,fraction=""]=amount.trim().split(".");
	try {
		const n=BigInt(whole)*100000000n+BigInt(fraction.padEnd(8,"0"));
		return n>0n&&n<=18446744073709551615n ? n.toString() : null;
	} catch{return null;}
}
export function octasToApt(octas:string):string {
	const n=BigInt(octas);
	const fraction=(n%100000000n).toString().padStart(8,"0").replace(/0+$/,"");
	return (n/100000000n).toString()+(fraction?"."+fraction:"");
}
// A missing or wrong-scope balance is unknown, never a synthetic zero.
export function decibelGasBalance(scope:{network:"mainnet"|"testnet";chainId:number;delegate:string},reply:unknown):string|null {
	if(!reply||typeof reply!=="object")return null;
	const r=reply as {venue?:unknown;network?:unknown;chain_id?:unknown;delegate?:string;balance_octas?:unknown;status?:unknown};
	const delegate=accountIdentity("decibel",scope.delegate);
	if(!delegate||r.venue!=="decibel"||r.network!==scope.network||r.chain_id!==scope.chainId||
		accountIdentity("decibel",r.delegate||"")!==delegate||r.status!=="confirmed"||
		typeof r.balance_octas!=="string"||!/^\d+$/.test(r.balance_octas)||r.balance_octas.length>20||
		BigInt(r.balance_octas)>18446744073709551615n)return null;
	return octasToApt(r.balance_octas);
}

// This is a baseline network estimate, not authorization to open a strategy.
// Check the same scoped balance and quote using integer octas, never floats.
export function decibelGasReserve(scope:{network:"mainnet"|"testnet";chainId:number;delegate:string},reply:unknown):{requiredApt:string;gasUnitPriceOctas:string;orderBudget:number;sufficient:boolean}|null {
	if(decibelGasBalance(scope,reply)===null)return null;
	const r=reply as {balance_octas:string;required_reserve_octas?:unknown;gas_unit_price_octas?:unknown;reserve_order_budget?:unknown;reserve_status?:unknown};
	const positive=(v:unknown):v is string=>typeof v==="string"&&/^[0-9]{1,20}$/.test(v)&&BigInt(v)>0n&&BigInt(v)<=18446744073709551615n;
	if(!positive(r.required_reserve_octas)||!positive(r.gas_unit_price_octas)||
		typeof r.reserve_order_budget!=="number"||!Number.isSafeInteger(r.reserve_order_budget)||r.reserve_order_budget<1)return null;
	const sufficient=BigInt(r.balance_octas)>=BigInt(r.required_reserve_octas);
	if(r.reserve_status!==(sufficient?"sufficient":"insufficient"))return null;
	return {requiredApt:octasToApt(r.required_reserve_octas),gasUnitPriceOctas:r.gas_unit_price_octas,orderBudget:r.reserve_order_budget,sufficient};
}
