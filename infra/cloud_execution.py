"""Provider contract for the durable compute dispatcher."""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, AsyncIterator, Mapping, Protocol


LaunchConfig = Mapping[str, Any]


@dataclass(frozen=True)
class ComputeRequest:
    task_id: str
    vcpu: int
    memory_mib: int
    timeout_seconds: int
    disk_gib: int = 20
    capacity: str = "ON_DEMAND"
    isolated_pipeline: bool = False
    ai_worker: bool = False
    pipeline_token: str | None = field(default=None, repr=False)
    isolated_research: bool = False
    research_token: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class Execution:
    ref: str
    stopped: bool = False
    stopping: bool = False
    billable_seconds: int | None = None
    stopped_at: datetime | None = None
    interrupted: bool = False


@dataclass(frozen=True)
class LaunchResult:
    execution_ref: str | None = None
    rejected: bool = False
    spot_unavailable: bool = False


class ComputeProvider(Protocol):
    name: str

    async def launch(
        self, config: LaunchConfig, request: ComputeRequest
    ) -> LaunchResult: ...

    async def find(self, config: LaunchConfig, task_id: str) -> list[str]: ...

    async def find_stopped(
        self, config: LaunchConfig, task_id: str
    ) -> Execution | None: ...

    async def inspect(self, config: LaunchConfig, ref: str) -> Execution | None: ...

    async def cancel(self, config: LaunchConfig, ref: str, reason: str) -> None: ...

    def owned_executions(
        self, config: LaunchConfig
    ) -> AsyncIterator[tuple[str, str]]: ...
