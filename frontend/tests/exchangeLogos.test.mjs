import test from "node:test";
import assert from "node:assert/strict";
import {readFile} from "node:fs/promises";
import {fileURLToPath} from "node:url";
import {build} from "esbuild";

// Load the production metadata (including real imported SVGs) instead of a
// duplicated test mapping. Public SVGs are served without a bundler transform.
const root = new URL("../", import.meta.url);
const result = await build({
 entryPoints: [fileURLToPath(new URL("src/lib/exchanges.ts", root))],
 bundle: true, write: false, format: "esm", platform: "node",
 alias: {"@": fileURLToPath(new URL("src", root))},
 loader: {".svg": "dataurl"},
});
const {exchangeLogos, exchangeLabels, normalizeExchangeKey} = await import(
 "data:text/javascript;base64," + Buffer.from(result.outputFiles[0].text).toString("base64")
);

test("RISEx and Decibel display their actual exchange logo across network aliases and casing", async () => {
 for (const [id,label] of [["risex","RISEx"],["decibel","Decibel"]]) {
  const url = "/logos/"+id+".svg";
  for (const variant of [id,label,id+"_testnet",label+"_Testnet"," "+label+"_TESTNET "]) {
   const key = normalizeExchangeKey(variant);
   assert.equal(key,id);
   assert.equal(exchangeLogos[key],url);
   assert.equal(exchangeLabels[key],label);
  }
  assert.equal(exchangeLogos[id+"_testnet"],url);
  const svg = await readFile(new URL("public"+url,root),"utf8");
  assert.match(svg,/<svg\b/);
  assert.match(svg,/<path\b|<circle\b|<rect\b|<polygon\b|<g\b/);
 }
});
test("existing exchanges still use their real logos and unknown exchanges remain unknown",()=>{
 for(const id of ["binance","bybit","okx","bitget","gate","bingx","weex","hyperliquid"]) {
  assert.ok(exchangeLogos[id]?.startsWith("data:image/svg+xml"));
 }
 assert.equal(normalizeExchangeKey("not_an_exchange"),null);
 assert.equal(normalizeExchangeKey(""),null);
});

test("Decibel original black logo receives light backing in dark direct image surfaces", async()=>{
 for(const path of ["src/components/mining/PromoBanner.tsx","src/components/mining/PromoQuestsTab.tsx"]) {
  const code=await readFile(new URL(path,root),"utf8");
  assert.match(code,/targetExKey === "decibel" \? "bg-white rounded-md p-1"/);
 }
 const admin=await readFile(new URL("src/pages/admin/AdminPromoPage.tsx",root),"utf8");
 assert.equal([...admin.matchAll(/=== exchangeLogos\.decibel \? "bg-white/g)].length,4);
});
