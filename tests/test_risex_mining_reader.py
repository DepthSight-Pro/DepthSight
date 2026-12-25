# ruff: noqa: E402 -- optional dependency checks precede provider imports.
"""No network or real rewards: replay captured finalized RISEx Mainnet data."""

import base64
from collections import OrderedDict
from copy import deepcopy
from decimal import Decimal
import gzip
import json
from pathlib import Path

import pytest

from bot_module.exchanges.native.catalog import NativeVenueError
from tests.optional_dependencies import require_optional_package

require_optional_package("hub_private", allow_module_level=True)

from hub_private import risex_mining
from hub_private.risex_mining import RisexMiningReader

ROOT = Path(__file__).parent / "fixtures" / "risex"
RECIPIENTS = {
    "maker": (3, "0xd9bbee0cdec37b5270b56bbe33c02914d75a8780", "0.053269403"),
    "multi": (3, "0xd9bbee0cdec37b5270b56bbe33c02914d75a8780", "0.00063109332"),
    "taker": (81, "0x7808c2ed7c38cd5674975cea2371f35bc0e948a0", "0.000358538284"),
    "aggregate_taker": (
        5,
        "0x799dd27c11a17692b512cf0cfe4f555cd610eda8",
        "0.0048251424",
    ),
    "zero_maker": (3, "0xd9bbee0cdec37b5270b56bbe33c02914d75a8780", "0"),
}


def fixture(name):
    return json.loads(gzip.decompress(base64.b64decode((ROOT / name).read_bytes())))


class ReplayResponse:
    status = 200

    def __init__(self, doc):
        self.doc = doc
        self.content = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def iter_chunked(self, size):
        raw = json.dumps(self.doc, separators=(",", ":")).encode()
        for offset in range(0, len(raw), size):
            yield raw[offset : offset + size]

    async def json(self, *, loads=json.loads):
        return loads(json.dumps(self.doc))


