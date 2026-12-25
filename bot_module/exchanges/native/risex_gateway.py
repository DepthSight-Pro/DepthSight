"""RISEx venue transport for an authenticated, ownership-fenced session."""

from __future__ import annotations

import asyncio
import base64
import json
import re
import time

import aiohttp
from eth_account import Account
from eth_account.messages import encode_typed_data

from .accounts import NativeAccounts, _payload
from .catalog import NativeVenueError, integer, positive
from .execution import (
    FeeAuthorization,
    IndeterminateOrder,
    Intent,
    IntentJournal,
    RequestScope,
    submit_risex_limit,
    route_builder_fee,
)
from .signing import evm_address, risex_cancel_hash, risex_permit
from .protection import (
    ProtectiveIntent,
    check_ack,
    checked_rise_budget,
    rise_cancel_protection,
    rise_order_uuid,
    rise_place_protection,
    validate_protection,
)


class RiseXGateway:
    def __init__(
        self,
        *,
        accounts: NativeAccounts,
        scope: RequestScope,
        delegate_key: bytes,
        journal: IntentJournal,
        builder_slug: str | None = None,
        builder_id: int = 0,
        builder_recipient: str | None = None,
        builder_fee_bps: str = "0",
        clock=time.time,
        post_once=None,
        verify_operator_budget=None,
    ):
        if scope.network != accounts.network or scope.network.venue != "risex":
            raise NativeVenueError("RISEx gateway network mismatch")
        if evm_address(scope.account) != accounts.account:
            raise NativeVenueError("RISEx gateway wallet mismatch")
        self._signer = Account.from_key(delegate_key)
        if evm_address(self._signer.address) != evm_address(scope.delegate):
            raise NativeVenueError("RISEx delegated key mismatch")
        self._key = delegate_key
        self.accounts, self.scope, self.journal = accounts, scope, journal
        self.public = accounts.public
        self._lock = asyncio.Lock()
        self._post_once = post_once or self._post_http
        self._clock = clock
        self._verify_operator_budget = verify_operator_budget
        self._builder_slug = builder_slug
        self._builder_id = builder_id
        self._builder_recipient = builder_recipient
        self._builder_fee_bps = builder_fee_bps

    async def _post_http(self, path, payload):
        if (
            path
            not in {
                "/v1/orders/place",
                "/v1/orders/cancel",
                "/v1/orders/tpsl",
                "/v1/orders/tpsl/cancel",
            }
            or not self.scope.allow_submit
        ):
            raise NativeVenueError("RISEx write denied")
        async with self.public._http().post(
            self.public.network.rest_url + path,
            json=payload,
            timeout=aiohttp.ClientTimeout(total=15),
            allow_redirects=False,
        ) as response:
            if not 200 <= response.status < 300:
                # Do not include payload, wallet, signature, or full API body in logs.
                raise IndeterminateOrder(
                    f"RISEx rejected acknowledgement (HTTP {response.status}); reconcile"
                )
            return json.loads(await response.text())

    async def _signing_context(self):
        if not self.scope.allow_submit:
            raise NativeVenueError(
                "Native trading is not enabled for this ownership scope"
            )
        signer = evm_address(self._signer.address)
        account = self.accounts.account
        if signer == account:
            raise NativeVenueError(
                "Primary RISEx wallet keys are not usable for automated execution"
            )
        domain_raw, config_raw, nonce_raw, status_raw = await asyncio.gather(
            self.public.get("/v1/auth/eip712-domain"),
            self.public.get("/v1/system/config"),
            self.public.get(f"/v1/nonce-state/{account}"),
            self.public.get(
                "/v1/auth/session-key-status", {"account": account, "signer": signer}
            ),
        )
        domain, config, nonce, status = map(
            _payload, (domain_raw, config_raw, nonce_raw, status_raw)
        )
        if integer(status["status"], 0, 3) != 1:
            raise NativeVenueError("RISEx delegated key inactive or revoked")
        addresses = config.get("addresses", config)
        auth = evm_address(addresses["auth"])
        if auth != evm_address(
            domain.get("verifying_contract", domain.get("verifyingContract"))
        ):
            raise NativeVenueError("RISEx authorization domain changed during lookup")
        router = evm_address(addresses["router"])
        anchor = integer(nonce["nonce_anchor"], 0, 2**48 - 1)
        index = integer(nonce["current_bitmap_index"], 0, 208)
        if index == 208:
            anchor, index = integer(anchor + 1, 0, 2**48 - 1), 0
        operator = (
            evm_address(addresses["operator_hub"])
            if addresses.get("operator_hub")
            else None
        )
        return domain, router, anchor, index, operator

    async def _builder_approval(self):
        from .catalog import decimal

        if decimal(self._builder_fee_bps) == 0:
            return None
        if not (
            self._builder_slug and re.fullmatch(r"[a-z0-9_-]{3,32}", self._builder_slug)
        ):
            raise NativeVenueError("Missing configured RISEx builder reference")
        raw = await self.public.get(
            f"/v1/builders/{self._builder_slug}", {"account": self.accounts.account}
        )
        row = _payload(raw)
        info = row["builder"]
        if (
            info["is_active"] is not True
            or row["has_approval"] is not True
            or integer(info["builder_id"], 1, 65535) != self._builder_id
            or evm_address(info["fee_recipient"])
            != evm_address(self._builder_recipient)
        ):
            raise NativeVenueError("RISEx builder or fee-approval scope mismatch")
        return FeeAuthorization(
            self.scope.network,
            self.accounts.account,
            str(self._builder_id),
            integer(row["user_max_fee_bps"], 0, 65535),
            int(self._clock()),
        )

    def _tpsl_signature(self, typed):
        # Both conditional endpoints use a protobuf bytes field in REST JSON.
        sig = self._signer.sign_message(encode_typed_data(full_message=typed))
        return base64.b64encode(bytes(sig.signature)).decode("ascii")

    async def _need_trigger_budget(self, operator, notional):
        if self._verify_operator_budget is None or not operator:
            raise NativeVenueError(
                "RISEx TP/SL needs independent OperatorHub PermitSingle allowance proof"
            )
        budget = await self._verify_operator_budget(self.scope, operator)
        checked_rise_budget(
            budget,
            self.scope.network,
            owner=self.accounts.account,
            operator=operator,
            notional=notional,
            now=int(self._clock()),
        )

    async def check_entry_protection(self, symbol, quantity, entry_price, stop_price):
        """Check conditional-stop permission before a strategy increases exposure."""
        if self._verify_operator_budget is None:
            raise NativeVenueError(
                "RISEx entry requires a verified OperatorHub allowance for its configured stop"
            )
        mark, pending, context = await asyncio.gather(
            self.public.get_mark_price_exact(symbol),
            self.accounts.open_orders(symbol),
            self._signing_context(),
        )
        _, _, _, _, operator = context
        pending_entries = [row for row in pending if row["reduceOnly"] is not True]
        await self._need_trigger_budget(
            operator,
            (
                positive(quantity)
                + sum(positive(row["remainingQty"]) for row in pending_entries)
            )
            * max(
                positive(mark),
                positive(entry_price),
                positive(stop_price),
                *(positive(row["price"]) for row in pending_entries),
            ),
        )

    async def _place_protective(self, intent, domain, operator):
        account = self.accounts.account
        mark = await self.public.get_mark_price_exact(intent.market.symbol)
        validate_protection(intent, await self.accounts.positions(), mark)
        await self._need_trigger_budget(
            operator, intent.quantity * max(mark, intent.trigger)
        )
        typed, payload = rise_place_protection(
            self.scope.network,
            domain,
            owner=account,
            signer=self._signer.address,
            intent=intent,
            deadline=int(self._clock()) + 60,
        )
        payload["signature"] = self._tpsl_signature(typed)
        key = (
            "risex",
            self.scope.network.name,
            str(self.scope.network.chain_id),
            account,
            intent.durable_id,
        )
        await self.journal.reserve_once(
            key,
            (
                intent.market.native_id,
                "tp_sl",
                intent.stop,
                intent.buy,
                str(intent.quantity),
                str(intent.trigger),
            ),
        )
        try:
            result = _payload(await self._post_once("/v1/orders/tpsl", payload))
            guid = rise_order_uuid(result["order_id"])
            if result["status"] != "TPSL_ORDER_STATUS_ACCEPTED":
                raise IndeterminateOrder(
                    "RISEx did not acknowledge an armed protective order"
                )
            # Submission is never repeated. Allow a short read-model delay on
            # the independent account-scoped lookup of this exact UUID.
            for delay in (0, 0.1, 0.25):
                if delay:
                    await asyncio.sleep(delay)
                live = [
                    order
                    for order in await self.accounts.conditional_orders(
                        intent.market.symbol
                    )
                    if order["orderId"] == guid
                ]
                if live:
                    break
            if len(live) != 1:
                raise IndeterminateOrder(
                    "RISEx protection has not yet been independently confirmed"
                )
            check_ack(live[0], intent)
            if live[0]["triggerBasis"] != "MARK_PRICE":
                raise IndeterminateOrder(
                    "RISEx armed protection with a different trigger basis"
                )
            report = {**live[0], "algoId": guid, "clientOrderId": intent.durable_id}
            await self.journal.record_confirmation(key, report)
            return report
        except IndeterminateOrder:
            raise
        except Exception as exc:
            raise IndeterminateOrder(
                "RISEx TP/SL outcome not established; do not re-submit"
            ) from exc

    async def _cancel_protective(self, market, oid, domain):
        guid = rise_order_uuid(oid)
        orders = [
            r
            for r in await self.accounts.conditional_orders(market.symbol)
            if r["orderId"] == guid and r["status"] == "NEW"
        ]
        if len(orders) != 1:
            raise NativeVenueError(
                "RISEx TP/SL is not a uniquely armed order of this account"
            )
        typed, payload = rise_cancel_protection(
            self.scope.network,
            domain,
            owner=self.accounts.account,
            signer=self._signer.address,
            oid=guid,
            deadline=int(self._clock()) + 60,
        )
        payload["signature"] = self._tpsl_signature(typed)
        key = (
            "risex",
            self.scope.network.name,
            str(self.scope.network.chain_id),
            self.accounts.account,
            "cancel",
            guid,
        )
        await self.journal.reserve_once(key, (market.native_id, "tp_sl", guid))
        try:
            response = _payload(
                await self._post_once("/v1/orders/tpsl/cancel", payload)
            )
            terminal = await self.accounts.conditional_order(market.symbol, guid)
            if (
                response["success"] is not True
                or rise_order_uuid(response["order_id"]) != guid
                or not terminal
                or terminal["status"] != "CANCELED"
            ):
                raise IndeterminateOrder(
                    "RISEx conditional cancellation lacks terminal confirmation"
                )
            await self.journal.record_confirmation(key, terminal)
            return terminal
        except IndeterminateOrder:
            raise
        except Exception as exc:
            raise IndeterminateOrder(
                "RISEx TP/SL cancel cannot be established; reconcile"
            ) from exc

    async def place(self, intent: Intent | ProtectiveIntent):
        async with self._lock:
            domain, router, anchor, index, operator = await self._signing_context()
            protective = isinstance(intent, ProtectiveIntent)
            route = await route_builder_fee(
                self.scope,
                requested_bps=self._builder_fee_bps,
                expected_builder=str(self._builder_id),
                ceiling=65535,
                now=self._clock,
                read_approval=self._builder_approval,
                protection=protective,
                reduce_only=not protective and intent.reduce_only is True,
                # RISEx TPSL EIP-712 schema has no signed builder fields.
                supported=not protective,
            )
            if protective:
                report = await self._place_protective(intent, domain, operator)
                return route.annotate(report)
            report = await submit_risex_limit(
                scope=self.scope,
                intent=intent,
                configured_builder_id=str(self._builder_id),
                fee=route.authorization,
                requested_bps=route.bps,
                delegated_key=self._key,
                domain=domain,
                router=router,
                nonce_anchor=anchor,
                nonce_bit=index,
                now=int(self._clock()),
                journal=self.journal,
                send_once=self._post_once,
            )
            return route.annotate(report)

    async def cancel(self, open_order: dict):
        async with self._lock:
            domain, router, anchor, index, operator = await self._signing_context()
            markets = await self.public.catalog()
            market = markets.resolve(open_order["symbol"])
            venue_id = str(open_order["orderId"])
            if open_order.get("isAlgo") is True:
                return await self._cancel_protective(market, venue_id, domain)
            # Re-read exact current scoped order before signing. Do not trust
            # an unchecked identifier or resting-ID supplied by the client.
            orders = await self.accounts.open_orders(market.symbol)
            found = [
                row
                for row in orders
                if row["orderId"] == venue_id and not row.get("isAlgo")
            ]
            if len(found) != 1:
                raise NativeVenueError(
                    "RISEx cancel order is not provably an open order of this account"
                )
            row = found[0]
            now = int(self._clock())
            action = risex_cancel_hash(
                int(market.native_id), int(row["restingOrderId"])
            )
            typed = risex_permit(
                self.scope.network,
                domain=domain,
                router=router,
                account=self.accounts.account,
                action_hash=action,
                nonce_anchor=anchor,
                nonce_bit=index,
                expiry=now + 60,
                now=now,
            )
            signed = self._signer.sign_message(encode_typed_data(full_message=typed))
            payload = {
                "market_id": int(market.native_id),
                "order_id": venue_id,
                "permit": {
                    "account": self.accounts.account,
                    "signer": evm_address(self._signer.address),
                    "nonce_anchor": str(anchor),
                    "nonce_bitmap_index": index,
                    "deadline": now + 60,
                    "signature": base64.b64encode(bytes(signed.signature)).decode(),
                },
            }
            key = (
                "risex",
                self.scope.network.name,
                str(self.scope.network.chain_id),
                self.accounts.account,
                "cancel",
                venue_id,
            )
            await self.journal.reserve_once(
                key, (market.native_id, row["restingOrderId"])
            )
            try:
                await self._post_once("/v1/orders/cancel", payload)
                terminal = await self.accounts.order(market.symbol, venue_id)
                if not terminal or terminal["status"] not in {"CANCELED", "FILLED"}:
                    raise IndeterminateOrder(
                        "RISEx cancel is awaiting final order history"
                    )
            except IndeterminateOrder:
                raise
            except Exception as exc:
                raise IndeterminateOrder(
                    "RISEx cancel requires reconciliation; do not retry blindly"
                ) from exc
            await self.journal.record_confirmation(key, terminal)
            return terminal
