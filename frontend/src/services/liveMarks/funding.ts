// frontend/src/services/liveMarks/funding.ts
// Funding-rate feeds for the hedge preview. Prefer public client sockets;
// use the existing cached API where a market catalog or server credential is required.

import { cleanSymbol } from "./types";
import { openFundingSocket as openSocket } from "./fundingSocket";
import { fundingNumber as num, subscribeHyperliquidFunding, subscribeNativeFunding } from "./fundingNative";

export interface FundingTick {
	symbol: string; // unified, e.g. "BTCUSDT"
	exchange: string; // network-qualified where applicable
	ts: number; // ms, venue timestamp where available
	/** Funding rate as a decimal (0.0001 = +0.0100%). Null when unknown. */
	rate: number | null;
	/** Next settlement timestamp (ms). Null when the venue doesn't send it. */
	nextFundingMs?: number | null;
	/** Settlement interval in hours. Null if not known. */
	intervalHours?: number | null;
	maxAgeMs?: number;
	nextFundingEstimated?: boolean;
	accrualOnly?: boolean;
	intervalAssumed?: boolean;
}

export type FundingCallback = (tick: FundingTick) => void;

export interface FundingHandle {
	close: () => void;
}

/** First finite number found under any of the given keys (object or [obj]). */
function firstNum(data: unknown, keys: string[]): number | null {
	const obj = Array.isArray(data) ? data[0] : data;
	if (!obj || typeof obj !== "object") return null;
	for (const key of keys) {
		const v = num((obj as Record<string, unknown>)[key]);
		if (v !== null) return v;
	}
	return null;
}

function firstNumMs(data: unknown, keys: string[]): number | null {
	const v = firstNum(data, keys);
	if (v === null || v <= 0) return null;
	// Exchanges send ms; tolerate seconds just in case.
	return v < 1e12 ? v * 1000 : v;
}

const emit =
	(
		cb: FundingCallback,
		exchange: string,
		symbol: string,
		partial: Omit<FundingTick, "symbol" | "exchange" | "ts">,
	) =>
	() =>
		cb({ symbol, exchange, ts: Date.now(), ...partial });

function subscribeBinance(symbol: string, cb: FundingCallback): FundingHandle {
	const sym = cleanSymbol(symbol).toLowerCase();
	const stream = `${sym}@markPrice@1s`;
	return openSocket(`wss://fstream.binance.com/stream?streams=${stream}`, {
		onOpen: () => {},
		onMessage: (_ws, msg) => {
			// markPrice stream: { data: { s, r: fundingRate, T: nextFundingMs } }
			const d = (msg as Record<string, unknown>)?.data;
			if (!d || typeof d !== "object") return;
			const streamSym = cleanSymbol(String((d as Record<string, unknown>).s ?? ""));
			if (streamSym && streamSym !== cleanSymbol(symbol)) return;
			emit(
				cb,
				"binance",
				symbol,
				{
					rate: num((d as Record<string, unknown>).r),
					nextFundingMs: firstNumMs(d, ["T"]),
					intervalHours: 8,
					intervalAssumed: true,
				},
			)();
		},
	});
}

function subscribeBybit(symbol: string, cb: FundingCallback): FundingHandle {
	const sym = cleanSymbol(symbol);
	let previous: Record<string, unknown> = {};
	return openSocket("wss://stream.bybit.com/v5/public/linear", {
		ping: '{"op":"ping"}',
		onOpen: (ws) => {
			previous = {};
			ws.send(JSON.stringify({ op: "subscribe", args: [`tickers.${sym}`] }));
		},
		onMessage: (_ws, msg) => {
			const m = msg as Record<string, unknown>;
			if (m?.topic !== `tickers.${sym}` || !m.data || typeof m.data !== "object") return;
			previous = m.type === "snapshot" ? { ...m.data } : { ...previous, ...m.data };
			const hours = num(previous.fundingIntervalHour);
			const rate = num(previous.fundingRate);
			if (rate === null) return;
			emit(cb, "bybit", symbol, {
				rate,
				nextFundingMs: firstNumMs(previous, ["nextFundingTime"]),
				intervalHours: hours !== null && hours > 0 ? hours : null,
			})();
		},
	});
}