class ReplaySession:
    """Replay only captured Mainnet results, plus an isolated historical FX row."""

    def __init__(self, role):
        self.role = role
        self.data = fixture("mainnet_public.json.gz.b64")
        self.code = fixture("mainnet_code.json.gz.b64")
        self.meta = self.data["metadata"]
        if role in {"aggregate_taker", "zero_maker"}:
            supplemental = fixture("mainnet_aggregate_and_zero.json.gz.b64")
            self.data["account_history"].update(supplemental["account_history"])
            self.data["txs"].update(supplemental["txs"])
            self.data["txs"]["multi_match"]["prestate"] = supplemental[
                "multi_match_prestate"
            ]
            self.meta["historical_calls"].update(supplemental["historical_calls"])
            self.data["log_queries"].update(supplemental["log_queries"])
            for name, items in supplemental["pins"].items():
                self.meta["pins"][name].update(items)
        self.account = self.data["account_history"][role]
        self.txs = {t["hash"]: t for t in self.data["txs"].values()}
        self.blocks = {t["block"]["number"]: t["block"] for t in self.txs.values()}
        self.calls = []

    def post(self, url, *, json, **kwargs):
        assert url == "https://risex-fixture.invalid"
        method, params = json["method"], json["params"]
        self.calls.append((method, params))
        if method == "eth_chainId":
            result = self.meta["rpc_chain_id"]
        elif method == "eth_getBlockByNumber":
            result = (
                self.meta["finalized_block"]
                if params[0] == "finalized"
                else self.blocks[params[0]]
            )
        elif method == "eth_getTransactionReceipt":
            result = self.txs[params[0]]["receipt"]
        elif method == "eth_getTransactionByHash":
            result = self.txs[params[0]]["transaction"]
        elif method == "debug_traceTransaction":
            tx = self.txs[params[0]]
            result = (
                tx["trace"] if params[1]["tracer"] == "callTracer" else tx["prestate"]
            )
        elif method == "eth_getStorageAt":
            (result,) = [
                pin[params[2]]["slot"]
                for pin in self.meta["pins"].values()
                if params[2] in pin and pin[params[2]]["proxy"] == params[0]
            ]
        elif method == "eth_getCode":
            result = (
                "0x" + gzip.decompress(base64.b64decode(self.code[params[0]])).hex()
            )
        elif method == "eth_call":
            (result,) = [
                item["result"]
                for item in self.meta["historical_calls"].values()
                if item["block"] == params[1]
                and item["to"] == params[0]["to"]
                and item["data"] == params[0]["data"]
            ]
        elif method == "eth_getLogs":
            # Exact locators from captured receipts. The fixture includes the
            # target and competing settlements in the historical search range.
            filt = params[0]
            for query in self.data.get("log_queries", {}).values():
                if params == query["params"]:
                    return ReplayResponse(
                        {"jsonrpc": "2.0", "id": json["id"], "result": query["result"]}
                    )
            addresses = filt["address"]
            if isinstance(addresses, str):
                addresses = [addresses]
            result = []
            for tx in self.txs.values():
                for log in tx["receipt"]["logs"]:
                    if (
                        int(filt["fromBlock"], 16)
                        <= int(log["blockNumber"], 16)
                        <= int(filt["toBlock"], 16)
                        and log["address"].lower() in addresses
                        and all(
                            want is None or log["topics"][i].lower() == want.lower()
                            for i, want in enumerate(filt.get("topics", []))
                        )
                    ):
                        result.append(log)
            result.sort(
                key=lambda log: (int(log["blockNumber"], 16), int(log["logIndex"], 16))
            )
        else:
            raise AssertionError(f"Unexpected historical RPC method {method}")
        return ReplayResponse({"jsonrpc": "2.0", "id": json["id"], "result": result})

    def get(self, url, *, params=None, **kwargs):
        if url.endswith("/v1/markets"):
            return ReplayResponse(self.data["markets"])
        if url.endswith("/v1/orders"):
            return ReplayResponse(self.account["orders"])
        if url.endswith("/v1/history/trades"):
            assert params["product"] == "perps"
            return ReplayResponse(self.account["trades"])
        if "/v1/markets/id/27/" in url and url.endswith("/trade-history"):
            return ReplayResponse(self.data["market_history"]["multi"])
        if "/v1/markets/id/" in url and url.endswith("/trade-history"):
            return ReplayResponse(
                self.data["market_history"]["xag" if self.role == "maker" else "taker"]
            )
        if url.endswith("/klines"):
            minute = params["startTime"]
            return ReplayResponse(
                [[minute, "1", "1", "1", "0.9997", "10", minute + 59999, "10", 4]]
            )
        raise AssertionError(f"Unexpected external fixture URL {url}")


@pytest.fixture(autouse=True)
def clean_rpc_cache(monkeypatch):
    monkeypatch.setattr(risex_mining, "_RPC_CACHE", OrderedDict())
    monkeypatch.setattr(risex_mining, "_RPC_CACHE_SIZE", 0)


async def _candidate(role, *, cap=65535):
    session = ReplaySession(role)
    builder, recipient, _ = RECIPIENTS[role]
    reader = RisexMiningReader(
        session, builder, recipient, "https://risex-fixture.invalid", max_fee_units=cap
    )
    await reader.prepare()
    order = session.account["orders"]["data"]["orders"][0]
    market = (await reader.public.catalog()).by_native_id[str(order["market_id"])]
    row = session.account["trades"]["data"]["trades"][0]
    return reader, session, order, market, row


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["maker", "taker", "multi"])
async def test_public_mainnet_leg_replay(role):
    reader, session, order, market, row = await _candidate(role)
    leg = await reader._leg(
        order["sender"].lower(),
        market,
        order["id"],
        order["side"],
        Decimal(order["filled_size"]),
        closing=False,
        closed_at_ms=int(row["time"]) // 10**6 + 60_000,
    )
    assert leg.fee.amount == Decimal(RECIPIENTS[role][2])
    assert leg.quantity == Decimal(row["size"])
    assert leg.price == Decimal(row["price"])
    assert leg.time_ms == int(row["time"]) // 10**6
    assert leg.quality_time_ms == leg.time_ms
    assert leg.verified_volume_usdt == leg.quantity * leg.price * Decimal("0.9997")
    assert len(leg.fee_receipts) == 1
    assert any(
        m == "debug_traceTransaction" and p[1]["tracer"] == "prestateTracer"
        for m, p in session.calls
    )


