import json
from datetime import datetime, timezone
from io import BytesIO
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlsplit

import pandas as pd
import pytest

from bot_module.backtest_trade_output import emit_vector_trades, insert_backtest_trade
from bot_module.cloud_history import CandleArchive
from infra.job_worker_client import JobWorkerClient


@pytest.mark.asyncio
async def test_precision_trade_output_keeps_partial_fills_and_l2_without_database():
    from bot_module.datatypes import SignalDirection
    from bot_module.depthsight_backtester import DepthSightBacktester

    bt = DepthSightBacktester.__new__(DepthSightBacktester)
    bt.run_id = "test-run"
    bt.db_session = None
    bt.trade_output = AsyncMock()
    when = datetime(2024, 1, 1, tzinfo=timezone.utc)
    fills = [
        {"timestamp": when, "price": price, "quantity": qty, "type": kind}
        for price, qty, kind in [
            (100, 2, "ENTRY"),
            (101, 1, "TP_PARTIAL"),
            (102, 1, "EXIT"),
        ]
    ]
    position = dict(
        client_order_id="fixture",
        entry_time=when,
        entry_price=100,
        initial_quantity=2,
        pnl=3,
        commission=0.2,
        direction=SignalDirection.LONG,
        executions=fills,
        signal_details={
            "ideal_entry_price_l2": 99,
            "decision_trace": {"rule": "fixture"},
        },
    )
    await bt._close_position(position, 102, "TP", when, l2_exit_slippage_usd=0.25)
    trade, recorded_fills = bt.trade_output.await_args.args
    assert recorded_fills == fills
    assert trade["decision_trace_json"] == {"rule": "fixture"}
    assert trade["l2_ideal_entry_price"] == 99
    assert trade["l2_exit_slippage_usd"] == 0.25
    await bt._close_position(position, 102, "END_OF_DATA", when)
    assert bt.trade_output.await_count == 1
    bt.trade_output.side_effect = OSError("output unavailable")
    with pytest.raises(OSError, match="output unavailable"):
        await bt._close_position(position, 102, "TP", when)


@pytest.mark.asyncio
async def test_turbo_trade_output_keeps_normalized_trade_and_fills_separate():
    output = AsyncMock()
    fills = [{"type": "ENTRY"}, {"type": "TP_PARTIAL"}]
    normalized = {"client_order_id": "vector-0", "pnl": 3.0, "executions": fills}
    await emit_vector_trades(output, [normalized])
    output.assert_awaited_once_with(
        {
            "client_order_id": "vector-0",
            "pnl": 3.0,
            "l2_entry_slippage_usd": 0.0,
            "l2_exit_slippage_usd": 0.0,
        },
        fills,
    )
    assert normalized["executions"] == fills


@pytest.mark.asyncio
async def test_local_writer_links_fills_and_leaves_commit_to_caller():
    from api import models

    session = AsyncMock()
    session.add = Mock()
    trade = {"client_order_id": "vector-fixture"}
    when = datetime(2024, 1, 1, tzinfo=timezone.utc)
    fills = [{"timestamp": when, "price": 101, "quantity": 1, "type": "TP_PARTIAL"}]

    async def assign_id():
        session.add.call_args.args[0].id = "test-trade-id"

    session.flush.side_effect = assign_id
    stored = await insert_backtest_trade(session, "test-run-id", trade, fills)
    (first,), (second,) = [call.args for call in session.add.call_args_list]
    assert isinstance(first, models.BacktestTrade) and first is stored
    assert first.backtest_run_id == "test-run-id"
    assert isinstance(second, models.BacktestTradeExecution)
    assert (second.trade_id, second.type, second.quantity) == (
        stored.id,
        "TP_PARTIAL",
        1,
    )
    session.flush.assert_awaited_once()
    session.commit.assert_not_awaited()


def test_job_history_only_requests_logical_partitions_and_keeps_token_at_hub(tmp_path):
    source = pd.DataFrame(
        {"close": [100.0]}, index=pd.to_datetime(["2024-01-01"], utc=True)
    )
    parquet = source.to_parquet()
    client = JobWorkerClient(
        "https://hub.invalid", "history-worker", "job-a", "ref-a", "test-token"
    )
    key = "binance/futures/BTCUSDT/kline_1m/2024-01-01.parquet"
    signed_read = "https://object.invalid/partition?fixture=read"
    signed_write = "https://object.invalid/output?fixture=write"

    def respond(request, timeout):
        origin = urlsplit(request.full_url)
        if origin.hostname == "hub.invalid":
            payload = json.loads(request.data)
            assert request.get_header("Authorization") == "Bearer test-token"
            assert payload["ref"] == "ref-a"
            assert origin.path.startswith("/api/internal/v1/history-worker/job-a/")
            if origin.path.endswith("/read"):
                assert payload == {"ref": "ref-a", "key": key}
                return BytesIO(json.dumps({"url": signed_read}).encode())
            assert origin.path.endswith("/write")
            assert payload == {"ref": "ref-a", "key": "candidate.json", "size": 2}
            return BytesIO(json.dumps({"url": signed_write}).encode())

        assert request.get_header("Authorization") is None
        if request.full_url == signed_read:
            reply = BytesIO(parquet)
            reply.headers = {"Content-Length": str(len(parquet))}
            return reply
        assert request.full_url == signed_write and request.get_method() == "PUT"
        assert request.get_header("If-none-match") == "*"
        assert request.data.read() == b"{}"
        return BytesIO()

    client.opener = Mock()
    client.opener.open.side_effect = respond
    archive = CandleArchive.for_job(client, tmp_path, len(parquet))
    start = end = source.index[0]
    for _ in range(2):
        frame = archive.read_days(
            "binance", "futures", "BTCUSDT", "kline_1m", start, end
        )
        pd.testing.assert_frame_equal(source, frame)
    assert client.opener.open.call_count == 2

    output = tmp_path / "candidate.json"
    output.write_bytes(b"{}")
    client.write_object("candidate.json", output)
    assert client.opener.open.call_count == 4
    client.call("write", key="candidate.json", size=2, ref="other-attempt")
