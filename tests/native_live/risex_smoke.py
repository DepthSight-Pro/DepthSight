"""Explicit RISEx Testnet integration smoke, never imported by pytest/CI.

Read-only mode needs only the owner and API delegate. Write mode additionally
requires the existing verified binding and durable, dedicated Testnet worker.
No live-account bootstrapping, owner signatures, or automatic journal repairs.
"""

from __future__ import annotations

import argparse
import asyncio
from contextlib import aclosing
from datetime import datetime, timezone
from decimal import Decimal
import getpass
import os
import re
import sys
import time
from uuid import uuid4

import aiohttp
from eth_account import Account

from bot_module.exchanges.native.accounts import NativeAccounts
from bot_module.exchanges.native.adapter import NativePerpAdapter
from bot_module.exchanges.native.catalog import (
    NativeReadUnavailable,
    decimal,
    network_for,
)
from bot_module.exchanges.native.hedge_contract import native_ioc_bound
from bot_module.exchanges.native.order_evidence import NativeOrderEvidence
from bot_module.exchanges.native.public import NativePublicMarket
from bot_module.exchanges.native.signing import (
    evm_address,
    risex_permit,
    risex_client_id,
)
from bot_module.exchanges.native.wallet_protocol import OwnerProtocol

NET = network_for("risex_testnet")
MAX_NOTIONAL = Decimal("25")
MAX_SLIPPAGE = 100


class Blocked(RuntimeError):
    """A prerequisite is unproven; no new order may be sent."""


def require(value, message):
    if not value:
        raise Blocked(message)


def emit(stage, status, **detail):
    # Callers supply only numeric/public market fields and static labels.
    print(stage, status, detail, flush=True)


def credentials(env, *, prompt=False):
    require(
        env.get("DEX_RISEX_SMOKE") == "read-only-testnet",
        "Set DEX_RISEX_SMOKE=read-only-testnet explicitly",
    )
    require(
        env.get("ACTIVE_TRADING_ENVIRONMENT", "testnet").lower() == "testnet"
        and env.get("HUB_NATIVE_MAINNET_TRADING", "false").lower() == "false"
        and not env.get("HUB_TRADING_MANAGED_KEYS")
        and env.get("DEPTH_NATIVE_BUILDER_FEE_CREDIT_ENABLED", "").lower()
        in ("", "0", "false"),
        "Mainnet/production rewards/managed inventory are prohibited",
    )
    owner = evm_address(env.get("DEX_RISEX_TESTNET_OWNER", ""))
    secret = (
        getpass.getpass("RISEx Testnet API delegate (hidden): ")
        if prompt
        else env.get("DEX_RISEX_TESTNET_API_KEY", "")
    )
    require(
        re.fullmatch(r"0x[0-9a-fA-F]{64}", secret),
        "DEX_RISEX_TESTNET_API_KEY is required (only the delegate)",
    )
    try:
        delegate = evm_address(Account.from_key(secret).address)
    except ValueError:
        raise Blocked("Invalid API delegate") from None
    require(owner != delegate, "Owner wallet private keys are prohibited")
    return owner, delegate, secret


