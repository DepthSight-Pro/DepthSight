# ruff: noqa: E402 -- optional dependency checks precede provider imports.
"""Builder fee routing over the real owned worker/gateway; no live calls.

Exchange boundaries are deterministic test fixtures. The assertions prove
authorized *routing*, not collection/credit or eligibility for DEPTH/NFT.
"""

from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tests.optional_dependencies import require_optional_package

require_optional_package("aptos_sdk", allow_module_level=True)
require_optional_package("decibel", allow_module_level=True)
from aptos_sdk.bcs import Deserializer

from bot_module import trading_ownership
from bot_module.exchanges.native.catalog import NativeVenueError, aptos_address
from tests import test_native_perp_lifecycle as lifecycle
from tests.test_native_perp_decibel_live_schema import opt
from tests.test_native_perp_decibel_wire_lifecycle import RestingDecibelRig
from tests.test_native_perp_risex_wire_lifecycle import RestingRiseRig, SYMBOL

RISE_BUILDER = "0x" + "71" * 20
DECIBEL_BUILDER = aptos_address("0x71")
UNITS = 25  # 0.25 bps (0.0025%) on both venue-native scales.
CODE = 21


class FeeRiseRig(RestingRiseRig):
    def __init__(self):
        super().__init__()
        self.fee_read = "ok"
        self.protocol_fee = "ok"
        self.signer_active = True

    def read_rise(self, path, params):
        if path == "/v1/auth/session-key-status" and not self.signer_active:
            return {"status": 0}
        if path == "/v1/builders/depthsight-fixture":
            assert params == {"account": self.account}
            if self.fee_read == "unavailable":
                raise TimeoutError("fixture fee lookup unavailable")
            return {
                "builder": {
                    "is_active": True,
                    "builder_id": CODE if self.fee_read != "mismatch" else CODE + 1,
                    "fee_recipient": RISE_BUILDER,
                },
                "has_approval": self.fee_read != "revoked",
                "user_max_fee_bps": 0 if self.fee_read == "revoked" else self.units,
            }
        return super().read_rise(path, params)

    def fee_wire(self):
        path, body = self.writes[-1]
        if path == "/v1/orders/place":
            return body["builder_id"], body["builder_fee_bps"]
        assert path == "/v1/orders/tpsl"
        assert "builder_id" not in body and "builder_fee_bps" not in body
        return None


class FeeDecibelRig(RestingDecibelRig):
    def __init__(self):
        super().__init__()
        self.protocol_fee = "ok"
        self.wire_fees = []

    async def aptos_send(self, signed):
        # Decode the *actual* BCS options before feeding the existing test
        # matching fixture. Its pre-builder matching logic does not inspect
        # fee routing; the synthetic receipt below echoes exactly the actual
        # signed arguments (including the options) for independent proof.
        entry = signed.transaction.payload.value
        args = list(entry.args)
        name = entry.function
        if name not in {"place_order_to_subaccount", "place_tp_sl_order_for_position"}:
            return await super().aptos_send(signed)
        builders = Deserializer(args[-2]).sequence(
            lambda d: aptos_address("0x" + d.fixed_bytes(32).hex())
        )
        fees = Deserializer(args[-1]).sequence(Deserializer.u64)
        assert len(builders) == len(fees) in (0, 1)
        self.wire_fees.append((name, builders, fees))
        tif = (
            Deserializer(args[5]).u8() if name == "place_order_to_subaccount" else None
        )
        # The resting fixture has GTC but no POST_ONLY matcher; a post-only
        # order in this fixture rests (no opposing liquidity). Preserve its
        # actual signed TIF in the simulated receipt.
        neutral = args[:-2] + [bytes(1), bytes(1)]
        if tif == 1:
            neutral[5] = bytes(1)
        mock_entry = SimpleNamespace(
            args=neutral,
            function=entry.function,
            module=entry.module,
            ty_args=entry.ty_args,
        )
        mock_signed = SimpleNamespace(
            transaction=SimpleNamespace(
                payload=SimpleNamespace(value=mock_entry),
                max_gas_amount=signed.transaction.max_gas_amount,
            ),
            hash=signed.hash,
        )
        tx_hash = await super().aptos_send(mock_signed)
        tx = next(tx for tx in self.txs.values() if tx["hash"] == tx_hash)
        tx["payload"]["arguments"][-2:] = [
            opt(*builders),
            opt(*[str(f) for f in fees]),
        ]
        if tif == 1:
            tx["payload"]["arguments"][5] = 1
            self.rows[-1]["fixture_tif"] = "POST_ONLY"
        return tx_hash

    def fee_wire(self):
        _, builders, fees = self.wire_fees[-1]
        return (builders[0], fees[0]) if builders else (None, 0)


