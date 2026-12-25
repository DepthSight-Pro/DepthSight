"""Process-local public CCXT catalogs. Private clients keep their own sessions."""

import asyncio
import hashlib
import logging
import time
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)


@dataclass
class _Entry:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    source: object = None
    next_refresh: float = 0


class PublicMarketCatalog:
    def __init__(self, ttl=3600, parallelism=1):
        self.ttl = ttl
        self._slots = asyncio.Semaphore(parallelism)
        self._entries = {}

    async def load(self, key, build):
        entry = self._entries.setdefault(key, _Entry())
        if entry.source is not None and time.monotonic() < entry.next_refresh:
            return entry.source
        async with entry.lock:
            if time.monotonic() < entry.next_refresh:
                if entry.source is None:
                    raise RuntimeError("Public market catalog temporarily unavailable")
                return entry.source
            async with self._slots:
                try:
                    source = await build()
                    if not source.markets or not source.markets_by_id:
                        raise ValueError("Empty or incomplete public market catalog")
                except Exception:
                    entry.next_refresh = time.monotonic() + min(self.ttl, 60)
                    if entry.source is None:
                        raise
                    logger.warning(
                        "Public market refresh failed for %s; keeping last snapshot",
                        key,
                        exc_info=True,
                    )
                    return entry.source
            logger.info("Public market catalog refreshed for %s", key)
            entry.source = source
            phase = int.from_bytes(
                hashlib.sha256(repr(key).encode()).digest()[:2], "big"
            )
            entry.next_refresh = time.monotonic() + self.ttl * (
                1 + 0.25 * phase / 65535
            )
            return entry.source
