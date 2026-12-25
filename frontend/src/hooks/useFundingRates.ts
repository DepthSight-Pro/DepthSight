// Open funding feeds only while their exchange/symbol pairs are displayed.
import { useEffect, useState } from "react";
import { subscribeFunding, type FundingTick } from "@/services/liveMarks/funding";

export interface FundingRequest {
	exchange?: string | null;
	symbol: string;
}

type FundingState = Omit<FundingTick, "symbol" | "exchange">;

export const fundingKey = (exchange: string, symbol: string) =>
	`${exchange.toLowerCase()}|${symbol.trim().toUpperCase()}`;

export function useFundingRates(requests: FundingRequest[]): Record<string, FundingState> {
	const [snapshot, setSnapshot] = useState<{ selection: string; states: Record<string, FundingState> }>({
		selection: "",
		states: {},
	});
	const selection = JSON.stringify([...new Set(requests.flatMap(({ exchange, symbol }) =>
		exchange && symbol.trim() ? [fundingKey(exchange, symbol)] : [],
	))].sort());

	useEffect(() => {
		let active = true;
		const handles = (JSON.parse(selection) as string[]).map((key) => {
			const [exchange, symbol] = key.split("|");
			return subscribeFunding(exchange, symbol, (tick) => {
				if (!active || fundingKey(tick.exchange, tick.symbol) !== key) return;
				setSnapshot((previous) => ({
					selection,
					states: {
						...(previous.selection === selection ? previous.states : {}),
						[key]: tick,
					},
				}));
			});
		});
		return () => {
			active = false;
			handles.forEach((handle) => handle.close());
		};
	}, [selection]);

	return snapshot.selection === selection ? snapshot.states : {};
}
