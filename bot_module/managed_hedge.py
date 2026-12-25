"""Persist a close for one exact leg of a managed hedge."""

import hashlib
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from api.models import TradingHedgeClose, TradingHedgeLeg
from bot_module.trading_ownership import TradingWriteBlocked, now


async def record_entry(owner, position, group):
    if not position.entry_client_order_id or not position.entry_time:
        raise TradingWriteBlocked("Missing identity of managed hedge entry")
    async with owner.sessions.begin() as db:
        if not owner.matches(await owner.owner(db)):
            raise TradingWriteBlocked("Hedge entry owner is fenced")
        await db.execute(
            insert(TradingHedgeLeg)
            .values(
                user_id=owner.user_id,
                key_id=owner.key_id,
                entry_id=position.entry_client_order_id,
                group_ref=group,
                symbol=position.symbol,
                entered_at=datetime.fromtimestamp(position.entry_time, timezone.utc),
                generation=owner.generation,
                quantity=Decimal(str(position.initial_quantity)),
            )
            .on_conflict_do_nothing()
        )


async def sibling_entry(owner, position, group, target_key, window=60):
    if not position.entry_client_order_id or not position.entry_time or not target_key:
        return False, None
    async with owner.sessions() as db:
        source = await db.get(
            TradingHedgeLeg,
            (owner.user_id, owner.key_id, position.entry_client_order_id),
        )
        if (
            source is None
            or source.group_ref != group
            or source.symbol != position.symbol
        ):
            return False, None
        radius = timedelta(seconds=window)
        siblings = (
            await db.scalars(
                select(TradingHedgeLeg)
                .where(
                    TradingHedgeLeg.user_id == owner.user_id,
                    TradingHedgeLeg.key_id == int(target_key),
                    TradingHedgeLeg.group_ref == group,
                    TradingHedgeLeg.symbol == position.symbol,
                    TradingHedgeLeg.entered_at.between(
                        source.entered_at - radius, source.entered_at + radius
                    ),
                )
                .limit(2)
            )
        ).all()
        return True, siblings[0] if len(siblings) == 1 else None


async def record_close(owner, position, target_key, group, reason, target_entry):
    if not position.entry_client_order_id:
        raise TradingWriteBlocked("Missing managed hedge source identity")
    payload = {
        "group": group,
        "symbol": position.symbol,
        "market": position.market_type,
        "target_entry": target_entry,
        "source_entry": position.entry_client_order_id,
        "source_generation": owner.generation,
        "reason": reason,
    }
    key = json.dumps(
        [
            owner.key_id,
            target_key,
            group,
            position.symbol,
            position.entry_client_order_id,
        ],
        separators=(",", ":"),
    )
    request_id = hashlib.sha256(key.encode()).hexdigest()[:32]
    async with owner.sessions.begin() as db:
        if not owner.matches(await owner.owner(db)):
            raise TradingWriteBlocked("Hedge source is fenced")
        await db.execute(
            insert(TradingHedgeClose)
            .values(
                user_id=owner.user_id,
                request_id=request_id,
                target_key_id=target_key,
                payload=payload,
                created_at=now(),
            )
            .on_conflict_do_nothing()
        )
    return request_id


async def pending_closes(owner):
    async with owner.sessions() as db:
        return (
            await db.scalars(
                select(TradingHedgeClose)
                .where(
                    TradingHedgeClose.user_id == owner.user_id,
                    TradingHedgeClose.target_key_id == owner.key_id,
                    TradingHedgeClose.acknowledged_at.is_(None),
                )
                .order_by(TradingHedgeClose.created_at)
                .limit(25)
            )
        ).all()


async def acknowledge_close(owner, request_id):
    async with owner.sessions.begin() as db:
        if not owner.matches(await owner.owner(db)):
            return
        row = await db.get(TradingHedgeClose, (owner.user_id, request_id))
        if row and row.target_key_id == owner.key_id:
            row.acknowledged_at = now()


def targets_position(payload, position):
    return bool(
        position is not None
        and position.mode == "live"
        and payload["target_entry"]
        and payload["target_entry"] == position.entry_client_order_id
        and payload["group"] == (position.signal_details or {}).get("hedge_group_id")
    )
