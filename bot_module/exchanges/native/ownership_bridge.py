"""Reuse the current distributed trading owner's durable write reservation.

Native venue gateways consume the one-shot reservation created by
OwnedExecutor. They do not create a second journal or a bypass around it.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from hashlib import sha256

from .catalog import NativeVenueError, Network
from .signing import aptos_address, evm_address


def account_scope(network: Network, account: str) -> str:
    if network.venue not in {"risex", "decibel"}:
        raise NativeVenueError("Unknown native trading scope")
    address = (
        evm_address(account) if network.venue == "risex" else aptos_address(account)
    )
    return f"{network.venue}:{network.name}:{sha256(address.encode()).hexdigest()[:48]}"


class NativeWriteNotSent(NativeVenueError):
    """Trusted native preflight rejected a write before the gateway could send."""


class NativeWriteRejected(NativeVenueError):
    """An exact node validation response proves the signed write was not accepted."""


@dataclass
class HeldWrite:
    account_scope: str
    action: str
    symbol: str
    client_ref: str | None
    order_ref: str | None
    task: asyncio.Task
    consumed: bool = False
    before_consume: object = None


_HELD: ContextVar[HeldWrite | None] = ContextVar("native_perp_held_write", default=None)


@contextmanager
def leased_native_write(confirmed_scope, intent, *, before_consume=None):
    task = asyncio.current_task()
    if not task or not confirmed_scope or _HELD.get() is not None:
        raise NativeVenueError("Missing/disallowed native trading-owner scope")
    held = HeldWrite(
        confirmed_scope,
        intent.operation,
        intent.symbol,
        intent.client_ref,
        intent.order_ref,
        task,
        before_consume=before_consume,
    )
    token = _HELD.set(held)
    try:
        yield held
    finally:
        _HELD.reset(token)


class OwnershipJournalBridge:
    def __init__(self, network: Network, account: str):
        self.network = network
        self.address = (
            evm_address(account) if network.venue == "risex" else aptos_address(account)
        )
        self.scope = account_scope(network, self.address)

    def _check(self, key) -> HeldWrite:
        held = _HELD.get()
        if (
            held is None
            or held.task is not asyncio.current_task()
            or held.account_scope != self.scope
        ):
            raise NativeVenueError("No matching ownership-reserved native write")
        prefix = (
            self.network.venue,
            self.network.name,
            str(self.network.chain_id),
            self.address,
        )
        if tuple(key[:4]) != prefix:
            raise NativeVenueError(
                "Native write identity does not match active trading scope"
            )
        if held.action == "place":
            if len(key) != 5 or key[4] != held.client_ref:
                raise NativeVenueError(
                    "Native new-order identity changed after reservation"
                )
        elif held.action == "cancel":
            if (
                len(key) != 6
                or key[4] != "cancel"
                or str(key[5]) != str(held.order_ref)
            ):
                raise NativeVenueError(
                    "Native cancel identity changed after reservation"
                )
        else:
            raise NativeVenueError("Owned native write is not an order mutation")
        return held

    async def reserve_once(self, key, fingerprint):
        held = self._check(key)
        if held.consumed:
            raise NativeVenueError(
                "The existing ownership reservation has already been used"
            )
        # The owner may have paused new mutations during an asynchronous
        # preflight after reserving the DB slot. Check again at the last
        # synchronous boundary before the gateway may send the request.
        if held.before_consume is not None:
            held.before_consume()
        held.consumed = True

    async def record_confirmation(self, key, report):
        held = self._check(key)
        if not held.consumed or str(report["symbol"]).upper() != held.symbol.upper():
            raise NativeVenueError(
                "Native write result does not match the reserved market"
            )
        # OwnedExecutor decides whether to resolve the durable intent. This
        # bridge does not commit, release, or create ownership state.
