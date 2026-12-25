import type { CreateMarksAdapter } from "./types";

// Authenticates to our own API. The API multiplexes native WS upstreams; the
// browser receives coalesced NDJSON and never sees a venue API key.
const NOT_NATIVE = /^(?!risex(?:_testnet)?$|decibel(?:_testnet)?$)/;
function accessToken(): string | null {
	const raw = localStorage.getItem("authToken");
	if (!raw) return null;
	if (!raw.startsWith("{")) return raw;
	try {
		const row = JSON.parse(raw) as { access_token?: string };
		return row.access_token || null;
	} catch {
		return null;
	}
}

export function nativeMarks(exchange: string): CreateMarksAdapter {
	return (onTick) => {
		let active: AbortController | null = null;
		let retry: ReturnType<typeof setTimeout> | null = null;
		let selection = "";
		let closed = false;
		let delay = 1000;
		const stop = () => {
			if (retry !== null) clearTimeout(retry);
			retry = null;
			active?.abort();
			active = null;
		};
		const connect = async () => {
			if (closed || !selection || NOT_NATIVE.test(exchange)) return;
			const ctrl = new AbortController();
			active = ctrl;
			const requested = new Set(selection.split(","));
			const query = new URLSearchParams({ exchange, symbols: selection });
			let reader: ReadableStreamDefaultReader<Uint8Array> | undefined;
			try {
				const token = accessToken();
				if (!token) throw new Error("Native marks need an authenticated session");
				const apiBase = (import.meta.env.VITE_API_BASE_URL || "/api/v1").replace(/\/$/, "");
				const response = await fetch(apiBase + "/proxy/native/perp-marks?" + query, {
					headers: { Authorization: "Bearer " + token },
					signal: ctrl.signal, cache: "no-store", redirect: "error",
				});
				if (!response.ok || !response.body) throw new Error("Native price stream unavailable");
				reader = response.body.getReader();
				const decoder = new TextDecoder();
				let pending = "";
				while (!ctrl.signal.aborted) {
					const { value, done } = await reader.read();
					if (done) break;
					pending += decoder.decode(value, { stream: true });
					if (pending.length > 256_000) throw new Error("Native price frame too large");
					let offset = pending.indexOf("\n");
					while (offset >= 0) {
						const packet = JSON.parse(pending.slice(0, offset)) as {
							exchange: string;
							marks?: Array<{ symbol: string; price: string; timestamp: number; kind: string }>;
						};
						pending = pending.slice(offset + 1);
						offset = pending.indexOf("\n");
						if (packet.exchange !== exchange || ctrl.signal.aborted) continue;
						delay = 1000;
						for (const row of packet.marks ?? []) {
							const price = Number(row.price);
							if (!requested.has(row.symbol) || row.kind !== "mark" || !Number.isFinite(price)
								|| price <= 0 || !Number.isSafeInteger(row.timestamp)
								|| row.timestamp < Date.now() - 60_000 || row.timestamp > Date.now() + 5_000) continue;
							onTick({ symbol: row.symbol, price, ts: row.timestamp, exchange, market: "futures" });
						}
					}
				}
			} catch {
				// A disconnected native stream must not use a replacement venue.
			} finally {
				if (reader) {
					try { await reader.cancel(); } catch { /* cancellation can race an aborted request */ }
					reader.releaseLock();
				}
				if (active === ctrl) active = null;
				if (!closed && selection && !ctrl.signal.aborted) {
					retry = setTimeout(() => { void connect(); }, delay);
					delay = Math.min(delay * 2, 25_000);
				}
			}
		};
		return {
			setSymbols(symbols) {
				const next = Array.from(new Set(symbols)).sort().slice(0, 80).join(",");
				if (next === selection || closed) return;
				stop();
				selection = next;
				delay = 1000;
				void connect();
			},
			close() {
				closed = true;
				stop();
			},
		};
	};
}