def mutation_settings(env, args, owner):
    require(
        env.get("DEX_RISEX_SMOKE_WRITES") == "isolated-verified-testnet-only"
        and env.get("ACTIVE_TRADING_ENVIRONMENT") == "testnet"
        and env.get("DEPTH_NATIVE_TESTNET_RUNTIME") == "verified-binding-only"
        and env.get("HUB_TRADING_OWNERSHIP") == "native-testnet"
        and env.get("HUB_TRADING_AUTOSCALE", "false") == "false"
        and env.get("HUB_NATIVE_TESTNET_TRADING", "false") == "false"
        and env.get("HUB_NATIVE_MAINNET_TRADING", "false") == "false"
        and re.fullmatch(
            r"native-smoke-[a-z0-9-]{1,36}", env.get("HUB_TRADING_WORKER", "")
        )
        and re.fullmatch(
            r"[A-Za-z0-9_-]+testnet[A-Za-z0-9_-]*", env.get("POSTGRES_DB", "")
        )
        and env.get("DEX_RISEX_SMOKE_DB") == env.get("POSTGRES_DB"),
        "Writes need an isolated Testnet DB and stopped dedicated owner worker",
    )
    require(
        evm_address(env.get("DEX_RISEX_SMOKE_ISOLATED_ACCOUNT", "")) == owner,
        "Confirm this is an isolated account with no other running strategy/terminal",
    )
    require(
        args.user_id
        and args.user_id > 0
        and args.binding_id
        and re.fullmatch(r"[0-9a-f]{32}", args.binding_id)
        and args.key_id
        and args.key_id > 0
        and env.get("HUB_TRADING_NATIVE_TESTNET_KEYS") == str(args.key_id),
        "Exactly one verified Testnet inventory key and binding must be selected",
    )
    require(
        1 <= args.slippage_bps <= MAX_SLIPPAGE,
        "Testnet IOC cap must be 1–100 bps for this smoke",
    )


async def fresh_book(public, symbol):
    async with (
        asyncio.timeout(12),
        aclosing(public.stream_public(symbol, "depth")) as stream,
    ):
        async for snap in stream:
            if (
                snap["s"] != symbol
                or not snap["a"]
                or not snap["b"]
                or not -1000 <= time.time_ns() // 1_000_000 - int(snap["E"]) <= 3000
            ):
                continue
            bid, ask = decimal(snap["b"][0][0]), decimal(snap["a"][0][0])
            if 0 < bid < ask:
                return snap
    raise Blocked("No fresh two-sided RISEx Testnet order book")


async def read_retry(label, call):
    # Reads only, bounded. Never retry a signed trade request or mutation.
    for attempt in range(2):
        try:
            return await call()
        except NativeReadUnavailable:
            if attempt:
                raise Blocked(
                    f"{label}: transient read unavailable after two attempts"
                ) from None
            await asyncio.sleep(1)


async def observations(public, owner, delegate, secret, symbol):
    require(public.network == NET, "Testnet endpoint must match pinned network")
    protocol = OwnerProtocol(NET, public._http(), policy=None, public=public)
    verified_owner, account, verified_delegate, _ = await read_retry(
        "delegate authorization",
        lambda: protocol.verify_imported_delegate(owner, secret, int(time.time())),
    )
    require(
        (verified_owner, account, verified_delegate) == (owner, owner, delegate),
        "Delegation identity mismatch",
    )
    domain, router, anchor, index = await read_retry(
        "authorization domain/config/nonce", lambda: protocol._rise_context(owner)
    )
    now = int(time.time())
    # Validate the exact venue EIP-712 domain/target/nonce. Never transmit a
    # dummy signature as a trade or claim signed execution from this check.
    risex_permit(
        NET,
        domain=domain,
        router=router,
        account=owner,
        action_hash=bytes(32),
        nonce_anchor=anchor,
        nonce_bit=index,
        expiry=now + 30,
        now=now,
    )
    emit("delegation_and_domain", "PASS")
    accounts = NativeAccounts(public, account=owner, owner_wallet=owner)
    adapter = NativePerpAdapter(accounts)
    evidence = NativeOrderEvidence(adapter)
    first = await read_retry("first account obligations", evidence.obligations)
    await asyncio.sleep(1)
    second = await read_retry("second account obligations", evidence.obligations)
    require(first == second, "Account changed between complete snapshots")
    emit("account_obligations", "PASS", positions=len(second[0]), orders=len(second[1]))
    balance = await read_retry("USDC balance", adapter.get_account_balance)
    free = decimal(balance["USDC"]["free"])
    require(free >= 0, "Invalid USDC free collateral")
    emit("balance", "PASS", positive=free > 0)
    market = (await public.catalog()).resolve(symbol)
    require(market.active and market.quote == "USDC", "Required perpetual is inactive")
    mark = await public.get_mark_price_exact(market.symbol)
    book = await fresh_book(public, market.symbol)
    bid, ask = decimal(book["b"][0][0]), decimal(book["a"][0][0])
    emit(
        "book", "PASS", symbol=market.symbol, spread_bps=str((ask - bid) / mark * 10000)
    )
    return second, free, market, mark, book


