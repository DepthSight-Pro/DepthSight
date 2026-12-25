"""Private, network-scoped native credentials. Not legacy API keys or referral events."""

from __future__ import annotations

from sqlalchemy import (
    Column,
    ForeignKey,
    Index,
    Integer,
    JSON,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
)
from sqlalchemy import and_, delete, insert, or_, select, update

from bot_module.exchanges.native.adapter import VerifiedNativeBinding
from bot_module.exchanges.native.catalog import network_for
from bot_module.exchanges.native.wallet_protocol import RISEX_STATUS_ONLY

metadata = MetaData()
# The real database already owns this table; this stub supplies FK resolution
# for the two Core tables and is never created by application startup.
Table("users", metadata, Column("id", Integer, primary_key=True))
Table("api_keys", metadata, Column("id", Integer, primary_key=True))
sessions = Table(
    "native_wallet_sessions",
    metadata,
    Column("id", String(32), primary_key=True),
    Column(
        "user_id", Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    ),
    Column("state", String(28), nullable=False),
    Column("expires_at", Integer, nullable=False),
    Column("record", JSON, nullable=False),
    Index("ix_native_wallet_sessions_user", "user_id", "expires_at"),
)
bindings = Table(
    "native_wallet_bindings",
    metadata,
    Column("id", String(32), primary_key=True),
    Column(
        "user_id", Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    ),
    Column("venue", String(12), nullable=False),
    Column("network", String(10), nullable=False),
    Column("chain_id", Integer, nullable=False),
    Column("owner", String(66), nullable=False),
    Column("account", String(66), nullable=False),
    Column("delegate", String(66), nullable=False),
    Column("sealed_key", Text, nullable=False),
    Column(
        "runtime_key_id",
        Integer,
        ForeignKey("api_keys.id", ondelete="SET NULL"),
        unique=True,
    ),
    Column("builder", String(66)),
    Column("fee_units", Integer, nullable=False),
    Column("expires_at", Integer, nullable=False),
    UniqueConstraint(
        "venue", "network", "chain_id", "account", name="uq_native_wallet_binding_scope"
    ),
    Index("ix_native_wallet_bindings_user", "user_id"),
)


def usable_binding(now):
    return or_(
        bindings.c.expires_at > now,
        and_(
            bindings.c.venue == "risex",
            bindings.c.network == "testnet",
            bindings.c.expires_at == RISEX_STATUS_ONLY,
            or_(
                and_(bindings.c.fee_units == 0, bindings.c.builder.is_(None)),
                and_(bindings.c.fee_units > 0, bindings.c.builder.is_not(None)),
            ),
        ),
    )


def public_record(value):
    return {
        k: value[k]
        for k in (
            "id",
            "venue",
            "network",
            "chain_id",
            "owner",
            "account",
            "delegate",
            "builder",
            "fee_units",
            "expires_at",
        )
    }


def can_recover_decibel_fee(row, now):
    """Only original pending paid onboarding after verified delegation.

    The session contains no evidence that a fee transaction succeeded.
    A caller must prove the original committed owner receipt and *current*
    delegation/fee approval before committing anything.
    """
    try:
        record = row["record"]
        started, deadline, expires = (
            record["challenge_started"],
            record["challenge_expiry"],
            record["expires_at"],
        )
        return (
            row["state"] == "fee"
            and record["id"] == row["id"]
            and record["venue"] == "decibel"
            and record["network"] in ("mainnet", "testnet")
            and record["chain_id"] == (1 if record["network"] == "mainnet" else 2)
            and record.get("fee_update_binding_id") is None
            and type(record["fee_units"]) is int
            and 0 < record["fee_units"] <= 1000
            and all(
                isinstance(record.get(k), str) and bool(record[k])
                for k in (
                    "owner",
                    "account",
                    "delegate",
                    "builder",
                    "sealed_key",
                )
            )
            and all(type(v) is int for v in (started, deadline, expires))
            and 0 < started < deadline == row["expires_at"] <= expires
            and now < expires
        )
    except (KeyError, TypeError, ValueError):
        return False


