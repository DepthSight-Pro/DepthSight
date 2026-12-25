"""Coalesce native display marks on each API worker without sharing secrets."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import logging
from time import time_ns

from .catalog import NativeVenueError, network_for
from .public import NativePublicMarket

logger = logging.getLogger(__name__)


class MarkBus:
    def __init__(self, exchange_id):
        self.exchange_id = exchange_id
        self._lock = asyncio.Lock()
        self._listeners = {}
        self._task = None

    async def listen(self, requested: set[str]):
        if not requested or len(requested) > 80:
            raise NativeVenueError("Expected between 1 and 80 native perp symbols")
        queue = asyncio.Queue(maxsize=1)
        async with self._lock:
            self._listeners[queue] = frozenset(requested)
            if self._task is None:
                self._task = asyncio.create_task(self._run())
        try:
            while True:
                try:
                    yield await asyncio.wait_for(queue.get(), timeout=20.0)
                except TimeoutError:
                    # A heartbeat is not a quote, and keeps intermediate proxies alive.
                    yield {}
        finally:
            finishing = None
            async with self._lock:
                self._listeners.pop(queue, None)
                if not self._listeners and self._task is not None:
                    finishing, self._task = self._task, None
                    finishing.cancel()
            if finishing:
                with suppress(asyncio.CancelledError):
                    await finishing

    def publish(self, batch):
        current = time_ns() // 1_000_000
        for queue, requested in self._listeners.items():
            selected = {}
            for row in batch:
                ts = row["timestamp"]
                sym = row["symbol"]
                # Drop delayed and wildly future upstream marks rather than
                # filling account valuations with fabricated/current-looking values.
                if sym in requested and current - 60_000 <= ts <= current + 5_000:
                    old = selected.get(sym)
                    if old is None or old["timestamp"] <= ts:
                        selected[sym] = row
            if not selected:
                continue
            if queue.full():
                old = queue.get_nowait()
                for sym, row in old.items():
                    ts = row["timestamp"]
                    if current - 60_000 <= ts <= current + 5_000 and (
                        sym not in selected or selected[sym]["timestamp"] < ts
                    ):
                        selected[sym] = row
            queue.put_nowait(selected)

    async def _run(self):
        client = NativePublicMarket(self.exchange_id)
        delay = 1.0
        try:
            while True:
                try:
                    async for rows in client.stream_all_marks():
                        self.publish(rows)
                        delay = 1.0
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning(
                        "%s native public marks unavailable (%s)",
                        self.exchange_id,
                        type(exc).__name__,
                    )
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30.0)
        finally:
            await client.close()


_buses: dict[str, MarkBus] = {}


def bus_for(exchange_id: str) -> MarkBus:
    network = network_for(exchange_id)
    name = network.venue + ("_testnet" if network.name == "testnet" else "")
    if name not in _buses:
        _buses[name] = MarkBus(name)
    return _buses[name]
