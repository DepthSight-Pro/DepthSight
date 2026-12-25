import unittest

from bot_module.exchanges.native.catalog import NativeVenueError, parse_risex_catalog


def market(mid, name, unlocked):
    return {
        "market_id": str(mid),
        "active": True,
        "config": {
            "name": name,
            "unlocked": unlocked,
            "step_size": "0.000001",
            "step_price": "0.1",
            "min_order_size": "0.0001",
        },
    }


class RiseRetiredCatalogTest(unittest.TestCase):
    def test_mixed_live_and_halted_rows_use_only_one_tradeable_alias(self):
        c = parse_risex_catalog(
            {
                "markets": [
                    market(1, "BTC/USDC", True),
                    market(5, "DOGE/USDC [deprecated-1779950366]", False),
                    market(10, "AAVE/USDC", False),
                    market(32, "AAVE/USDC", False),
                    market(33, "AAVE/USDC", False),
                    market(34, "AAVE/USDC", True),
                    market(23, "LIT/USD", False),
                ]
            }
        )
        self.assertEqual(c.resolve("BTC/USDC:USDC").native_id, "1")
        self.assertEqual(c.resolve("AAVEUSDT").native_id, "34")
        self.assertFalse(c.by_native_id["5"].active or c.by_native_id["32"].active)
        self.assertNotIn("23", c.by_native_id)

    def test_active_wrong_quote_or_duplicate_contract_cannot_be_hidden(self):
        for rows in (
            (market(1, "BTC/USDC", True), market(2, "BTC/USDC", True)),
            (market(1, "BTC/USDC", True), market(23, "LIT/USD", True)),
            (market(1, "BTC/USDC", True), market(1, "LIT/USD", False)),
        ):
            with self.subTest(rows=rows), self.assertRaises(NativeVenueError):
                parse_risex_catalog({"markets": list(rows)})

    def test_two_halted_rows_are_never_silently_chosen_by_symbol(self):
        c = parse_risex_catalog(
            {
                "markets": [
                    market(31, "AAVE/USDC", False),
                    market(32, "AAVE/USDC", False),
                ]
            }
        )
        with self.assertRaises(NativeVenueError):
            c.resolve("AAVEUSDT")
        self.assertEqual(set(c.by_native_id), {"31", "32"})

    def test_mainnet_inactive_unlocked_legacy_ids_are_halted(self):
        # Real mainnet row 13 retained the old DOGE name while reporting
        # active=false, unlocked=true; row 14 was the sole active contract.
        c = parse_risex_catalog(
            {
                "data": {
                    "markets": [
                        {
                            **market(13, "DOGE/USDC [deprecated-1779958099]", True),
                            "active": False,
                        },
                        market(14, "DOGE/USDC", True),
                        {**market(65, "PEARL/USDC", True), "active": False},
                    ]
                }
            }
        )
        self.assertEqual(c.resolve("DOGEUSDT").native_id, "14")
        self.assertEqual(c.by_native_id["13"].mode, "HALTED")
        self.assertFalse(c.resolve("PEARLUSDT").active)
        # An active deprecated name is still an invalid catalog, not a
        # reason to hide an ambiguous live contract.
        with self.assertRaises(NativeVenueError):
            parse_risex_catalog(
                {
                    "markets": [
                        market(13, "DOGE/USDC [deprecated-1779958099]", True),
                        market(14, "DOGE/USDC", True),
                    ]
                }
            )
