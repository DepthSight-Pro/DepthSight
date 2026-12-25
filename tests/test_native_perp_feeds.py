from decimal import Decimal
import unittest

from bot_module.exchanges.native.catalog import Market, NativeVenueError
from bot_module.exchanges.native.feeds import (
    Book,
    CandleSequence,
    Seen,
    risex_mark,
    risex_trade,
)


class NativePerpFeedTests(unittest.TestCase):
    def setUp(self):
        self.market = Market(
            "7",
            "ETH/USDC",
            "ETH",
            Decimal("0.1"),
            Decimal("0.01"),
            Decimal("0.01"),
            "OPEN",
            "crypto",
        )

    def test_rise_book_requires_snapshot_removes_empty_price_level(self):
        book = Book(self.market)
        row = {
            "channel": "orderbook",
            "type": "update",
            "market_id": "7",
            "worker_timestamp": "1760000000000000000",
            "data": {"bids": [{"price": "2200.1", "quantity": "1.6"}], "asks": []},
            "block_number": 800,
            "log_index": 2,
        }
        self.assertIsNone(book.risex(row))
        self.assertEqual(
            book.risex({**row, "type": "snapshot"})["b"], [["2200.1", "1.6"]]
        )
        deleted = {
            **row,
            "log_index": 3,
            "data": {"bids": [{"price": "2200.1", "quantity": "0"}], "asks": []},
        }
        self.assertEqual(book.risex(deleted)["b"], [])
        with self.assertRaises(NativeVenueError):
            book.risex(row)

    def test_rise_mark_and_trade_wire_units_never_mixed(self):
        mark = risex_mark(
            self.market,
            {
                "channel": "oracle",
                "type": "update",
                "data": {
                    "timestamp": 1760000000,
                    "prices": {"7": {"mark_price": "2200100000000000000000"}},
                },
            },
        )
        self.assertEqual(Decimal(mark["price"]), Decimal("2200.1"))
        frame = {
            "channel": "trades",
            "type": "update",
            "market_id": "7",
            "tx_hash": "test",
            "worker_timestamp": "1760000000000000000",
            "log_index": 4,
            "data": {
                "id": "maker-taker",
                "maker_side": 0,
                "price": "2200.1",
                "size": "1.6",
            },
        }
        seen = Seen()
        trade = risex_trade(self.market, frame, seen)
        self.assertEqual(trade["p"], "2200.1")
        self.assertTrue(trade["m"])
        self.assertEqual(trade["T"], mark["timestamp"])
        self.assertIsNone(risex_trade(self.market, frame, seen))

    def test_candle_not_closed_until_next_bucket(self):
        stream = CandleSequence(60_000)
        first = [120_000, 1, 3, 1, 2, 0]
        self.assertFalse(stream.update(first)[0]["k"]["x"])
        new = [180_000, 2, 3, 1, 2, 1]
        result = stream.update(new)
        self.assertEqual([ev["k"]["x"] for ev in result], [True, False])
        self.assertEqual(stream.update(first), [])
        with self.assertRaises(NativeVenueError):
            stream.update([240_001, 2, 3, 1, 2, 1])