async def build_fee_rig(monkeypatch, venue, *, selected=None, invalid_config=False):
    rig = FeeRiseRig() if venue.startswith("risex") else FeeDecibelRig()
    if not venue.endswith("_testnet"):
        # Reuse matching fixtures on the real pinned Mainnet network object,
        # but every HTTP/Aptos RPC boundary remains local test data.
        original_public = rig.public
        public = lifecycle.NativePublicMarket(venue, api_token="fixture-only")
        public.get = original_public.get
        public.get_mark_price_exact = original_public.get_mark_price_exact
        rig.public, rig.net = public, public.network
        rig.rest.chain_id.return_value = rig.net.chain_id
    rig.units = 100 if rig.net.name == "mainnet" else UNITS
    selected = rig.units if selected is None else selected
    original = lifecycle.prepare_native_worker

    async def prepare(binding, **kw):
        recipient = RISE_BUILDER if rig.rise else DECIBEL_BUILDER
        binding = {
            **binding,
            "fee_units": selected,
            "builder": recipient if selected else None,
            "network": rig.net.name,
            "chain_id": rig.net.chain_id,
        }
        env = dict(kw["env"])
        if rig.net.name == "mainnet":
            env.update(
                ACTIVE_TRADING_ENVIRONMENT="mainnet",
                HUB_NATIVE_MAINNET_TRADING="true",
                HUB_TRADING_MAINNET_GATE="exchange-and-handoff-accepted",
                DECIBEL_GEOMI_MAINNET_API_KEY="fixture-only",
            )
        prefix = (
            "DEPTH_" + rig.net.venue.upper() + "_" + rig.net.name.upper() + "_BUILDER_"
        )
        env.update(
            {prefix + "RECIPIENT": recipient, prefix + "MAX_UNITS": str(rig.units)}
        )
        if rig.rise:
            env.update(
                {prefix + "SLUG": "depthsight-fixture", prefix + "ID": str(CODE)}
            )
        if invalid_config:
            env.pop(prefix + "RECIPIENT")
        protocol_factory = kw["protocol_factory"]

        async def verify_fee(record):
            assert record["builder"] == recipient and record["fee_units"] == rig.units
            if rig.protocol_fee == "unavailable":
                raise TimeoutError("fixture approval read unavailable")
            if rig.protocol_fee == "revoked":
                raise NativeVenueError("fixture approved cap revoked")
            if rig.protocol_fee == "mismatch":
                raise NativeVenueError("fixture approval belongs to another builder")
            return rig.units

        def protocol(*args, **kwargs):
            value = protocol_factory(*args, **kwargs)
            value.verify_fee = AsyncMock(side_effect=verify_fee)
            return value

        return await original(
            binding,
            **{**kw, "exchange": venue, "env": env, "protocol_factory": protocol},
        )

    monkeypatch.setattr(lifecycle, "prepare_native_worker", prepare)
    await rig.build(trading_ownership)
    return rig


@pytest.fixture(params=["risex_testnet", "decibel_testnet"])
async def fee_rig(monkeypatch, request):
    rig = await build_fee_rig(monkeypatch, request.param)
    try:
        yield rig
    finally:
        await rig.adapter.close()


def expected_fee(rig):
    return CODE if rig.rise else DECIBEL_BUILDER, rig.units


def zero_fee(rig):
    return (0, 0) if rig.rise else (None, 0)


