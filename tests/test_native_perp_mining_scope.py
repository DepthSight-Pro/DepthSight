from dataclasses import dataclass
from decimal import Decimal
from unittest import TestCase

import pytest

from bot_module.exchanges.native.mining_scope import (
    constrain_native_epoch_reports,
    native_mainnet_mining_venue,
    native_paid_totals,
)


@dataclass
class Report:
    id: str
    exchange_id: str
    estimated_rebate_usdt: float
    market_type: str = "futures"
    trade_mode: str = "LIVE"
    verification_status: str = "VERIFIED"
    is_verified: bool = True
    is_mining_eligible: bool = True


class NativeEpochProofOnlyTests(TestCase):
    def test_native_unproved_and_testnet_excluded_even_when_estimate_exists(self):
        cex, native, testnet = (
            Report("1", "okx", 0.12),
            Report("2", "risex", 9),
            Report("3", "decibel_testnet", 9),
        )
        reports = [cex, native, testnet]
        self.assertEqual(
            constrain_native_epoch_reports(
                reports,
                {("2", "risex"): Decimal("1.2")},
                enabled=False,
                enabled_exchanges=["risex"],
            ),
            [cex],
        )
        self.assertEqual(
            constrain_native_epoch_reports(
                reports, {}, enabled=True, enabled_exchanges=["risex"]
            ),
            [cex],
        )
        self.assertEqual(
            constrain_native_epoch_reports(
                reports,
                {("2", "risex"): Decimal("0.0013"), ("3", "decibel"): Decimal("2")},
                enabled=True,
                enabled_exchanges=["risex", "decibel"],
            ),
            [cex, native],
        )
        self.assertEqual(native.estimated_rebate_usdt, 0.0013)
        self.assertEqual(cex.estimated_rebate_usdt, 0.12)

    def test_explicit_live_perp_and_same_venue_required(self):
        for venue, market, mode, listed in (
            ("risex", "futures", "LIVE", []),
            ("risex", "futures", "LIVE", ["risex_testnet", "risex_futures"]),
            ("decibel_testnet", "futures", "LIVE", ["decibel"]),
            ("decibel_spot", "futures", "LIVE", ["decibel"]),
            ("decibel", "spot", "LIVE", ["decibel"]),
            ("decibel", "futures", "PAPER", ["decibel"]),
            ("decibel", "futures", None, ["decibel"]),
        ):
            with self.subTest(venue=venue, market=market, mode=mode, listed=listed):
                self.assertIsNone(
                    native_mainnet_mining_venue(venue, market, mode, listed)
                )
        self.assertEqual(
            native_mainnet_mining_venue("decibel", "perp", "LIVE", ["decibel"]),
            "decibel",
        )

        native = Report("r", "decibel", 200)
        for receipts in (
            {("r", "risex"): Decimal(6)},
            {("r", "decibel"): Decimal("NaN")},
        ):
            self.assertEqual(
                constrain_native_epoch_reports(
                    [native], receipts, enabled=True, enabled_exchanges=["decibel"]
                ),
                [],
            )
        native.verification_status = "PENDING"
        self.assertEqual(
            constrain_native_epoch_reports(
                [native],
                {("r", "decibel"): Decimal("1")},
                enabled=True,
                enabled_exchanges=["decibel"],
            ),
            [],
        )

    def test_cutting_off_one_native_venue_does_not_change_legacy_weight(self):
        legacy = Report("cex", "weex", 2)
        a = Report("a", "decibel", 9)
        b = Report("b", "risex", 9)
        rows = constrain_native_epoch_reports(
            [legacy, a, b],
            {("a", "decibel"): Decimal("0.5"), ("b", "risex"): Decimal("0.8")},
            enabled=True,
            enabled_exchanges=["decibel"],
        )
        self.assertEqual(rows, [legacy, a])
        self.assertEqual(
            (legacy.estimated_rebate_usdt, a.estimated_rebate_usdt), (2, 0.5)
        )


class LegacyPendingGateTests(TestCase):
    def test_native_pending_aliases_do_not_block_existing_epochs(self):
        import sqlalchemy as sa
        from bot_module.exchanges.native.mining_scope import legacy_epoch_pending_filter

        metadata = sa.MetaData()
        tbl = sa.Table("fixture", metadata, sa.Column("exchange_id", sa.String))
        engine = sa.create_engine("sqlite:///:memory:")
        legacy = ["weex", "bybit", None, "risexother", "binarytest", "decibelish"]
        native = [
            "risex",
            "RiSeX_testnet",
            " Decibel ",
            "decibel_testnet",
            "decibel_futures",
        ]
        with engine.begin() as db:
            metadata.create_all(db)
            db.execute(sa.insert(tbl), [{"exchange_id": x} for x in legacy + native])
            found = (
                db.execute(
                    sa.select(tbl.c.exchange_id).where(
                        legacy_epoch_pending_filter(tbl.c.exchange_id)
                    )
                )
                .scalars()
                .all()
            )
        self.assertCountEqual(found, legacy)


@pytest.mark.asyncio
async def test_native_receipt_query_preserves_venue_and_excludes_testnet_and_zero():
    import sqlalchemy as sa
    from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
    from types import SimpleNamespace

    md = sa.MetaData()
    t = sa.Table(
        "receipts",
        md,
        sa.Column("report_id", sa.String),
        sa.Column("venue", sa.String),
        sa.Column("network", sa.String),
        sa.Column("amount_usdc", sa.Numeric(12, 6)),
        sa.Column("amount_usdt_equiv", sa.Numeric(12, 6)),
    )
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as db:
            await db.run_sync(md.create_all)
            for a, venue, network, usd in (
                ("a", "decibel", "mainnet", Decimal("0.12")),
                ("a", "decibel", "mainnet", Decimal("0.03")),
                ("a", "risex", "mainnet", Decimal("0.88")),
                ("a", "decibel", "testnet", Decimal("0.90")),
                ("a", "decibel", "mainnet", 0),
                ("b", "risex", "mainnet", Decimal("0.91")),
            ):
                await db.execute(
                    t.insert().values(
                        report_id=a,
                        venue=venue,
                        network=network,
                        amount_usdc=usd,
                        amount_usdt_equiv=usd,
                    )
                )
        async with AsyncSession(engine) as session:
            assert await native_paid_totals(
                session, SimpleNamespace(**{c.key: c for c in t.c}), ["a"]
            ) == {("a", "decibel"): Decimal("0.15"), ("a", "risex"): Decimal("0.88")}
    finally:
        await engine.dispose()