def plan(market, mark, book, balance, slippage_bps):
    require(
        1 <= slippage_bps <= MAX_SLIPPAGE, "Testnet smoke IOC cap must be 1–100 bps"
    )
    # Tiny exact minimum-lot cycle only. Never widen the cap to chase liquidity.
    qty = market.size_lots(market.minimum) * market.lot
    require(qty == market.minimum, "Minimum cannot be represented in native lots")
    buy = native_ioc_bound(
        market, mark, buy=True, slippage_bps=slippage_bps, testnet=True
    )
    sell = native_ioc_bound(
        market, mark, buy=False, slippage_bps=slippage_bps, testnet=True
    )
    require(
        qty * max(buy, mark) <= min(MAX_NOTIONAL, balance / 2),
        "Minimum notional exceeds smoke cap or collateral reserve",
    )
    for side, bound, levels in (("BUY", buy, book["a"]), ("SELL", sell, book["b"])):
        available = sum(
            (
                decimal(size)
                for px, size in levels
                if (decimal(px) <= bound if side == "BUY" else decimal(px) >= bound)
            ),
            Decimal(0),
        )
        require(available >= qty, "Not enough two-sided liquidity inside the IOC cap")
    return qty, buy, sell


async def rpc(io, method, params):
    from bot_module.exchanges.native.risex_operator import RPC_URL

    require(
        method
        in {
            "eth_chainId",
            "eth_getBlockByNumber",
            "eth_call",
            "eth_getStorageAt",
            "eth_getCode",
            "eth_getBlockByHash",
        },
        "Only pinned Testnet read-only JSON-RPC methods allowed",
    )
    async with io.post(
        RPC_URL,
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        timeout=aiohttp.ClientTimeout(total=10),
        allow_redirects=False,
    ) as response:
        require(response.status == 200, "OperatorHub RPC read unavailable")
        result = await response.json()
        require("result" in result and result.get("error") is None, "RPC read failed")
        return result["result"]


async def wait_order(accounts, symbol, order_id, statuses):
    # Exact ID reads. An indexer delay is not a signal to replay a mutation.
    async with asyncio.timeout(20):
        while True:
            row = await accounts.order(symbol, order_id)
            if row and row["status"] in statuses:
                return row
            await asyncio.sleep(0.5)


def client_matches(accounts, cid, row):
    scope = ":".join((NET.venue, NET.name, str(NET.chain_id), accounts.account))
    return str(row.get("clientOrderId")) == str(risex_client_id(scope, cid))


