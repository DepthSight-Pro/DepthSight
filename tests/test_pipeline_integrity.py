from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pandas as pd
import pytest

from scripts import download_pipeline as pipeline


@pytest.mark.asyncio
async def test_admin_incremental_request_plans_gaps_before_reserving(monkeypatch):
    from api import cloud_history_pipeline
    from api.routes import admin
    from infra import history_incremental, history_pipeline

    monkeypatch.setattr(history_pipeline, "staging_bucket", lambda: "test-candidates")
    monkeypatch.setattr(
        history_incremental,
        "plan_incremental",
        lambda params, _day: {**params, "missing_partitions": []},
    )
    reserve = AsyncMock()
    monkeypatch.setattr(cloud_history_pipeline, "queue_history_candidate", reserve)
    request = admin.PipelineStartRequest(
        symbols="TESTUSDT", data_types="klines", update_only=True
    )
    result = await admin._start_cloud_pipeline(
        request, AsyncMock(), SimpleNamespace(id=1)
    )
    assert result["task_id"] is None
    reserve.assert_not_awaited()


@pytest.mark.asyncio
async def test_daily_window_plans_before_reserving_when_catalogue_is_current(
    monkeypatch,
):
    from datetime import datetime, timedelta, timezone

    from api import cloud_history_pipeline
    from api.routes import admin
    from infra import history_incremental, history_pipeline

    yesterday = datetime.now(timezone.utc).date() - timedelta(days=1)
    monkeypatch.setenv("HUB_HISTORY_AUTO_PUBLISH", "true")
    monkeypatch.setattr(admin, "_uses_cloud_pipeline", lambda: True)
    monkeypatch.setattr(
        admin,
        "get_data_pipeline_storage_info",
        AsyncMock(
            return_value={
                "symbols": [
                    {"symbol": "BTCUSDT", "klines_1m": {"end_date": str(yesterday)}}
                ]
            }
        ),
    )
    monkeypatch.setattr(history_pipeline, "staging_bucket", lambda: "test-candidates")

    def plan(params, end, *, first):
        assert (end - first).days == 13
        return {**params, "missing_partitions": []}

    monkeypatch.setattr(history_incremental, "plan_incremental", plan)
    reserve = AsyncMock()
    monkeypatch.setattr(cloud_history_pipeline, "queue_history_candidate", reserve)
    db = AsyncMock()
    result = await admin.catch_up_history(
        admin.CatchUpRequest(),
        None,
        db,
        SimpleNamespace(id=1),
        commit=False,
    )
    assert result["task_id"] is None
    reserve.assert_not_awaited()


@pytest.mark.asyncio
async def test_empty_daily_scan_is_recorded_and_is_not_repeated(
    monkeypatch, db_session, test_user
):
    from contextlib import asynccontextmanager

    from api import models
    from api.routes import admin
    from api import history_schedule

    @asynccontextmanager
    async def session():
        yield db_session

    test_user.role = "admin"
    await db_session.commit()
    catch_up = AsyncMock(return_value={"task_id": None})
    monkeypatch.setattr(history_schedule, "AsyncSessionLocal", session)
    monkeypatch.setattr(history_schedule, "hold_compute_lock", AsyncMock())
    monkeypatch.setattr(admin, "catch_up_history", catch_up)

    await history_schedule.admit_daily_scan(test_user.id)
    await history_schedule.admit_daily_scan(test_user.id)

    catch_up.assert_awaited_once()
    marker = await db_session.get(models.SystemSetting, history_schedule.DAILY_SCAN)
    assert marker.value["task_id"] is None


@pytest.mark.asyncio
async def test_cloud_catch_up_admits_entire_catalog_as_one_gap_fill(monkeypatch):
    from datetime import datetime, timedelta, timezone

    from api import cloud_history_pipeline
    from api.routes import admin
    from infra import history_incremental, history_pipeline

    yesterday = datetime.now(timezone.utc).date() - timedelta(days=1)
    symbols = [f"TEST{i}USDT" for i in range(35)]
    inventory = {
        "symbols": [
            {
                "symbol": symbol,
                "klines_1m": {"end_date": str(yesterday - timedelta(days=7))},
            }
            for symbol in symbols
        ]
    }
    missing = [f"binance/futures/{symbols[0]}/kline_1m/{yesterday}.parquet"]

    def plan_for_window(params, end, *, first):
        assert first == yesterday - timedelta(days=6)
        assert end == yesterday
        assert params["symbols"] == symbols
        return {**params, "missing_partitions": missing}

    reserve = AsyncMock(return_value="catch-up-task")
    monkeypatch.setattr(admin, "_uses_cloud_pipeline", lambda: True)
    monkeypatch.setattr(
        admin, "get_data_pipeline_storage_info", AsyncMock(return_value=inventory)
    )
    monkeypatch.setattr(history_pipeline, "staging_bucket", lambda: "test-candidates")
    monkeypatch.setattr(history_incremental, "plan_incremental", plan_for_window)
    monkeypatch.setattr(cloud_history_pipeline, "queue_history_candidate", reserve)
    db = AsyncMock()

    result = await admin.catch_up_data_pipeline(
        admin.CatchUpRequest(), AsyncMock(), db, SimpleNamespace(id=1)
    )

    assert result["task_id"] == "catch-up-task"
    reserve.assert_awaited_once()
    assert reserve.await_args.args[2]["missing_partitions"] == missing
    assert reserve.await_args.kwargs == {"operator": True}
    db.commit.assert_awaited_once()