function subscribeBitget(symbol: string, cb: FundingCallback): FundingHandle {
	const sym = cleanSymbol(symbol);
	return openSocket("wss://ws.bitget.com/v2/ws/public", {
		ping: "ping",
		onOpen: (ws) =>
			ws.send(
				JSON.stringify({
					op: "subscribe",
					args: [{ instType: "USDT-FUTURES", channel: "ticker", instId: sym }],
				}),
			),
		onMessage: (_ws, msg) => {
			// v2 ticker: { arg: { instId }, data: [{ fundingRate, ... }] }
			const data = msg as { arg?: { instId?: string }; data?: unknown[] };
			const arr = data?.data;
			if (data?.arg?.instId !== sym || !Array.isArray(arr) || arr.length === 0) return;
			const hours = firstNum(arr, ["fundingRateInterval"]);
			emit(
				cb,
				"bitget",
				symbol,
				{
					rate: firstNum(arr, ["fundingRate"]),
					nextFundingMs: firstNumMs(arr, [
						"nextFundingTime",
						"fundingTime",
						"nextUpdate",
					]),
					intervalHours: hours !== null && hours > 0 ? hours : 8,
					intervalAssumed: hours === null || hours <= 0,
				},
			)();
		},
	});
}

function subscribeOkx(symbol: string, cb: FundingCallback): FundingHandle {
	const base = cleanSymbol(symbol);
	const instId = symbol.endsWith("-SWAP")
		? symbol
		: base.endsWith("USDT")
			? `${base.slice(0, -4)}-USDT-SWAP`
			: base;
	return openSocket("wss://ws.okx.com:8443/ws/v5/public", {
		ping: "ping",
		onOpen: (ws) =>
			ws.send(JSON.stringify({ op: "subscribe", args: [{ channel: "funding-rate", instId }] })),
		onMessage: (_ws, msg) => {
			const data = msg as { arg?: { channel?: string; instId?: string }; data?: unknown[] };
			if (data?.arg?.channel !== "funding-rate" || data.arg.instId !== instId ||
				!Array.isArray(data.data) || data.data.length !== 1) return;
			const [row] = data.data;
			const fundingTime = firstNumMs(row, ["fundingTime"]);
			const followingTime = firstNumMs(row, ["nextFundingTime"]);
			emit(cb, "okx", symbol, {
				rate: firstNum(row, ["fundingRate"]),
				nextFundingMs: fundingTime,
				intervalHours: fundingTime !== null && followingTime !== null && followingTime > fundingTime
					? (followingTime - fundingTime) / 3_600_000
					: null,
			})();
		},
	});
}

function subscribeWeex(symbol: string, cb: FundingCallback): FundingHandle {
	// WEEX WS ticker carries no funding fields — poll the backend funding
	// proxy instead (same pattern as the WEEX price adapter). Funding moves
	// rarely, 60s cadence is plenty.
	const sym = cleanSymbol(symbol);
	let timer: ReturnType<typeof setTimeout> | undefined;
	const lifetime = new AbortController();

	const pollOnce = async () => {
		if (lifetime.signal.aborted) return;
		try {
			const { apiClient } = await import("@/lib/apiClient");
			const data = await apiClient<{
				funding_rate?: number | null;
				next_funding_time_ms?: number | null;
				interval_hours?: number | null;
			}>(
				`/proxy/funding?${new URLSearchParams({
					exchange: "weex",
					symbol: sym,
				}).toString()}`,
				{ signal: AbortSignal.any([lifetime.signal, AbortSignal.timeout(28_000)]) },
			);
			if (lifetime.signal.aborted) return;
			const rate =
				typeof data?.funding_rate === "number" ? data.funding_rate : null;
			emit(
				cb,
				"weex",
				symbol,
				{
					maxAgeMs: 180_000,
					rate,
					nextFundingMs:
						typeof data?.next_funding_time_ms === "number"
							? data.next_funding_time_ms
							: null,
					intervalHours:
						typeof data?.interval_hours === "number" &&
						data.interval_hours > 0
							? data.interval_hours
							: 8,
				},
			)();
		} catch {
			/* The most recent quote expires when the proxy is unavailable. */
		} finally {
			if (!lifetime.signal.aborted) timer = setTimeout(() => { void pollOnce(); }, 60_000);
		}
	};

	void pollOnce();

	return {
		close: () => {
			lifetime.abort();
			clearTimeout(timer);
		},
	};
}

const FACTORIES: Record<
	string,
	(sym: string, cb: FundingCallback) => FundingHandle
> = {
	binance: subscribeBinance,
	bybit: subscribeBybit,
	bitget: subscribeBitget,
	okx: subscribeOkx,
	weex: subscribeWeex,
};

/** Subscribe to funding ticks for one exchange+symbol. No-op handle for unknown venues. */
export function subscribeFunding(
	exchange: string,
	symbol: string,
	cb: FundingCallback,
): FundingHandle {
	const selected = symbol.trim().toUpperCase();
	if (!selected) return { close: () => {} };
	if (/^(risex|decibel)(?:_testnet)?$/.test(exchange)) {
		return subscribeNativeFunding(exchange, selected, cb);
	}
	if (/^hyperliquid(?:_testnet)?$/.test(exchange)) {
		return subscribeHyperliquidFunding(exchange, selected, cb);
	}
	const factory = FACTORIES[exchange];
	return factory ? factory(selected, cb) : { close: () => {} };
}
