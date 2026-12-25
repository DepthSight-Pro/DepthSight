# ruff: noqa: E402 -- optional dependency checks precede provider imports.
"""Sanitized fixtures from live Decibel testnet shapes; I/O here is entirely mocked."""

import copy
from decimal import Decimal
import json
import time
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock


from tests.optional_dependencies import require_optional_package

require_optional_package("aptos_sdk", allow_module_level=True)
require_optional_package("decibel", allow_module_level=True)

from aptos_sdk.account import Account
from bot_module.exchanges.native.accounts import NativeAccounts
from bot_module.exchanges.native.catalog import (
    NativeVenueError,
    aptos_address,
    parse_decibel_catalog,
)
from bot_module.exchanges.native.decibel_deployments import decibel_package
from bot_module.exchanges.native.decibel_gateway import DecibelGateway
from bot_module.exchanges.native.decibel_onchain import (
    TESTNET,
    prove_order_ack,
    prove_testnet_grant,
    prove_testnet_terminal,
)
from bot_module.exchanges.native.execution import (
    Intent,
    IndeterminateOrder,
    RequestScope,
)
from bot_module.exchanges.native.order_evidence import NativeOrderEvidence
from bot_module.exchanges.native.public import NativePublicMarket
from bot_module.exchanges.native.signing import decibel_perp_order

PKG = decibel_package(TESTNET)
A, OWNER, M, B = map(aptos_address, ("0x44", "0x45", "0x46", "0x47"))
TX = "0x" + "cd" * 32
NOW = 2000
END = 2300
OID = "170145000000000000000000000009"
REF = "decibel-sanitized-fixture"
LOT = Decimal("0.00010")
BOUND = Decimal("47000")
FILLED = Decimal("46953")
CAT = parse_decibel_catalog(
    [
        {
            "asset_type": "perp",
            "market_addr": M,
            "market_name": "BTC/USD",
            "px_decimals": 6,
            "sz_decimals": 9,
            "tick_size": 1000000,
            "lot_size": 10000,
            "min_size": 20000,
            "mode": "Open",
        }
    ]
)
MARKET = CAT.resolve("BTCUSDT")
LEDGER = {
    "chain_id": 2,
    "ledger_version": "1150",
    "ledger_timestamp": str(NOW * 1_000_000),
}


def v(kind, **extra):
    return {"__variant__": kind, **extra}


def opt(*items):
    return {"vec": list(items)}


def grants(delegate, admin=OWNER, ends=END, mode="TradePerpsAllMarkets"):
    p = {
        "key": v(mode),
        "value": v(
            "UnlimitedUntilVia", authorized_by=admin, expiration_time_s=str(ends)
        ),
    }
    return [
        v(
            "SortedVectorMap",
            entries=[
                {
                    "key": delegate,
                    "value": v("V1", perms=v("SortedVectorMap", entries=[p])),
                }
            ],
        )
    ]


def scenario(signer, buy=True, reduce=False):
    sign = str(signer.address())
    scope = RequestScope(TESTNET, A, sign, True, OWNER)
    p = decibel_perp_order(
        TESTNET,
        package=PKG,
        market=MARKET,
        subaccount=A,
        price=BOUND,
        amount=LOT,
        buy=buy,
        tif=2,
        reduce_only=reduce,
        client_order_id=REF,
        builder="",
        fee_bps=0,
        approved_fee_units=0,
    )
    raw = p["arguments"]
    ack_args = [{"inner": A}, {"inner": M}, *raw[2:7], *(opt(*ls) for ls in raw[7:])]
    node = {
        "type": "user_transaction",
        "success": True,
        "hash": TX,
        "version": "1000",
        "sender": sign,
        "payload": {**p, "arguments": ack_args, "type": "entry_function_payload"},
    }
    e = {
        "user": A,
        "market": M,
        "parent": B,
        "order_id": OID,
        "client_order_id": opt(REF),
        "orig_size": raw[3],
        "remaining_size": raw[3],
        "size_delta": raw[3],
        "price": raw[2],
        "status": v("ACKNOWLEDGED"),
        "time_in_force": v("IOC"),
        "is_bid": buy,
        "trigger_condition": opt(),
    }
    node["events"] = [
        {"type": PKG + "::market_types::OrderEvent", "data": v("V1", **e)}
    ]
    event_terminal = {
        **e,
        "status": v("FILLED"),
        "remaining_size": "0",
        "price": str(int(FILLED.scaleb(6))),
    }
    direction = (
        ("CloseShort" if buy else "CloseLong")
        if reduce
        else ("OpenLong" if buy else "OpenShort")
    )
    trade = v(
        "V2",
        account=A,
        market={"inner": M},
        price=str(int(FILLED.scaleb(6))),
        size=raw[3],
        order_id=opt({"order_id": OID}),
        client_order_id=opt(REF),
        fill_id="123456789",
        action=v(direction),
        source=v("OrderFill"),
        builder_code=opt(),
    )
    terminal = {
        "type": "user_transaction",
        "success": True,
        "version": "1113",
        "events": [
            {
                "type": PKG + "::market_types::OrderEvent",
                "data": v("V1", **event_terminal),
            },
            {"type": PKG + "::perp_positions::TradeEvent", "data": trade},
        ],
    }
    index = {
        "status": "Filled",
        "order": {
            "status": "Filled",
            "asset_type": "perp",
            "market": M,
            "parent": B,
            "client_order_id": REF,
            "order_id": OID,
            "orig_size": str(LOT),
            "remaining_size": "0.0",
            "price": str(FILLED),
            "is_buy": buy,
            "is_reduce_only": reduce,
            "is_tpsl": False,
            "order_type": "Market",
            "transaction_version": 1113,
            "unix_ms": NOW * 1000,
        },
    }
    return scope, p, node, terminal, index


