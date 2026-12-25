import test from "node:test";
import assert from "node:assert/strict";
import * as web from "../src/components/settings/nativeBuilderFee.ts";
import {readFileSync} from "node:fs";

for (const [app,fee] of [["Web",web]]) {
	const profile = {venue:"risex",network:"mainnet",builder:"0x"+"1".repeat(40),max_fee_units:500};
	const account="0x"+"2".repeat(40);
	const approval={...profile,owner:account,account,recipient:profile.builder,configured:true,approved:true,
		approved_fee_units:800,usable_fee_units:500};
	const choice={scope:fee.approvalScope(profile,account),approval,units:300,consent:true};
	test(app+" Mainnet requires explicit 0.01% minimum and Testnet retains zero",()=>{
        assert.equal(fee.manualFeeFields(profile,account),null);
        assert.equal(fee.manualFeeFields(profile,account,{...choice,units:0,consent:false}),null);
        for(const venue of ["risex","decibel"]) {
            const p={...profile,venue};
            const a={...approval,venue};
            const acc=venue==="risex"?account:"0x"+"2".repeat(64);
            a.account=acc;
            const selection={scope:fee.approvalScope(p,acc),approval:a,units:100,consent:true};
            assert.equal(fee.manualFeeFields(p,acc,{...selection,units:99}),null);
            assert.equal(fee.manualFeeFields(p,acc,{...selection,approval:{...a,usable_fee_units:99}}),null);
            assert.equal(fee.manualFeeFields(p,acc,selection)?.native_builder_fee_units,100);
            assert.deepEqual(fee.manualFeeFields({...p,network:"testnet"},acc),{api_password:"manual_api_wallet_no_builder_fee"});
        }
	});
	test(app+" positive choice is bounded, explicit, scoped, exact integer",()=>{
		assert.equal(fee.verifiedLimit(profile,account,approval),500);
		assert.deepEqual(fee.manualFeeFields(profile,account,choice),{api_password:"manual_api_wallet_verified_builder_fee",native_builder_fee_units:300});
		assert.equal(fee.manualFeeFields(profile,account,{...choice,consent:false}),null);
		for(const units of [-1,500.1,501,NaN,Infinity,"100"]) assert.equal(fee.manualFeeFields(profile,account,{...choice,units}),null);
	});
	test(app+" never reuse approval across network, venue, account, recipient or configuration change",()=>{
		for(const changed of [{...profile,network:"testnet"},{...profile,venue:"decibel"},{...profile,builder:"different"},{...profile,max_fee_units:1000}])
			assert.equal(fee.manualFeeFields(changed,account,choice),null);
		assert.equal(fee.manualFeeFields(profile,"0x"+"3".repeat(40),choice),null);
		for(const changed of [{...approval,network:"testnet"},{...approval,venue:"decibel"},{...approval,recipient:"wrong"},{...approval,account:"0x"+"3".repeat(40)},{...approval,approved:false},{...approval,configured:false},{...approval,usable_fee_units:299},{...approval,owner:null},{...approval,owner:"0x"+"3".repeat(40)},{...approval,account:undefined}])
			assert.equal(fee.manualFeeFields(profile,account,{...choice,approval:changed}),null);
	});
	test(app+" Aptos canonical account only, unusable missing/malformed data fail closed",()=>{
		const p={venue:"decibel",network:"testnet",builder:"0x"+"4".repeat(64),max_fee_units:1000};
		const a={...approval,...p,owner:"0x9",account:"0x"+"0".repeat(63)+"a",recipient:p.builder,approved_fee_units:51,usable_fee_units:51};
		assert.equal(fee.verifiedLimit(p,"0xA",a),51);
		for(const invalid of [{...a,approved_fee_units:-1},{...a,usable_fee_units:"51"},{...a,max_fee_units:NaN},{...a,recipient:null},undefined]) assert.equal(fee.verifiedLimit(p,"0xA",invalid),0);
		assert.equal(fee.verifiedLimit(p,"typo",a),0);
		assert.equal(fee.feePercent(500),"0.0500%");
	});
}


