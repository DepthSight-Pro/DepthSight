"""Read-only reconciliation of a saved supervised native testnet attempt."""

from __future__ import annotations

import os

import aiohttp
from sqlalchemy import select

from .accounts import NativeAccounts
from .adapter import NativePerpAdapter
from .catalog import NativeVenueError, decimal, network_for
from .decibel_fills import verified_decibel_average
from .order_evidence import NativeOrderEvidence
from .ownership_bridge import account_scope
from .public import NativePublicMarket


async def read_canary(uid, worker, attempt_id, close_id):
    from api.database import AsyncSessionLocal
    from api.models import User
    from api.native_canary_journal import canary_attempts
    from api.native_wallet_store import bindings
    from aptos_sdk.async_client import ClientConfig, RestClient
    from decibel import TESTNET_CONFIG

    async with AsyncSessionLocal() as db:
        if db.get_bind().dialect.name != "postgresql" or not await db.scalar(
            select(User.id).where(
                User.id == uid,
                User.role == "admin",
                User.is_active.is_(True),
            )
        ):
            raise NativeVenueError(
                "Manual recovery is scoped to existing testnet operator inventory"
            )
        c = canary_attempts.c
        record = (
            (
                await db.execute(
                    select(canary_attempts).where(
                        c.id == attempt_id,
                        c.user_id == uid,
                        c.worker == worker,
                    )
                )
            )
            .mappings()
            .first()
        )
        if not record:
            raise NativeVenueError("Unknown supervised testnet canary")
        rows = []
        for leg in record["plan"]["legs"]:
            venue = leg["venue"]
            if venue not in {"risex", "decibel"} or leg["network"] != "testnet":
                raise NativeVenueError(
                    "Only isolated native testnet history is recoverable"
                )
            net = network_for(venue + "_testnet")
            bind = bindings.c
            # Read only account ownership identity; no delegate decryption.
            row = (
                (
                    await db.execute(
                        select(bind.account, bind.owner).where(
                            bind.user_id == uid,
                            bind.runtime_key_id == leg["key_id"],
                            bind.network == "testnet",
                            bind.venue == venue,
                            bind.chain_id == net.chain_id,
                        )
                    )
                )
                .mappings()
                .first()
            )
            if (
                not row
                or net.chain_id != leg["chain_id"]
                or account_scope(net, row["account"]) != leg["scope"]
            ):
                raise NativeVenueError(
                    "The original canary wallet binding no longer matches"
                )
            rows.append((net, leg, row))

    state = record["state"]
    history = {event["state"] for event in record["events"]}
    results = []
    async with aiohttp.ClientSession(trust_env=False) as io:
        for ix, (net, leg, row) in enumerate(rows):
            public = NativePublicMarket(net.venue + "_testnet", session=io)
            accounts = NativeAccounts(
                public, account=row["account"], owner_wallet=row["owner"]
            )
            rpc = (
                RestClient(
                    TESTNET_CONFIG.fullnode_url,
                    ClientConfig(
                        api_key=os.environ.get("DECIBEL_GEOMI_TESTNET_API_KEY"),
                        http_retries=0,
                    ),
                )
                if net.venue == "decibel"
                else None
            )

            async def exact_average(symbol, order_id, amount, side):
                return await verified_decibel_average(
                    accounts, rpc, symbol, order_id, amount, side
                )

            evidence = NativeOrderEvidence(
                NativePerpAdapter(
                    accounts, execution_price=exact_average if rpc else None
                )
            )
            try:
                if (await public.catalog()).resolve(leg["symbol"]).native_id != leg[
                    "market_id"
                ]:
                    raise NativeVenueError("Saved canary market identity changed")
                positions, orders = await evidence.obligations()
                item = {
                    "venue": net.venue,
                    "entry": "not_submitted",
                    "open_positions": positions,
                    "open_order_refs": [x[2] for x in orders],
                    "cleanup": "not_submitted",
                }
                if ("FIRST_SENDING" if ix == 0 else "SECOND_SENDING") in history:
                    try:
                        entry = await evidence.terminal_hedge_order(
                            leg["symbol"], leg["client_id"]
                        )
                        if (
                            entry["marketId"] != leg["market_id"]
                            or decimal(entry["price"]) != decimal(leg["bound"])
                            or decimal(entry["origQty"]) != decimal(leg["size"])
                            or entry["side"] != ("BUY" if leg["buy"] else "SELL")
                            or entry["reduceOnly"] is not False
                        ):
                            raise NativeVenueError(
                                "Original canary IOC evidence does not match the saved intent"
                            )
                        item["entry"] = entry
                    except NativeVenueError:
                        item["entry"] = (
                            "unknown; check exact original ID, never resubmit"
                        )
                if (
                    "CLOSE_FIRST_SENDING" if ix == 0 else "CLOSE_SECOND_SENDING"
                ) in history:
                    try:
                        cleanup = await evidence.terminal_hedge_order(
                            leg["symbol"], close_id(attempt_id, ix)
                        )
                        if cleanup["reduceOnly"] is not True or cleanup["side"] != (
                            "SELL" if leg["buy"] else "BUY"
                        ):
                            raise NativeVenueError(
                                "Unexpected original reduce-only cleanup execution"
                            )
                        item["cleanup"] = cleanup
                    except NativeVenueError:
                        item["cleanup"] = (
                            "unknown or no cleanup needed; inspect current obligations"
                        )
                results.append(item)
            finally:
                if rpc:
                    await rpc.close()
    return {
        "testnet_plan": attempt_id,
        "state": state,
        "read_only": True,
        "legs": results,
    }