async def run_cycle(executor, evidence, public, args):
    accounts = evidence.accounts
    symbol = args.symbol
    market = (await public.catalog()).resolve(symbol)
    symbol = market.symbol
    mark = await public.get_mark_price_exact(symbol)
    book = await fresh_book(public, symbol)
    free = decimal((await executor.get_account_balance())["USDC"]["free"])
    qty, buy_bound, _ = plan(market, mark, book, free, args.slippage_bps)
    # Existing allowance—not a new owner approval—must cover stop protection.
    stop_price = market.price_ticks(mark * Decimal("0.95"), buy=False) * market.tick
    await executor.check_entry_protection(symbol, qty, buy_bound, stop_price)
    await evidence.verify_checkpoint({})

    # No opening maker order: even post-only can fill while waiting for a
    # cancel, leaving a position before any protection is established. Opening
    # GTC/partial/cancel behavior is exercised in the deterministic wire rig.

    # Recheck grant and then account/quotes/collateral immediately before
    # funding risk. All submissions still use a hard price cap.
    await evidence.verify_checkpoint({})
    free = decimal((await executor.get_account_balance())["USDC"]["free"])
    mark = await public.get_mark_price_exact(symbol)
    qty, bound, _ = plan(
        market, mark, await fresh_book(public, symbol), free, args.slippage_bps
    )
    require(
        bound <= buy_bound,
        "Market moved above independently verified stop allowance; no trade",
    )
    entry_client = "smk-" + uuid4().hex[:24]
    # A partial minimum-lot IOC can strand exposure below the venue minimum.
    # Use bounded FOK in that case; actual partial IOC is tested offline.
    tif = "FOK" if market.minimum > market.lot else "IOC"
    emit("entry", "SUBMITTING", client=entry_client, tif=tif)
    entry = await executor.place_order(
        symbol,
        "BUY",
        "LIMIT",
        timeInForce=tif,
        quantity=qty,
        price=bound,
        newClientOrderId=entry_client,
    )
    emit("entry", "ACKNOWLEDGED", order=entry["orderId"])
    row = await wait_order(
        accounts, symbol, entry["orderId"], {"FILLED", "CANCELED", "EXPIRED"}
    )
    require(
        client_matches(accounts, entry_client, row)
        and row["symbol"] == symbol
        and row["side"] == "BUY"
        and row["reduceOnly"] is False
        and decimal(row["origQty"]) == qty,
        "Entry order identity/terms mismatch",
    )
    position_qty = decimal(row["executedQty"])
    if not position_qty:
        await evidence.verify_checkpoint({})
        return False  # Explicit BLOCKED; no repeated entry on illiquid Testnet.
    require(
        0 < position_qty <= qty
        and market.size_lots(position_qty) * market.lot == position_qty,
        "Entry size cannot support exact protective order; reconcile original fill",
    )
    # Independent execution and current position, not the submit ACK.
    # Allow only a bounded read-model delay; never resend the entry. Arm
    # protection immediately once exact quantity and identity are visible.
    async with asyncio.timeout(8):
        while True:
            state, orders = await evidence.obligations()
            if (
                set(state) == {symbol}
                and state[symbol][0] == position_qty
                and not orders
            ):
                break
            require(
                not state and not orders,
                "Entry obligations conflict with acknowledged fill",
            )
            await asyncio.sleep(0.3)
    # Real conditional stop, then normal reduce-only TP, and replace TP.
    # Keep SL live until closing is independently confirmed.
    mark = await public.get_mark_price_exact(symbol)
    trigger = market.price_ticks(mark * Decimal("0.95"), buy=False) * market.tick
    sl_client = "smk-" + uuid4().hex[:24]
    emit("conditional_stop", "SUBMITTING", client=sl_client)
    sl = await executor.place_order(
        symbol,
        "SELL",
        "STOP_MARKET",
        stopPrice=trigger,
        quantity=position_qty,
        reduceOnly=True,
        newClientOrderId=sl_client,
    )
    emit("conditional_stop", "ACKNOWLEDGED", order=sl["orderId"])
    confirm = await wait_order(
        accounts, symbol, sl["orderId"], {"NEW", "TRIGGERED", "FILLED", "CANCELED"}
    )
    require(
        confirm["status"] == "NEW"
        and confirm.get("isAlgo") is True
        and decimal(confirm["origQty"]) == position_qty
        and decimal(confirm["triggerPrice"]) == trigger
        and confirm["reduceOnly"] is True,
        "Conditional stop not confirmed exactly",
    )
    emit("conditional_stop", "PASS", order=sl["orderId"])
    # Use the actual safe replacement route, not a cancel-first sequence.
    protected_state, _ = await evidence.obligations()
    require(protected_state == state, "Position changed after arming stop")
    mark = await public.get_mark_price_exact(symbol)
    replacement_trigger = (
        market.price_ticks(mark * Decimal("0.96"), buy=False) * market.tick
    )
    if replacement_trigger == trigger:
        replacement_trigger += market.tick
    emit("conditional_stop_replaced", "SUBMITTING", previous_order=sl["orderId"])
    changed = await executor.replace_native_stop(
        symbol, sl["orderId"], state[symbol], replacement_trigger
    )
    require(changed and changed[0] != sl["orderId"], "Updated stop not proven")
    new_ref, _ = changed
    sl = {"orderId": new_ref}
    emit("conditional_stop_replaced", "PASS", order=new_ref)

    # History may lag the exact entry and stop. Do not delay initial
    # protection to wait for your trade history.
    fills = await executor.get_my_trades(symbol, limit=100)
    exact_fills = [x for x in fills if str(x["order"]) == str(row["orderId"])]
    require(
        sum((decimal(x["amount"]) for x in exact_fills), Decimal(0)) == position_qty,
        "Entry fill history is not complete; known stop remains armed",
    )
    emit("entry_fill_history", "PASS", filled=str(position_qty), fills=len(exact_fills))

    async def take(multiplier):
        observed_positions, observed_orders = await evidence.obligations()
        require(
            observed_positions == protected_state
            and set(observed_orders) == {(symbol, True, str(sl["orderId"]))},
            "Position or protected obligations changed before limit TP",
        )
        px = (
            market.price_ticks(
                (await public.get_mark_price_exact(symbol)) * multiplier, buy=False
            )
            * market.tick
        )
        cid = "smk-" + uuid4().hex[:24]
        emit("take_profit", "SUBMITTING", client=cid)
        tp = await executor.place_order(
            symbol,
            "SELL",
            "LIMIT",
            timeInForce="POST_ONLY",
            quantity=position_qty,
            price=px,
            reduceOnly=True,
            newClientOrderId=cid,
        )
        emit("take_profit", "ACKNOWLEDGED", order=tp["orderId"])
        exact = await wait_order(
            accounts, symbol, tp["orderId"], {"NEW", "FILLED", "CANCELED"}
        )
        require(
            exact["status"] == "NEW"
            and exact["reduceOnly"] is True
            and client_matches(accounts, cid, exact)
            and decimal(exact["origQty"]) == position_qty
            and decimal(exact["price"]) == px,
            "TP not confirmed; no speculative replace",
        )
        await executor.cancel_order(symbol, orderId=tp["orderId"])
        exact = await wait_order(
            accounts, symbol, tp["orderId"], {"CANCELED", "FILLED", "EXPIRED"}
        )
        require(
            exact["status"] == "CANCELED" and decimal(exact["executedQty"]) == 0,
            "TP cancellation was not independently confirmed",
        )
        observed_positions, observed_orders = await evidence.obligations()
        require(
            observed_positions == protected_state
            and set(observed_orders) == {(symbol, True, str(sl["orderId"]))},
            "Position or protected obligations changed after TP cancel",
        )
        emit("take_profit_place_cancel", "PASS", order=tp["orderId"])

    await take(Decimal("1.05"))
    await take(Decimal("1.04"))
    state, orders = await evidence.obligations()
    require(
        state.get(symbol, (0,))[0] == position_qty
        and set(state) == {symbol}
        and set(orders) == {(symbol, True, str(sl["orderId"]))},
        "Unexpected exposure/orders before exact close",
    )
    mark = await public.get_mark_price_exact(symbol)
    book = await fresh_book(public, symbol)
    close_bound = native_ioc_bound(
        market, mark, buy=False, slippage_bps=args.slippage_bps, testnet=True
    )
    available = sum(
        (decimal(sz) for px, sz in book["b"] if decimal(px) >= close_bound), Decimal(0)
    )
    require(
        available >= position_qty and position_qty * mark <= MAX_NOTIONAL,
        "Insufficient close liquidity; keep known stop and reconcile manually",
    )
    close_client = "smk-" + uuid4().hex[:24]
    emit("close", "SUBMITTING", client=close_client)
    close = await executor.place_order(
        symbol,
        "SELL",
        "LIMIT",
        timeInForce="IOC",
        quantity=position_qty,
        price=close_bound,
        reduceOnly=True,
        newClientOrderId=close_client,
    )
    emit("close", "ACKNOWLEDGED", order=close["orderId"])
    row = await wait_order(
        accounts, symbol, close["orderId"], {"FILLED", "CANCELED", "EXPIRED"}
    )
    require(
        row["status"] == "FILLED"
        and decimal(row["executedQty"]) == position_qty
        and client_matches(accounts, close_client, row)
        and row["reduceOnly"] is True,
        "Close not proved complete; no second close submission",
    )
    state, orders = await evidence.obligations()
    require(
        not state and set(orders) <= {(symbol, True, str(sl["orderId"]))},
        "Unexpected residual obligations after close",
    )
    if orders:
        await executor.cancel_order(symbol, orderId=sl["orderId"], is_algo_order=True)
    await evidence.verify_checkpoint({})
    emit("close_and_cleanup", "PASS", order=close["orderId"])
    return True


