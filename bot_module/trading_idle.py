"""Read-only evidence required before an ordinary account can go dormant."""

import asyncio
import json
import logging
from decimal import Decimal

from sqlalchemy import or_, select

from api import models, security
from bot_module.exchanges import create_exchange_executor
from bot_module.trading_ownership import BinanceCheckpointExchange, mainnet_evidence

logger = logging.getLogger(__name__)
_STATE_FIELDS = (
    "active_positions",
    "running_strategies",
    "closing_managed_symbols",
    "strategy_runtime",
)
_FUTURES_EVIDENCE = {"binance", "bybit", "okx", "bitget", "weex", "hyperliquid"}


def has_obligations(snapshot):
    return any(snapshot.get(field) for field in _STATE_FIELDS)


async def durable_obligations(db, redis, user_id, key_id):
    saved = await redis.get(f"depthsight:controller:runtime_state:{user_id}:{key_id}")
    if not saved:
        saved = await redis.get(f"depthsight:controller:runtime_state:{user_id}")
    if saved and has_obligations(json.loads(saved)):
        return True
    owner = models.TradingAccountOwner
    order = models.TradingOrderWrite
    leg = models.TradingHedgeLeg
    close = models.TradingHedgeClose
    checks = (
        (owner, owner.user_id == user_id, owner.api_key_id == key_id),
        (
            order,
            order.user_id == user_id,
            order.api_key_id == key_id,
            order.resolved_at.is_(None),
        ),
        (leg, leg.user_id == user_id, leg.key_id == key_id),
        (
            close,
            close.user_id == user_id,
            close.target_key_id == key_id,
            close.acknowledged_at.is_(None),
        ),
    )
    # EXISTS keeps the transaction short and never loads the stored payloads.
    expressions = [
        select(model).where(*conditions).exists() for model, *conditions in checks
    ]
    return bool(await db.scalar(select(or_(*expressions))))


def _empty_lists(*responses):
    return all(isinstance(response, list) and not response for response in responses)


async def _spot_flat(executor):
    client = executor._exchange
    venue = executor.exchange_id
    if venue == "binance":
        return _empty_lists(
            await client.privateGetOpenOrders({}),
            await client.privateGetOpenOrderList({}),
        )
    if venue == "bitget":
        return _empty_lists(
            await client.fetch_open_orders(params={"type": "spot"}),
            await client.fetch_open_orders(params={"type": "spot", "stop": True}),
        )
    if venue == "okx":
        return _empty_lists(
            await client.fetch_open_orders(params={"type": "spot"}),
            *[
                await client.fetch_open_orders(params={"type": "spot", "ordType": kind})
                for kind in ("conditional", "oco", "trigger", "move_order_stop")
            ],
        )
    if venue == "bybit":
        return _empty_lists(
            *[
                await client.fetch_open_orders(
                    params={"category": "spot", "orderFilter": kind}
                )
                for kind in (
                    "Order",
                    "StopOrder",
                    "tpslOrder",
                    "OcoOrder",
                    "BidirectionalTpslOrder",
                )
            ],
        )
    # Other account/market combinations have no verified all-symbol spot probe.
    return False


async def _futures_flat(executor):
    venue = executor.exchange_id
    if venue == "binance":
        # Avoid the managed adapter's one-way restriction. Either position side
        # is sufficient to keep a controller awake.
        adapter = BinanceCheckpointExchange(executor, sandbox=executor.sandbox)
        positions = await adapter.request("positionRisk", {}, api="fapiPrivateV3")
        if not isinstance(positions, list) or any(
            not p["symbol"] or Decimal(str(p["positionAmt"])) != 0 for p in positions
        ):
            return False
        return _empty_lists(
            await adapter.request("openOrders", {}),
            await adapter.request("openAlgoOrders", {}),
        )
    if executor.sandbox or venue not in _FUTURES_EVIDENCE:
        return False
    positions, orders = await mainnet_evidence(
        executor, f"{venue}-mainnet"
    ).obligations()
    return (
        isinstance(positions, dict)
        and not positions
        and isinstance(orders, dict)
        and not orders
    )


async def exchange_flat(key, session):
    """True only on positive evidence. Never submits or cancels orders."""
    try:
        async with asyncio.timeout(25):
            api_key = security.decrypt_data(key.encrypted_api_key)
            secret = security.decrypt_data(key.encrypted_api_secret)
            if not api_key or not secret:
                return False
            for market, check in (
                ("futures_usdtm", _futures_flat),
                ("spot", _spot_flat),
            ):
                reader = create_exchange_executor(
                    key.exchange,
                    api_key,
                    secret,
                    session,
                    market_type=market,
                    rest_only=True,
                )
                try:
                    if not await check(reader):
                        return False
                finally:
                    await reader.close()
            return True
    except Exception as exc:
        # Exchange exceptions may include signed request details.
        logger.info("Idle account probe inconclusive (%s)", type(exc).__name__)
        return False