class WalletStore:
    def __init__(self, db):
        self.db = db

    async def new_session(self, user_id, record, now, *, phase="delegate"):
        if phase not in {"delegate", "fee", "builder_register"}:
            return False
        users = metadata.tables["users"]
        # Lock the same user's parent row when applying the pending-session cap.
        await self.db.execute(
            select(users.c.id).where(users.c.id == user_id).with_for_update()
        )
        expired = (
            (
                await self.db.execute(
                    select(sessions)
                    .where(
                        sessions.c.user_id == user_id,
                        sessions.c.expires_at <= now,
                    )
                    .order_by(sessions.c.expires_at.desc())
                )
            )
            .mappings()
            .all()
        )
        # Retain a small number of potentially already signed Decibel fee
        # actions only until their original delegate expires. Their challenge
        # remains expired; no new signature or relay is allowed through them.
        retained = {
            r["id"] for r in [r for r in expired if can_recover_decibel_fee(r, now)][:8]
        }
        obsolete = [r["id"] for r in expired if r["id"] not in retained]
        if obsolete:
            await self.db.execute(
                delete(sessions).where(
                    sessions.c.user_id == user_id,
                    sessions.c.id.in_(obsolete),
                    sessions.c.expires_at <= now,
                )
            )
        pending = (
            (
                await self.db.execute(
                    select(sessions.c.record).where(
                        sessions.c.user_id == user_id,
                        sessions.c.expires_at > now,
                    )
                )
            )
            .scalars()
            .all()
        )
        if len(pending) >= 8:
            return False
        fee_binding = record.get("fee_update_binding_id")
        if fee_binding and any(
            old.get("fee_update_binding_id") == fee_binding for old in pending
        ):
            return False
        registration = record.get("builder_registration")
        if registration and any(
            (old_reg := old.get("builder_registration"))
            and (old_reg["network"], old_reg["owner"], old_reg["slug"])
            == (registration["network"], registration["owner"], registration["slug"])
            for old in pending
        ):
            return False
        await self.db.execute(
            insert(sessions).values(
                id=record["id"],
                user_id=user_id,
                state=phase,
                expires_at=record["challenge_expiry"],
                record=record,
            )
        )
        return True

    async def session(self, user_id, sid):
        q = select(sessions).where(sessions.c.user_id == user_id, sessions.c.id == sid)
        return (await self.db.execute(q)).mappings().first()

    async def proceed(self, user_id, sid, old, new, now, *, record=None):
        vals = {"state": new}
        if record is not None:
            vals.update(record=record, expires_at=record["challenge_expiry"])
        result = await self.db.execute(
            update(sessions)
            .where(
                sessions.c.user_id == user_id,
                sessions.c.id == sid,
                sessions.c.state == old,
                sessions.c.expires_at > now,
            )
            .values(**vals)
        )
        return result.rowcount == 1

    async def verify_and_store(self, user_id, record, now, phase):
        if not await self.proceed(user_id, record["id"], phase, "finalizing", now):
            return False
        saved = await self.store_binding(user_id, record)
        if saved:
            await self.db.execute(
                delete(sessions).where(
                    sessions.c.user_id == user_id, sessions.c.id == record["id"]
                )
            )
        return saved

    async def recoverable_decibel_fees(self, user_id, now):
        rows = (
            (
                await self.db.execute(
                    select(sessions)
                    .where(
                        sessions.c.user_id == user_id,
                        sessions.c.state == "fee",
                    )
                    .order_by(sessions.c.expires_at.desc())
                )
            )
            .mappings()
            .all()
        )
        fields = (
            "id",
            "venue",
            "network",
            "owner",
            "account",
            "delegate",
            "fee_units",
            "expires_at",
            "challenge_expiry",
        )
        return [
            {k: row["record"][k] for k in fields}
            for row in rows
            if can_recover_decibel_fee(row, now)
        ][:16]

    async def verify_and_store_expired_decibel_fee(self, user_id, record, now):
        """CAS after independent proof of the *original* committed fee receipt.

        Never extend the challenge/delegation, resend anything, or replace an
        existing binding (including a later unlinked setup for this account).
        """
        row = {
            "id": record["id"],
            "state": "fee",
            "expires_at": record["challenge_expiry"],
            "record": record,
        }
        if not can_recover_decibel_fee(row, now) or row["expires_at"] > now:
            return False
        result = await self.db.execute(
            update(sessions)
            .where(
                sessions.c.user_id == user_id,
                sessions.c.id == record["id"],
                sessions.c.state == "fee",
                sessions.c.expires_at == record["challenge_expiry"],
                sessions.c.expires_at <= now,
            )
            .values(state="finalizing")
        )
        if result.rowcount != 1:
            return False
        saved = await self.store_binding(user_id, record, create_only=True)
        if saved:
            await self.db.execute(
                delete(sessions).where(
                    sessions.c.user_id == user_id,
                    sessions.c.id == record["id"],
                )
            )
        return saved

    async def store_binding(self, user_id, record, *, create_only=False):
        filters = (
            bindings.c.venue == record["venue"],
            bindings.c.network == record["network"],
            bindings.c.chain_id == record["chain_id"],
            bindings.c.account == record["account"],
        )
        existing = (
            (await self.db.execute(select(bindings).where(*filters).with_for_update()))
            .mappings()
            .first()
        )
        payload = {
            **public_record(record),
            "user_id": user_id,
            "sealed_key": record["sealed_key"],
        }
        if record.get("fee_update_binding_id") is not None and (
            not existing
            or existing["id"] != record["fee_update_binding_id"]
            or existing["delegate"] != record["delegate"]
            or existing["sealed_key"] != record["sealed_key"]
            or existing["fee_units"] != record["fee_update_previous_units"]
            or existing["builder"] != record["fee_update_previous_builder"]
        ):
            return False
        if existing:
            if (
                create_only
                or existing["user_id"] != user_id
                or existing["runtime_key_id"] is not None
            ):
                return False
            payload["id"] = existing["id"]
            await self.db.execute(
                update(bindings)
                .where(*filters, bindings.c.user_id == user_id)
                .values(**payload)
            )
        else:
            await self.db.execute(insert(bindings).values(**payload))
        return public_record(payload)

    async def list(self, user_id, now):
        result = await self.db.execute(
            select(bindings).where(bindings.c.user_id == user_id, usable_binding(now))
        )
        return [
            {
                **public_record(row),
                "runtime_key_id": row["runtime_key_id"],
            }
            for row in result.mappings().all()
        ]

    async def linked_inventory(self, user_id):
        """Public metadata for explicitly linked API keys, including expired ones."""
        rows = (
            (
                await self.db.execute(
                    select(bindings).where(
                        bindings.c.user_id == user_id,
                        bindings.c.runtime_key_id.is_not(None),
                    )
                )
            )
            .mappings()
            .all()
        )
        return [
            {**public_record(row), "runtime_key_id": row["runtime_key_id"]}
            for row in rows
        ]

    async def linked_inventory_row(self, user_id, binding_id, network):
        """Read only, never a credential usability/authorization check."""
        row = (
            (
                await self.db.execute(
                    select(bindings).where(
                        bindings.c.user_id == user_id,
                        bindings.c.id == binding_id,
                        bindings.c.venue == network.venue,
                        bindings.c.network == network.name,
                        bindings.c.chain_id == network.chain_id,
                        bindings.c.runtime_key_id.is_not(None),
                    )
                )
            )
            .mappings()
            .first()
        )
        return (
            {**public_record(row), "runtime_key_id": row["runtime_key_id"]}
            if row
            else None
        )

    async def remove(self, user_id, binding_id):
        result = await self.db.execute(
            delete(bindings).where(
                bindings.c.user_id == user_id,
                bindings.c.id == binding_id,
                bindings.c.runtime_key_id.is_(None),
            )
        )
        return result.rowcount == 1

    async def verified_row(self, user_id, binding_id, network, now, *, lock=False):
        q = select(bindings).where(
            bindings.c.id == binding_id,
            bindings.c.user_id == user_id,
            bindings.c.venue == network.venue,
            bindings.c.network == network.name,
            bindings.c.chain_id == network.chain_id,
            usable_binding(now),
        )
        if lock:
            q = q.with_for_update()
        return (await self.db.execute(q)).mappings().first()

    async def linked_worker(self, user_id, key_id, network, now):
        query = select(bindings).where(
            bindings.c.runtime_key_id == key_id,
            bindings.c.user_id == user_id,
            bindings.c.venue == network.venue,
            bindings.c.network == network.name,
            bindings.c.chain_id == network.chain_id,
            usable_binding(now),
        )
        row = (await self.db.execute(query)).mappings().first()
        return dict(row) if row else None

    async def link_testnet_worker(self, user_id, binding_id, key_id, now):
        return await self.link_worker(user_id, binding_id, key_id, now, "testnet")

    async def link_worker(self, user_id, binding_id, key_id, now, network):
        if network not in {"mainnet", "testnet"}:
            return False
        # Serialize linking with fee-only prepare/confirm. The challenge stays
        # durable across an EVM relay claim commit until finalized or expired.
        locked = (
            await self.db.execute(
                select(bindings.c.id)
                .where(
                    bindings.c.id == binding_id,
                    bindings.c.user_id == user_id,
                    bindings.c.network == network,
                    bindings.c.runtime_key_id.is_(None),
                    usable_binding(now),
                )
                .with_for_update()
            )
        ).first()
        if not locked:
            return False
        pending = (
            (
                await self.db.execute(
                    select(sessions.c.record).where(
                        sessions.c.user_id == user_id,
                        sessions.c.expires_at > now,
                        sessions.c.state.in_(("fee", "fee_verify", "finalizing")),
                    )
                )
            )
            .scalars()
            .all()
        )
        if any(record.get("fee_update_binding_id") == binding_id for record in pending):
            return False
        stmt = (
            update(bindings)
            .where(
                bindings.c.id == binding_id,
                bindings.c.user_id == user_id,
                bindings.c.network == network,
                bindings.c.runtime_key_id.is_(None),
                usable_binding(now),
            )
            .values(runtime_key_id=key_id)
        )
        return (await self.db.execute(stmt)).rowcount == 1


async def resolve_native_binding(
    db, *, user_id, binding_id, exchange, sandbox=None, now
):
    """Use the user/app-owned ID, never a user-supplied wallet or generic API key."""
    network = network_for(exchange, sandbox)
    record = await WalletStore(db).verified_row(user_id, binding_id, network, now)
    if not record:
        return None
    # This is the read binding. Writes require the usual durable owner-scoped
    # worker/request context and re-verification, not DB presence alone.
    return VerifiedNativeBinding(
        network, record["account"], record["owner"], owner_verified=True
    )
