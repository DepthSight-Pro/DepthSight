import test from "node:test";
import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";

const root = new URL("../", import.meta.url);
const result = await build({
	stdin: {
		contents: `export * from "./src/services/liveMarks/fundingMath";
		export * from "./src/services/liveMarks/fundingNative";
		export * from "./src/services/liveMarks/funding";`,
		resolveDir: fileURLToPath(root),
	},
	bundle: true,
	write: false,
	format: "esm",
	platform: "node",
	alias: { "@": fileURLToPath(new URL("src", root)) },
	loader: { ".svg": "dataurl" },
	define: { "import.meta.env.VITE_API_BASE_URL": '"/api/v1"' },
});
const {
	estimateFundingUsd8h,
	hyperliquidFundingCoin,
	netFunding8h,
	normalizeFundingExchange,
	parseHyperliquidFunding,
	parseNativeFundingProxy,
	parseRiseFunding,
	subscribeFunding,
} = await import("data:text/javascript;base64," + Buffer.from(result.outputFiles[0].text).toString("base64"));

const now = 1_798_180_000_000;
const ns = (ms) => `${ms}000000`;
const riseFrame = {
	channel: "expected_funding_rate",
	worker_timestamp: ns(now - 500),
	data: [{ market_id: "7", estimated_rate: "-0.0000125", next_funding_time: ns(now + 3500) }],
};

test("preserves DEX network and exact perpetual symbol identity", () => {
	assert.equal(normalizeFundingExchange("RISEx_Testnet"), "risex_testnet");
	assert.equal(normalizeFundingExchange("decibel_futures_testnet"), "decibel_testnet");
	assert.equal(normalizeFundingExchange("Hyperliquid_Testnet"), "hyperliquid_testnet");
	assert.equal(normalizeFundingExchange("decibel_spot_testnet"), null);
	assert.equal(normalizeFundingExchange("Bybit"), "bybit");
	assert.equal(hyperliquidFundingCoin("1000PEPEUSDT"), "KPEPE");
	assert.equal(hyperliquidFundingCoin("BTC/USDC:USDC"), "BTC");
	assert.equal(hyperliquidFundingCoin("BTC/USDC:USDT"), null);
});

test("RISEx takes decimal once and validates market ID, ns time and staleness", () => {
	const quote = parseRiseFunding(riseFrame, "7", 1, now);
	assert.equal(quote.rate, -0.0000125);
	assert.equal(quote.intervalHours, 1);
	assert.equal(quote.nextFundingMs, now + 3500);
	assert.equal(parseRiseFunding(riseFrame, "1", 1, now), null);
	assert.equal(parseRiseFunding(riseFrame, "7", 1, now + 30_000), null);
	assert.equal(parseRiseFunding({ ...riseFrame, worker_timestamp: String(now) }, "7", 1, now), null);
	assert.equal(parseRiseFunding({
		...riseFrame, data: [{ ...riseFrame.data[0], estimated_rate: " " }],
	}, "7", 1, now), null);
	assert.equal(parseRiseFunding({
		...riseFrame, data: [{ ...riseFrame.data[0], is_overdue: "true" }],
	}, "7", 1, now).nextFundingMs, null);
});

test("Hyperliquid consumes an hourly quote, not next funding divided by 8", () => {
	const message = { channel: "activeAssetCtx", data: { coin: "BTC", ctx: { funding: "0.0000125" } } };
	const quote = parseHyperliquidFunding(message, "BTC", now);
	assert.equal(quote.intervalHours, 1);
	assert.equal(quote.rate, 0.0000125);
	assert.equal(quote.nextFundingEstimated, true);
	assert.equal(parseHyperliquidFunding(message, "ETH", now), null);
});

test("Decibel displays market rate, separates accrual boundaries and fails closed", () => {
	const payload = {
		exchange: "decibel_testnet",
		symbol: "BTCUSDT",
		funding_rate: -0.000125,
		interval_hours: 1,
		funding_period_s: 3600,
		observed_at_ms: now - 500,
	};
	const { quote } = parseNativeFundingProxy(payload, "decibel_testnet", "BTCUSDT", now);
	assert.equal(quote.rate, -0.000125);
	assert.equal(quote.intervalHours, 1);
	assert.equal(quote.accrualOnly, true);
	assert.equal(quote.nextFundingEstimated, true);
	assert.equal(parseNativeFundingProxy(payload, "decibel", "BTCUSDT", now), null);
	assert.equal(parseNativeFundingProxy(payload, "decibel_testnet", "ETHUSDT", now), null);
	assert.equal(parseNativeFundingProxy({
		...payload, observed_at_ms: now - 181_000,
	}, "decibel_testnet", "BTCUSDT", now).quote, null);
	assert.equal(parseNativeFundingProxy({
		...payload, funding_rate: null,
	}, "decibel_testnet", "BTCUSDT", now).quote, null);
	assert.equal(parseNativeFundingProxy({
		...payload, funding_rate: 0, funding_period_s: 0,
	}, "decibel_testnet", "BTCUSDT", now).quote.rate, 0);
	assert.equal(parseNativeFundingProxy({
		...payload, funding_period_s: 0,
	}, "decibel_testnet", "BTCUSDT", now).quote.nextFundingMs, null);
});

