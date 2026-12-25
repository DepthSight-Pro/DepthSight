import { readFile, access } from "node:fs/promises";
import { test } from "node:test";
import assert from "node:assert/strict";
import vm from "node:vm";
import ts from "typescript";

// Evaluate the actual TypeScript registry with Vite's build-time base value.
async function registry(base) {
  const source = await readFile(new URL("../lib/exchanges.ts", import.meta.url), "utf8");
  const withBase = source.replace("import.meta.env.BASE_URL", JSON.stringify(base));
  const { outputText } = ts.transpileModule(withBase, {
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext },
  });
  return import("data:text/javascript;base64," + Buffer.from(outputText).toString("base64"));
}

test("native exchange aliases resolve bundled icons at root and installed PWA paths", async () => {
  for (const base of ["/", "/pwa/", "/pwa"]) {
    const { normalizeExchangeKey, exchangeLogos, exchangeLabels } = await registry(base);
    for (const [venue, label, variants] of [
      ["risex", "RISEx", ["risex", "RISEx", " risex_testnet ", "RISEX_TESTNET"]],
      ["decibel", "Decibel", ["decibel", "Decibel", " decibel_testnet ", "DECIBEL_TESTNET"]],
    ]) {
      for (const variant of variants) {
        const norm = normalizeExchangeKey(variant);
        assert.equal(norm, venue);
        assert.equal(exchangeLabels[norm], label);
        assert.equal(exchangeLogos[norm], `${base.replace(/\/$/, "")}/logos/${venue}.svg`);
      }
      await access(new URL(`../public/logos/${venue}.svg`, import.meta.url));
    }
    assert.equal(exchangeLogos[normalizeExchangeKey("BINANCE_FUTURES")], `${base.replace(/\/$/, "")}/logos/binance.svg`);
    assert.equal(exchangeLogos[normalizeExchangeKey("HL")], `${base.replace(/\/$/, "")}/logos/hyperliquid.svg`);
    assert.equal(exchangeLogos[normalizeExchangeKey("unknown")], undefined);
  }
});

test("service worker install precaches both native logos", async () => {
  const callbacks = new Map();
  let cached;
  let name;
  const source = await readFile(new URL("../public/sw.js", import.meta.url), "utf8");
  vm.runInNewContext(source, {
    self: { addEventListener: (type, callback) => callbacks.set(type, callback) },
    console: { log() {} },
    caches: { open: async cacheName => {
      name = cacheName;
      return { addAll: async urls => { cached = [...urls]; } };
    } },
  });
  let installing;
  callbacks.get("install")({ waitUntil: promise => { installing = promise; } });
  await installing;
  assert.match(name, /depthsight-cache-v10/);
  assert.ok(cached.includes("logos/risex.svg"));
  assert.ok(cached.includes("logos/decibel.svg"));
});
