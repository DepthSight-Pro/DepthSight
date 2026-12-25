"""Dedicated human-only supervised native testnet canary; no web launch route."""

from __future__ import annotations

import argparse
import asyncio
from decimal import Decimal
from hashlib import sha256
import json
import os
import re
import sys
import time
from uuid import uuid4


def _clock_ms():
    return time.time_ns() // 1_000_000


def _enable(env, *, terminal):
    if (
        not terminal
        or env.get("DEPTH_NATIVE_MANUAL_CANARY_EXECUTION") != "supervised-testnet-only"
        or env.get("DEPTH_NATIVE_MANUAL_CANARY") != "read-only-preflight"
        or env.get("ACTIVE_TRADING_ENVIRONMENT") != "testnet"
        or env.get("DEPTH_NATIVE_WALLET_ONBOARDING") != "testnet"
        or env.get("DEPTH_RISEX_OPERATORHUB_RELAY") != "explicit-testnet"
        or env.get("DEPTH_NATIVE_TESTNET_RUNTIME") != "verified-binding-only"
        or env.get("HUB_TRADING_OWNERSHIP") != "native-testnet"
        or env.get("DEPTH_NATIVE_BUILDER_FEE_CREDIT_ENABLED", "")
        not in ("", "0", "false")
        or env.get("HUB_TRADING_AUTOSCALE", "false") != "false"
        or not re.fullmatch(
            r"[A-Za-z0-9_-]+testnet[A-Za-z0-9_-]*", env.get("POSTGRES_DB", "")
        )
        or env.get("DEPTH_NATIVE_MANUAL_CANARY_DB") != env.get("POSTGRES_DB")
        or not re.fullmatch(
            r"native-manual-[a-z0-9-]{1,40}", env.get("HUB_TRADING_WORKER", "")
        )
    ):
        raise ValueError(
            "Manual execution needs a human terminal, isolated testnet DB, dedicated worker and explicit flags"
        )
    if any(
        key
        for key in ("DECIBEL_GEOMI_MAINNET_API_KEY", "HUB_TRADING_MANAGED_KEYS")
        if env.get(key)
    ):
        raise ValueError(
            "Production trading credentials/inventory are not allowed in this manual process"
        )


def _parser():
    p = argparse.ArgumentParser(
        description="Prepare and optionally execute exactly one explicit two-leg native testnet canary"
    )
    p.add_argument(
        "--user-id", type=int, required=True, help="existing verified testnet admin"
    )
    p.add_argument(
        "--recover-id",
        help="read-only exact original fills and current obligations; never resubmit",
    )
    p.add_argument("--risex-binding")
    p.add_argument("--decibel-binding")
    p.add_argument("--symbol")
    p.add_argument("--side", choices=("BUY", "SELL"), help="RISEx first-leg direction")
    p.add_argument("--quantity", help="exact common-lot base quantity")
    p.add_argument(
        "--reference-cap",
        type=int,
        help="reference quote notional cap, up to 100 USDC per leg",
    )
    p.add_argument("--slippage-bps", type=int)
    return p


def _consent(text, expected):
    return isinstance(text, str) and text.strip() == expected


def _close_id(rid, index):
    return sha256(f"native-testnet-manual-close:{rid}:{index}".encode()).hexdigest()[
        :32
    ]


