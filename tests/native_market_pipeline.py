"""Shared native public market -> production consumer -> strategy test harness.

This helper never acquires credentials or synthesizes venue observations.
Offline tests supply explicit fixture responses at HTTP/WS boundary; opt-in
live tests pass real adapters. No orders are submitted.
"""

import copy
import random
import time
from datetime import datetime, timezone

from bot_module.data_consumer import DataConsumer
from bot_module.exchanges.native.public import INTERVAL_MS
from bot_module.strategy import VisualBuilderStrategy
from tests.test_prod_pipeline_e2e import (
    PROD_REGISTRY,
    _assert_trace_sane,
    _generate_fuzz_trees,
)


def full_condition_registry():
    """Explicit scenarios and aliases from the production dispatcher.

    Fails when a new dispatcher type is added without a test scenario.
    """
    registry = copy.deepcopy(PROD_REGISTRY)
    by_type = {entry["type"]: entry for entry in registry}
    aliases = {
        "stoch_condition": "stochastic_condition",
        "bb_condition": "bollinger_bands_condition",
        "price_condition": "value_comparison",
        "time_filter": "trading_session",
        "l2_microstructure_check": "l2_microstructure",
        "orderbook_imbalance": "l2_microstructure",
    }
    for alias, canonical in aliases.items():
        registry.append(
            dict(copy.deepcopy(by_type[canonical]), id=f"native_{alias}", type=alias)
        )
    registry += [
        {"id": "native_significant_level", "type": "significant_level", "params": {}},
        {"id": "native_position_state", "type": "position_state", "params": {}},
        {
            "id": "native_orderbook_condition",
            "type": "orderbook_condition",
            "params": {},
        },
    ]
    return registry


FULL_REGISTRY = full_condition_registry()


class NativePipeline:
    def __init__(self, executor, symbol="BTCUSDT"):
        self.executor = executor
        self.symbol = symbol
        self.consumer = DataConsumer(executor=executor, market_data_mode="direct")
        self.market = self.consumer._effective_market_type()
        self.exchange = self.consumer._stream_exchange_id(self.market)
        self.strategy = VisualBuilderStrategy(
            params={
                "enabled": True,
                "config": {
                    "entryTrigger": {"type": "on_candle_close", "timeframe": "1m"},
                    "entryConditions": {
                        "id": "native-probe",
                        "type": "AND",
                        "children": copy.deepcopy(FULL_REGISTRY),
                    },
                },
            }
        )
        self.consumer._required_metrics[symbol.upper()].update(
            self.strategy.required_indicators
        )
        self.timeframes = ()

    async def ingest(self, data_type, payload):
        await self.consumer._update_local_cache(
            data_type,
            self.symbol,
            payload,
            self.market,
            self.exchange,
        )
        if data_type == "aggTrade":
            await self.consumer._recalculate_tape_metrics(
                self.symbol,
                payload["T"],
                self.market,
                self.exchange,
            )

    async def seed_candles(self, timeframes=("1m", "5m", "15m", "1h"), limit=100):
        self.timeframes = tuple(timeframes)
        rows_by_tf = {}
        for tf in self.timeframes:
            step = INTERVAL_MS[tf]
            end = int(time.time() * 1000) // step * step - 1
            start = end + 1 - limit * step
            rows = await self.executor.fetch_ohlcv(
                self.symbol,
                tf,
                since=start,
                limit=limit,
                params={"endTime": end},
            )
            rows_by_tf[tf] = rows
            for row in rows:
                await self.ingest(
                    f"kline_{tf}",
                    {
                        "e": "kline",
                        "k": {
                            "t": int(row[0]),
                            "o": str(row[1]),
                            "h": str(row[2]),
                            "l": str(row[3]),
                            "c": str(row[4]),
                            "v": str(row[5]),
                            "x": False,
                        },
                    },
                )
        # Pair-state unsuffixed indicator names describe the base timeframe.
        # HTF checkers receive their own raw history below.
        for tf in reversed(self.timeframes):
            await self.consumer._recalculate_kline_indicators(
                self.symbol,
                tf,
                self.market,
                self.exchange,
            )
        return rows_by_tf

    async def snapshot(self):
        pair_info = await self.consumer.get_active_pair_by_symbol(self.symbol)
        assert pair_info is not None, f"{self.exchange}: pair state missing"
        # Same metadata as production controller; no synthetic market values.
        tick_size = await self.executor.get_tick_size(self.symbol)
        assert tick_size > 0
        pair_info.update(
            is_live_mode=True,
            candle_timeframe="1m",
            tick_size=tick_size,
            market_type=self.market,
            exchange=self.exchange,
            timestamp_dt=datetime.now(timezone.utc),
        )
        market_data = {}
        for tf in self.timeframes:
            df = await self.consumer.get_kline_history(
                self.symbol, tf, market_type=self.market
            )
            if df is not None and not df.empty:
                market_data[f"kline_{tf}"] = df
        if "kline_1m" in market_data:
            pair_info["current_candle_index"] = len(market_data["kline_1m"]) - 1
            if self.symbol == "BTCUSDT":
                market_data["kline_1m_BTCUSDT"] = market_data["kline_1m"]
        depth = await self.consumer.get_latest_depth(self.symbol, self.market)
        if depth:
            market_data["depth_trading"] = depth["full_l2_depth"]
            market_data["depth_analysis"] = depth["aggregated_depth"]
            market_data["depth"] = depth["full_l2_depth"]
        market_data["aggTrade"] = await self.consumer.get_recent_trades(
            self.symbol,
            market_type=self.market,
        )
        market_data["open_interest"] = await self.consumer.get_open_interest(
            self.symbol
        )
        return pair_info, market_data

    async def exercise_registry(self):
        pair_info, market_data = await self.snapshot()
        errors = []
        results = {}
        assert {tree["type"] for tree in FULL_REGISTRY} == set(
            self.strategy.condition_checkers
        )
        trees = list(FULL_REGISTRY) + _generate_fuzz_trees(
            random.Random(20260921), count=12
        )
        for tree in trees:
            result, trace = self.strategy._evaluate_condition_tree(
                node=copy.deepcopy(tree),
                pair_info=dict(pair_info),
                market_data=market_data,
                prev_pair_info={},
                context={},
            )
            _assert_trace_sane(errors, f"{self.exchange}:{tree['id']}", trace)
            stack = [trace]
            while stack:
                current = stack.pop()
                error = (current.get("details") or {}).get("error", "")
                if "Exception during evaluation" in str(error):
                    errors.append(f"{self.exchange}:{tree['id']}: {error}")
                stack.extend(current.get("children") or [])
            results[tree["id"]] = (result, trace)
        assert not errors, "\n".join(errors)
        return results