def assert_route(report, submitted, reason, *, requested=UNITS):
    assert report["nativeBuilderFeeRequestedUnits"] == requested
    assert report["nativeBuilderFeeSubmittedUnits"] == submitted
    assert report["nativeBuilderFeeRouting"] == reason


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["BUY", "SELL"])
async def test_owned_native_builder_fee_routes_entry_dca_grid_limit_tp_and_close(
    fee_rig, side
):
    rig = fee_rig
    opposite = "SELL" if side == "BUY" else "BUY"
    opened = await rig.entry(side, ".02", "entry-fee")
    assert opened["status"] == "FILLED"
    assert_route(opened, UNITS, "approval_verified_intent")
    assert rig.fee_wire() == expected_fee(rig)

    # All strategy ladder blocks share the ordinary LIMIT entry route.
    for client in ("x-dca-fixture", "x-grid-fixture", "x-scalein-fixture"):
        await rig.limit(side, ".01", "99.8" if side == "BUY" else "100.2", client)
        assert rig.fee_wire() == expected_fee(rig)
    await rig.executor.place_order(
        SYMBOL,
        side,
        "LIMIT",
        quantity=".01",
        price="99.8" if side == "BUY" else "100.2",
        timeInForce="GTX",
        newClientOrderId="maker-fee",
    )
    assert rig.fee_wire() == expected_fee(rig)
    await rig.limit(
        opposite, ".01", "101" if side == "BUY" else "99", "tp-resting-fee", reduce=True
    )
    assert rig.fee_wire() == expected_fee(rig)

    # Native triggered STOP / TP are supported builder options only on Decibel.
    stop = await rig.stop(opposite, ".02", "99" if side == "BUY" else "101", "stop-fee")
    assert rig.fee_wire() == (None if rig.rise else expected_fee(rig))
    assert stop["reduceOnly"] is True
    assert_route(
        stop,
        0 if rig.rise else UNITS,
        "unsupported_conditional" if rig.rise else "approval_verified_intent",
    )
    trigger = await rig.executor.place_order(
        SYMBOL,
        opposite,
        "TAKE_PROFIT_MARKET",
        quantity=".02",
        stopPrice="101" if side == "BUY" else "99",
        reduceOnly=True,
        newClientOrderId="conditional-tp-fee",
        workingType="MARK_PRICE",
    )
    assert trigger["reduceOnly"] is True
    assert_route(
        trigger,
        0 if rig.rise else UNITS,
        "unsupported_conditional" if rig.rise else "approval_verified_intent",
    )
    assert rig.fee_wire() == (None if rig.rise else expected_fee(rig))

    # Manual bounded IOC close uses the same fee-bearing normal route.
    close = await rig.executor.place_order(
        SYMBOL,
        opposite,
        "MARKET",
        quantity=".02",
        reduceOnly=True,
        closePosition=True,
        newClientOrderId="exit-fee",
        **{
            "maxExecutionPrice" if opposite == "BUY" else "minExecutionPrice": "100.2"
            if opposite == "BUY"
            else "99.8"
        },
    )
    assert close["status"] == "FILLED" and rig.position == 0
    assert_route(close, UNITS, "approval_verified_intent")
    assert rig.fee_wire() == expected_fee(rig)


@pytest.mark.asyncio
async def test_decibel_same_id_resize_preserves_verified_builder_routing(monkeypatch):
    rig = await build_fee_rig(monkeypatch, "decibel_testnet")
    try:
        await rig.entry("BUY", ".02", "entry-builder")
        stop = await rig.stop("SELL", ".02", "99", "stop-before-dca")
        assert rig.fee_wire() == expected_fee(rig)
        await rig.entry("BUY", ".01", "dca-builder")
        resized = await rig.executor.place_order(
            SYMBOL,
            "SELL",
            "STOP_MARKET",
            quantity=".03",
            stopPrice="99",
            reduceOnly=True,
            nativeReplaceStopOrderId=stop["orderId"],
            newClientOrderId="resize-builder",
            workingType="MARK_PRICE",
        )
        assert resized["orderId"] == stop["orderId"]
        assert resized["nativeStopResizeProof"] == "aptos_in_place"
        assert_route(resized, UNITS, "approval_verified_intent")
        assert rig.fee_wire() == expected_fee(rig)
    finally:
        await rig.adapter.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["revoked", "unavailable", "mismatch"])
