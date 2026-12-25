"""Aptos SDK transport for a scoped Decibel perpetuals writer.

Only two typed perp entry functions are encoded by this module. No deposit,
withdrawal, transfer, or arbitrary payload signing is available.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from decimal import Decimal
import json
import re
import time

from .accounts import NativeAccounts
from .decibel_deployments import decibel_package
from .decibel_fills import verified_decibel_average
from .decibel_onchain import (
    prove_in_place_stop_receipt,
    prove_order_ack,
    prove_scoped_terminal,
    read_scoped_grant,
)
from .catalog import NativeVenueError, aptos_address, decimal, integer
from .ownership_bridge import NativeWriteNotSent, NativeWriteRejected
from .decibel_gas import (
    DECIBEL_BASE_FUTURE_OPERATIONS,
    DECIBEL_GAS_FLOOR,
    DECIBEL_MAX_PLAN_OPERATIONS,
    gas_price_from_estimate,
    simulation_cap,
)
from .execution import (
    IndeterminateOrder,
    Intent,
    IntentJournal,
    RequestScope,
    submit_decibel_limit,
    route_builder_fee,
)
from .protection import (
    ProtectiveIntent,
    check_ack,
    decibel_place_protection,
    validate_protection,
)


DECIBEL_TX_EXPIRATION_SECONDS = 90

_GAS_REJECTION_MESSAGE = "Invalid transaction: Type: Validation Code: INSUFFICIENT_BALANCE_FOR_TRANSACTION_FEE"


def is_definitive_gas_rejection(exc):
    from aptos_sdk.async_client import ApiError

    if not isinstance(exc, ApiError) or exc.status_code != 400:
        return False
    try:
        row = json.loads(str(exc))
        return (
            isinstance(row, dict)
            and row.get("message") == _GAS_REJECTION_MESSAGE
            and row.get("error_code") == "vm_error"
            and type(row.get("vm_error_code")) is int
            and row["vm_error_code"] == 5
        )
    except (TypeError, ValueError):
        return False


def perp_bcs_payload(payload: dict, package: str):
    from aptos_sdk.account_address import AccountAddress
    from aptos_sdk.bcs import Serializer
    from aptos_sdk.transactions import (
        EntryFunction,
        TransactionArgument,
        TransactionPayload,
    )

    prefix = f"{aptos_address(package)}::dex_accounts_entry"
    if payload["type_arguments"] or not payload["function"].startswith(prefix + "::"):
        raise NativeVenueError(
            "Unexpected Decibel entry point package or type arguments"
        )
    name = payload["function"].removeprefix(prefix + "::")
    a = payload["arguments"]

    def addr(x):
        return AccountAddress.from_str_relaxed(aptos_address(x))

    def typed_opt(value, convert, encoder):
        if not isinstance(value, list) or len(value) > 1:
            raise NativeVenueError("Invalid Move Option value")
        return TransactionArgument(
            [convert(x) for x in value], Serializer.sequence_serializer(encoder)
        )

    def u64(x):
        return integer(x, 0, 2**64 - 1)

    if name == "place_order_to_subaccount" and len(a) == 15:
        if any(type(a[i]) is not bool for i in (4, 6)):
            raise NativeVenueError("Invalid Decibel boolean order flags")
        args = [
            TransactionArgument(addr(a[0]), Serializer.struct),
            TransactionArgument(addr(a[1]), Serializer.struct),
            TransactionArgument(u64(a[2]), Serializer.u64),
            TransactionArgument(u64(a[3]), Serializer.u64),
            TransactionArgument(a[4], Serializer.bool),
            TransactionArgument(integer(a[5], 0, 2), Serializer.u8),
            TransactionArgument(a[6], Serializer.bool),
            typed_opt(a[7], str, Serializer.str),
        ]
        args.extend(typed_opt(value, u64, Serializer.u64) for value in a[8:13])
        args.extend(
            (
                typed_opt(a[13], addr, Serializer.struct),
                typed_opt(a[14], u64, Serializer.u64),
            )
        )
    elif name == "place_tp_sl_order_for_position" and len(a) == 10:
        # Move ABI includes the optional builder subaccount and fee. Receipt
        # verification is independent of the requested attribution.
        if bool(a[8]) != bool(a[9]):
            raise NativeVenueError("Decibel protective builder and fee must be paired")
        if a[9]:
            if not isinstance(a[9], list) or len(a[9]) != 1:
                raise NativeVenueError("Invalid Decibel protective builder fee option")
            integer(a[9][0], 1, 1000)
        args = [
            TransactionArgument(addr(a[0]), Serializer.struct),
            TransactionArgument(addr(a[1]), Serializer.struct),
        ]
        args.extend(typed_opt(v, u64, Serializer.u64) for v in a[2:8])
        args.extend(
            (
                typed_opt(a[8], addr, Serializer.struct),
                typed_opt(a[9], u64, Serializer.u64),
            )
        )
    elif name == "cancel_tp_sl_order_for_position" and len(a) == 3:
        args = [
            TransactionArgument(addr(a[0]), Serializer.struct),
            TransactionArgument(addr(a[1]), Serializer.struct),
            TransactionArgument(integer(a[2], 1, 2**128 - 1), Serializer.u128),
        ]
    elif name == "cancel_order_to_subaccount" and len(a) == 3:
        args = [
            TransactionArgument(addr(a[0]), Serializer.struct),
            TransactionArgument(integer(a[1], 1, 2**128 - 1), Serializer.u128),
            TransactionArgument(addr(a[2]), Serializer.struct),
        ]
    else:
        raise NativeVenueError(
            "Only approved Decibel perpetual order entry points are allowed"
        )
    return TransactionPayload(EntryFunction.natural(prefix, name, [], args))


class DecibelGateway:
    def __init__(
        self,
        *,
        accounts: NativeAccounts,
        scope: RequestScope,
        delegate_key: str,
        journal: IntentJournal,
        builder_subaccount: str = "",
        builder_fee_bps: str = "0",
        verify_fee_approval=None,
        rest_client=None,
        public_token=None,
        clock=time.time,
    ):
        from aptos_sdk.account import Account
        from aptos_sdk.async_client import ClientConfig, RestClient
        from decibel import MAINNET_CONFIG, TESTNET_CONFIG

        if scope.network != accounts.network or scope.network.venue != "decibel":
            raise NativeVenueError("Decibel gateway network mismatch")
        if (
            aptos_address(scope.account) != accounts.account
            or aptos_address(scope.owner_wallet) != accounts.owner_wallet
        ):
            raise NativeVenueError("Decibel gateway subaccount/owner mismatch")
        self._delegate = Account.load_key(delegate_key)
        if aptos_address(str(self._delegate.address())) != aptos_address(
            scope.delegate
        ):
            raise NativeVenueError("Decibel delegate key mismatch")
        config = TESTNET_CONFIG if scope.network.name == "testnet" else MAINNET_CONFIG
        if config.chain_id != scope.network.chain_id:
            raise NativeVenueError("Decibel SDK network configuration mismatch")
        self.package = decibel_package(scope.network)
        self.accounts, self.scope, self.journal = accounts, scope, journal
        self._owns_client = rest_client is None
        self._rest = rest_client or RestClient(
            config.fullnode_url,
            ClientConfig(
                expiration_ttl=DECIBEL_TX_EXPIRATION_SECONDS,
                transaction_wait_in_seconds=15,
                api_key=public_token,
                http_retries=0,
            ),
        )
        accounts.decibel_rpc = self._rest
        self._clock = clock
        self._lock = asyncio.Lock()
        self._builder, self._fee = builder_subaccount, builder_fee_bps
        self._verified_fee = verify_fee_approval
        self._scoped_ioc_acks = OrderedDict()
        self._gas_plans = {}

    async def close(self):
        if self._owns_client:
            await self._rest.close()

    async def _authorize(self, market_id: str):
        if not self.scope.allow_submit:
            raise NativeVenueError(
                "Native trading is not enabled for this verified scope"
            )
        delegate = aptos_address(self.scope.delegate)
        if delegate == self.accounts.owner_wallet:
            raise NativeVenueError("Primary wallet cannot be a Decibel runtime signer")
        await self.accounts.verify_binding()
        if await self._rest.chain_id() != self.scope.network.chain_id:
            raise NativeVenueError("Aptos RPC chain does not match the trading network")

        async def aptos(method, path, data):
            from urllib.parse import parse_qs, urlsplit

            route = urlsplit(path)
            version = (
                int(parse_qs(route.query)["ledger_version"][0]) if route.query else None
            )
            if method == "GET" and not route.path:
                return await self._rest.info()
            if method == "POST" and route.path == "/view":
                return json.loads(
                    await self._rest.view(
                        data["function"],
                        data["type_arguments"],
                        data["arguments"],
                        ledger_version=version,
                    )
                )
            resource = (
                "/accounts/"
                + self.accounts.account
                + "/resource/0x1::object::ObjectCore"
            )
            if method == "GET" and route.path == resource:
                from aptos_sdk.account_address import AccountAddress

                obj = AccountAddress.from_str_relaxed(self.accounts.account)
                return await self._rest.account_resource(
                    obj, "0x1::object::ObjectCore", ledger_version=version
                )
            raise NativeVenueError("Unexpected Decibel proof route")

        await read_scoped_grant(
            aptos,
            self.scope.network,
            account=self.accounts.account,
            owner=self.accounts.owner_wallet,
            delegate=delegate,
            now=int(self._clock()),
        )

    async def _gas_read(self):
        ledger = await self._rest.info()
        if integer(ledger["chain_id"], 0, 255) != self.scope.network.chain_id:
            raise NativeVenueError("Aptos gas ledger is on another network")
        version = integer(ledger["ledger_version"], 1, 2**64 - 1)
        stamp = integer(ledger["ledger_timestamp"], 1, 2**64 - 1) / 1_000_000
        if not -5 <= self._clock() - stamp <= 30:
            raise NativeVenueError("Aptos gas ledger is stale")
        balance = json.loads(
            await self._rest.view(
                "0x1::coin::balance",
                ["0x1::aptos_coin::AptosCoin"],
                [aptos_address(self.scope.delegate)],
                ledger_version=version,
            )
        )
        if (
            not isinstance(balance, list)
            or len(balance) != 1
            or not isinstance(balance[0], str)
            or not re.fullmatch(r"[0-9]{1,20}", balance[0])
        ):
            raise NativeVenueError("Unknown Decibel delegate APT balance")
        estimate = await self._rest.client.get(
            self._rest.base_url + "/estimate_gas_price"
        )
        if estimate.status_code != 200 or not -5 <= self._clock() - stamp <= 30:
            raise NativeVenueError("Current Aptos gas price unavailable")
        return integer(balance[0], 0, 2**64 - 1), gas_price_from_estimate(
            estimate.json()
        )

    @staticmethod
    def _simulation_argument_matches(actual, wanted):
        # Aptos REST can render Move Object and Option arguments wrapped;
        # canonicalize only their documented shapes, retain exact typed values.
        if isinstance(wanted, list):
            if isinstance(actual, dict):
                if set(actual) != {"vec"}:
                    return False
                actual = actual["vec"]
            return (
                isinstance(actual, list)
                and len(actual) == len(wanted)
                and all(
                    DecibelGateway._simulation_argument_matches(a, b)
                    for a, b in zip(actual, wanted)
                )
            )
        if type(wanted) is bool:
            return actual is wanted
        if isinstance(wanted, str) and wanted.startswith("0x"):
            if isinstance(actual, dict):
                if set(actual) != {"inner"}:
                    return False
                actual = actual["inner"]
            return aptos_address(actual) == aptos_address(wanted)
        if (
            type(wanted) is int
            or isinstance(wanted, str)
            and wanted.isascii()
            and wanted.isdecimal()
        ):
            return type(actual) in (int, str) and str(actual) == str(wanted)
        return type(actual) is type(wanted) and actual == wanted

    def _simulation_used(self, rows, raw, payload):
        if (
            not isinstance(rows, list)
            or len(rows) != 1
            or not isinstance(rows[0], dict)
        ):
            raise NativeVenueError("Malformed Decibel gas simulation")
        row = rows[0]
        actual = row.get("payload")
        if (
            not isinstance(actual, dict)
            or actual.get("type") != "entry_function_payload"
            or actual.get("function") != payload["function"]
            or actual.get("type_arguments") != payload["type_arguments"]
            or not isinstance(actual.get("arguments"), list)
            or len(actual["arguments"]) != len(payload["arguments"])
            or not all(
                self._simulation_argument_matches(a, b)
                for a, b in zip(actual["arguments"], payload["arguments"])
            )
        ):
            raise NativeVenueError(
                "Decibel gas simulation payload differs from the exact order"
            )
        # Aptos BCS simulation is a different response schema from a
        # committed transaction. The public Testnet simulator currently
        # omits user_transaction's outer discriminant. If returned, however,
        # the discriminant must still identify the expected transaction.
        if "type" in row and row["type"] != "user_transaction":
            raise NativeVenueError(
                "Decibel gas simulation response has unexpected transaction type"
            )
        try:
            sender_matches = aptos_address(row.get("sender")) == aptos_address(
                self.scope.delegate
            )
        except (NativeVenueError, TypeError, ValueError):
            sender_matches = False
        if not sender_matches:
            raise NativeVenueError(
                "Decibel gas simulation sender differs from the exact delegate"
            )
        try:
            sequence_matches = (
                integer(row.get("sequence_number"), 0, 2**64 - 1) == raw.sequence_number
            )
        except (NativeVenueError, TypeError, ValueError):
            sequence_matches = False
        if not sequence_matches:
            raise NativeVenueError(
                "Decibel gas simulation sequence differs from the exact draft"
            )
        if row.get("success") is not True:
            # Report bounded printable VM status only; never include the raw
            # response, signed payload, authentication, or request headers.
            vm_status = row.get("vm_status")
            if isinstance(vm_status, str):
                vm_status = re.sub(r"[^ -~]", " ", vm_status).strip()[:300]
            else:
                vm_status = ""
            raise NativeVenueError(
                "Decibel gas simulation rejected the exact draft"
                + (f": {vm_status}" if vm_status else " (VM status unavailable)")
            )
        return integer(row["gas_used"], 1, 2**64 - 1), integer(
            row["gas_unit_price"], 1, 2**64 - 1
        )

    async def _prepare_gas_submission(self, payload, *, future_operations=0):
        """Simulate exact unsigned draft; never submit in the balance/estimate path."""
        from aptos_sdk.transactions import SignedTransaction

        if not self.scope.allow_submit:
            raise NativeWriteNotSent("Decibel submission disabled")
        if (
            type(future_operations) is not int
            or not 0 <= future_operations <= DECIBEL_MAX_PLAN_OPERATIONS
        ):
            raise NativeWriteNotSent("Invalid Decibel strategy gas reserve")
        try:
            async with asyncio.timeout(15):
                available, estimated_price = await self._gas_read()
                compiled = perp_bcs_payload(payload, self.package)
                raw = await self._rest.create_bcs_transaction(self._delegate, compiled)
                sdk_max = integer(raw.max_gas_amount, 1, 2**64 - 1)
                original_price = integer(raw.gas_unit_price, 1, 2**64 - 1)
                if raw.chain_id != self.scope.network.chain_id or aptos_address(
                    str(raw.sender)
                ) != aptos_address(self.scope.delegate):
                    raise NativeVenueError("Decibel signed draft scope mismatch")
                if available < estimated_price:
                    raise NativeVenueError("Decibel delegate lacks APT gas funds")
                raw.gas_unit_price = estimated_price
                raw.max_gas_amount = min(sdk_max, available // estimated_price)
                # SDK simulation uses all-zero authentication and is read only.
                # The node estimates the max gas amount and gas price even when
                # the prior SDK's full default reservation exceeds the balance.
                try:
                    rows = await self._rest.simulate_transaction(
                        raw,
                        self._delegate,
                        estimate_gas_usage=True,
                    )
                except Exception as exc:
                    from aptos_sdk.async_client import ApiError
                    from httpx import TransportError

                    unavailable = (
                        isinstance(exc, (TimeoutError, TransportError))
                        or isinstance(exc, ApiError)
                        and (exc.status_code == 429 or 500 <= exc.status_code < 600)
                    )
                    # Only a reduction may retain the existing full SDK budget
                    # on simulation *transport* failure, with confirmed funds.
                    # A deterministic/malformed simulation rejection is not success.
                    if (
                        not unavailable
                        or future_operations
                        or available < sdk_max * max(original_price, estimated_price)
                    ):
                        raise
                    fresh_available, fresh_price = await self._gas_read()
                    raw.max_gas_amount = sdk_max
                    raw.gas_unit_price = max(
                        original_price, estimated_price, fresh_price
                    )
                    if fresh_available < raw.max_gas_amount * raw.gas_unit_price:
                        raise NativeVenueError(
                            "Decibel gas balance no longer covers fallback transaction"
                        )
                    return SignedTransaction(raw, self._delegate.sign_transaction(raw))
                try:
                    used, sim_price = self._simulation_used(rows, raw, payload)
                except NativeVenueError as exc:
                    raise NativeVenueError(f"Gas estimate stage: {exc}") from None
                raw.gas_unit_price = max(estimated_price, sim_price)
                cap = simulation_cap(used, sdk_max)
                required = cap * raw.gas_unit_price
                if future_operations:
                    # Budget each remaining write at least the conservative
                    # floor, and more if the current simulated order needs it.
                    required += integer(
                        max(cap, DECIBEL_GAS_FLOOR)
                        * raw.gas_unit_price
                        * future_operations,
                        1,
                        2**64 - 1,
                    )
                if available < required:
                    raise NativeVenueError(
                        f"Decibel APT gas reserve insufficient: available {available} octas, required {required} octas"
                    )
                raw.max_gas_amount = cap
                final_rows = await self._rest.simulate_transaction(
                    raw,
                    self._delegate,
                    estimate_gas_usage=False,
                )
                try:
                    exact_used, exact_price = self._simulation_used(
                        final_rows, raw, payload
                    )
                except NativeVenueError as exc:
                    raise NativeVenueError(f"Exact gas cap stage: {exc}") from None
                if exact_used > cap or exact_price != raw.gas_unit_price:
                    raise NativeVenueError(
                        "Decibel final gas cap simulation differs from the signed budget"
                    )
                fresh_available, fresh_price = await self._gas_read()
                if fresh_price > raw.gas_unit_price or fresh_available < required:
                    raise NativeVenueError(
                        "Decibel gas price or balance changed during preflight"
                    )
                return SignedTransaction(raw, self._delegate.sign_transaction(raw))
        except NativeWriteNotSent:
            raise
        except Exception as exc:
            message = (
                str(exc)
                if isinstance(exc, NativeVenueError)
                else "balance or simulation read unavailable"
            )
            raise NativeWriteNotSent(f"Decibel gas preflight: {message}") from None

    async def _submit_transaction_once(self, payload, *, signed=None):
        if not self.scope.allow_submit:
            raise NativeVenueError("Decibel submission disabled")
        if signed is None:
            raise NativeWriteNotSent("Decibel transaction requires gas preflight")
        submitted = False
        try:
            async with asyncio.timeout(22):
                is_ioc = (
                    payload["function"].endswith("::place_order_to_subaccount")
                    and integer(payload["arguments"][5], 0, 2) == 2
                )
                expected = signed.hash() if is_ioc else None
                if is_ioc and not re.fullmatch(r"0x[0-9A-Fa-f]{64}", expected):
                    raise NativeVenueError("Cannot hash the exact signed Decibel IOC")
                try:
                    tx = await self._rest.submit_bcs_transaction(signed)
                    submitted = True
                except Exception as exc:
                    if is_definitive_gas_rejection(exc):
                        raise NativeWriteRejected(
                            "Decibel transaction rejected before acceptance: insufficient APT gas balance"
                        ) from None
                    raise
                if not re.fullmatch(r"0x[0-9A-Fa-f]{64}", tx) or (
                    expected is not None and tx.lower() != expected.lower()
                ):
                    raise IndeterminateOrder(
                        "Decibel SDK did not return a valid transaction identifier"
                    )
                await self._rest.wait_for_transaction(tx)
                committed = await self._rest.transaction_by_hash(tx)
            if (
                committed.get("success") is not True
                or committed.get("type") != "user_transaction"
                or str(committed.get("hash", "")).lower() != tx.lower()
                or aptos_address(committed["sender"])
                != aptos_address(self.scope.delegate)
            ):
                raise IndeterminateOrder(
                    "Decibel transaction ownership or commit not established"
                )
            return committed
        except IndeterminateOrder:
            raise
        except Exception as exc:
            if type(exc) is NativeWriteRejected and not submitted:
                raise
            raise IndeterminateOrder(
                "Decibel submission cannot be established; reconcile first"
            ) from exc

    async def _send_order(self, payload, *, signed):
        committed = await self._submit_transaction_once(payload, signed=signed)
        if integer(payload["arguments"][5], 0, 2) == 2:
            catalog = await self.accounts.public.catalog()
            market = catalog.by_native_id.get(aptos_address(payload["arguments"][1]))
            if market is None:
                raise IndeterminateOrder(
                    "Decibel committed IOC is not from a recognized perpetual market"
                )
            ack = prove_order_ack(committed, payload, market, self.scope)
            self._scoped_ioc_acks[ack.order_id] = ack
            self._scoped_ioc_acks.move_to_end(ack.order_id)
            while len(self._scoped_ioc_acks) > 128:
                self._scoped_ioc_acks.popitem(last=False)
            return {
                "success": True,
                "orderId": ack.order_id,
                "transactionHash": committed["hash"],
            }
        target_market = aptos_address(payload["arguments"][1])
        expected_client = payload["arguments"][7][0]
        order_ids = set()
        for item in committed.get("events", []):
            parts = item["type"].split("::")
            if len(parts) != 3 or parts[1:] != ["market_types", "OrderEvent"]:
                continue
            if aptos_address(parts[0]) != self.package:
                continue
            row = item["data"]
            client = row.get("client_order_id")
            if isinstance(client, dict):
                client = client.get("vec")
            if isinstance(client, list):
                if len(client) > 1:
                    raise IndeterminateOrder("Malformed on-chain client reference")
                client = client[0] if client else None
            if (
                aptos_address(row["user"]) != self.accounts.account
                or aptos_address(row["market"]) != target_market
                or (client is not None and client != expected_client)
            ):
                continue
            oid = row.get("order_id")
            if isinstance(oid, dict):
                oid = oid.get("order_id")
            if oid is not None:
                order_ids.add(str(integer(oid, 1, 2**128 - 1)))
        if len(order_ids) != 1:
            raise IndeterminateOrder(
                "Decibel transaction has no unique scoped order ID; reconcile"
            )
        return {
            "success": True,
            "orderId": order_ids.pop(),
            "transactionHash": committed["hash"],
        }

    async def _place_protective(self, intent, route):
        public = self.accounts.public
        validate_protection(
            intent,
            await self.accounts.positions(),
            await public.get_mark_price_exact(intent.market.symbol),
        )
        payload = decibel_place_protection(
            self.package,
            self.accounts.account,
            intent,
            builder=self._builder,
            fee_units=route.submitted_units,
        )
        key = (
            "decibel",
            self.scope.network.name,
            str(self.scope.network.chain_id),
            self.accounts.account,
            intent.durable_id,
        )
        signed = await self._prepare_gas_submission(payload)
        await self.journal.reserve_once(
            key,
            (
                intent.market.native_id,
                "tp_sl",
                intent.stop,
                intent.buy,
                str(intent.quantity),
                str(intent.trigger),
                intent.replace_order_id,
                self._builder if route.submitted_units else None,
                route.submitted_units,
            ),
        )
        submitted = False
        try:
            committed = await self._submit_transaction_once(payload, signed=signed)
            submitted = True
            version = integer(committed["version"], 1, 2**64 - 1)
            symbol = intent.market.symbol
            async with asyncio.timeout(15):
                before, after = await asyncio.gather(
                    self.accounts.decibel_protection_snapshot(
                        symbol, version=version - 1
                    ),
                    self.accounts.decibel_protection_snapshot(symbol, version=version),
                )
                previous_ids = {r["orderId"] for r in before}
                candidates = [r for r in after if r["orderId"] not in previous_ids]
                resized = False
                if not candidates and intent.replace_order_id and intent.stop:
                    # Decibel can resize a fixed SL in place. Only the known
                    # prior ID, changed at this exact committed transaction,
                    # is eligible; an already-existing matching stop isn't.
                    ref = intent.replace_order_id
                    pre = [r for r in before if r["orderId"] == ref]
                    post = [r for r in after if r["orderId"] == ref]
                    if (
                        self.scope.network.name == "testnet"
                        and len(pre) == len(post) == 1
                        and previous_ids == {r["orderId"] for r in after}
                        and pre[0]["symbol"] == symbol
                        and pre[0]["type"] == "STOP_MARKET"
                        and pre[0]["status"] == "NEW"
                        and pre[0]["reduceOnly"] is True
                        and pre[0]["isAlgo"] is True
                        and pre[0]["side"] == ("BUY" if intent.buy else "SELL")
                        and pre[0]["chainVersion"] == version - 1
                        and post[0]["chainVersion"] == version
                        and (
                            decimal(pre[0]["origQty"]),
                            decimal(pre[0]["triggerPrice"]),
                        )
                        != (intent.quantity, intent.trigger)
                        and prove_in_place_stop_receipt(
                            committed,
                            payload,
                            intent.market,
                            self.scope,
                            ref,
                            intent.quantity,
                            intent.trigger,
                            buy=intent.buy,
                        )
                    ):
                        candidates, resized = post, True
                if len(candidates) == 1:
                    check_ack(candidates[0], intent)
                    candidates = [
                        r
                        for r in await self.accounts.decibel_protection_snapshot(symbol)
                        if r["orderId"] == candidates[0]["orderId"]
                    ]
            if len(candidates) != 1:
                raise IndeterminateOrder(
                    "Decibel protective order lacks unique on-chain transaction linkage"
                )
            result = candidates[0]
            check_ack(result, intent)
            result = {
                **result,
                "algoId": result["orderId"],
                "clientOrderId": intent.durable_id,
                "txHash": committed["hash"],
            }
            if resized:
                result["nativeStopResizeProof"] = "aptos_in_place"
                result["resizeVersion"] = version
            await self.journal.record_confirmation(key, result)
            return result
        except IndeterminateOrder:
            raise
        except Exception as exc:
            if type(exc) is NativeWriteRejected and not submitted:
                raise
            raise IndeterminateOrder(
                "Decibel TP/SL outcome not established; do not re-submit"
            ) from exc

    async def verified_execution_average(self, symbol, order_id, amount, side):
        return await verified_decibel_average(
            self.accounts, self._rest, symbol, order_id, amount, side
        )

    async def _verified_order(self, intent, order_id):
        from .catalog import decimal

        if intent.tif == "IOC":
            ack = self._scoped_ioc_acks.get(str(order_id))
            if ack is None:
                raise IndeterminateOrder(
                    "Missing independently verified Decibel signed IOC acknowledgement"
                )
            try:
                async with asyncio.timeout(18):
                    for attempt in range(8):
                        # Read only; never repeat a wallet submission. The commit
                        # acknowledges the IOC before Decibel's matching worker.
                        value = await self.accounts.raw_decibel_order_lookup(
                            intent.market, order_id=ack.order_id
                        )
                        row = value.get("order", {}) if value else {}
                        if str(row.get("status", "")).upper() in {
                            "FILLED",
                            "CANCELLED",
                            "CANCELED",
                            "REJECTED",
                        }:
                            version = integer(
                                row["transaction_version"], ack.chain_version, 2**64 - 1
                            )
                            receipt = await self._rest.transaction_by_version(version)
                            # Use optional exact trade locators for a multi-tx
                            # fill, never an unverified price or attributed fee.
                            from .decibel_fills import receipt_order_fills

                            current = receipt_order_fills(
                                receipt,
                                network=self.scope.network,
                                account=ack.account,
                                market=intent.market,
                                order_id=ack.order_id,
                                client_order_id=ack.client,
                            )
                            proven = sum(
                                (q for q, _, _ in current.values()), Decimal(0)
                            )
                            expected = ack.quantity - Decimal(
                                str(row["remaining_size"])
                            )
                            extra = []
                            if 0 <= proven < expected:
                                history = await self.accounts.trade_history(
                                    intent.market.symbol, limit=24
                                )
                                locators = {
                                    integer(t["chainLocator"], 1, 2**64 - 1)
                                    for t in history
                                    if t.get("order") == ack.order_id
                                    and t.get("side") == ("buy" if ack.buy else "sell")
                                }
                                locators.discard(version)
                                if len(locators) > 10 or any(
                                    not ack.chain_version <= v < version
                                    for v in locators
                                ):
                                    raise IndeterminateOrder(
                                        "Unbounded or mismatched Decibel fill evidence"
                                    )
                                versions = sorted(locators)
                                extra = await asyncio.gather(
                                    *(
                                        self._rest.transaction_by_version(v)
                                        for v in versions
                                    )
                                )
                                if any(
                                    integer(tx["version"], 1, 2**64 - 1) != v
                                    for v, tx in zip(versions, extra)
                                ):
                                    raise IndeterminateOrder(
                                        "Decibel fill version differs from the exact locator"
                                    )
                            row = prove_scoped_terminal(
                                ack,
                                value,
                                receipt,
                                intent.market,
                                self.scope.network,
                                additional_receipts=extra,
                            )
                            self.accounts.remember_decibel_ioc(intent.market, row)
                            return row
                        if attempt < 7:
                            await asyncio.sleep(0.45)
            except TimeoutError as exc:
                raise IndeterminateOrder(
                    "Decibel IOC is still awaiting exact independently scoped terminal evidence"
                ) from exc
            raise IndeterminateOrder(
                "Decibel IOC is still awaiting exact independently scoped terminal evidence"
            )
        row = await self._read_book_order(intent.market.symbol, order_id)
        if row is None:
            raise IndeterminateOrder("Decibel order is not yet indexed")
        if decimal(row["executedQty"]):
            px = await self.verified_execution_average(
                intent.market.symbol,
                order_id,
                row["executedQty"],
                "BUY" if intent.buy else "SELL",
            )
            row = {**row, "avgPrice": px}
        return row

    async def _read_book_order(self, symbol, order_id, *, terminal=False):
        attempts = 8
        async with asyncio.timeout(18):
            for attempt in range(attempts):
                row = await self.accounts.order(symbol, order_id)
                if row is not None and (
                    not terminal or row["status"] in {"FILLED", "CANCELED"}
                ):
                    return row
                if attempt + 1 < attempts:
                    await asyncio.sleep(0.65)
        return None

    async def place(self, intent: Intent | ProtectiveIntent):

        async with self._lock:
            await self._authorize(intent.market.native_id)
            protective = isinstance(intent, ProtectiveIntent)
            route = await route_builder_fee(
                self.scope,
                requested_bps=self._fee,
                expected_builder=self._builder,
                ceiling=1000,
                now=self._clock,
                read_approval=(
                    (lambda: self._verified_fee(self.scope, self._builder))
                    if self._verified_fee
                    else None
                ),
                protection=protective,
                reduce_only=not protective and intent.reduce_only is True,
            )
            if protective:
                report = await self._place_protective(intent, route)
                return route.annotate(report)
            signed = None
            future = 0
            if not intent.reduce_only:
                future = intent.native_gas_future_operations or self._gas_plans.get(
                    intent.market.symbol,
                    DECIBEL_BASE_FUTURE_OPERATIONS,
                )

            async def prepare(payload):
                nonlocal signed
                signed = await self._prepare_gas_submission(
                    payload, future_operations=future
                )

            async def send(payload):
                return await self._send_order(payload, signed=signed)

            report = await submit_decibel_limit(
                scope=self.scope,
                intent=intent,
                configured_builder=self._builder,
                fee=route.authorization,
                requested_bps=route.bps,
                package=self.package,
                now=int(self._clock()),
                journal=self.journal,
                sign_and_send_once=send,
                verify_order=self._verified_order,
                prepare_submit=prepare,
            )
            if (
                intent.native_gas_future_operations is not None
                and not intent.reduce_only
            ):
                self._gas_plans[intent.market.symbol] = future
            return route.annotate(report)

    async def cancel(self, open_order):
        async with self._lock:
            market = (await self.accounts.public.catalog()).resolve(
                open_order["symbol"]
            )
            oid = str(integer(open_order["orderId"], 1, 2**128 - 1))
            await self._authorize(market.native_id)
            conditional = open_order.get("isAlgo") is True
            rows = await (
                self.accounts.conditional_orders
                if conditional
                else self.accounts.open_orders
            )(market.symbol)
            if (
                len(
                    [
                        r
                        for r in rows
                        if r["orderId"] == oid and r.get("isAlgo") is conditional
                    ]
                )
                != 1
            ):
                raise NativeVenueError("Decibel cancel target is not owned and open")
            if conditional:
                name, args = (
                    "cancel_tp_sl_order_for_position",
                    [self.accounts.account, market.native_id, oid],
                )
            else:
                name, args = (
                    "cancel_order_to_subaccount",
                    [self.accounts.account, oid, market.native_id],
                )
            payload = {
                "function": f"{self.package}::dex_accounts_entry::{name}",
                "type_arguments": [],
                "arguments": args,
            }
            key = (
                "decibel",
                self.scope.network.name,
                str(self.scope.network.chain_id),
                self.accounts.account,
                "cancel",
                oid,
            )
            signed = await self._prepare_gas_submission(payload)
            await self.journal.reserve_once(key, (market.native_id, oid, conditional))
            committed = await self._submit_transaction_once(payload, signed=signed)
            if conditional:
                version = integer(committed["version"], 2, 2**64 - 1)
                before, after = await asyncio.gather(
                    self.accounts.decibel_protection_snapshot(
                        market.symbol, version=version - 1
                    ),
                    self.accounts.decibel_protection_snapshot(
                        market.symbol, version=version
                    ),
                )
                prior = next((row for row in before if row["orderId"] == oid), None)
                if prior is None or any(row["orderId"] == oid for row in after):
                    raise IndeterminateOrder(
                        "Decibel cancellation has no exact on-chain transition"
                    )
                terminal = {
                    **prior,
                    "status": "CANCELED",
                    "chainVersion": version,
                    "txHash": committed["hash"],
                    # Internally generated only from this exact scoped
                    # cancellation's before/after Aptos ledger proof.
                    "nativeCancellationProof": "aptos_pre_post",
                }
                await self.journal.record_confirmation(key, terminal)
                return terminal
            terminal = await self._read_book_order(market.symbol, oid, terminal=True)
            if not terminal or terminal["status"] not in {"FILLED", "CANCELED"}:
                raise IndeterminateOrder(
                    "Decibel cancellation has no terminal evidence"
                )
            await self.journal.record_confirmation(key, terminal)
            return terminal
