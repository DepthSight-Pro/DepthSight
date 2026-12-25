"""Persist a RISEx testnet allowance workflow, never wallet signatures or keys."""

from sqlalchemy import (
    Column,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Table,
    insert,
    select,
    update,
)

from .native_wallet_store import bindings, metadata, usable_binding


operator_approvals = Table(
    "native_risex_operator_approvals",
    metadata,
    Column("id", String(32), primary_key=True),
    Column(
        "user_id", Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    ),
    Column(
        "binding_id",
        String(32),
        ForeignKey("native_wallet_bindings.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("owner", String(42), nullable=False),
    Column("delegate", String(42), nullable=False),
    Column("state", String(20), nullable=False),
    Column("intent", JSON, nullable=False),
    Column("created_at", Integer, nullable=False),
    Column("sign_by", Integer, nullable=False),
    Column("expires_at", Integer, nullable=False),
    Column("submitted_at", Integer),
    Column("min_observed_at", Integer),
    Column("verified_at", Integer),
    Column("proof_block", String(66)),
    Index(
        "ix_native_risex_approvals_scope",
        "user_id",
        "binding_id",
        "state",
        "expires_at",
    ),
)


class OperatorAuditStore:
    def __init__(self, db):
        self.db = db

    @staticmethod
    def _scope(uid, binding_id):
        return (
            operator_approvals.c.user_id == uid,
            operator_approvals.c.binding_id == binding_id,
        )

    async def _bound(
        self, uid, binding_id, now, owner, delegate, *, allowance_expiry=None
    ):
        row = (
            await self.db.execute(
                select(bindings.c.id, bindings.c.expires_at)
                .where(
                    bindings.c.id == binding_id,
                    bindings.c.user_id == uid,
                    bindings.c.venue == "risex",
                    bindings.c.network == "testnet",
                    bindings.c.chain_id == 11155931,
                    usable_binding(now),
                    bindings.c.owner == owner,
                    bindings.c.account == owner,
                    bindings.c.delegate == delegate,
                )
                .with_for_update()
            )
        ).first()
        # Revalidate the finite delegation window under the same lock used
        # for a prepared/claimed approval; an already relayed audit remains readable.
        return bool(
            row
            and (
                allowance_expiry is None
                or row.expires_at == 0
                or row.expires_at >= allowance_expiry
            )
        )

    async def record(self, uid, binding_id, row, now):
        if not await self._bound(
            uid,
            binding_id,
            now,
            row["owner"],
            row["delegate"],
            allowance_expiry=row["expires_at"],
        ):
            return False
        scope = self._scope(uid, binding_id)
        busy = await self.db.scalar(
            select(operator_approvals.c.id)
            .where(
                *scope,
                operator_approvals.c.state.in_(("pending", "verified")),
                operator_approvals.c.expires_at > now,
            )
            .limit(1)
        )
        if busy:
            return False
        recent = (
            await self.db.execute(
                select(operator_approvals.c.id)
                .where(
                    *scope,
                    operator_approvals.c.created_at > now - 600,
                )
                .limit(8)
            )
        ).all()
        if len(recent) >= 8:
            return False
        await self.db.execute(
            update(operator_approvals)
            .where(*scope, operator_approvals.c.state == "prepared")
            .values(state="abandoned")
        )
        await self.db.execute(
            insert(operator_approvals).values(user_id=uid, binding_id=binding_id, **row)
        )
        await self.db.commit()
        return True

    async def get(self, uid, binding_id, rid):
        row = (
            (
                await self.db.execute(
                    select(operator_approvals).where(
                        *self._scope(uid, binding_id),
                        operator_approvals.c.id == rid,
                    )
                )
            )
            .mappings()
            .first()
        )
        return dict(row) if row else None

    async def claim(self, uid, binding_id, row, now, observed_at):
        # The exact current binding lock serializes all competing attempts,
        # including different web/PWA tabs with different approval IDs.
        if not await self._bound(
            uid,
            binding_id,
            now,
            row["owner"],
            row["delegate"],
            allowance_expiry=row["expires_at"],
        ):
            return False
        scope = self._scope(uid, binding_id)
        if await self.db.scalar(
            select(operator_approvals.c.id)
            .where(
                *scope,
                operator_approvals.c.state.in_(("pending", "verified")),
                operator_approvals.c.expires_at > now,
            )
            .limit(1)
        ):
            return False
        changed = await self.db.execute(
            update(operator_approvals)
            .where(
                *scope,
                operator_approvals.c.id == row["id"],
                operator_approvals.c.state == "prepared",
                operator_approvals.c.sign_by > now,
            )
            .values(
                state="pending",
                submitted_at=now,
                min_observed_at=max(observed_at + 1, now - 2),
            )
        )
        if changed.rowcount != 1:
            return False
        # Persist the one-shot dispatch claim before crossing the network.
        await self.db.commit()
        return True

    async def mark_verified(self, uid, binding_id, row, now, block_hash):
        if not await self._bound(uid, binding_id, now, row["owner"], row["delegate"]):
            return False
        changed = await self.db.execute(
            update(operator_approvals)
            .where(
                *self._scope(uid, binding_id),
                operator_approvals.c.id == row["id"],
                operator_approvals.c.state == "pending",
                operator_approvals.c.expires_at > now,
            )
            .values(state="verified", verified_at=now, proof_block=block_hash)
        )
        if changed.rowcount == 1:
            await self.db.commit()
            return True
        return False

    async def mark_revoked(self, uid, binding_id, row, now):
        if not await self._bound(uid, binding_id, now, row["owner"], row["delegate"]):
            return False
        changed = await self.db.execute(
            update(operator_approvals)
            .where(
                *self._scope(uid, binding_id),
                operator_approvals.c.id == row["id"],
                operator_approvals.c.state == "verified",
            )
            .values(state="revoked")
        )
        if changed.rowcount == 1:
            await self.db.commit()
            return True
        return False

    async def latest_current(self, uid, binding_id, now):
        query = (
            select(operator_approvals)
            .where(
                *self._scope(uid, binding_id),
                operator_approvals.c.expires_at > now,
                operator_approvals.c.state.in_(("verified", "pending")),
            )
            .order_by(operator_approvals.c.created_at.desc())
            .limit(2)
        )
        rows = (await self.db.execute(query)).mappings().all()
        return dict(rows[0]) if len(rows) == 1 else None
