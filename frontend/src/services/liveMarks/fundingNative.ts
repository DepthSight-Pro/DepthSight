import { apiClient } from "@/lib/apiClient";
import { normalizeExchangeKey } from "@/lib/exchanges";
import type { FundingCallback, FundingHandle, FundingTick } from "./funding";
import { openFundingSocket } from "./fundingSocket";

const HOUR_MS = 3_600_000;
export const RISEX_LIVE_MAX_AGE_MS = 20_000;
export const NATIVE_PROXY_MAX_AGE_MS = 180_000;
const NOOP = { close: () => {} };

const RISEX_WS: Record<string, string> = {
	risex: "wss://ws.rise.trade/ws",
	risex_testnet: "wss://api.testnet.rise.trade/ws/",
};
const HYPERLIQUID_WS: Record<string, string> = {
	hyperliquid: "wss://api.hyperliquid.xyz/ws",
	hyperliquid_testnet: "wss://api.hyperliquid-testnet.xyz/ws",
};

export function normalizeFundingExchange(exchange?: string | null): string | null {
	const raw = exchange?.trim().toLowerCase();
	if (!raw || /_spot(?:_testnet)?$/.test(raw)) return null;
	const venue = normalizeExchangeKey(raw);
	const native = venue === "decibel" || venue === "risex" || venue === "hyperliquid";
	return native && raw.endsWith("_testnet") ? `${venue}_testnet` : venue;
}

type Row = Record<string, unknown>;
function object(value: unknown): Row | null {
	return value && typeof value === "object" && !Array.isArray(value)
		? (value as Row)
		: null;
}

export function fundingNumber(value: unknown): number | null {
	if (typeof value === "string" && value.trim() === "") return null;
	const result = typeof value === "string" || typeof value === "number" ? Number(value) : NaN;
	return Number.isFinite(result) ? result : null;
}

function rateNumber(value: unknown): number | null {
	const rate = fundingNumber(value);
	return rate !== null && Math.abs(rate) <= 1 ? rate : null;
}

function intervalNumber(value: unknown): number | null {
	const hours = fundingNumber(value);
	return hours !== null && hours > 0 && hours <= 7 * 24 ? hours : null;
}

function nanosToMilliseconds(value: unknown): number | null {
	if (typeof value !== "string" || !/^\d{7,19}$/.test(value)) return null;
	const ms = Number(value.slice(0, -6));
	return Number.isSafeInteger(ms) && ms > 0 ? ms : null;
}

function futureTimestamp(value: unknown, now: number): number | null {
	return typeof value === "number" && Number.isSafeInteger(value) && value > now
		? value
		: null;
}

type Quote = Omit<FundingTick, "exchange" | "symbol">;

export function parseRiseFunding(
	message: unknown,
	marketId: string,
	intervalHours: number | null,
	now = Date.now(),
): Quote | null {
	const packet = object(message);
	if (packet?.channel !== "expected_funding_rate" || !Array.isArray(packet.data)) return null;
	const rows = packet.data.filter((row) => object(row)?.market_id === marketId);
	if (rows.length !== 1) return null;
	const row = rows[0];
	const rate = rateNumber(row.estimated_rate);
	const ts = nanosToMilliseconds(packet.worker_timestamp);
	if (rate === null || ts === null || ts < now - RISEX_LIVE_MAX_AGE_MS || ts > now + 5_000) return null;
	const overdue = row.is_overdue === "true" || row.is_overdue === true;
	return {
		rate,
		ts,
		intervalHours,
		nextFundingMs: overdue ? null : futureTimestamp(nanosToMilliseconds(row.next_funding_time), now),
		maxAgeMs: RISEX_LIVE_MAX_AGE_MS,
	};
}

export function hyperliquidFundingCoin(symbol: string): string | null {
	// Match the existing runtime's 1000TOKEN -> KTOKEN symbol alias.
	const pair = /^([A-Z0-9][A-Z0-9_.-]*)\/(USDT|USDC|USD)(?::\2)?$/.exec(symbol);
	const base = pair?.[1] ?? symbol.replace(/(USDT|USDC|USD|[-_]?PERP)$/, "");
	return /^[A-Z0-9][A-Z0-9_.-]{0,39}$/.test(base)
		? base.replace(/^1000(?=[A-Z])/, "K")
		: null;
}

export function parseHyperliquidFunding(
	message: unknown,
	coin: string,
	now = Date.now(),
): Quote | null {
	const packet = object(message);
	const data = object(packet?.data);
	if (packet?.channel !== "activeAssetCtx" || data?.coin !== coin) return null;
	const rate = rateNumber(object(data.ctx)?.funding);
	if (rate === null) return null;
	return {
		rate,
		ts: now,
		intervalHours: 1,
		// Hyperliquid settles on the hour; the frame itself has no timestamp.
		nextFundingMs: (Math.floor(now / HOUR_MS) + 1) * HOUR_MS,
		nextFundingEstimated: true,
		maxAgeMs: 60_000,
	};
}