@pytest.mark.asyncio
async def test_duplicate_account_index_row_fails_closed():
    reader, session, order, market, row = await _candidate("maker")
    session.account["trades"]["data"]["trades"].append(deepcopy(row))
    with pytest.raises(NativeVenueError, match="Duplicate RISEx"):
        await reader._fills(
            order["sender"].lower(),
            market,
            order,
            order["side"],
            Decimal(order["filled_size"]),
        )
    assert not any(m == "debug_traceTransaction" for m, _ in session.calls)


@pytest.mark.asyncio
async def test_unproved_foreign_wire_client_and_incomplete_pagination():
    reader, session, order, market, _ = await _candidate("maker")
    with pytest.raises(NativeVenueError, match="no unique exact managed order"):
        await reader._order(
            order["sender"].lower(),
            market,
            "depthsight-not-this-order",
            order["side"],
            Decimal(order["filled_size"]),
            order_hint=order["id"],
        )
    session.account["orders"]["data"]["has_next_page"] = True
    with pytest.raises(NativeVenueError, match="no unique exact managed order"):
        await reader._order(
            order["sender"].lower(),
            market,
            order["id"],
            order["side"],
            Decimal(order["filled_size"]),
        )


@pytest.mark.asyncio
async def test_fee_above_configured_cap_rejected():
    reader, _, order, market, _ = await _candidate("maker", cap=1)
    with pytest.raises(NativeVenueError):
        await reader._leg(
            order["sender"].lower(),
            market,
            order["id"],
            order["side"],
            Decimal(order["filled_size"]),
            closing=False,
        )


@pytest.mark.asyncio
async def test_unfinalized_receipt_and_unsafe_rpc_rejected_before_trace():
    reader, session, order, _, _ = await _candidate("maker")
    reader._final_height = int(order["block_number"]) - 1
    with pytest.raises(NativeVenueError, match="not finalized"):
        await reader.tx(order["tx_hash"])
    with pytest.raises(NativeVenueError, match="Unsupported"):
        await reader.rpc("eth_sendRawTransaction", ["0x"])
    with pytest.raises(NativeVenueError, match="bounded block scope"):
        await reader.rpc(
            "eth_getLogs",
            [{"address": risex_mining.PERPS, "fromBlock": "0x1", "toBlock": "0x1000"}],
        )
    assert not any(m == "debug_traceTransaction" for m, _ in session.calls)


@pytest.mark.asyncio
async def test_mismatched_receipt_block_hash_fails_before_trace():
    reader, session, order, _, _ = await _candidate("maker")
    session.txs[order["tx_hash"]]["receipt"]["blockHash"] = "0x" + "11" * 32
    with pytest.raises(NativeVenueError, match="canonical successful execution"):
        await reader.tx(order["tx_hash"])
    assert not any(m == "debug_traceTransaction" for m, _ in session.calls)


@pytest.mark.asyncio
async def test_exact_group_retains_all_four_real_maker_members():
    reader, session, _, _, _ = await _candidate("maker")
    market = (await reader.public.catalog()).by_native_id["27"]
    trades = session.data["market_history"]["multi"]["data"]["trades"]
    selected = trades[1]
    row = {
        **selected,
        "side": selected["maker_side"],
        "liquidity_indicator": "MAKER",
        "blockchain_data": {
            "block_number": selected["block_number"],
            "log_index": selected["log_index"],
        },
    }
    match, group = await reader._match(market, row)
    assert match == selected
    assert len(group) == 4
    assert sum(Decimal(member["size"]) for member in group) == Decimal("0.1312")
    assert len({member["id"] for member in group}) == 4
    trades.append(deepcopy(trades[0]))
    with pytest.raises(NativeVenueError, match="duplicate members"):
        await reader._match(market, row)


async def _prove_leg(reader, order, market, row, *, closing, quantity=None):
    return await reader._leg(
        order["sender"].lower(),
        market,
        order["id"],
        order["side"],
        Decimal(order["filled_size"]) if quantity is None else quantity,
        closing=closing,
        closed_at_ms=int(row["time"]) // 10**6 + 60_000,
    )


