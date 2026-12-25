# ruff: noqa: E402 -- optional dependency checks precede provider imports.
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot_module.exchanges.native.catalog import (
    NativeVenueError,
    aptos_address,
    parse_decibel_catalog,
)
from tests.optional_dependencies import require_optional_package

require_optional_package("hub_private", allow_module_level=True)

from hub_private import decibel_mining
from hub_private.native_fee_ledger import FxAttestation

try:
    from tests.test_native_perp_decibel_fee_evidence import VerifiedDecibelFeeTests
except ModuleNotFoundError as exc:
    if exc.name != "tests.test_native_perp_decibel_fee_evidence":
        raise
    from hub_private.tests.test_native_perp_decibel_fee_evidence import (
        VerifiedDecibelFeeTests,
    )

pytestmark = pytest.mark.asyncio


def fixture():
    known = VerifiedDecibelFeeTests()
    known.setUp()
    tx = deepcopy(known.tx)
    tx["events"][1]["data"].update(
        price="2500000000",
        client_order_id={"vec": ["entry"]},
        # Aptos Mainnet v8644370086 emitted this u128 fill identifier.
        fill_id="129571301971948847928982270115841",
    )
    row = {
        "account": "0xab",
        "market": "0xda",
        "asset_type": "perp",
        "action": "OpenLong",
        "source": "OrderFill",
        "client_order_id": "entry",
        "trade_id": tx["events"][1]["data"]["fill_id"],
        "order_id": "10",
        "size": "0.15",
        "price": "2500",
        "transaction_version": 581,
        "transaction_unix_ms": 64000,
    }
    order = {
        "parent": "0xab",
        "market": "0xda",
        "is_tpsl": False,
        "order_id": "10",
        "client_order_id": "entry",
    }
    return known, tx, row, order


@pytest.mark.parametrize(
    "bad",
    [
        None,
        "batched",
        "fill-id-overflow",
        "wrong-fill-id",
        "other-market",
        "wrong-order",
        "other-account",
        "price",
        "fee",
        "no-history",
    ],
)
async def test_fee_requires_matching_native_order_and_finalized_aptos_credit(
    monkeypatch, bad
):
    known, tx, row, order = fixture()
    history = deepcopy(known.hist)
    if bad == "fill-id-overflow":
        tx["events"][1]["data"]["fill_id"] = row["trade_id"] = str(2**128)
    elif bad == "wrong-fill-id":
        row["trade_id"] = str(int(row["trade_id"]) + 1)
    elif bad == "other-market":
        row["market"] = "0xff"
    elif bad == "wrong-order":
        tx["events"][1]["data"]["order_id"]["vec"][0]["order_id"] = "99"
    elif bad == "other-account":
        row["account"] = "0xdd"
    elif bad == "price":
        row["price"] = "2501"
    elif bad == "fee":
        tx["events"][0]["data"]["delta"] = "-3125"
    elif bad == "no-history":
        history = []
    page = {"items": [row, deepcopy(row)] if bad == "batched" else [row]}
    rpc = AsyncMock(return_value=tx)
    monkeypatch.setattr(decibel_mining, "_get_json", rpc)
    reader = decibel_mining.DecibelMiningReader(None, "0xc1", "0xba", "fixture")
    reader.chain_id = 1
    reader.public = SimpleNamespace(get=AsyncMock(return_value=page))
    reader.get_builder_history = AsyncMock(return_value=history)
    reader.fx_at = AsyncMock(
        return_value=FxAttestation(Decimal("1.001"), "fixture-source")
    )
    accounts = SimpleNamespace(
        account=aptos_address("0xab"),
        raw_decibel_order_lookup=AsyncMock(return_value=order),
    )
    if bad:
        with pytest.raises(NativeVenueError):
            await reader.fill(
                accounts, known.market, "entry", "OpenLong", Decimal("0.15")
            )
    else:
        result = await reader.fill(
            accounts, known.market, "entry", "OpenLong", Decimal("0.15")
        )
        assert result.fee.amount == Decimal("0.003125") and result.price == Decimal(
            2500
        )
        assert result.fx.provenance == "fixture-source"
        rpc.assert_awaited_once()
        args = reader.public.get.await_args.args
        assert args[0] == "/api/v1/trade_history"
        assert args[1]["order_id"] == "10" and args[1]["asset_type"] == "perp"