export function parseNativeFundingProxy(
	packet: unknown,
	exchange: string,
	symbol: string,
	now = Date.now(),
): { marketId: string | null; intervalHours: number | null; quote: Quote | null } | null {
	const row = object(packet);
	if (row?.exchange !== exchange || row.symbol !== symbol) return null;
	const marketId = typeof row.market_id === "string" && /^\d{1,5}$/.test(row.market_id)
		? row.market_id
		: null;
	const intervalHours = intervalNumber(row.interval_hours);
	const rate = rateNumber(row.funding_rate);
	const ts = fundingNumber(row.observed_at_ms);
	let quote: Quote | null = null;
	const decibel = exchange.startsWith("decibel");
	if (rate !== null && ts !== null && Number.isSafeInteger(ts) &&
		ts >= now - NATIVE_PROXY_MAX_AGE_MS && ts <= now + 5_000) {
		const period = fundingNumber(row.funding_period_s);
		// Decibel realizes funding when size is reduced. Its hourly boundary
		// is informational/accrual, not a periodic payout to the balance.
		const step = period !== null && period > 0 ? period * 1000 : null;
		quote = {
			rate,
			ts,
			intervalHours,
			maxAgeMs: NATIVE_PROXY_MAX_AGE_MS,
			nextFundingMs: decibel
				? step && (Math.floor(now / step) + 1) * step
				: futureTimestamp(row.next_funding_time_ms, now),
			nextFundingEstimated: decibel,
			accrualOnly: decibel,
		};
	}
	return { marketId, intervalHours, quote };
}

export function subscribeHyperliquidFunding(
	exchange: string,
	symbol: string,
	cb: FundingCallback,
): FundingHandle {
	const coin = hyperliquidFundingCoin(symbol);
	const url = HYPERLIQUID_WS[exchange];
	if (!coin || !url) return NOOP;
	return openFundingSocket(url, {
		ping: '{"method":"ping"}',
		onOpen: (ws) => ws.send(JSON.stringify({
			method: "subscribe", subscription: { type: "activeAssetCtx", coin },
		})),
		onMessage: (_ws, msg) => {
			const quote = parseHyperliquidFunding(msg, coin);
			if (quote) cb({ exchange, symbol, ...quote });
		},
	});
}

/** RISEx: cached initial metadata/quote, then direct WS and REST only if needed.
 * Decibel: only the server reads Geomi; UI and calculations remain client-side.
 */
export function subscribeNativeFunding(
	exchange: string,
	symbol: string,
	cb: FundingCallback,
): FundingHandle {
	const riseUrl = RISEX_WS[exchange];
	if (!riseUrl && exchange !== "decibel" && exchange !== "decibel_testnet") return NOOP;
	if (!/^[A-Z0-9][A-Z0-9_.:/-]{0,55}$/.test(symbol)) return NOOP;

	const lifetime = new AbortController();
	let timer: ReturnType<typeof setTimeout> | undefined;
	let socket: FundingHandle | undefined;
	let marketId: string | null = null;
	let intervalHours: number | null = null;
	let wsQuoteAt = 0;

	const connectRise = (id: string) => {
		if (!riseUrl || marketId === id) return;
		socket?.close();
		marketId = id;
		wsQuoteAt = 0;
		socket = openFundingSocket(riseUrl, {
			onOpen: (ws) => ws.send(JSON.stringify({
				method: "subscribe",
				params: { channel: "expected_funding_rate", market_ids: [Number(id)] },
			})),
			onMessage: (_ws, msg) => {
				if (lifetime.signal.aborted || marketId !== id) return;
				const quote = parseRiseFunding(msg, id, intervalHours);
				if (!quote) return;
				wsQuoteAt = Date.now();
				cb({ exchange, symbol, ...quote });
			},
		});
	};

	const poll = async () => {
		if (lifetime.signal.aborted) return;
		try {
			if (Date.now() - wsQuoteAt <= RISEX_LIVE_MAX_AGE_MS && wsQuoteAt !== 0) return;
			const query = new URLSearchParams({ exchange, symbol });
			const packet = await apiClient<unknown>(
				`/proxy/funding?${query}`,
				{ signal: AbortSignal.any([lifetime.signal, AbortSignal.timeout(16_000)]) },
			);
			if (lifetime.signal.aborted) return;
			const data = parseNativeFundingProxy(packet, exchange, symbol);
			if (!data) return;
			intervalHours = data.intervalHours;
			if (riseUrl && data.marketId) connectRise(data.marketId);
			// A fresh direct update received during the fetch always wins.
			if (data.quote && Date.now() - wsQuoteAt > RISEX_LIVE_MAX_AGE_MS) {
				cb({ exchange, symbol, ...data.quote });
			}
		} catch {
			/* On failure the last quote expires; don't substitute another venue. */
		} finally {
			if (!lifetime.signal.aborted) {
				timer = setTimeout(() => { void poll(); }, riseUrl ? 60_000 : 45_000);
			}
		}
	};
	void poll();
	return {
		close() {
			lifetime.abort();
			clearTimeout(timer);
			socket?.close();
		},
	};
}
