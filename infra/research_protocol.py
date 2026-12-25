"""Validated result records sent by an isolated research execution."""

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat


class WireModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Fill(WireModel):
    timestamp: datetime
    price: FiniteFloat
    quantity: FiniteFloat
    type: str = Field(max_length=64)


class Trade(WireModel):
    client_order_id: str = Field(max_length=200)
    direction: str = Field(max_length=32)
    timestamp_entry: datetime
    timestamp_exit: datetime
    entry_price: FiniteFloat
    exit_price: FiniteFloat
    quantity: FiniteFloat
    pnl: FiniteFloat
    commission: FiniteFloat
    exit_reason: str = Field(max_length=128)
    decision_trace_json: dict[str, Any] | None = None
    l2_ideal_entry_price: FiniteFloat | None = None
    l2_entry_slippage_usd: FiniteFloat | None = None
    l2_entry_filled_quantity: FiniteFloat | None = None
    l2_ideal_exit_price: FiniteFloat | None = None
    l2_exit_slippage_usd: FiniteFloat | None = None
    l2_filled_qty_at_exit: FiniteFloat | None = None


class TradeRecord(WireModel):
    trial: int | None = Field(default=None, ge=1, le=30)
    symbol: str
    trade: Trade
    fills: list[Fill] = Field(max_length=2048)


class GeneticCandidate(WireModel):
    rank: int = Field(ge=1)
    strategy_json: dict[str, Any]
    fitness_score: FiniteFloat
    kpis_json: dict[str, Any]


class ResultManifest(WireModel):
    files: list[str] = Field(default_factory=list, max_length=4)
    summary: dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def bounded_summary(cls, data):
        kpis = data.get("portfolio_kpis")
        if not isinstance(kpis, dict):
            return {}
        return {
            "portfolio_kpis": {
                key: value
                for key, value in kpis.items()
                if isinstance(key, str)
                and len(key) <= 80
                and type(value) in {int, float}
            }
        }


class Result(WireModel):
    archived: bool = False
    data: dict[str, Any] | list[dict[str, Any]]
    files: list[str] = Field(default_factory=list, max_length=4)


class Trial(WireModel):
    iteration: int = Field(ge=1, le=30, strict=True)
    params: dict[str, Any]