test("PWA settings intentionally do not expose DEX wallet or API-key onboarding", ()=> {
	const settings = readFileSync(new URL("../../pwa/screens/SettingsScreen.tsx",import.meta.url),"utf8");
	assert.doesNotMatch(settings,/\bNativeWalletPanel\b|\bAddApiKeyModal\b|\/config\/native-wallets/);
});


test("ordinary DEX onboarding omits registry and registration UI",()=>{
 const modal=readFileSync(new URL("../src/components/settings/AddApiKeyModal.tsx",import.meta.url),"utf8");
 const panel=readFileSync(new URL("../src/components/settings/NativeWalletPanel.tsx",import.meta.url),"utf8");
 assert.doesNotMatch(modal+panel,/NativeBuilderAdminStatus|RisexBuilderRegistration|builder-admin-(?:lookup|status)|builder-register\//);
});

test("native wallet binding is prepared through selected-network route and pending receipts are recoverable",()=>{
 const panel=readFileSync(new URL("../src/components/settings/NativeWalletPanel.tsx",import.meta.url),"utf8");
 assert.match(panel,/prepare-["\s]*\+profile\.network\+["\s]*-worker/);
 assert.match(panel,/pending_decibel_fee/);
 assert.match(panel,/Check previous approval/);
 assert.match(panel,/API key added/);
 assert.match(panel,/Complete connection/);
 assert.doesNotMatch(panel,/prepareMainnetBinding\(/);
});

test("a submitted wallet verification error does not keep the modal locked",()=>{
 const panel=readFileSync(new URL("../src/components/settings/NativeWalletPanel.tsx",import.meta.url),"utf8");
 const modal=readFileSync(new URL("../src/components/settings/AddApiKeyModal.tsx",import.meta.url),"utf8");
 assert.match(panel,/onPendingChange\?\.\(busy\)/);
 assert.doesNotMatch(panel,/onPendingChange\?\.\(busy\s*\|\|/);
 assert.match(modal,/if \(!open && !nativePending\) onClose\(\)/);
 assert.doesNotMatch(modal,/showNativeWalletPanel\s*&&\s*<DialogFooter/);
});

test("RISEx Testnet owner allowance is an explicit final step, and linked key inventory exposes it",()=>{
 const panel=readFileSync(new URL("../src/components/settings/NativeWalletPanel.tsx",import.meta.url),"utf8");
 const inventory=readFileSync(new URL("../src/components/settings/NativeApiKeyInventory.tsx",import.meta.url),"utf8");
 assert.match(panel,/until_binding_expiry:true/);
 assert.match(panel,/current\.ready!==true\|\|current\.readiness!=="ready"/);
 assert.match(panel,/r\.ready===true&&r\.readiness==="ready"/);
 assert.match(panel,/await sign\(prepared\)/);
 assert.match(panel,/typed\.domain\.name !== "RISEx"/);
 assert.doesNotMatch(panel,/RiseXAuthorization/);
 assert.match(panel,/Add API key \(gas can be funded later\)/);
 assert.match(inventory,/riseTestnet&&!expired/);
 assert.match(inventory,/OperatorHubPreview/);
 assert.doesNotMatch(panel,/Sign and relay this testnet allowance/);
});

test("RISEx manual path offers the shared rate slider, dynamic builder slug and all three public Google-wallet guide images",()=>{
 const manual=readFileSync(new URL("../src/components/settings/ManualBuilderApproval.tsx",import.meta.url),"utf8");
 assert.match(manual,/NativeFeeTierSelector units=\{units\} cap=\{profile.max_fee_units\} min=\{minimum\}/);
 assert.match(manual,/profile.builder_slug/);
 assert.match(manual,/Authorize API Wallet/);
 for(const name of ["risex-builder-menu.png","risex-approve-fee.png","risex-api-wallet.png"]) {
   assert.ok(manual.includes("/guides/"+name));
   assert.equal(readFileSync(new URL("../public/guides/"+name,import.meta.url)).subarray(1,4).toString(),"PNG");
 }
});