async def _close_known(plan_id, plan, executors, journal, prior, cap, slippage):
    from .catalog import NativeVenueError
    from .hedge_contract import native_ioc_bound

    # Review only verified exact original residuals. This runner never
    # cancels protection, liquidates unrelated positions or closes unknowns.
    rows = []
    for executor, leg in zip(executors, plan.legs):
        ps, orders = await executor.evidence.obligations()
        m = leg.mark.market
        if orders or (ps and set(ps) != {m.symbol}):
            raise NativeVenueError(
                "Manual cleanup requires no unrelated position or open orders"
            )
        residual = ps[m.symbol][0] if ps else Decimal(0)
        if residual and ((residual > 0) != leg.buy or abs(residual) > leg.quantity):
            raise NativeVenueError(
                "Manual cleanup residual does not match the supervised entry"
            )
        rows.append(residual)
    print("Independently observed residuals:", [str(x) for x in rows], flush=True)
    if not any(rows):
        return True
    if not _consent(
        await asyncio.to_thread(
            input, f"To separately authorize reduce-only cleanup type CLOSE {plan_id}: "
        ),
        f"CLOSE {plan_id}",
    ):
        return False
    deadline = _clock_ms() + 30_000
    previous = prior
    for ix, (executor, leg, expected_qty) in enumerate(zip(executors, plan.legs, rows)):
        mark = leg.mark.market
        ps, orders = await executor.evidence.obligations()
        if (
            await executor.evidence.account_scope() != leg.owner_scope
            or orders
            or (ps and set(ps) != {mark.symbol})
            or (ps[mark.symbol][0] if ps else 0) != expected_qty
        ):
            raise NativeVenueError(
                "Position or venue ownership changed before reduce-only cleanup"
            )
        nxt = "CLOSE_FIRST_SENDING" if ix == 0 else "CLOSE_SECOND_SENDING"
        if _clock_ms() >= deadline or not await journal.transition(
            plan_id, previous, nxt
        ):
            raise NativeVenueError(
                "Cleanup confirmation or durable owner fence no longer valid"
            )
        previous = nxt
        if not expected_qty:
            continue
        if (await executor.evidence.accounts.public.catalog()).resolve(
            mark.symbol
        ) != mark:
            raise NativeVenueError(
                "Native market changed before planned reduce-only cleanup"
            )
        started = _clock_ms()
        latest = await executor.evidence.accounts.public.get_mark_price_exact(
            mark.symbol
        )
        buy = expected_qty < 0
        bound = native_ioc_bound(mark, latest, buy=buy, slippage_bps=slippage)
        if (
            _clock_ms() - started > 3000
            or _clock_ms() >= deadline
            or abs(expected_qty) * max(latest, bound) > cap
            or mark.size_lots(abs(expected_qty)) * mark.lot != abs(expected_qty)
        ):
            raise NativeVenueError(
                "Cleanup mark, cap or exact reduce-only lot is not safe"
            )
        result = await executor.place_order(
            mark.symbol,
            "BUY" if buy else "SELL",
            "LIMIT",
            timeInForce="IOC",
            quantity=abs(expected_qty),
            price=bound,
            newClientOrderId=_close_id(plan_id, ix),
            reduceOnly=True,
        )
        if (
            result.get("status") != "FILLED"
            or result.get("reduceOnly") is not True
            or Decimal(result["executedQty"]) != abs(expected_qty)
        ):
            raise NativeVenueError(
                "Close was not proven complete; no further cleanup while uncertain"
            )
        await executor.evidence.verify_checkpoint({})
    for executor in executors:
        await executor.evidence.verify_checkpoint({})
    return await journal.transition(plan_id, previous, "FLAT")