def test_enrichment_reads_previous_month_and_preserves_unprocessed_raw_trades(tmp_path):
    day = date(2026, 5, 1)
    symbol = "TESTUSDT"
    candle_path = pipeline.get_target_path(symbol, "klines", "1m", base_path=tmp_path)
    prior_path = pipeline.get_target_path(
        symbol, "aggTrades", partition_date=date(2026, 4, 30), base_path=tmp_path
    )
    current_path = pipeline.get_target_path(
        symbol, "aggTrades", partition_date=day, base_path=tmp_path
    )

    def utc_index(times):
        return pd.DatetimeIndex(times, tz="UTC", name="timestamp")

    def save_trades(path, times):
        pd.DataFrame(
            {"price": 10.0, "quantity": 1.0, "is_buyer_maker": False},
            index=utc_index(times),
        ).to_parquet(path)

    candles = pd.DataFrame(
        {"open": 10.0, "high": 11.0, "low": 9.0, "close": 10.0, "volume": 1.0},
        index=utc_index(["2026-05-01 00:00", "2026-05-01 00:01"]),
    )
    candles.to_parquet(candle_path)
    save_trades(prior_path, ["2026-04-30 23:59:58"])
    save_trades(current_path, ["2026-05-01 00:00:10", "2026-05-02 00:00:15"])

    pipeline.run_enrichment_for_1m(symbol, day, day, base_path=tmp_path)
    enriched = pd.read_parquet(candle_path)
    assert enriched[pipeline.ENRICHMENT_MARKER_COLUMN].tolist() == [1.0, 1.0]

    pipeline.delete_aggtrades_for_range(symbol, day, day, base_path=tmp_path)
    assert prior_path.is_file()
    assert pd.read_parquet(current_path).index.equals(
        utc_index(["2026-05-02 00:00:15"])
    )


@pytest.mark.parametrize("retain_processed_raw_trades", [False, True])
def test_incremental_candidate_excludes_warmup_only_raw_trades(
    monkeypatch, retain_processed_raw_trades
):
    from infra.history_pipeline import stage_history

    def download(*, symbols, data_types, start_date_obj, base_path, **_kwargs):
        symbol = symbols[0]
        index = pd.DatetimeIndex([str(start_date_obj)], tz="UTC", name="timestamp")
        if data_types == ["aggTrades"] or retain_processed_raw_trades:
            trades = pipeline.get_target_path(
                symbol, "aggTrades", partition_date=start_date_obj, base_path=base_path
            )
            frame = pd.DataFrame({"price": [1.0]}, index=index)
            if trades.exists():
                frame = pd.concat([pd.read_parquet(trades), frame])
            frame.to_parquet(trades)
        if "klines" in data_types:
            for kind in ("klines", "klines_1s"):
                path = pipeline.get_target_path(
                    symbol,
                    kind,
                    "1m",
                    partition_date=start_date_obj,
                    base_path=base_path,
                )
                pd.DataFrame({"close": [1.0]}, index=index).to_parquet(path)

    uploads = []
    store = SimpleNamespace(
        scheme="s3", upload=lambda _bucket, key, _file: uploads.append(key)
    )
    monkeypatch.setenv("CLOUD_HISTORY_PIPELINE_BUCKET", "test-candidates")
    monkeypatch.setattr(pipeline, "run_pipeline", download)
    params = {
        "symbols": ["BTCUSDT"],
        "data_types": ["klines", "aggTrades"],
        "timeframes": ["1m"],
        "start_date": "2026-12-08",
        "end_date": "2026-12-09",
        "delete_aggtrades": True,
        "missing_partitions": [
            f"binance/futures/BTCUSDT/{collection}/2026-12-09.parquet"
            for collection in ("kline_1m", "klines_1s")
        ],
    }
    if retain_processed_raw_trades:
        with pytest.raises(ValueError, match="Raw trades retained"):
            stage_history("test", params, lambda *_: None, store=store)
        assert not uploads
    else:
        result = stage_history("test", params, lambda *_: None, store=store)
        assert result["objects"] == 2
        assert not any("aggTrade" in key or "2026-12-08" in key for key in uploads)
