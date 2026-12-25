"""Durable one-time native testnet canary coordinator; no exchange writes."""

from __future__ import annotations

from sqlalchemy import (
    BigInteger,
    Column,
    Integer,
    JSON,
    String,
    Table,
    insert,
    select,
    update,
)

from bot_module.exchanges.native.catalog import NativeVenueError, amount_string

from .native_wallet_store import metadata


canary_attempts = Table(
    "native_testnet_canary_attempts",
    metadata,
    Column("id", String(32), primary_key=True),
    Column("user_id", Integer, nullable=False),
    Column("worker", String(64), nullable=False),
    Column("state", String(24), nullable=False),
    Column("deadline_ms", BigInteger, nullable=False),
    Column("touched_at_ms", BigInteger, nullable=False),
    Column("plan", JSON, nullable=False),
    Column("events", JSON, nullable=False),
)
_STAGES = {
    ("CLAIMED", "FIRST_SENDING"),
    ("FIRST_SENDING", "FIRST_STOPPED"),
    ("FIRST_SENDING", "FIRST_PROVEN"),
    ("FIRST_PROVEN", "SECOND_SENDING"),
    ("SECOND_SENDING", "MATCHED"),
    ("SECOND_SENDING", "UNBALANCED"),
    ("MATCHED", "CLOSE_FIRST_SENDING"),
    ("UNBALANCED", "CLOSE_FIRST_SENDING"),
    ("FIRST_STOPPED", "CLOSE_FIRST_SENDING"),
    ("CLOSE_FIRST_SENDING", "CLOSE_SECOND_SENDING"),
    ("CLOSE_SECOND_SENDING", "FLAT"),
}


def plan_record(plan, owners):
    return {
        "checked_at_ms": plan.checked_at_ms,
        "legs": [
            {
                "venue": leg.mark.network.venue,
                "chain_id": leg.mark.network.chain_id,
                "network": leg.mark.network.name,
                "market_id": leg.mark.market.native_id,
                "symbol": leg.mark.market.symbol,
                "pair": leg.mark.market.pair,
                "buy": leg.buy,
                "size": amount_string(leg.quantity),
                "bound": amount_string(leg.bound),
                "mark": amount_string(leg.mark.price),
                "observed_at_ms": leg.mark.observed_at_ms,
                "ref_usdc": amount_string(notional),
                "client_id": leg.client_id,
                "scope": leg.owner_scope,
                "key_id": owner.key_id,
                "generation": owner.generation,
            }
            for leg, notional, owner in zip(
                plan.legs, plan.reference_notionals_usdc, owners
            )
        ],
    }


class FencedCanaryJournal:
    def __init__(self, sessions, owners, *, clock_ms):
        if (
            len(owners) != 2
            or owners[0].user_id != owners[1].user_id
            or owners[0].worker != owners[1].worker
            or owners[0].key_id == owners[1].key_id
            or not owners[0].account_scope
            or not owners[1].account_scope
            or owners[0].account_scope == owners[1].account_scope
        ):
            raise NativeVenueError("Manual canary owners do not form an isolated pair")
        self.sessions, self.owners, self.now = sessions, owners, clock_ms
        self.uid, self.worker = owners[0].user_id, owners[0].worker

    async def _fences(self, db, *, closing=False):
        if db.get_bind().dialect.name != "postgresql":
            raise NativeVenueError(
                "Durable manual execution requires PostgreSQL owner fences"
            )
        states = {"active", "quarantined"} if closing else {"active"}
        for owner in sorted(self.owners, key=lambda o: o.key_id):
            row = await owner.owner(db)
            if (
                not owner.matches(row)
                or row.state not in states
                or row.requested_worker is not None
                or row.account_scope != owner.account_scope
            ):
                return False
            if not closing and not await owner.key_is_active(db):
                return False
        return True

    def _scope(self, plan_id):
        return (
            canary_attempts.c.id == plan_id,
            canary_attempts.c.user_id == self.uid,
            canary_attempts.c.worker == self.worker,
        )

    async def get(self, plan_id):
        async with self.sessions() as db:
            row = (
                (await db.execute(select(canary_attempts).where(*self._scope(plan_id))))
                .mappings()
                .first()
            )
            return dict(row) if row else None

    async def prepare(self, plan_id, plan, deadline_ms):
        now = self.now()
        if not plan.checked_at_ms <= now < deadline_ms <= plan.checked_at_ms + 60_000:
            return False
        async with self.sessions.begin() as db:
            if not await self._fences(db):
                return False
            await db.execute(
                insert(canary_attempts).values(
                    id=plan_id,
                    user_id=self.uid,
                    worker=self.worker,
                    state="PREPARED",
                    deadline_ms=deadline_ms,
                    touched_at_ms=now,
                    plan=plan_record(plan, self.owners),
                    events=[{"state": "PREPARED", "at_ms": now}],
                )
            )
        return True

    async def claim(self, plan_id, plan, deadline_ms):
        now = self.now()
        async with self.sessions.begin() as db:
            if not await self._fences(db):
                return False
            row = (
                (
                    await db.execute(
                        select(canary_attempts)
                        .where(*self._scope(plan_id))
                        .with_for_update()
                    )
                )
                .mappings()
                .first()
            )
            if (
                not row
                or row["state"] != "PREPARED"
                or row["deadline_ms"] != deadline_ms
                or now >= deadline_ms
                or row["plan"] != plan_record(plan, self.owners)
            ):
                return False
            changed = await db.execute(
                update(canary_attempts)
                .where(*self._scope(plan_id), canary_attempts.c.state == "PREPARED")
                .values(
                    state="CLAIMED",
                    touched_at_ms=now,
                    events=[*row["events"], {"state": "CLAIMED", "at_ms": now}],
                )
            )
            return changed.rowcount == 1

    async def transition(self, plan_id, expected, state):
        if (expected, state) not in _STAGES:
            return False
        now = self.now()
        closing = state.startswith("CLOSE_") or state == "FLAT"
        async with self.sessions.begin() as db:
            if not await self._fences(db, closing=closing):
                return False
            row = (
                (
                    await db.execute(
                        select(canary_attempts)
                        .where(*self._scope(plan_id))
                        .with_for_update()
                    )
                )
                .mappings()
                .first()
            )
            if (
                not row
                or row["state"] != expected
                or (not closing and row["deadline_ms"] <= now)
                or any(
                    p["key_id"] != o.key_id or p["generation"] != o.generation
                    for p, o in zip(row["plan"]["legs"], self.owners)
                )
            ):
                return False
            res = await db.execute(
                update(canary_attempts)
                .where(*self._scope(plan_id), canary_attempts.c.state == expected)
                .values(
                    state=state,
                    touched_at_ms=now,
                    events=[*row["events"], {"state": state, "at_ms": now}],
                )
            )
            return res.rowcount == 1