async def signed_smoke(io, public, args, owner_wallet, delegate, secret, preflight):
    """Real writes only through a selected verified binding and durable PG owner."""
    obligations, free, market, mark, book = preflight
    require(not obligations[0] and not obligations[1], "Account not flat: no writes")
    plan(market, mark, book, free, args.slippage_bps)
    from sqlalchemy import select
    from api.database import AsyncSessionLocal
    from api.models import ApiKey, TradingAccountOwner, TradingOrderWrite, User
    from api.native_wallet_store import WalletStore
    from bot_module.exchanges.native.ownership_bridge import account_scope
    from bot_module.exchanges.native.risex_operator import RiseOperatorReader
    from bot_module.exchanges.native.runtime import prepare_native_worker
    from bot_module.trading_ownership import OwnedExecutor, TradingOwnership

    scope = account_scope(NET, owner_wallet)
    worker = os.environ["HUB_TRADING_WORKER"]
    async with AsyncSessionLocal() as db:
        require(
            db.get_bind().dialect.name == "postgresql",
            "Real durable PostgreSQL fence required",
        )
        user = await db.get(User, args.user_id)
        key = await db.get(ApiKey, args.key_id)
        slot = await db.get(TradingAccountOwner, args.key_id)
        require(
            user
            and user.role == "admin"
            and user.is_active
            and key
            and key.is_active
            and key.user_id == args.user_id
            and key.exchange == "risex_testnet"
            and slot
            and slot.user_id == args.user_id
            and slot.account_scope == scope
            and slot.worker == worker
            and slot.state in {"assigned", "inactive"}
            and not slot.token
            and not slot.requested_worker
            and not (slot.checkpoint or {}).get("active_positions"),
            "Account is not assigned flat to the isolated stopped worker",
        )
        row = await WalletStore(db).verified_row(
            args.user_id, args.binding_id, NET, int(time.time())
        )
        require(
            row
            and row["owner"] == owner_wallet
            and row["account"] == owner_wallet
            and row["delegate"] == delegate
            and row["runtime_key_id"] == args.key_id
            and row["fee_units"] == 0
            and not row["builder"],
            "Verified Testnet binding does not match provided delegate or fee policy",
        )
        pending = await db.scalar(
            select(TradingOrderWrite)
            .where(
                TradingOrderWrite.api_key_id == args.key_id,
                TradingOrderWrite.resolved_at.is_(None),
            )
            .limit(1)
        )
        require(not pending, "Unresolved durable writes: no smoke")
        binding, generation = dict(row), slot.generation

    async def fresh_binding(record):
        async with AsyncSessionLocal() as db:
            current = await WalletStore(db).linked_worker(
                args.user_id, args.key_id, NET, int(time.time())
            )
            return bool(
                current
                and all(
                    current[f] == record[f]
                    for f in (
                        "id",
                        "owner",
                        "account",
                        "delegate",
                        "fee_units",
                        "sealed_key",
                        "expires_at",
                        "builder",
                    )
                )
            )

    reader = RiseOperatorReader(lambda method, params: rpc(io, method, params), public)

    async def budget(bound_scope, operator):
        return await reader.read_existing(bound_scope, operator)

    adapter, evidence = await prepare_native_worker(
        binding,
        exchange="risex_testnet",
        user_id=args.user_id,
        key_id=args.key_id,
        session=io,
        decrypt=lambda _: secret,
        verify_current=fresh_binding,
        operator_budget_reader=budget,
    )
    owned = TradingOwnership(args.user_id, args.key_id, worker, account_scope=scope)
    require(
        await owned.claim(expected_generation=generation), "Owner generation changed"
    )
    executor = OwnedExecutor(adapter, owned, evidence)

    async def empty():
        return {}

    async def drain_flat():
        await evidence.verify_checkpoint({})
        require(
            await owned.drain(evidence, empty, require_flat=True),
            "Cannot prove clean drain",
        )
        await owned.save_checkpoint({}, datetime.now(timezone.utc))
        await owned.finish_handoff()

    started = False
    try:
        await owned.start(evidence)
        started = True
        complete = await run_cycle(executor, evidence, public, args)
        await drain_flat()
        return complete
    except BaseException:
        # A lost ACK, filled maker, triggered condition, partial close, or
        # unavailable read requires the original durable intent to be reviewed.
        # No wildcard cleanup, retries of signed submissions, or DB purges.
        if started:
            try:
                # If a read-only prerequisite failed after claim OR the
                # exact cycle settled flat, don't create a false quarantine.
                # The real drain rejects unresolved writes even if flat.
                await drain_flat()
            except Exception:
                await owned.quarantine()
        else:
            await owned.quarantine()
        raise