async def _run(args):
    # No DB, secret or wallet access before CLI terminal and mode validation.
    from datetime import datetime, timezone
    import aiohttp
    from sqlalchemy import select
    from api.database import AsyncSessionLocal
    from api.models import ApiKey, TradingAccountOwner, User
    from api.native_canary_journal import FencedCanaryJournal, plan_record
    from api.native_wallet_operator_relay import OperatorRelay
    from api.native_wallet_operator_store import OperatorAuditStore
    from api.native_wallet_store import WalletStore
    from api.security import decrypt_data
    from bot_module.trading_ownership import OwnedExecutor, TradingOwnership
    from .catalog import NativeVenueError, network_for
    from .hedge_contract import VerifiedMark
    from .manual_canary import prepare_manual_canary
    from .manual_execution import execute_supervised_testnet_pair
    from .ownership_bridge import account_scope
    from .risex_operator import OPERATOR
    from .runtime import prepare_native_worker

    if (
        args.user_id < 1
        or not all(
            re.fullmatch(r"[0-9a-f]{32}", b)
            for b in (args.risex_binding, args.decibel_binding)
        )
        or args.risex_binding == args.decibel_binding
    ):
        raise NativeVenueError(
            "An exact testnet admin and two distinct binding IDs are required"
        )
    uid = args.user_id
    worker = os.environ["HUB_TRADING_WORKER"]
    keys = {
        int(item)
        for item in os.environ.get("HUB_TRADING_NATIVE_TESTNET_KEYS", "").split(",")
        if item
    }
    if len(keys) != 2 or min(keys) < 1:
        raise NativeVenueError("Exactly two isolated testnet keys must be allowlisted")
    async with AsyncSessionLocal() as db:
        if db.get_bind().dialect.name != "postgresql":
            raise NativeVenueError(
                "Manual canary requires existing PostgreSQL ownership infrastructure"
            )
        if not await db.scalar(
            select(User.id).where(
                User.id == uid, User.role == "admin", User.is_active.is_(True)
            )
        ):
            raise NativeVenueError(
                "Canary owner must be an active testnet administrator"
            )
        inventory = []
        for venue, bid in (
            ("risex", args.risex_binding),
            ("decibel", args.decibel_binding),
        ):
            network = network_for(venue + "_testnet")
            row = await WalletStore(db).verified_row(
                uid, bid, network, int(time.time()) + 600
            )
            if not row or row["fee_units"] != 0 or row["runtime_key_id"] not in keys:
                raise NativeVenueError(
                    "Canary requires both inventoried testnet bindings with builder fee set to zero"
                )
            slot = await db.get(TradingAccountOwner, row["runtime_key_id"])
            key = await db.get(ApiKey, row["runtime_key_id"])
            expected = account_scope(network, row["account"])
            if (
                not key
                or key.exchange != venue + "_testnet"
                or key.user_id != uid
                or not key.is_active
                or not slot
                or slot.worker != worker
                or slot.user_id != uid
                or slot.account_scope != expected
                or slot.state not in {"assigned", "inactive"}
                or slot.token
                or slot.requested_worker is not None
                or (slot.checkpoint or {}).get("active_positions")
            ):
                raise NativeVenueError(
                    "Both isolated keys must first be assigned flat to the dedicated stopped worker"
                )
            inventory.append((network, dict(row), expected, slot.generation))

    owners = []
    executors = []
    async with aiohttp.ClientSession(trust_env=False) as io:

        async def operator(notional):
            async with AsyncSessionLocal() as db:
                return await OperatorRelay(
                    WalletStore(db), io, uid=uid, audit=OperatorAuditStore(db)
                ).current_for_canary(args.risex_binding, notional)

        def fresh_binding(network, key):
            async def unchanged(record):
                async with AsyncSessionLocal() as db:
                    row = await WalletStore(db).linked_worker(
                        uid, key, network, int(time.time())
                    )
                    return bool(
                        row
                        and all(
                            record[f] == row[f]
                            for f in (
                                "id",
                                "owner",
                                "account",
                                "delegate",
                                "fee_units",
                                "sealed_key",
                                "expires_at",
                            )
                        )
                    )

            return unchanged

        async def rise_budget(scope, addr):
            if (
                addr != OPERATOR
                or scope.network != inventory[0][0]
                or scope.account != inventory[0][1]["account"]
            ):
                raise NativeVenueError("Manual worker RISEx OperatorHub scope mismatch")
            return await operator("1")

        try:
            for net, row, scope, generation in inventory:
                key = row["runtime_key_id"]
                owner = TradingOwnership(uid, key, worker, account_scope=scope)
                if not await owner.claim(expected_generation=generation):
                    raise NativeVenueError(
                        "Dedicated canary owner changed; nothing submitted"
                    )
                owners.append(owner)
                adapter, evidence = await prepare_native_worker(
                    row,
                    exchange=net.venue + "_testnet",
                    user_id=uid,
                    key_id=key,
                    session=io,
                    decrypt=decrypt_data,
                    verify_current=fresh_binding(net, key),
                    operator_budget_reader=rise_budget
                    if net.venue == "risex"
                    else None,
                )
                exec = OwnedExecutor(adapter, owner, evidence)
                executors.append(exec)
                await owner.start(evidence)

            async def mark(exec):
                p = exec.evidence.accounts.public
                m = (await p.catalog()).resolve(args.symbol)
                return VerifiedMark(
                    p.network, m, await p.get_mark_price_exact(m.symbol), _clock_ms()
                )

            marks = await asyncio.gather(*(mark(e) for e in executors))
            plan = await prepare_manual_canary(
                marks,
                tuple(e.evidence for e in executors),
                expected_scopes=tuple(o.account_scope for o in owners),
                durable_ids=(uuid4().hex, uuid4().hex),
                buy_first=args.side == "BUY",
                target_size=args.quantity,
                slippage_bps=args.slippage_bps,
                max_reference_notional_usdc=args.reference_cap,
                clock_ms=_clock_ms,
                env=os.environ,
            )

            async def check_decibel_depth():
                leg = plan.legs[1]
                stream = executors[1].evidence.accounts.public
                book = await stream.get_decibel_testnet_depth_exact(
                    leg.mark.market.symbol
                )
                available = sum(
                    Decimal(amount)
                    for price, amount in (book["a"] if leg.buy else book["b"])
                    if (
                        Decimal(price) <= leg.bound
                        if leg.buy
                        else Decimal(price) >= leg.bound
                    )
                )
                if available < leg.quantity:
                    raise NativeVenueError(
                        "Fresh Decibel bid/ask cannot satisfy the authorized hedge IOC"
                    )

            await check_decibel_depth()
            await operator(plan.reference_notionals_usdc[0] * 2)
            journal = FencedCanaryJournal(
                AsyncSessionLocal, tuple(owners), clock_ms=_clock_ms
            )
            rid, deadline = uuid4().hex, plan.checked_at_ms + 60_000
            if not await journal.prepare(rid, plan, deadline):
                raise NativeVenueError(
                    "Manual canary plan could not be bound to both owner generations"
                )
            print(
                json.dumps(
                    {
                        "testnet_plan": rid,
                        "expires_ms": deadline,
                        **plan_record(plan, owners),
                    },
                    indent=2,
                ),
                flush=True,
            )
            print(
                "Confirm test collateral and venue dashboards. Second leg is not sent after unknown/partial first.",
                flush=True,
            )
            if not _consent(
                await asyncio.to_thread(
                    input, f"To send exactly this pair type EXECUTE {rid}: "
                ),
                f"EXECUTE {rid}",
            ):
                print("No order sent.", flush=True)
                flat = True
            else:

                async def recheck_operator(_index, _leg):
                    await asyncio.gather(
                        operator(plan.reference_notionals_usdc[0] * 2),
                        check_decibel_depth(),
                    )

                try:
                    outcome = await execute_supervised_testnet_pair(
                        rid,
                        plan,
                        tuple(executors),
                        journal,
                        deadline_ms=deadline,
                        clock_ms=_clock_ms,
                        env=os.environ,
                        verify_before_write=recheck_operator,
                    )
                    print("Read-only terminal evidence:", outcome, flush=True)
                except Exception:
                    row = await journal.get(rid)
                    # Never send or flatten from an unknown state. Even a
                    # risk-reducing action needs separate reviewed evidence.
                    if not row or row["state"] != "FIRST_STOPPED":
                        print(
                            f"Attempt {rid}: stop. Reconcile original IDs and scope; never resubmit.",
                            flush=True,
                        )
                        raise
                    print(
                        "First leg was definitely incomplete; second not sent.",
                        flush=True,
                    )
                row = await journal.get(rid)
                flat = bool(
                    row
                    and row["state"] in {"MATCHED", "UNBALANCED", "FIRST_STOPPED"}
                    and await _close_known(
                        rid,
                        plan,
                        executors,
                        journal,
                        row["state"],
                        args.reference_cap,
                        args.slippage_bps,
                    )
                )
            if flat:

                async def empty():
                    return {}

                for e in executors:
                    await e.evidence.verify_checkpoint({})
                    if not await e.owner.drain(e.evidence, empty, require_flat=True):
                        raise NativeVenueError(
                            "Cannot release the manual fence before confirming a clean drain"
                        )
                    await e.owner.save_checkpoint({}, datetime.now(timezone.utc))
                    await e.owner.finish_handoff()
            else:
                for o in owners:
                    await o.quarantine()
                print(
                    f"Attempt {rid}: manual fences quarantined; no automatic cleanup.",
                    flush=True,
                )
        except BaseException:
            for o in owners:
                await o.quarantine()
            raise
        finally:
            for e in executors:
                await e.executor.close()


def main():
    args = _parser().parse_args()
    try:
        _enable(os.environ, terminal=sys.stdin.isatty())
        if args.recover_id:
            if not re.fullmatch(r"[0-9a-f]{32}", args.recover_id):
                raise ValueError("Invalid original canary ID")
            from .manual_recovery import read_canary

            report = asyncio.run(
                read_canary(
                    args.user_id,
                    os.environ["HUB_TRADING_WORKER"],
                    args.recover_id,
                    _close_id,
                )
            )
            print(json.dumps(report, default=str, indent=2))
        else:
            if not all(
                (
                    args.risex_binding,
                    args.decibel_binding,
                    args.symbol,
                    args.side,
                    args.quantity,
                    args.reference_cap,
                    args.slippage_bps,
                )
            ):
                raise ValueError(
                    "Supply both testnet binding IDs and all exact order bounds"
                )
            asyncio.run(_run(args))
    except (ValueError, RuntimeError, OSError, KeyboardInterrupt) as exc:
        # Do not print third-party payloads that could contain signatures.
        print(
            f"Manual testnet canary stopped ({type(exc).__name__}). Check the isolated operator runbook and journal.",
            file=sys.stderr,
        )
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