async def test_verified_decibel_trade_attaches_receipt_atomically_before_eligibility(
    monkeypatch,
):
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from api import models
    from api.native_mining import NativeWorkerReportScope

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    known, tx, _, _ = fixture()
    basis = known.prove(tx=tx, expected_fill_id=tx["events"][1]["data"]["fill_id"])
    entry = decibel_mining.VerifiedFill(
        basis,
        Decimal("2500"),
        Decimal("0.15"),
        64000,
        FxAttestation(Decimal("1.001"), "official-price-fixture"),
    )
    exit = decibel_mining.VerifiedFill(
        None, Decimal("2502"), Decimal("0.15"), 126000, entry.fx
    )
    market = SimpleNamespace(
        eligible_exchanges=["decibel"],
        min_trade_duration_sec=60,
        min_price_movement_percent=0,
        quality_gate_operator="AND",
    )
    ref = "native-perp:" + "4" * 64
    try:
        async with engine.begin() as sql:
            tables = [
                models.Trade.__table__,
                models.HubTelemetryReport.__table__,
                models.NativePerpFeeReceipt.__table__,
            ]
            await sql.run_sync(
                lambda conn: models.Base.metadata.create_all(conn, tables=tables)
            )
        async with AsyncSession(engine, expire_on_commit=False) as db:
            await db.execute(
                models.Trade.__table__.insert().values(
                    id=1,
                    user_id=2,
                    api_key_id=3,
                    trade_uuid="exit",
                    position_entry_id="entry",
                    symbol="ETHUSDT",
                    direction="LONG",
                    trade_mode="LIVE",
                    quantity=0.15,
                    is_final_exit=True,
                    timestamp_close=datetime.fromtimestamp(126, timezone.utc),
                )
            )
            report = models.HubTelemetryReport(
                symbol="ETHUSDT",
                direction="LONG",
                exchange_id="decibel",
                trade_mode="LIVE",
                market_type="futures",
                broker_trade_id=ref,
                entry_broker_trade_ids=["entry"],
                node_uuid="node",
                entry_price=1,
                exit_price=1000,
                estimated_rebate_usdt=10_000,
                verification_status="PENDING",
                is_verified=False,
                is_mining_eligible=False,
            )
            db.add(report)
            await db.commit()
            scope = NativeWorkerReportScope(ref, "trader", "owner", "builder", 1)
            monkeypatch.setattr(
                decibel_mining,
                "native_worker_report_scope",
                AsyncMock(return_value=scope),
            )
            reader = SimpleNamespace(
                round_trip=AsyncMock(
                    return_value=decibel_mining.VerifiedRoundTrip(entry, exit)
                )
            )
            now = datetime.fromtimestamp(130, timezone.utc)
            assert await decibel_mining._prove_report(db, report, market, reader, now)
            await db.commit()

            saved = await db.get(models.NativePerpFeeReceipt, basis.scoped_payment_id)
            assert saved.report_id == report.id
            assert saved.amount_usdt_equiv == Decimal("0.003128125000000000")
            assert report.is_mining_eligible and report.is_verified
            assert report.estimated_rebate_usdt == float(saved.amount_usdt_equiv)
            assert report.verified_volume_usdt == float(
                Decimal("0.15") * (Decimal(2500) + Decimal(2502)) * entry.fx.rate
            )

            # Same payment under another report must not produce additional
            # weight. Simulate second dispatch after crash/duplicate locator.
            ref2 = "native-perp:" + "5" * 64
            monkeypatch.setattr(
                decibel_mining,
                "native_worker_report_scope",
                AsyncMock(
                    return_value=NativeWorkerReportScope(
                        ref2, "trader", "owner", "builder", 1
                    )
                ),
            )
            other = models.HubTelemetryReport(
                symbol="ETHUSDT",
                direction="LONG",
                exchange_id="decibel",
                trade_mode="LIVE",
                market_type="futures",
                broker_trade_id=ref2,
                entry_broker_trade_ids=["entry"],
                node_uuid="node",
                entry_price=1,
                exit_price=1000,
                estimated_rebate_usdt=0,
                verification_status="PENDING",
                is_verified=False,
                is_mining_eligible=False,
            )
            db.add(other)
            await db.flush()
            with pytest.raises(decibel_mining.DuplicateNativeProof):
                await decibel_mining._prove_report(db, other, market, reader, now)
            await db.refresh(other)
            assert (
                other.verification_status == "PENDING" and not other.is_mining_eligible
            )
            assert not other.estimated_rebate_usdt
            assert (
                await db.get(models.NativePerpFeeReceipt, basis.scoped_payment_id)
            ).report_id == report.id
    finally:
        await engine.dispose()


async def test_public_mainnet_zero_fee_close_is_execution_not_cashflow(monkeypatch):
    """Independent committed Aptos Mainnet trade; index inputs are replay locators."""
    record = json.loads(
        (
            Path(__file__).parent / "fixtures/decibel/mainnet_no_builder_close.json"
        ).read_text()
    )
    events = record.pop("events")
    record["events"] = [{} for _ in range(max(i for i, _ in events) + 1)]
    for i, event in events:
        record["events"][i] = event
    row = events[0][1]["data"]
    mid, owner = row["market"]["inner"], row["account"]
    order_id = row["order_id"]["vec"][0]["order_id"]
    market = parse_decibel_catalog(
        [
            {
                "market_addr": mid,
                "market_name": "AMZN/USD",
                "asset_type": "perp",
                "mode": "Open",
                "px_decimals": 6,
                "sz_decimals": 7,
                "tick_size": 10000,
                "lot_size": 10000,
                "min_size": 100000,
            }
        ]
    ).resolve("AMZNUSDT")
    order = {"parent": owner, "market": mid, "order_id": order_id, "is_tpsl": False}
    index = {
        "account": owner,
        "market": mid,
        "asset_type": "perp",
        "action": "CloseLong",
        "source": "OrderFill",
        "order_id": order_id,
        "trade_id": row["fill_id"],
        "size": "0.01",
        "price": "274.23",
        "transaction_version": record["version"],
        "transaction_unix_ms": int(record["timestamp"]) // 1000,
    }
    monkeypatch.setattr(decibel_mining, "_get_json", AsyncMock(return_value=record))
    reader = decibel_mining.DecibelMiningReader(None, "0xc1", "0xba", "fixture")
    reader.chain_id = 1
    reader.public = SimpleNamespace(get=AsyncMock(return_value={"items": [index]}))
    reader.get_builder_history = AsyncMock()
    reader.fx_at = AsyncMock(
        return_value=FxAttestation(Decimal("0.999"), "fixture-price")
    )
    accounts = SimpleNamespace(
        account=owner, raw_decibel_order_lookup=AsyncMock(return_value=order)
    )
    got = await reader.fill(accounts, market, order_id, "CloseLong", Decimal("0.01"))
    assert got.quantity == Decimal("0.01") and got.price == Decimal("274.23")
    assert got.fee is None and got.fee_receipts == ()
    reader.get_builder_history.assert_not_awaited()