@pytest.mark.asyncio
async def test_mainnet_aggregate_taker_reconciles_one_credit_not_four():
    reader, session, order, market, row = await _candidate("aggregate_taker")
    assert len(session.account["trades"]["data"]["trades"]) == 4
    leg = await _prove_leg(reader, order, market, row, closing=False)
    assert leg.quantity == Decimal("0.1312") and leg.price == Decimal("735.54")
    assert leg.verified_volume_usdt == Decimal("96.502848") * Decimal("0.9997")
    assert len(leg.fee_receipts) == 1
    assert leg.fee.amount == Decimal(RECIPIENTS["aggregate_taker"][2])
    session.account["trades"]["data"]["trades"].reverse()
    repeated = await _prove_leg(reader, order, market, row, closing=False)
    assert repeated.fee == leg.fee


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", ["amount", "incomplete", "foreign_builder", "locator"]
)
async def test_mainnet_aggregate_taker_rejects_inexact_bundle(change):
    reader, session, order, market, row = await _candidate("aggregate_taker")
    rows = session.account["trades"]["data"]["trades"]
    if change == "incomplete":
        missing = rows.pop()
        # Make history total consistent; chain completeness must still catch it.
        qty = Decimal(order["filled_size"]) - Decimal(missing["size"])
        order["filled_size"] = str(qty)
        order["status"] = "ORDER_STATUS_CANCELLED"
    elif change == "amount":
        rows[1]["size"], rows[2]["size"] = rows[2]["size"], rows[1]["size"]
    elif change == "locator":
        rows[1]["blockchain_data"]["tx_hash"] = "0x" + "11" * 32
    else:
        reader.builder_id = 3
    with pytest.raises(NativeVenueError):
        await _prove_leg(reader, order, market, row, closing=False)


@pytest.mark.asyncio
async def test_mainnet_ordinary_zero_fee_maker_fill_proves_no_credit():
    from hub_private.risex_execution_evidence import verify_fill

    reader, session, order, market, row = await _candidate("zero_maker")
    match, group = await reader._match(market, row)
    inputs = dict(
        row=row,
        match=match,
        match_group=group,
        placement=order,
        market=market,
        account=order["sender"].lower(),
        expected_side=row["side"],
        builder_id=reader.builder_id,
        builder_recipient=reader.builder_recipient,
        wire_client_id=order["client_order_id"],
    )
    leg = await verify_fill(reader, allow_fee_free=True, **inputs)
    assert leg.fee is None
    assert leg.quantity == Decimal("0.0677") and leg.price == Decimal("735.54")
    assert leg.quote == Decimal("49.796058")
    assert not any(
        method == "debug_traceTransaction" and params[1]["tracer"] == "prestateTracer"
        for method, params in session.calls
    )
    with pytest.raises(NativeVenueError):
        await verify_fill(reader, **inputs)
    # This public fill is one part of a large market-maker order. Never treat
    # its one-second history window as proof that the whole order was a close.
    with pytest.raises(NativeVenueError, match="complete managed quantity"):
        await _prove_leg(reader, order, market, row, closing=True)


@pytest.mark.asyncio
async def test_mining_reader_preserves_zero_fee_exit_without_payment(monkeypatch):
    reader, session, order, market, row = await _candidate("zero_maker")

    async def known_order(*args, **kwargs):
        return order, order["client_order_id"]

    async def known_fills(*args, **kwargs):
        return [row]

    # Isolate whole-leg order selection here (tested separately); preserve the
    # actual canonical settlement, fee policy, volume, and historical FX code.
    monkeypatch.setattr(reader, "_order", known_order)
    monkeypatch.setattr(reader, "_fills", known_fills)
    leg = await _prove_leg(
        reader, order, market, row, closing=True, quantity=Decimal(row["size"])
    )
    assert leg.fee is None and leg.fee_receipts == ()
    assert leg.verified_volume_usdt == Decimal("49.796058") * Decimal("0.9997")