test("mixed CEX/DEX and DEX/DEX use the correct sign and normalize once", () => {
	const mixed = netFunding8h(0.0001, 0.000025, 8, 1);
	assert.equal(mixed, 0.0001);
	assert.equal(estimateFundingUsd8h(mixed, 10_000), 1);
	assert.equal(netFunding8h(0.0001, 0.000025, 8, 1, "short"), -mixed);
	const native = netFunding8h(-0.000125, 0.0000125, 1, 1);
	assert.equal(native, 0.0011);
	assert.equal(estimateFundingUsd8h(native, 10_000), 11);
	assert.equal(netFunding8h(0.0001, 0.000025, null, 1), null);
});

class Socket {
	static current = [];
	static OPEN = 1;
	static CONNECTING = 0;
	static CLOSED = 3;
	constructor(url) {
		this.url = url;
		this.readyState = Socket.CONNECTING;
		this.sent = [];
		Socket.current.push(this);
	}
	open() { this.readyState = Socket.OPEN; this.onopen?.(); }
	send(data) { this.sent.push(JSON.parse(data)); }
	push(value) { this.onmessage?.({ data: JSON.stringify(value) }); }
	close() { this.readyState = Socket.CLOSED; this.onclose?.(); }
}

test("RISEx fetches only same-network metadata; WebSocket stays client-side and closes", async (t) => {
	Socket.current = [];
	t.mock.method(globalThis, "fetch", async (url) => {
		assert.equal(url, "/api/v1/proxy/funding?exchange=risex_testnet&symbol=BTCUSDT");
		return Response.json({
			exchange: "risex_testnet", symbol: "BTCUSDT", market_id: "7", interval_hours: 1,
		});
	});
	globalThis.WebSocket = Socket;
	globalThis.localStorage = { getItem: () => null };
	const ticks = [];
	const handle = subscribeFunding("risex_testnet", "BTCUSDT", (tick) => ticks.push(tick));
	try {
		for (let i = 0; i < 10 && Socket.current.length === 0; i++) {
			await new Promise((resolve) => setImmediate(resolve));
		}
		const [socket] = Socket.current;
		assert.ok(socket);
		assert.equal(socket.url, "wss://api.testnet.rise.trade/ws/");
		socket.open();
		assert.deepEqual(socket.sent, [{
			method: "subscribe", params: { channel: "expected_funding_rate", market_ids: [7] },
		}]);
		socket.push({ ...riseFrame, worker_timestamp: ns(Date.now()) });
		assert.equal(ticks.length, 1);
		assert.equal(ticks[0].rate, -0.0000125);
		assert.equal(ticks[0].intervalHours, 1);
		assert.equal(ticks[0].exchange, "risex_testnet");
		handle.close();
		assert.equal(socket.readyState, Socket.CLOSED);
		socket.push({ ...riseFrame, worker_timestamp: ns(Date.now()) });
		assert.equal(ticks.length, 1);
	} finally {
		handle.close();
		delete globalThis.WebSocket;
		delete globalThis.localStorage;
	}
});

test("closing Decibel aborts a pending request and never opens a socket", async (t) => {
	Socket.current = [];
	globalThis.WebSocket = Socket;
	globalThis.localStorage = { getItem: () => null };
	let signal;
	t.mock.method(globalThis, "fetch", async (url, opts) => {
		assert.equal(url, "/api/v1/proxy/funding?exchange=decibel&symbol=BTCUSDT");
		signal = opts.signal;
		return await new Promise((resolve, reject) =>
			signal.addEventListener("abort", () => reject(signal.reason), { once: true }));
	});
	const seen = [];
	const handle = subscribeFunding("decibel", "BTCUSDT", (tick) => seen.push(tick));
	try {
		assert.equal(signal.aborted, false);
		handle.close();
		assert.equal(signal.aborted, true);
		assert.equal(Socket.current.length, 0);
		assert.deepEqual(seen, []);
	} finally {
		handle.close();
		delete globalThis.WebSocket;
		delete globalThis.localStorage;
	}
});
