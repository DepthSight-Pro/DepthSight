from unittest import TestCase

from bot_module.exchanges.native.catalog import network_for, parse_risex_catalog
from bot_module.exchanges.native.order_events import OrderFeed


class NativeOrderEventsTests(TestCase):
    def test_rise_order_stream_filters_accounts_and_reordered_updates(self):
        net = network_for("risex_testnet")
        arn = "0x" + "12" * 20
        cat = parse_risex_catalog(
            {
                "markets": [
                    {
                        "market_id": "45",
                        "active": True,
                        "config": {
                            "name": "XRP/USDC",
                            "step_price": "0.01",
                            "step_size": "0.01",
                            "min_order_size": "0.01",
                            "unlocked": True,
                        },
                    }
                ]
            }
        )
        feed = OrderFeed(arn, net, cat)
        row = {
            "market_id": "45",
            "sender": arn,
            "id": "0x" + "31" * 24,
            "client_order_id": "33",
            "size": "1",
            "filled_size": "0.3",
            "side": "BUY",
            "type": "LIMIT",
            "status": "ORDER_STATUS_OPEN",
            "price": "2.1",
            "avg_price": "2.1",
            "created_at": "1760000000000000000",
            "block_number": "49",
            "log_index": "6",
            "reduce_only": False,
        }
        packet = {"channel": "orders", "type": "snapshot", "data": [row]}
        update = feed.risex(packet)
        self.assertEqual(update[0]["o"]["X"], "PARTIALLY_FILLED")
        self.assertEqual(update[0]["o"]["i"], row["id"])
        self.assertEqual(feed.risex(packet), [])
        parser = feed.risex(
            {**packet, "type": "update", "data": [{**row, "block_number": "48"}]}
        )
        self.assertEqual(parser, [])
        parser = feed.risex(
            {**packet, "type": "update", "data": [{**row, "sender": "0x" + "14" * 20}]}
        )
        self.assertEqual(parser, [])
