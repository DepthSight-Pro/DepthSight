"""RISEx partial ladder fill vs ambiguous on-chain size_steps.

Derived quantities from a real Testnet incident; wallet and order IDs are
synthetic. The original open-book snapshot was not retained, so the
original-sized representation is an explicit regression scenario, not a claim
about a captured wire response. All I/O here uses fixture HTTP responses.
"""

from decimal import Decimal as D, localcontext
from unittest.mock import AsyncMock

import pytest

from bot_module.exchanges.native.accounts import NativeAccounts
from bot_module.exchanges.native.adapter import NativePerpAdapter
from bot_module.exchanges.native.catalog import NativeReadUnavailable, NativeVenueError
from bot_module.exchanges.native.order_evidence import NativeOrderEvidence
from bot_module.exchanges.native.public import NativePublicMarket

MARKET = "BTCUSDT"
OWNER = "0x" + "ac" * 20
ORDER = "0x" + "ab" * 24
BASE_SIZE = D("0.010571")
BASE_PRICE = D("47186.379765395894428152")
SO_SIZE = D("0.013742")
SO_PRICE = D("47092")
LOT = D("0.000001")
FILL_SIZES = [D("0.007922"), D("0.000480"), D("0.000213")]
NOW_NS = 1_798_094_400_000_000_000


class IncidentBoundary:
    def __init__(self, count, exchange="risex_testnet"):
        self.fills = [
            {
                "id": str(i + 1),
                "order_id": ORDER,
                "market_id": "1",
                "size": str(size),
                "price": str(SO_PRICE),
                "side": "BUY",
                "time": str(NOW_NS + (i + 1) * 10**9),
                "fee": "0",
            }
            for i, size in enumerate(FILL_SIZES[:count])
        ]
        self.filled = sum(FILL_SIZES[:count], D(0))
        self.position = BASE_SIZE + self.filled
        with localcontext() as ctx:
            ctx.prec = 60
            self.average = (
                BASE_SIZE * BASE_PRICE + self.filled * SO_PRICE
            ) / self.position
        self.raw_steps = int(SO_SIZE / LOT)
        self.open_reads = 0
        self.order_reads = 0
        self.position_reads = 0
        self.order_override = {}
        self.refreshed_override = {}
        self.open_override = {}
        self.position_drift = False
        self.return_missing_open = False
        self.resting_id_drift = False
        self.order_fill_drift = False
        self.public = NativePublicMarket(exchange)
        self.public.get = AsyncMock(side_effect=self.read)
        self.accounts = NativeAccounts(self.public, account=OWNER, owner_wallet=OWNER)
        self.evidence = NativeOrderEvidence(NativePerpAdapter(self.accounts))

    async def read(self, path, params=None):
        if path == "/v1/markets":
            return {
                "markets": [
                    {
                        "market_id": "1",
                        "active": True,
                        "config": {
                            "name": "BTC/USDC",
                            "step_price": "0.1",
                            "step_size": str(LOT),
                            "min_order_size": "0.00015",
                            "unlocked": True,
                        },
                    }
                ]
            }
        assert params is not None
        if path == "/v1/positions":
            assert params["account"] == OWNER
            self.position_reads += 1
            qty = self.position + (
                LOT if self.position_drift and self.position_reads > 1 else D(0)
            )
            return {
                "positions": [
                    {
                        "account": OWNER,
                        "market_id": "1",
                        "side": "BUY",
                        "size": str(int(qty.scaleb(18))),
                        "avg_entry_price": str(int(self.average.scaleb(18))),
                        "leverage": "2",
                        "isolated_usdc_balance": "0",
                        "unsettled_funding": "0",
                    }
                ],
                "has_next_page": False,
            }
        if path == "/v1/orders/tpsl":
            assert ("account", OWNER) in params
            return {"orders": [], "total": "0"}
        if path == "/v1/orders/open":
            assert params["account"] == OWNER
            self.open_reads += 1
            if self.return_missing_open and self.open_reads > 1:
                return {"orders": [], "total_orders": "0"}
            return {
                "orders": [
                    {
                        "account": OWNER,
                        "market_id": "1",
                        "order_id": ORDER,
                        "resting_order_id": "22"
                        if self.resting_id_drift and self.open_reads > 1
                        else "21",
                        "size_steps": str(self.raw_steps),
                        "price_ticks": "470920",
                        "side": 0,
                        "reduce_only": False,
                        "client_order_id": "123",
                        **self.open_override,
                    }
                ],
                "total_orders": "1",
            }
        if path == "/v1/orders":
            assert params["account"] == OWNER and params["order_ids"] == ORDER
            self.order_reads += 1
            filled = self.filled + (
                LOT if self.order_fill_drift and self.order_reads > 1 else D(0)
            )
            return {
                "orders": [
                    {
                        "sender": OWNER,
                        "market_id": "1",
                        "id": ORDER,
                        "size": str(SO_SIZE),
                        "filled_size": str(filled),
                        "status": "ORDER_STATUS_OPEN",
                        "side": "BUY",
                        "price": str(SO_PRICE),
                        "avg_price": str(SO_PRICE),
                        "client_order_id": "123",
                        "created_at": str(NOW_NS),
                        "type": "LIMIT",
                        "reduce_only": False,
                        **self.order_override,
                        **(self.refreshed_override if self.order_reads > 1 else {}),
                    }
                ],
                "has_next_page": False,
            }
        if path == "/v1/trade-history":
            assert params["account"] == OWNER and params["market_id"] == "1"
            return {"wallet_address": OWNER, "trades": self.fills}
        raise AssertionError(path)


