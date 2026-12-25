"""VM lifecycle contract. Strategy assignment is owned by the trading runtime."""

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol


class WorkerState(StrEnum):
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    STOPPED = "stopped"
    TERMINATED = "terminated"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class TradingWorker:
    reference: str
    request_id: str
    state: WorkerState


class TradingWorkerProvider(Protocol):
    def create(self, request_id: str) -> TradingWorker: ...

    def list_workers(self) -> list[TradingWorker]: ...

    def terminate(self, reference: str, *, request_id: str | None = None) -> None: ...
