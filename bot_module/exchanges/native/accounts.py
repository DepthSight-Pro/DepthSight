"""Account-scoped native perp reads and recovery snapshots, no writes."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import json
import time

from .catalog import (
    NativeVenueError,
    amount_string,
    aptos_address,
    decimal,
    integer,
    positive,
)
from .public import NativePublicMarket
from .order_evidence import decibel_order
from .decibel_onchain import (
    PROVEN_DECIBEL_NETWORKS,
    prove_indexed_book_order,
    protection_view_rows,
)
from .decibel_deployments import decibel_package
from .protection import rise_order_uuid, risex_condition
from .signing import evm_address


def _payload(raw):
    if not isinstance(raw, dict):
        raise NativeVenueError("Expected account response envelope")
    return raw.get("data", raw)


class NativeAccounts:
    """Requires a previously authenticated DepthSight user's wallet binding."""

    def __init__(self, public: NativePublicMarket, *, account: str, owner_wallet: str):
        self.public = public
        self.network = public.network
        self._normalize = (
            evm_address if self.network.venue == "risex" else aptos_address
        )
        self.account = self._normalize(account)
        self.owner_wallet = self._normalize(owner_wallet)
        if self.network.venue == "risex" and self.account != self.owner_wallet:
            raise NativeVenueError(
                "RISEx account differs from the verified owner wallet"
            )
        self._proven_iocs = OrderedDict()
        self._book_proofs = OrderedDict()
        self.decibel_rpc = None
        self._binding_expiry = 0.0
        self._lock = asyncio.Lock()

    async def verify_binding(self):
        if self.network.venue == "risex":
            return
        async with self._lock:
            if time.monotonic() < self._binding_expiry:
                return
            limit = 50
            for offset in range(0, 500, limit):
                rows = await self.public.get(
                    "/api/v1/subaccounts",
                    {
                        "owner": self.owner_wallet,
                        "limit": str(limit),
                        "offset": str(offset),
                    },
                )
                if not isinstance(rows, list):
                    raise NativeVenueError("Malformed Decibel subaccounts response")
                for row in rows:
                    if aptos_address(row["subaccount_address"]) != self.account:
                        continue
                    if (
                        aptos_address(row["primary_account_address"])
                        != self.owner_wallet
                        or row.get("is_active") is False
                    ):
                        raise NativeVenueError(
                            "Decibel subaccount ownership or lifecycle mismatch"
                        )
                    self._binding_expiry = time.monotonic() + 20
                    return
                if len(rows) < limit:
                    break
            raise NativeVenueError(
                "Decibel owner does not control the selected trading subaccount"
            )

    async def positions(self) -> list[dict]:
        await self.verify_binding()
        markets = await self.public.catalog()
        if self.network.venue == "decibel":
            result = await self.public.get(
                "/api/v1/account_positions", {"account": self.account, "limit": "500"}
            )
            if not isinstance(result, list) or len(result) >= 500:
                raise NativeVenueError("Decibel position snapshot is incomplete")
            out = []
            for row in result:
                if self._normalize(row["user"]) != self.account:
                    raise NativeVenueError(
                        "Decibel position belongs to a different account"
                    )
                size = decimal(row["size"])
                if row.get("is_deleted") or not size:
                    continue
                market = markets.by_native_id.get(aptos_address(row["market"]))
                if market is None:
                    raise NativeVenueError(
                        "Position references an unknown Decibel perp"
                    )
                entry = {
                    "symbol": market.symbol,
                    "marketId": market.native_id,
                    "quoteAsset": market.quote,
                    "positionAmt": amount_string(size),
                    "positionSide": "BOTH",
                    "entryPrice": amount_string(row["entry_price"]),
                    "leverage": amount_string(row["user_leverage"]),
                    "marginType": "isolated" if row["is_isolated"] else "cross",
                    "liquidationPrice": amount_string(
                        row["estimated_liquidation_price"]
                    ),
                    "unrealizedFunding": amount_string(row["unrealized_funding"]),
                    "tpOrderId": row.get("tp_order_id"),
                    "slOrderId": row.get("sl_order_id"),
                }
                out.append(entry)
            return _unique(out, "symbol")
        out = []
        for page in range(1, 21):
            result = _payload(
                await self.public.get(
                    "/v1/positions",
                    {
                        "account": self.account,
                        "page": str(page),
                        "page_size": "100",
                    },
                )
            )
            for row in result["positions"]:
                if self._normalize(row["account"]) != self.account:
                    raise NativeVenueError(
                        "RISEx position belongs to a different account"
                    )
                market = markets.by_native_id.get(str(row["market_id"]))
                if market is None:
                    raise NativeVenueError("Position references an unknown RISEx perp")
                raw_size = decimal(row["size"])
                if raw_size == 0:
                    continue
                side = row["side"]
                if side not in {"BUY", "SELL"}:
                    raise NativeVenueError("Unknown RISEx position direction")
                size = abs(raw_size).scaleb(-18)
                out.append(
                    {
                        "symbol": market.symbol,
                        "marketId": market.native_id,
                        "quoteAsset": market.quote,
                        "positionAmt": amount_string(size if side == "BUY" else -size),
                        "positionSide": "BOTH",
                        "entryPrice": amount_string(
                            decimal(row["avg_entry_price"]).scaleb(-18)
                        ),
                        "leverage": amount_string(row["leverage"]),
                        "isolatedWallet": amount_string(
                            decimal(row["isolated_usdc_balance"]).scaleb(-18)
                        ),
                        "unrealizedFunding": amount_string(
                            decimal(row["unsettled_funding"]).scaleb(-18)
                        ),
                    }
                )
            if result["has_next_page"] is False:
                return _unique(out, "symbol")
        raise NativeVenueError("RISEx position snapshot did not finish pagination")

    async def open_orders(self, symbol: str | None = None) -> list[dict]:
        await self.verify_binding()
        catalog = await self.public.catalog()
        selected = catalog.resolve(symbol) if symbol is not None else None
        out = []
        for offset in range(0, 2000, 100):
            if self.network.venue == "decibel":
                result = await self.public.get(
                    "/api/v1/open_orders",
                    {
                        "account": self.account,
                        "asset_type": "perp",
                        "limit": "100",
                        "offset": str(offset),
                    },
                )
                rows, total = (
                    result["items"],
                    integer(result["total_count"], 0, 2**31 - 1),
                )
                for row in rows:
                    if row.get("asset_type") not in (None, "perp"):
                        raise NativeVenueError(
                            "Received a spot order in the Decibel perp snapshot"
                        )
                    market = catalog.by_native_id.get(aptos_address(row["market"]))
                    if market is None:
                        raise NativeVenueError("Decibel order market unavailable")
                    if selected is not None and selected != market:
                        continue
                    if self.decibel_rpc is not None:
                        if row.get("is_tpsl") is True:
                            continue  # Read position protection directly from Aptos.
                        report = await self._decibel_order_lookup(
                            market, order_id=str(row["order_id"])
                        )
                        if report and report["status"] in {"NEW", "PARTIALLY_FILLED"}:
                            out.append(report)
                        elif not report:
                            raise NativeVenueError(
                                "Decibel open order lacks exact indexed evidence"
                            )
                    else:
                        if aptos_address(row["parent"]) != self.account:
                            raise NativeVenueError(
                                "Decibel open order is outside the verified subaccount"
                            )
                        out.append(decibel_order(market, row, is_open=True))
            else:
                params = {
                    "account": self.account,
                    "start_index": str(offset),
                    "limit": "100",
                }
                if selected:
                    params["market_id"] = selected.native_id
                result = _payload(await self.public.get("/v1/orders/open", params))
                rows, total = (
                    result["orders"],
                    integer(result["total_orders"], 0, 2**31 - 1),
                )
                for row in rows:
                    if evm_address(row["account"]) != self.account:
                        raise NativeVenueError(
                            "RISEx open order is outside the verified account"
                        )
                    market = catalog.by_native_id.get(str(row["market_id"]))
                    if market is None or (selected and selected != market):
                        raise NativeVenueError("RISEx order market unavailable")
                    out.append(
                        {
                            "symbol": market.symbol,
                            "marketId": market.native_id,
                            "orderId": str(row["order_id"]),
                            "restingOrderId": str(row["resting_order_id"]),
                            "clientOrderId": row.get("client_order_id"),
                            "remainingQty": amount_string(
                                positive(row["size_steps"]) * market.lot
                            ),
                            "price": amount_string(
                                decimal(row["price_ticks"]) * market.tick
                            ),
                            "status": "OPEN",
                            "side": "BUY"
                            if integer(row["side"], 0, 1) == 0
                            else "SELL",
                            "reduceOnly": row.get("reduce_only"),
                            "isAlgo": False,
                            "quoteAsset": market.quote,
                        }
                    )
            if len(rows) > 100 or (len(rows) < 100 and offset + len(rows) < total):
                raise NativeVenueError(
                    "Incomplete or inconsistent native order snapshot"
                )
            if offset + len(rows) >= total:
                if self.decibel_rpc is not None:
                    out.extend(await self.conditional_orders(symbol))
                return _unique(out, "orderId")
        raise NativeVenueError("Native order snapshot did not finish pagination")

    async def conditional_orders(self, symbol=None, *, include_terminal=False):
        if self.network.venue == "decibel":
            if include_terminal:
                raise NativeVenueError("Use exact ID for Decibel conditional history")
            if self.decibel_rpc is not None:
                return await self.decibel_protection_snapshot(symbol)
            return [row for row in await self.open_orders(symbol) if row["isAlgo"]]
        catalog = await self.public.catalog()
        selected = catalog.resolve(symbol) if symbol is not None else None
        out = []
        for page in range(1, 31):
            params = [("account", self.account), ("page", str(page)), ("limit", "100")]
            if selected is not None:
                params.append(("market_id", selected.native_id))
            if not include_terminal:
                for state in ("ACCEPTED", "TRIGGERED", "PENDING"):
                    params.append(("statuses", "TPSL_ORDER_STATUS_" + state))
            response = _payload(await self.public.get("/v1/orders/tpsl", params))
            rows, total = response["orders"], integer(response["total"], 0, 2**31 - 1)
            if len(rows) > 100 or (
                len(rows) < 100 and (page - 1) * 100 + len(rows) < total
            ):
                raise NativeVenueError("RISEx conditional order snapshot is incomplete")
            for row in rows:
                market = catalog.by_native_id.get(str(row["market_id"]))
                if (
                    evm_address(row["account"]) != self.account
                    or market is None
                    or (selected is not None and market != selected)
                ):
                    raise NativeVenueError(
                        "RISEx returned conditional orders outside the wallet and market"
                    )
                value = risex_condition(market, row)
                if not include_terminal and value["status"] not in {
                    "NEW",
                    "TRIGGERED",
                    "PENDING",
                }:
                    raise NativeVenueError(
                        "RISEx conditional live snapshot mixed terminal orders"
                    )
                out.append(value)
            if (page - 1) * 100 + len(rows) >= total:
                return _unique(out, "orderId")
        raise NativeVenueError("RISEx conditional snapshot did not finish pagination")

    async def conditional_order(self, symbol, oid):
        if self.network.venue == "decibel":
            if self.decibel_rpc is not None:
                for row in await self.decibel_protection_snapshot(symbol):
                    if row["orderId"] == str(oid):
                        return row
            row = await self.order(symbol, oid)
            return row if row and row["isAlgo"] else None
        want = rise_order_uuid(oid)
        rows = await self.conditional_orders(symbol, include_terminal=True)
        matches = [r for r in rows if r["orderId"] == want]
        return matches[0] if len(matches) == 1 else None

    async def order(self, symbol, order_id):
        """Exact-ID recovery from the selected market; no blind fallback/replay."""
        await self.verify_binding()
        market = (await self.public.catalog()).resolve(symbol)
        want = str(order_id)
        if not want or len(want) > 160:
            raise NativeVenueError("Invalid native order identifier")
        if self.network.venue == "risex":
            if len(want) == 36 and want.count("-") == 4:
                # Conditional UUIDs are not ordinary deterministic book IDs.
                return await self.conditional_order(symbol, want)
            page = _payload(
                await self.public.get(
                    "/v1/orders",
                    {
                        "account": self.account,
                        "market_id": market.native_id,
                        "order_ids": want,
                        "limit": "5",
                    },
                )
            )
            rows = [r for r in page["orders"] if str(r["id"]) == want]
            if not rows and page.get("has_next_page") is not False:
                raise NativeVenueError("RISEx order history was inconclusive")
            if not rows:
                return None
            row = rows[0]
            if (
                len(rows) != 1
                or evm_address(row["sender"]) != self.account
                or str(row["market_id"]) != market.native_id
            ):
                raise NativeVenueError("RISEx order recovery identity mismatch")
            original, filled = decimal(row["size"]), decimal(row["filled_size"])
            if filled < 0 or filled > original:
                raise NativeVenueError("Inconsistent RISEx order quantities")
            status = {
                "ORDER_STATUS_OPEN": "PARTIALLY_FILLED" if filled else "NEW",
                "ORDER_STATUS_FILLED": "FILLED",
                "ORDER_STATUS_CANCELLED": "CANCELED",
            }.get(row["status"])
            if status is None or row["side"] not in {"BUY", "SELL"}:
                raise NativeVenueError("Unknown authoritative RISEx order state")
            if status == "FILLED" and original != filled:
                raise NativeVenueError("RISEx filled status conflicts with size")
            return {
                "symbol": market.symbol,
                "marketId": market.native_id,
                "orderId": want,
                "clientOrderId": row.get("client_order_id"),
                "origQty": amount_string(original),
                "executedQty": amount_string(filled),
                "price": amount_string(row["price"]),
                "avgPrice": amount_string(row["avg_price"])
                if row.get("avg_price")
                else None,
                "transactTime": integer(row["created_at"], 1, 2**64 - 1) // 1_000_000,
                "status": status,
                "side": row["side"],
                "type": row.get("type"),
                "reduceOnly": row["reduce_only"],
                "isAlgo": False,
                "quoteAsset": market.quote,
            }
        return await self._decibel_order_lookup(market, order_id=want)

    def remember_decibel_ioc(self, market, validated):
        if self.network not in PROVEN_DECIBEL_NETWORKS:
            raise NativeVenueError(
                "Decibel IOC proof cache needs a pinned Aptos network"
            )
        for key in ("order_id", "client_order_id"):
            value = validated["orderId" if key == "order_id" else "clientOrderId"]
            cache_key = (market.native_id, key, str(value))
            self._proven_iocs[cache_key] = dict(validated)
            self._proven_iocs.move_to_end(cache_key)
        while len(self._proven_iocs) > 256:
            self._proven_iocs.popitem(last=False)

    def get_proven_decibel_ioc(self, market, **lookup):
        if len(lookup) != 1:
            return None
        key, value = next(iter(lookup.items()))
        report = self._proven_iocs.get((market.native_id, key, str(value)))
        return dict(report) if report is not None else None

    async def raw_decibel_order_lookup(self, market, **lookup):
        if self.network.venue != "decibel":
            raise NativeVenueError("Wrong provider for exact Decibel order read")
        try:
            result = await self.public.get(
                "/api/v1/orders",
                {
                    "account": self.account,
                    "market": market.native_id,
                    "asset_type": "perp",
                    **lookup,
                },
            )
        except NativeVenueError as exc:
            if str(exc) == "decibel market read: HTTP 404":
                return None
            raise
        return result

    async def _decibel_order_lookup(self, market, **lookup):
        proof = self.get_proven_decibel_ioc(market, **lookup)
        if proof is not None:
            return proof
        result = await self.raw_decibel_order_lookup(market, **lookup)
        if result is None:
            return None
        # The current SDK uses a status/details/order envelope. Accept the
        # documented older flat response only with equally strict identity.
        row = result.get("order", result)
        if aptos_address(row["market"]) != market.native_id or any(
            str(row[k]) != v for k, v in lookup.items()
        ):
            raise NativeVenueError("Decibel order recovery identity mismatch")
        if self.decibel_rpc is not None and row.get("is_tpsl") is False:
            version = integer(row["transaction_version"], 1, 2**64 - 1)
            proof_key = (
                market.native_id,
                str(row["order_id"]),
                version,
                row["parent"],
                row.get("client_order_id"),
                row.get("status"),
                row.get("is_buy"),
            )
            if proof_key not in self._book_proofs:
                tx = await self.decibel_rpc.transaction_by_version(version)
                self._book_proofs[proof_key] = prove_indexed_book_order(
                    tx, row, market, self.account, network=self.network
                )
                if len(self._book_proofs) > 256:
                    self._book_proofs.popitem(last=False)
            self._book_proofs.move_to_end(proof_key)
            canceled_size = self._book_proofs[proof_key]
            if canceled_size is not None:
                row = {**row, "remaining_size": canceled_size}
        elif aptos_address(row["parent"]) != self.account:
            raise NativeVenueError("Decibel order recovery identity mismatch")
        return decibel_order(market, row)

    async def decibel_protection_snapshot(self, symbol=None, *, version=None):
        await self.verify_binding()
        if self.network not in PROVEN_DECIBEL_NETWORKS or self.decibel_rpc is None:
            raise NativeVenueError(
                "Decibel protection proof requires a pinned deployment"
            )
        if version is None:
            ledger = await self.decibel_rpc.info()
            if integer(ledger["chain_id"], 0, 255) != self.network.chain_id:
                raise NativeVenueError("Decibel protection proof is on the wrong chain")
            version = integer(ledger["ledger_version"], 1, 2**64 - 1)
        package = decibel_package(self.network)

        async def view(name, args):
            value = json.loads(
                await self.decibel_rpc.view(
                    f"{package}::{name}",
                    [],
                    args,
                    ledger_version=version,
                )
            )
            if not isinstance(value, list) or len(value) != 1:
                raise NativeVenueError("Malformed Decibel protection view")
            return value[0]

        catalog = await self.public.catalog()
        selected = catalog.resolve(symbol) if symbol else None
        positions = await view("perp_engine::list_positions", [self.account])
        if not isinstance(positions, list):
            raise NativeVenueError("Malformed Decibel position view")
        reports = []
        for position in positions:
            market = catalog.by_native_id.get(
                aptos_address(position["market"]["inner"])
            )
            if market is None:
                raise NativeVenueError("Decibel position references an unknown market")
            if selected is not None and selected != market:
                continue
            args = [self.account, market.native_id]
            fixed_sl, fixed_tp, full_sl, full_tp = await asyncio.gather(
                view("position_tp_sl::get_fixed_sized_tp_sl_orders", [*args, False]),
                view("position_tp_sl::get_fixed_sized_tp_sl_orders", [*args, True]),
                view("position_tp_sl::get_sl_order", args),
                view("position_tp_sl::get_tp_order", args),
            )
            reports.extend(
                protection_view_rows(
                    self.account,
                    market,
                    position,
                    version,
                    fixed_sl,
                    fixed_tp,
                    full_sl,
                    full_tp,
                )
            )
        return _unique(reports, "orderId")

    async def order_by_client(self, symbol, client_order_id):
        await self.verify_binding()
        market = (await self.public.catalog()).resolve(symbol)
        want = str(client_order_id)
        if not want or len(want) > 64:
            raise NativeVenueError("Invalid native client reference")
        if self.network.venue == "decibel":
            return await self._decibel_order_lookup(market, client_order_id=want)
        # RISEx verified history does not expose a client-id filter. A
        # bounded scan may prove a match; no match never clears a pending write.
        for page_index in range(1, 11):
            raw = _payload(
                await self.public.get(
                    "/v1/orders",
                    {
                        "account": self.account,
                        "market_id": market.native_id,
                        "page": str(page_index),
                        "limit": "100",
                    },
                )
            )
            found = [r for r in raw["orders"] if r.get("client_order_id") == want]
            if found:
                if (
                    len(found) != 1
                    or str(found[0]["market_id"]) != market.native_id
                    or evm_address(found[0]["sender"]) != self.account
                ):
                    raise NativeVenueError(
                        "RISEx client reference is not unique to this account and market"
                    )
                return await self.order(symbol, found[0]["id"])
            if raw["has_next_page"] is False:
                return None
        return None

    async def trade_history(self, symbol, *, limit=100):
        """Return venue-reported fills, not proof of builder-revenue payments."""
        await self.verify_binding()
        market = (await self.public.catalog()).resolve(symbol)
        count = integer(limit, 1, 200)
        if self.network.venue == "risex":
            page = _payload(
                await self.public.get(
                    "/v1/trade-history",
                    {
                        "account": self.account,
                        "market_id": market.native_id,
                        "limit": str(count),
                        "sorted_by": "-time",
                    },
                )
            )
            if evm_address(page["wallet_address"]) != self.account:
                raise NativeVenueError("RISEx trade history wallet scope mismatch")
            out = []
            for row in page["trades"]:
                if str(row["market_id"]) != market.native_id or row["side"] not in {
                    "BUY",
                    "SELL",
                }:
                    raise NativeVenueError("RISEx trade scope or side mismatch")
                out.append(
                    {
                        "id": str(row["id"]),
                        "order": str(row["order_id"]),
                        "symbol": market.pair,
                        "amount": amount_string(positive(row["size"])),
                        "price": amount_string(positive(row["price"])),
                        "side": row["side"].lower(),
                        "timestamp": integer(row["time"], 1, 2**64 - 1) // 1_000_000,
                        "fee": {
                            "currency": market.quote,
                            "cost": amount_string(row["fee"]),
                        },
                        "isLiquidation": row.get("is_liquidation") is True,
                        "chainLocator": row.get("blockchain_data"),
                    }
                )
            return out
        # The documented history is scoped by subaccount/perp, not market.
        # Select the exact market locally; never expose another market's rows.
        page = await self.public.get(
            "/api/v1/trade_history",
            {
                "account": self.account,
                "asset_type": "perp",
                "limit": str(count),
            },
        )
        out = []
        for row in page["items"]:
            if aptos_address(row["account"]) != self.account or row.get(
                "asset_type"
            ) not in (None, "perp"):
                raise NativeVenueError("Decibel fill scope mismatch")
            if aptos_address(row["market"]) != market.native_id:
                continue
            side = {
                "OpenLong": "buy",
                "CloseLong": "sell",
                "OpenShort": "sell",
                "CloseShort": "buy",
            }.get(row["action"])
            # Some versions omit these IDs. Preserve the locator but never
            # fabricate a fill identifier or bind it to the wrong order.
            out.append(
                {
                    "id": str(row["trade_id"])
                    if row.get("trade_id") is not None
                    else None,
                    "order": str(row["order_id"])
                    if row.get("order_id") is not None
                    else None,
                    "symbol": market.pair,
                    "amount": amount_string(positive(row["size"])),
                    "price": amount_string(positive(row["price"])),
                    "side": side,
                    "timestamp": integer(row["transaction_unix_ms"], 1, 2**53 - 1),
                    "fee": {
                        "currency": market.quote,
                        "cost": amount_string(row["fee_amount"]),
                    },
                    "chainLocator": str(
                        integer(row["transaction_version"], 0, 2**64 - 1)
                    ),
                }
            )
        return out

    async def balance(self) -> dict:
        await self.verify_binding()
        if self.network.venue == "decibel":
            row = await self.public.get(
                "/api/v1/account_overviews", {"account": self.account}
            )
            # The overview can omit the owner; verify_binding already checked
            # the exact subaccount and owner against the venue inventory.
            if "owner" in row and aptos_address(row["owner"]) != self.owner_wallet:
                raise NativeVenueError(
                    "Decibel overview does not match the authenticated wallet owner"
                )
            equity = decimal(row["perp_equity_balance"])
            available = decimal(row["cross_available_to_trade"])
            quoted_total = max(decimal(0), equity)
            risk_free = min(quoted_total, max(decimal(0), available))
            return {
                "USDC": {
                    # Same free+locked shape the existing risk manager reads.
                    # Clamp the fungible risk budget conservatively; exact
                    # venue fields remain available for display and diagnosis.
                    "free": amount_string(risk_free),
                    "locked": amount_string(quoted_total - risk_free),
                    "equityWithPnl": amount_string(equity),
                    "freeCollateral": amount_string(row["cross_free_collateral"]),
                    "availableForTrade": amount_string(available),
                    "withdrawable": amount_string(
                        row["usdc_cross_withdrawable_balance"]
                    ),
                    "unrealizedPnl": amount_string(row["unrealized_pnl"]),
                    "unrealized_pnl": amount_string(row["unrealized_pnl"]),
                }
            }
        row = _payload(
            await self.public.get("/v1/portfolio/details", {"account": self.account})
        )
        if evm_address(row["account"]) != self.account:
            raise NativeVenueError(
                "RISEx portfolio does not match the authenticated account"
            )
        summary = row["summary"]
        equity = decimal(summary["total_account_value"])
        pnl = decimal(summary["total_unrealized_pnl"])
        wallet = max(decimal(0), equity - pnl)
        free_collateral = decimal(summary["free_collateral"])
        free = min(wallet, max(decimal(0), free_collateral))
        return {
            "USDC": {
                "free": amount_string(free),
                "locked": amount_string(wallet - free),
                "equityWithPnl": amount_string(equity),
                "freeCollateral": amount_string(free_collateral),
                "unrealized_pnl": amount_string(pnl),
                "venueCrossMarginBalance": amount_string(
                    summary["cross_margin_balance"]
                ),
            }
        }


def _unique(rows, key):
    if len({r[key] for r in rows}) != len(rows):
        raise NativeVenueError(f"Native account snapshot contains duplicate {key}")
    return rows
