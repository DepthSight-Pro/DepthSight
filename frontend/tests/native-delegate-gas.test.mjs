import test from "node:test";
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {aptToOctas,decibelGasBalance,decibelGasReserve} from "../src/components/settings/nativeBuilderFee.ts";

test("APT amount conversion is exact and refuses invalid or overflowing amounts",()=>{
 assert.equal(aptToOctas("0.12345678"),"12345678");
 assert.equal(aptToOctas("0.00000001"),"1");
 assert.equal(aptToOctas("184467440737.09551615"),"18446744073709551615");
 for(const bad of ["", "0", "-1","1e-8","1.123456789","184467440737.09551616","0.00000000","NaN"])assert.equal(aptToOctas(bad),null);
});
test("zero gas is actual zero; unavailable and mismatched scope are unknown",()=>{
 const scope={network:"testnet",chainId:2,delegate:"0x"+"1".repeat(64)};
 const reply={venue:"decibel",network:"testnet",chain_id:2,delegate:scope.delegate,balance_octas:"0",status:"confirmed"};
 assert.equal(decibelGasBalance(scope,reply),"0");
 assert.equal(decibelGasBalance(scope,{...reply,balance_octas:"12345678"}),"0.12345678");
 for(const wrong of [null,{...reply,status:"unavailable"},{...reply,chain_id:1},{...reply,network:"mainnet"},{...reply,delegate:"0x"+"2".repeat(64)},{...reply,balance_octas:null},{...reply,balance_octas:"18446744073709551616"}])assert.equal(decibelGasBalance(scope,wrong),null);
});
test("native owner onboarding and inventory do not add PWA/admin routes",()=>{
 const panel=readFileSync(new URL("../src/components/settings/NativeWalletPanel.tsx",import.meta.url),"utf8");
 const funding=readFileSync(new URL("../src/components/settings/DecibelGasFunding.tsx",import.meta.url),"utf8");
 assert.match(panel,/useState<30\|90\|365>\(90\)/);
 assert.match(panel,/expiry_days: expiryDays/);
 assert.match(panel,/verified=\{false\}/); // unverified generated delegate is not fundable
 assert.match(panel,/function:"0x1::aptos_account::transfer"/);
 assert.match(funding,/if\(!verified\|\|!onFund/);
 assert.match(funding,/funding\.current/);
 assert.doesNotMatch(panel,/NativeBuilderAdminStatus|RisexBuilderRegistration/);
});

test("baseline gas reserve uses confirmed scoped integer octas and fails closed on missing quote",()=>{
 const scope={network:"testnet",chainId:2,delegate:"0x"+"1".repeat(64)};
 const row={venue:"decibel",network:"testnet",chain_id:2,delegate:scope.delegate,status:"confirmed",balance_octas:"29999999",required_reserve_octas:"30000000",gas_unit_price_octas:"100",reserve_order_budget:6,reserve_status:"insufficient"};
 assert.deepEqual(decibelGasReserve(scope,row),{requiredApt:"0.3",gasUnitPriceOctas:"100",orderBudget:6,sufficient:false});
 assert.equal(decibelGasReserve(scope,{...row,balance_octas:"30000000",reserve_status:"sufficient"}).sufficient,true);
 assert.equal(decibelGasReserve(scope,{...row,balance_octas:"0"}).sufficient,false);
 for(const wrong of [{...row,chain_id:1},{...row,status:"unavailable"},{...row,reserve_status:"sufficient"},{...row,required_reserve_octas:null},{...row,required_reserve_octas:"0"},{...row,gas_unit_price_octas:"1e2"},{...row,reserve_order_budget:0},{...row,reserve_order_budget:1.5},{...row,required_reserve_octas:"18446744073709551616"}])assert.equal(decibelGasReserve(scope,wrong),null);
});
