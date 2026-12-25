from decimal import Decimal
import unittest

from bot_module.exchanges.native.catalog import (
    Catalog,
    NativeVenueError,
    decimal,
    network_for,
    parse_decibel_catalog,
    parse_risex_catalog,
)


class NativePerpCatalogTests(unittest.TestCase):
    def test_networks_are_disjoint_and_testnet_tag_is_authoritative(self):
        for venue in ("risex", "decibel"):
            main = network_for(venue)
            test = network_for(venue + "_testnet")
            self.assertNotEqual(main.chain_id, test.chain_id)
            self.assertNotEqual(main.rest_url, test.rest_url)
            self.assertNotEqual(main.websocket_url, test.websocket_url)
            with self.assertRaises(NativeVenueError):
                network_for(venue + "_testnet", sandbox=False)

    def test_decibel_spot_excluded_usdc_retained(self):
        fixture = {
            "market_addr": "0x0123",
            "market_name": "XRP/USD",
            "sz_decimals": 3,
            "px_decimals": 6,
            "lot_size": 10,
            "tick_size": 1000,
            "min_size": 20,
            "mode": "Open",
            "category": "crypto",
        }
        cat = parse_decibel_catalog(
            [{**fixture, "asset_type": "spot"}, {**fixture, "asset_type": "perp"}]
        )
        self.assertEqual(len(cat.by_symbol), 1)
        m = cat.resolve("XRPUSDT")
        self.assertEqual(m.tick, Decimal("0.001"))
        self.assertEqual(m.lot, Decimal("0.01"))
        self.assertEqual(m.pair, "XRP/USDC:USDC")
        self.assertEqual(m.exchange_info()["quoteAsset"], "USDC")
        self.assertEqual(m.price_ticks("1.2345", buy=True), 1234)
        self.assertEqual(m.price_ticks("1.2345", buy=False), 1235)
        with self.assertRaises(NativeVenueError):
            m.size_lots("0.019")
        self.assertEqual(m.size_lots("0.0299"), 2)
        with self.assertRaises(NativeVenueError):
            cat.resolve("BTCUSDT")

    def test_risex_dynamic_market_id_and_duplicate_rejection(self):
        row = {
            "market_id": "74",
            "market_status": "Open",
            "config": {
                "name": "XAU/USDC",
                "step_price": "0.2",
                "step_size": "0.001",
                "min_order_size": "0.002",
            },
        }
        cat = parse_risex_catalog({"data": {"markets": [row], "spot_markets": []}})
        m = cat.resolve("XAU/USDC:USDC")
        self.assertEqual(m.native_id, "74")
        self.assertTrue(m.active)
        with self.assertRaises(NativeVenueError):
            Catalog([m, m])
        self.assertFalse(
            parse_risex_catalog({"markets": [{**row, "market_status": "Halted"}]})
            .resolve("XAUUSDT")
            .active
        )

    def test_invalid_numeric_values_never_emitted(self):
        for value in ("NaN", "Infinity", None, False):
            with self.assertRaises(NativeVenueError):
                decimal(value)