async def main(args):
    owner, delegate, secret = credentials(os.environ, prompt=args.secret_prompt)
    if args.writes:
        mutation_settings(os.environ, args, owner)
    async with aiohttp.ClientSession(trust_env=args.use_env_proxy) as io:
        public = NativePublicMarket("risex_testnet", session=io)
        result = await observations(public, owner, delegate, secret, args.symbol)
        if not args.writes:
            if any(result[0]):
                emit("signed_execution", "BLOCKED", reason="existing positions/orders")
            else:
                try:
                    plan(result[2], result[3], result[4], result[1], args.slippage_bps)
                except Blocked as exc:
                    emit("signed_execution", "BLOCKED", reason=str(exc))
                else:
                    emit(
                        "signed_execution",
                        "BLOCKED",
                        reason="read-only: isolated verified worker not enabled",
                    )
            return 0
        if await signed_smoke(io, public, args, owner, delegate, secret, result):
            emit("signed_execution", "PASS")
            return 0
        emit("signed_execution", "BLOCKED", reason="bounded entry zero-fill")
        return 2


def cli():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbol", default="BTCUSDT")
    parser.add_argument("--slippage-bps", type=int, default=100)
    parser.add_argument("--secret-prompt", action="store_true")
    parser.add_argument("--use-env-proxy", action="store_true")
    parser.add_argument("--writes", action="store_true")
    parser.add_argument("--user-id", type=int)
    parser.add_argument("--key-id", type=int)
    parser.add_argument("--binding-id")
    args = parser.parse_args()
    try:
        return asyncio.run(main(args))
    except Blocked as exc:
        # Static labels intentionally created by this module.
        emit("smoke", "BLOCKED", reason=str(exc))
        return 2
    except Exception as exc:
        # Never render API response bodies, URLs with account values, signed
        # payloads, raw DB errors, or credentials in either CLI mode.
        emit("smoke", "BLOCKED_OR_FAILED", error=type(exc).__name__)
        return 2


if __name__ == "__main__":
    sys.exit(cli())