async def test_builder_fee_failure_blocks_entry_but_not_protection_or_reduction(
    fee_rig, failure
):
    rig = fee_rig
    await rig.entry("BUY", ".02", "initial-approved-entry")
    rig.protocol_fee = failure
    if rig.rise:
        rig.fee_read = failure
    previous_count = len(rig.writes if rig.rise else rig.mutations)
    with pytest.raises(
        (NativeVenueError, trading_ownership.TradingWriteBlocked, TimeoutError)
    ):
        await rig.entry("BUY", ".01", "blocked-unapproved-entry")
    assert len(rig.writes if rig.rise else rig.mutations) == previous_count
    assert "place:blocked-unapproved-entry" not in rig.owner.items
    stop = await rig.stop("SELL", ".02", "99", "safety-stop")
    assert stop["reduceOnly"] is True
    assert_route(
        stop, 0, "unsupported_conditional" if rig.rise else "fee_unavailable_reduction"
    )
    assert rig.fee_wire() == (None if rig.rise else zero_fee(rig))
    tp = await rig.limit("SELL", ".01", "101", "fee-free-tp", reduce=True)
    assert tp["reduceOnly"] is True and rig.fee_wire() == zero_fee(rig)
    assert_route(tp, 0, "fee_unavailable_reduction")
    closed = await rig.executor.place_order(
        SYMBOL,
        "SELL",
        "MARKET",
        quantity=".02",
        reduceOnly=True,
        closePosition=True,
        minExecutionPrice="99.8",
        newClientOrderId="fee-free-emergency-close",
    )
    assert closed["status"] == "FILLED" and rig.position == 0
    assert_route(closed, 0, "fee_unavailable_reduction")
    assert rig.fee_wire() == zero_fee(rig)


@pytest.mark.asyncio
async def test_builder_fee_fallback_does_not_bypass_wallet_binding_revocation(fee_rig):
    rig = fee_rig
    await rig.entry("BUY", ".02", "valid-binding-entry")
    rig.current.return_value = False
    rig.protocol_fee = "revoked"
    if rig.rise:
        rig.fee_read = "revoked"
    before = len(rig.writes if rig.rise else rig.mutations)
    with pytest.raises(
        (NativeVenueError, trading_ownership.TradingWriteBlocked, TimeoutError)
    ):
        await rig.stop("SELL", ".02", "99", "revoked-binding-stop")
    assert len(rig.writes if rig.rise else rig.mutations) == before
    assert "place:revoked-binding-stop" not in rig.owner.items


@pytest.mark.asyncio
async def test_builder_fee_lost_wire_ack_never_retries_without_fee(fee_rig):
    rig = fee_rig
    await rig.entry("BUY", ".02", "valid-entry")
    before = len(rig.writes if rig.rise else rig.mutations)
    rig.lose_next = True
    with pytest.raises(TimeoutError):
        await rig.limit("SELL", ".01", "101", "lost-ack-builder-tp", reduce=True)
    assert len(rig.writes if rig.rise else rig.mutations) == before + 1
    assert rig.fee_wire() == expected_fee(rig)
    assert "place:lost-ack-builder-tp" in rig.owner.items
    assert "place:lost-ack-builder-tp" not in rig.owner.resolved


@pytest.mark.parametrize(
    "bad_options",
    [
        ([], ["25"]),
        ([DECIBEL_BUILDER], []),
        ([DECIBEL_BUILDER], ["0"]),
        ([DECIBEL_BUILDER], ["1001"]),
        ([DECIBEL_BUILDER, DECIBEL_BUILDER], ["25"]),
    ],
)
def test_decibel_conditional_builder_bcs_rejects_invalid_options(bad_options):
    from bot_module.exchanges.native.decibel_gateway import perp_bcs_payload
    from bot_module.exchanges.native.decibel_deployments import decibel_package
    from bot_module.exchanges.native.catalog import network_for

    package = decibel_package(network_for("decibel_testnet"))
    payload = {
        "function": package + "::dex_accounts_entry::place_tp_sl_order_for_position",
        "type_arguments": [],
        "arguments": [
            lifecycle.APTOS_ACCOUNT,
            lifecycle.APTOS_MARKET,
            [],
            [],
            [],
            ["99000000"],
            [],
            ["2000"],
            *bad_options,
        ],
    }
    with pytest.raises(NativeVenueError):
        perp_bcs_payload(payload, package)