@pytest.mark.asyncio
@pytest.mark.parametrize("count", (1, 2, 3))
@pytest.mark.parametrize("exchange", ("risex_testnet", "risex"))
async def test_original_size_never_substitutes_for_exact_partial_fill(count, exchange):
    venue = IncidentBoundary(count, exchange)
    positions, orders = await venue.evidence.obligations()
    assert positions[MARKET][0] == venue.position
    order = orders[(MARKET, False, ORDER)]
    assert order == (
        "BUY",
        False,
        False,
        "LIMIT",
        SO_SIZE,
        D(0),
        SO_PRICE,
        venue.filled,
    )
    assert (
        venue.open_reads == 2 and venue.order_reads == 2 and venue.position_reads == 2
    )
    assert any(
        call.args[0] == "/v1/trade-history" for call in venue.public.get.await_args_list
    )


@pytest.mark.asyncio
async def test_remaining_size_normal_path_does_not_need_extra_fill_history():
    venue = IncidentBoundary(2)
    venue.raw_steps = int((SO_SIZE - venue.filled) / LOT)
    _, orders = await venue.evidence.obligations()
    assert orders[(MARKET, False, ORDER)][7] == D("0.008402")
    assert venue.open_reads == venue.order_reads == venue.position_reads == 1
    assert not any(
        call.args[0] == "/v1/trade-history" for call in venue.public.get.await_args_list
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mutation",
    (
        "arbitrary_book_mismatch",
        "missing_fill",
        "duplicate_fill",
        "missing_fill_id",
        "wrong_side",
        "wrong_fill_price",
        "drift_position",
        "drift_order",
        "disappeared_order",
        "resting_id_changed",
    ),
)
async def test_unproved_original_or_changed_partial_remains_read_unavailable(mutation):
    venue = IncidentBoundary(2)
    if mutation == "arbitrary_book_mismatch":
        venue.raw_steps -= 1
    if mutation == "missing_fill":
        venue.fills.pop()
    if mutation == "duplicate_fill":
        venue.fills[1]["id"] = venue.fills[0]["id"]
    if mutation == "missing_fill_id":
        venue.fills[0]["id"] = None
    if mutation == "wrong_side":
        venue.fills[1]["side"] = "SELL"
    if mutation == "wrong_fill_price":
        venue.fills[0]["price"] = "47100"
    if mutation == "drift_position":
        venue.position_drift = True
    if mutation == "drift_order":
        venue.order_fill_drift = True
    if mutation == "disappeared_order":
        venue.return_missing_open = True
    if mutation == "resting_id_changed":
        venue.resting_id_drift = True
    with pytest.raises(NativeReadUnavailable):
        await venue.evidence.obligations()


@pytest.mark.asyncio
async def test_exact_immutable_price_mismatch_is_still_hard_error():
    venue = IncidentBoundary(2)
    venue.order_override["price"] = "47092.1"
    with pytest.raises(NativeVenueError, match="identity or terms"):
        await venue.evidence.obligations()
    assert not any(
        call.args[0] == "/v1/trade-history" for call in venue.public.get.await_args_list
    )


@pytest.mark.asyncio
async def test_original_sized_partial_rejects_missing_resting_id():
    venue = IncidentBoundary(2)
    venue.open_override["resting_order_id"] = None
    with pytest.raises(NativeVenueError):
        await venue.evidence.obligations()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changed",
    (
        {"created_at": str(NOW_NS + 10**9)},
        {"type": "MARKET"},
        {"client_order_id": "456"},
    ),
)
async def test_original_sized_partial_rejects_changed_immutable_order_terms(changed):
    venue = IncidentBoundary(2)
    venue.refreshed_override = changed
    with pytest.raises(NativeVenueError):
        await venue.evidence.obligations()