class LiveDecibelSchema(TestCase):
    def test_scope_requires_chain_time_bound_and_owner_issued_perp_not_only_spot(self):
        sign = aptos_address("0xca")

        def check(d, ledger=LEDGER, root=OWNER):
            return prove_testnet_grant(
                ledger,
                [True],
                {"data": {"owner": root}},
                d,
                account=A,
                owner=OWNER,
                delegate=sign,
                now=NOW,
                expected_expiry=END,
            )

        self.assertEqual(check(grants(sign)), END)
        for bad in (
            grants(sign, mode="TradeSpotAllMarkets"),
            grants(sign, admin="0x2"),
            grants(sign, ends=END + 1),
            grants("0x55"),
            grants(sign) + grants(sign),
        ):
            with self.subTest(bad=bad), self.assertRaises(NativeVenueError):
                check(bad)
        for bad_l in ({**LEDGER, "chain_id": 1}, {**LEDGER, "ledger_timestamp": "10"}):
            with self.assertRaises(NativeVenueError):
                check(grants(sign), ledger=bad_l)
        with self.assertRaises(NativeVenueError):
            check(grants(sign), root="0x2")

    def test_terminal_execution_px_never_replaces_signed_ioc_limit(self):
        sc, p, tx, terminal, i = scenario(Account.generate())
        ack = prove_order_ack(tx, p, MARKET, sc)
        self.assertNotEqual(ack.book_parent, ack.account)
        result = prove_testnet_terminal(ack, i, terminal, MARKET, TESTNET)
        self.assertEqual(Decimal(result["price"]), BOUND)
        self.assertEqual(Decimal(result["avgPrice"]), FILLED)
        self.assertEqual(Decimal(result["executedQty"]), LOT)
        self.assertEqual(result["status"], "FILLED")
        for field, val in (
            ("parent", A),
            ("client_order_id", "altered"),
            ("is_reduce_only", True),
            ("order_id", "19"),
            ("transaction_version", 1112),
            ("remaining_size", "0.00005"),
        ):
            i_bad = copy.deepcopy(i)
            i_bad["order"][field] = val
            with self.subTest(field=field), self.assertRaises(IndeterminateOrder):
                prove_testnet_terminal(ack, i_bad, terminal, MARKET, TESTNET)

    def test_unknown_queue_wrong_signed_scope_and_conflicting_aptos_fills_fail_closed(
        self,
    ):
        sc, p, tx, terminal, i = scenario(Account.generate())
        bad = copy.deepcopy(tx)
        bad["payload"]["arguments"][6] = True
        with self.assertRaises(IndeterminateOrder):
            prove_order_ack(bad, p, MARKET, sc)
        ack = prove_order_ack(tx, p, MARKET, sc)
        pending = {**i, "status": "Open", "order": {**i["order"], "status": "Open"}}
        with self.assertRaises(IndeterminateOrder):
            prove_testnet_terminal(ack, pending, terminal, MARKET, TESTNET)
        for field, value in (
            ("client_order_id", opt("other")),
            ("market", {"inner": OWNER}),
            ("size", "3"),
            ("price", "47001000000"),
        ):
            bad = copy.deepcopy(terminal)
            bad["events"][1]["data"][field] = value
            with self.subTest(field=field), self.assertRaises(NativeVenueError):
                prove_testnet_terminal(ack, i, bad, MARKET, TESTNET)

    def test_terminal_cancel_without_any_fill_never_becomes_filled(self):
        sc, p, tx, terminal, i = scenario(Account.generate())
        ack = prove_order_ack(tx, p, MARKET, sc)
        i["status"] = i["order"]["status"] = "Cancelled"
        i["order"]["remaining_size"] = str(LOT)
        terminal["events"] = terminal["events"][:1]
        terminal["events"][0]["data"].update(
            status=v("CANCELLED"), remaining_size=str(int(LOT.scaleb(9)))
        )
        r = prove_testnet_terminal(ack, i, terminal, MARKET, TESTNET)
        self.assertEqual(r["status"], "CANCELED")
        self.assertEqual(Decimal(r["executedQty"]), 0)
        self.assertIsNone(r["avgPrice"])

    def test_two_versions_exact_fill_sum_no_duplicate(self):
        sc, p, tx, terminal, i = scenario(Account.generate())
        ack = prove_order_ack(tx, p, MARKET, sc)
        trade = terminal["events"][1]
        trade["data"]["size"] = str(int(LOT.scaleb(9) // 2))
        prior = {
            "type": "user_transaction",
            "success": True,
            "version": "1112",
            "events": [copy.deepcopy(trade)],
        }
        with self.assertRaises(IndeterminateOrder):
            prove_testnet_terminal(
                ack, i, terminal, MARKET, TESTNET, additional_receipts=[prior]
            )
        prior["events"][0]["data"]["fill_id"] = "999975"
        self.assertEqual(
            Decimal(
                prove_testnet_terminal(
                    ack, i, terminal, MARKET, TESTNET, additional_receipts=[prior]
                )["executedQty"]
            ),
            LOT,
        )


class LiveDecibelGatewayMock(IsolatedAsyncioTestCase):
    async def test_verified_new_reduce_only_ioc_and_stale_index_use_one_wire(self):
        signer = Account.generate()
        sc, _, ack, term, index = scenario(signer, buy=True, reduce=True)
        pub = NativePublicMarket("decibel_testnet", api_token="mock-bearer")
        pub.catalog = AsyncMock(return_value=CAT)
        io = AsyncMock()
        io.chain_id.return_value = 2
        io.info.return_value = LEDGER
        io.account_resource.return_value = {"data": {"owner": OWNER}}

        async def view(fn, types, args, ledger_version):
            self.assertEqual(ledger_version, 1150)
            self.assertEqual(args, [A])
            ret = (
                [True]
                if fn.endswith("::view_is_subaccount_active")
                else grants(sc.delegate)
            )
            return json.dumps(ret).encode()

        io.view.side_effect = view
        io.submit_bcs_transaction.return_value = TX
        io.transaction_by_hash.return_value = ack
        io.transaction_by_version.return_value = term
        queries = []

        async def get(path, params):
            queries.append(path)
            if path == "/api/v1/subaccounts":
                return [
                    {
                        "subaccount_address": A,
                        "primary_account_address": OWNER,
                        "is_active": True,
                    }
                ]
            if path == "/api/v1/orders":
                self.assertEqual(params["account"], A)
                return (
                    index
                    if queries.count(path) > 1
                    else {"status": "Open", "order": {"status": "Open"}}
                )
            self.fail("Spot-biased indexed grant must not be accepted")

        pub.get = AsyncMock(side_effect=get)
        acc = NativeAccounts(pub, account=A, owner_wallet=OWNER)
        journal = AsyncMock()
        g = DecibelGateway(
            accounts=acc,
            scope=sc,
            delegate_key=str(signer.private_key),
            journal=journal,
            rest_client=io,
            clock=lambda: NOW,
        )
        # This fixture targets receipt/index provenance, not gas estimation;
        # gas preflight itself is exercised with real SDK in wire and gas tests.
        g._prepare_gas_submission = AsyncMock(
            return_value=Mock(hash=Mock(return_value=TX))
        )
        result = await g.place(Intent(MARKET, REF, True, LOT, BOUND, "IOC", True))
        self.assertEqual(Decimal(result["executedQty"]), LOT)
        self.assertEqual(Decimal(result["avgPrice"]), FILLED)
        self.assertTrue(result["reduceOnly"])
        io.submit_bcs_transaction.assert_awaited_once()
        journal.reserve_once.assert_awaited_once()
        journal.record_confirmation.assert_awaited_once()
        from bot_module.exchanges.native.adapter import NativePerpAdapter

        e = NativeOrderEvidence(NativePerpAdapter(acc))
        r = await e.terminal_hedge_order(MARKET.symbol, REF)
        self.assertEqual(Decimal(r["price"]), BOUND)
        self.assertEqual(r["orderId"], OID)
        self.assertEqual(queries.count("/api/v1/orders"), 2)

    async def test_only_fresh_exact_decibel_topic_snapshot_is_executable(self):
        now = time.time_ns() // 1_000_000
        pub = NativePublicMarket("decibel_testnet", api_token="mock-bearer")
        pub.catalog = AsyncMock(return_value=CAT)

        closed = False

        async def stream(sym, kind):
            nonlocal closed
            self.assertEqual((sym, kind), (MARKET.symbol, "depth"))
            try:
                yield {
                    "s": sym,
                    "E": now - 20_000,
                    "a": [["10", "1"]],
                    "b": [["9", "1"]],
                }
                yield {"s": sym, "E": now, "a": [["9", "1"]], "b": [["10", "1"]]}
                yield {"s": sym, "E": now, "a": [["11", "1"]], "b": [["10", "1"]]}
            finally:
                closed = True

        pub.stream_public = stream
        self.assertEqual(
            (await pub.get_decibel_testnet_depth_exact(MARKET.symbol))["a"],
            [["11", "1"]],
        )
        self.assertTrue(closed)