@pytest.mark.asyncio
async def test_fee_fallback_never_bypasses_venue_delegation_proof(fee_rig):
    rig = fee_rig
    await rig.entry("BUY", ".02", "valid-grant-entry")
    rig.protocol_fee = "revoked"
    if rig.rise:
        rig.fee_read = "revoked"
        rig.signer_active = False
    else:
        # Real gateway compares the Aptos chain ID and scoped owner/grant
        # proof before any fee-only fallback is considered.
        rig.rest.chain_id.return_value = 99
    before = len(rig.writes if rig.rise else rig.mutations)
    with pytest.raises(
        (NativeVenueError, trading_ownership.TradingWriteBlocked, TimeoutError)
    ):
        await rig.stop("SELL", ".02", "99", "bad-authority-stop")
    assert len(rig.writes if rig.rise else rig.mutations) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("venue", ["risex", "decibel"])
async def test_mainnet_fee_routing_uses_pinned_scope_not_testnet_settings(
    monkeypatch, venue
):
    rig = await build_fee_rig(monkeypatch, venue)
    try:
        assert rig.net.name == "mainnet" and rig.adapter.sandbox is False
        opened = await rig.entry("BUY", ".02", "mainnet-fixture-entry")
        assert_route(opened, rig.units, "approval_verified_intent", requested=rig.units)
        assert rig.fee_wire() == expected_fee(rig)
        stop = await rig.stop("SELL", ".02", "99", "mainnet-fixture-stop")
        assert_route(
            stop,
            0 if rig.rise else rig.units,
            "unsupported_conditional" if rig.rise else "approval_verified_intent",
            requested=rig.units,
        )
        rig.protocol_fee = "revoked"
        if rig.rise:
            rig.fee_read = "revoked"
        close = await rig.executor.place_order(
            SYMBOL,
            "SELL",
            "MARKET",
            quantity=".02",
            reduceOnly=True,
            closePosition=True,
            minExecutionPrice="99.8",
            newClientOrderId="mainnet-fixture-close",
        )
        assert rig.position == 0
        assert_route(close, 0, "fee_unavailable_reduction", requested=rig.units)
        assert rig.fee_wire() == zero_fee(rig)
    finally:
        await rig.adapter.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("venue", ["risex", "decibel"])
@pytest.mark.parametrize(
    "selection,invalid_config", [(0, False), (99, False), (100, True)]
)
async def test_mainnet_legacy_or_unconfigured_binding_blocks_new_risk_keeps_recovery(
    monkeypatch, venue, selection, invalid_config
):
    rig = await build_fee_rig(
        monkeypatch, venue, selected=selection, invalid_config=invalid_config
    )
    try:
        with pytest.raises(
            trading_ownership.TradingWriteBlocked, match="builder fee|fee configuration"
        ):
            await rig.entry("BUY", ".02", "blocked-new-risk")
        # Reconstruct an existing exchange position independently of the blocked
        # entry and exercise actual adapter protections/reduction. No real calls.
        rig.position = D(".02")
        stop = await rig.stop("SELL", ".02", "99", "legacy-stop")
        assert stop["reduceOnly"] is True
        close = await rig.executor.place_order(
            SYMBOL,
            "SELL",
            "MARKET",
            quantity=".02",
            reduceOnly=True,
            closePosition=True,
            minExecutionPrice="99.8",
            newClientOrderId="legacy-close",
        )
        assert close["reduceOnly"] is True and rig.position == 0
        assert rig.fee_wire() == zero_fee(rig)
    finally:
        await rig.adapter.close()
