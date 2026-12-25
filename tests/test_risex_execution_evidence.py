# ruff: noqa: E402 -- optional dependency checks precede provider imports.
"""Offline replay of independently captured finalized RISEx public Mainnet data.

The fixture contains the original public account/market rows, successful
receipts, call and prestate traces, historical block membership, historical
getter results, implementation slots and actual pinned runtime bytecodes.
No wallets, secrets, state-changing requests, production Hub or token awards.
"""

import asyncio
import base64
from copy import deepcopy
from decimal import Decimal
import gzip
import json
from pathlib import Path

import pytest

from bot_module.exchanges.native.catalog import NativeVenueError, parse_risex_catalog
from tests.optional_dependencies import require_optional_package

require_optional_package("hub_private", allow_module_level=True)

from hub_private import risex_execution_evidence as proof

ROOT = Path(__file__).parent / "fixtures" / "risex"


def unpack(path):
    return json.loads(gzip.decompress(base64.b64decode((ROOT / path).read_bytes())))


PUBLIC = unpack("mainnet_public.json.gz.b64")
CODES = unpack("mainnet_code.json.gz.b64")


class Replay:
    def __init__(self):
        self.data = deepcopy(PUBLIC)
        self.meta = self.data["metadata"]
        self.txs = self.data["txs"]
        self.wrong_chain = False
        self.changed_pin = False
        self.bad_delta = False
        self.wrong_recipient = False
        self.extra_logs = False

    def bundle(self, name):
        return {**self.txs[name], "finalized_block": self.meta["finalized_block"]}

    async def tx(self, tx_hash):
        names = [name for name, doc in self.txs.items() if doc["hash"] == tx_hash]
        assert len(names) == 1, tx_hash
        return self.bundle(names[0])

    async def tx_for_log(self, block, idx):
        results = [
            name
            for name, doc in self.txs.items()
            if int(doc["block"]["number"], 16) == block
            and any(int(log["logIndex"], 16) == idx for log in doc["receipt"]["logs"])
        ]
        assert len(results) == 1, (block, idx, results)
        return self.bundle(results[0])

    async def rpc(self, method, params):
        if method == "eth_chainId":
            return "0x1" if self.wrong_chain else self.meta["rpc_chain_id"]
        if method == "eth_getStorageAt":
            proxy, slot, block = params
            assert slot == proof.IMPLEMENTATION_SLOT
            pins = [
                v[block]
                for v in self.meta["pins"].values()
                if block in v and v[block]["proxy"] == proxy
            ]
            assert len(pins) == 1, (proxy, block)
            return proof.word(0) if self.changed_pin else pins[0]["slot"]
        if method == "eth_getCode":
            address, block = params
            assert any(
                block in group and group[block]["implementation"] == address
                for group in self.meta["pins"].values()
            )
            return "0x" + gzip.decompress(base64.b64decode(CODES[address])).hex()
        if method == "eth_call":
            call, block = params
            matches = [
                c
                for c in self.meta["historical_calls"].values()
                if c["block"] == block
                and c["to"] == call["to"]
                and c["data"] == call["data"]
            ]
            assert matches and len({x["result"] for x in matches}) == 1, (call, block)
            if self.wrong_recipient and call["to"] == proof.FEE_MANAGER:
                return proof.word(7) + proof.word(1)[2:]
            return matches[0]["result"]
        if method == "eth_getLogs":
            filt = params[0]
            # Filter the actual canonical recorded event sequence. The
            # captured exact range, where present, is preferred over the
            # collection of receipts used by the focused decoder tests.
            queries = [
                v
                for v in self.data.get("log_queries", {}).values()
                if v["params"] == params
            ]
            assert len(queries) <= 1
            logs = queries[0]["result"] if queries else None
            if logs is None:
                logs = [
                    item for t in self.txs.values() for item in t["receipt"]["logs"]
                ]
            rows = [
                log
                for log in logs
                if int(filt["fromBlock"], 16)
                <= int(log["blockNumber"], 16)
                <= int(filt["toBlock"], 16)
                and log["address"] == filt["address"]
                and log["topics"] == filt["topics"]
            ]
            if self.extra_logs and rows:
                rows.append(rows[0])
            return rows
        if method == "debug_traceTransaction":
            tx = await self.tx(params[0])
            assert params[1] == {
                "tracer": "prestateTracer",
                "tracerConfig": {"diffMode": True},
            }
            return {"pre": {}, "post": {}} if self.bad_delta else tx["prestate"]
        raise AssertionError((method, params))


def arguments(name, replay):
    order = replay.data["account_history"][name]["orders"]["data"]["orders"][0]
    row = replay.data["account_history"][name]["trades"]["data"]["trades"][0]
    market = parse_risex_catalog(replay.data["markets"]).by_native_id[row["market_id"]]
    matches = [
        r
        for p in replay.data["market_history"].values()
        for r in p["data"]["trades"]
        if r["id"] == row["id"]
    ]
    assert len(matches) == 1
    match = matches[0]
    return dict(
        row=row,
        match=match,
        placement=order,
        market=market,
        account=order["sender"],
        expected_side=row["side"],
        builder_id=81 if name == "taker" else 3,
        builder_recipient=(
            "0xd9bbee0cdec37b5270b56bbe33c02914d75a8780"
            if name != "taker"
            else "0x7808c2ed7c38cd5674975cea2371f35bc0e948a0"
        ),
        wire_client_id=order["client_order_id"],
        max_fee_units=500,
        match_group=(
            replay.data["market_history"]["multi"]["data"]["trades"]
            if name == "multi"
            else [match]
        ),
    )


@pytest.mark.parametrize(
    "kind,amount",
    [
        ("maker", Decimal("0.053269403")),
        ("taker", Decimal("0.000358538284")),
        ("multi", Decimal("0.00063109332")),
    ],
)
def test_historical_public_exact_fee(kind, amount):
    replay = Replay()
    kwargs = arguments(kind, replay)
    result = asyncio.run(proof.verify_fill(replay, **kwargs))
    assert result.fee.amount == amount, result
    assert result.fee.amount != Decimal(kwargs["row"]["fee"])
    assert result.quantity == Decimal(kwargs["row"]["size"])
    assert result.price == Decimal(kwargs["row"]["price"])
    assert result.fee.venue == "risex" and result.fee.network == "mainnet"
    again = asyncio.run(proof.verify_fill(replay, **kwargs))
    assert again.fee.scoped_trade_id == result.fee.scoped_trade_id
    assert again.fee.scoped_payment_id == result.fee.scoped_payment_id


@pytest.mark.parametrize(
    "change",
    [
        "foreign_builder",
        "wrong_owner",
        "wrong_client",
        "fee_ceiling",
        "wrong_chain",
        "changed_pin",
        "bad_delta",
        "wrong_recipient",
        "extra_logs",
        "log_tamper",
        "unfinalized",
        "false_amount",
    ],
)
def test_real_maker_proof_rejects_invalid_or_ambiguous_evidence(change):
    replay = Replay()
    kwargs = arguments("maker", replay)
    if change == "foreign_builder":
        kwargs["builder_id"] = 5
    elif change == "wrong_owner":
        kwargs["account"] = "0x" + "11" * 20
    elif change == "wrong_client":
        kwargs["wire_client_id"] = "1"
    elif change == "fee_ceiling":
        kwargs["max_fee_units"] = 219
    elif change == "log_tamper":
        replay.txs["settlement"]["receipt"]["logs"][1]["data"] = proof.word(1)
    elif change == "unfinalized":
        replay.meta["finalized_block"]["number"] = "0x1"
    elif change == "false_amount":
        kwargs["row"]["size"] = "5.74"
    else:
        setattr(replay, change, True)
    with pytest.raises(NativeVenueError):
        asyncio.run(proof.verify_fill(replay, **kwargs))


def test_real_batched_credit_is_attributed_only_to_exact_settlement_subtree():
    replay = Replay()
    trace = proof.Trace(replay.bundle("multi_builder"))
    sypher = "0x799dd27c11a17692b512cf0cfe4f555cd610eda8"
    tread = "0xd9bbee0cdec37b5270b56bbe33c02914d75a8780"

    # These are three separate actual FeeManager logs in one receipt,
    # two with the same builder, and the fourth settlement is a rebate.
    async def run():
        one = await proof.fee_credit(
            replay, trace, (0, 0, 0), 5, sypher, 50, 21183552000000000000
        )
        two = await proof.fee_credit(
            replay, trace, (0, 1, 0), 5, sypher, 50, 15005016000000000000
        )
        three = await proof.fee_credit(
            replay, trace, (0, 2, 0), 3, tread, 60, 10518222000000000000
        )
        with pytest.raises(NativeVenueError):
            await proof.fee_credit(
                replay, trace, (0, 1, 0), 3, tread, 50, 15005016000000000000
            )
        with pytest.raises(NativeVenueError):
            await proof.fee_credit(
                replay, trace, (0, 3, 0), 5, sypher, 50, 49796058000000000000
            )
        return one, two, three

    actual = asyncio.run(run())
    assert actual == (
        (87, Decimal("0.0010591776")),
        (90, Decimal("0.0007502508")),
        (93, Decimal("0.00063109332")),
    )


def test_real_trace_logs_have_canonical_order_not_amount_based_pairing():
    for name in PUBLIC["txs"]:
        trace = proof.Trace(Replay().bundle(name))
        assert len(trace.logs) == len(trace.bundle["receipt"]["logs"])


def test_real_multi_maker_price_level_is_not_guessed_from_partial_qty():
    replay = Replay()
    market = parse_risex_catalog(replay.data["markets"]).by_native_id["27"]
    match = replay.data["market_history"]["multi"]["data"]["trades"][0]
    maker, taker = map(proof.order_parts, match["id"].split("-"))
    with pytest.raises(NativeVenueError, match="aggregate"):
        asyncio.run(proof.matched_trade(replay, match, market, maker, taker))


def test_complete_real_multi_maker_group_matches_aggregate_notional():
    replay = Replay()
    market = parse_risex_catalog(replay.data["markets"]).by_native_id["27"]
    group = replay.data["market_history"]["multi"]["data"]["trades"]
    match = group[1]  # One of four individual maker rows sharing exact match log.
    maker, taker = map(proof.order_parts, match["id"].split("-"))
    hit = asyncio.run(proof.matched_trade(replay, match, market, maker, taker, group))
    assert hit.raw_qty == 14300000000000000 and hit.quote == 10518222000000000000
    for invalid in (group[:3], group + [group[0]]):
        with pytest.raises(NativeVenueError):
            asyncio.run(
                proof.matched_trade(replay, match, market, maker, taker, invalid)
            )


def test_real_zero_builder_taker_callback_does_not_create_a_reward():
    replay = Replay()
    trace = proof.Trace(replay.bundle("match"))
    assert not trace.select_logs(proof.FEE_MANAGER, proof.COLLECTED)
    # The maker earns on a distinct later settlement; the taker's generic
    # protocol fee in this transaction is not our builder's compensation.
    with pytest.raises(NativeVenueError):
        asyncio.run(
            proof.fee_credit(
                replay,
                trace,
                (),
                3,
                "0xd9bbee0cdec37b5270b56bbe33c02914d75a8780",
                220,
                242133650000000000000,
            )
        )
