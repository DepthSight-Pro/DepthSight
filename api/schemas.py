# api/schemas.py
import re
from enum import Enum
from pydantic import (
    BaseModel,
    Field,
    EmailStr,
    ConfigDict,
    model_validator,
    field_validator,
    computed_field,
    AliasChoices,
)
from pydantic.alias_generators import to_snake, to_camel
from typing import TypeVar, Generic, Optional, List, Any, Dict, Union, Tuple, Literal
from datetime import datetime, date, timezone
from . import schemas
from bot_module.symbol_selection import SymbolSelectionConfig  # noqa: F401
import uuid

BACKTEST_ENGINE_ALIASES = {
    "vector": "vector",
    "turbo": "vector",
    "kline": "kline",
    "precision": "kline",
}


def normalize_backtest_engine(raw_engine: Any, default: str = "vector") -> str:
    normalized = str(raw_engine or "").strip().lower()
    if not normalized:
        return default

    if normalized not in BACKTEST_ENGINE_ALIASES:
        allowed_values = ", ".join(sorted(BACKTEST_ENGINE_ALIASES))
        raise ValueError(
            f"Invalid backtest_engine '{raw_engine}'. Allowed values: {allowed_values}."
        )

    return BACKTEST_ENGINE_ALIASES[normalized]


# --- User Schemas ---
class UserBase(BaseModel):
    username: str
    email: EmailStr


class UserCreate(UserBase):
    password: str
    ref_code: Optional[str] = None
    source: Optional[str] = None  # 'pwa' or 'desktop'

    @field_validator("username")
    def username_must_be_safe(cls, v: str) -> str:
        if not re.match(r"^[a-zA-Z0-9_.-]*$", v):
            raise ValueError("Username contains invalid characters.")
        return v


class EmailRequest(BaseModel):
    email: EmailStr


class PasswordResetRequest(BaseModel):
    email: EmailStr
    source: Optional[str] = None


class PasswordResetConfirm(BaseModel):
    token: str
    new_password: str = Field(min_length=6)


class User(UserBase):
    id: int
    created_at: datetime
    plan: str
    is_active: bool = True
    role: str
    xp: int
    level: int
    referral_code: Optional[str] = None
    affiliate_commission_rate: Optional[float] = None  # Added field
    is_totp_enabled: bool = False
    share_community_memories: bool = False

    model_config = ConfigDict(
        from_attributes=True,
        alias_generator=to_camel,
        populate_by_name=True,
    )


class PaginatedUsers(BaseModel):
    total: int
    users: List[User]


class AdminUserStats(BaseModel):
    referral_count: int
    paying_referral_count: int
    total_earnings: float
    pending_earnings: float

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class AdminUser(User):
    stats: Optional[AdminUserStats] = None


class PaginatedAdminUsers(BaseModel):
    total: int
    users: List[AdminUser]


# --- Token Schemas ---
class Token(BaseModel):
    access_token: str
    refresh_token: Optional[str] = None
    token_type: str = "bearer"


class LoginResponse(BaseModel):
    token: Optional[Token] = None
    user: Optional[User] = None
    requires_2fa: bool = False
    temp_token: Optional[str] = None


# --- 2FA / TOTP Schemas ---
class TotpSetupResponse(BaseModel):
    secret: str
    qr_code: str
    manual_entry_key: str
    otpauth_url: str

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class TotpConfirmRequest(BaseModel):
    secret: str
    code: str

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class TotpConfirmResponse(BaseModel):
    success: bool
    message: str
    backup_codes: List[str]

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class TotpVerifyLoginRequest(BaseModel):
    temp_token: str
    code: str

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class TotpDisableRequest(BaseModel):
    code: str
    password: Optional[str] = None

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class TotpRegenerateBackupCodesRequest(BaseModel):
    code: str

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class TotpBackupCodesResponse(BaseModel):
    backup_codes: List[str]

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class TotpStatusResponse(BaseModel):
    is_totp_enabled: bool
    remaining_backup_codes_count: int = 0

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class GoogleLoginRequest(BaseModel):
    token: str


class TokenData(BaseModel):
    username: Optional[str] = None


# --- Push Notification Schemas ---


class PushSubscriptionKeys(BaseModel):
    p256dh: str
    auth: str


class PushSubscription(BaseModel):
    endpoint: str
    keys: PushSubscriptionKeys


class PushUnsubscribePayload(BaseModel):
    endpoint: str


class CreatePaymentRequest(BaseModel):
    plan_name: str
    currency: Optional[str] = None


class ApiKeyBase(BaseModel):
    name: str
    exchange: str

    @field_validator("name")
    def name_must_be_safe(cls, v: str) -> str:
        if not re.match(r"^[a-zA-Z0-9_\s.-]*$", v):
            raise ValueError("Name contains invalid characters.")
        return v


class ApiKeyCreate(ApiKeyBase):
    api_key: str
    api_secret: str
    api_password: Optional[str] = None
    builder_fee_rate: Optional[str] = None
    native_builder_fee_units: Optional[int] = Field(
        default=None, strict=True, ge=0, le=65535
    )

    model_config = ConfigDict(
        alias_generator=to_snake,
        populate_by_name=True,
    )


class ApiKey(ApiKeyBase):
    id: int
    key_prefix: str
    status: str
    is_active: bool = True
    created_at: datetime
    last_used: Optional[datetime] = None

    model_config = ConfigDict(
        from_attributes=True,
        alias_generator=to_camel,
        populate_by_name=True,
    )


class ApiKeyStatusUpdate(BaseModel):
    is_active: bool


class AssetBalance(BaseModel):
    asset: str
    free: float
    locked: float
    total: float

    model_config = ConfigDict(
        from_attributes=True,
        alias_generator=to_camel,
        populate_by_name=True,
    )


class AccountBalance(BaseModel):
    api_key_id: int
    api_key_name: str
    exchange: str = "unknown"
    market_type: str = "futures_usdtm"
    balance: float
    available_balance: float
    unrealized_pnl: float
    margin_used: float
    total_equity: float = 0.0
    assets: List[AssetBalance] = Field(default_factory=list)

    model_config = ConfigDict(
        from_attributes=True,
        alias_generator=to_camel,
        populate_by_name=True,
    )


class MarketBalanceSummary(BaseModel):
    market_type: str
    total_balance: float
    total_available: float
    total_unrealized_pnl: float
    total_margin_used: float
    total_equity: float
    accounts_count: int

    model_config = ConfigDict(
        from_attributes=True,
        alias_generator=to_camel,
        populate_by_name=True,
    )


class MultiAccountOverview(BaseModel):
    market_type: str = "all"
    total_balance: float
    total_available: float
    total_unrealized_pnl: float
    total_margin_used: float = 0.0
    total_equity: float = 0.0
    market_breakdown: List[MarketBalanceSummary] = Field(default_factory=list)
    accounts: List[AccountBalance]

    model_config = ConfigDict(
        from_attributes=True,
        alias_generator=to_camel,
        populate_by_name=True,
    )


class PaperWallet(BaseModel):
    asset: str
    balance: float

    model_config = ConfigDict(
        from_attributes=True,
        alias_generator=to_camel,
        populate_by_name=True,
    )


# --- Config Schemas ---


# --- Blacklist Schemas ---
class BlacklistedCoin(BaseModel):
    """Represents a single blacklisted coin."""

    symbol: str  # e.g., "BTCUSDT"
    until: Optional[datetime] = (
        None  # None = permanent, datetime = until specified time
    )
    reason: Optional[str] = None  # Optional reason for blacklisting
    added_at: datetime = Field(default_factory=datetime.utcnow)

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        serialize_by_alias=True,  # Use camelCase during serialization
    )


class AutoBlacklistRule(BaseModel):
    """Rule for automatically blacklisting a coin."""

    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    enabled: bool = True
    consecutive_stops: int = Field(
        ge=1, description="Number of consecutive stop-losses to trigger the rule"
    )
    within_period: Optional[Literal["15m", "30m", "1h", "2h", "4h", "8h", "24h"]] = (
        Field(
            default=None,
            description="Time window to track stop-losses. None = no time limit (any consecutive stop-losses)",
        )
    )
    duration: Literal["1h", "4h", "8h", "end_of_day", "permanent"] = Field(
        default="end_of_day",
        description="Lock duration: 1h, 4h, 8h, end_of_day, permanent",
    )

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        serialize_by_alias=True,  # Use camelCase during serialization
    )


class BlacklistSettings(BaseModel):
    """Blacklist settings for coins."""

    coins: List[BlacklistedCoin] = Field(default_factory=list)
    auto_rules: List[AutoBlacklistRule] = Field(
        default_factory=list, description="Rules for automatically blacklisting"
    )

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        serialize_by_alias=True,  # Use camelCase during serialization
    )


class RiskManagementSettings(BaseModel):
    # Existing fields
    maxDrawdown: float
    maxConsecutiveLosses: Optional[int] = None
    dailyMaxLossPercent: Optional[float] = None
    maxConcurrentTrades: int
    stopLossEnabled: bool
    defaultStopLossPercent: Optional[float] = None
    maxStopDistancePct: float = Field(
        default=10.0,
        description="Maximum allowed distance to stop-loss in % of entry price",
    )
    riskPerTradePercent: Optional[float] = Field(
        default=1.0, description="Risk per trade in % of balance for live trading"
    )

    # NEW FIELDS for Adaptive RM
    strategySymbolAdjustmentEnabled: bool = Field(
        default=False, description="Enable adaptive risk manager"
    )
    strategySymbolWindowSize: int = Field(
        default=20, gt=0, description="Number of trades for analysis"
    )
    strategySymbolMinTradesForAssessment: int = Field(
        default=10,
        gt=0,
        description="Minimum number of trades for the first evaluation",
    )
    strategySymbolPnlThresholdPct: float = Field(
        default=-150.0, description="PnL threshold to reduce risk (in % of risk)"
    )
    strategySymbolWinRateThresholdPct: float = Field(
        default=35.0, ge=0, le=100, description="WinRate threshold to reduce risk (%)"
    )
    strategySymbolMaxConsecutiveLosses: int = Field(
        default=5, gt=0, description="Max consecutive losses to reduce risk"
    )

    strategySymbolRecoveryConsecutiveWins: int = Field(
        default=3, gt=0, description="Number of wins to restore risk"
    )
    strategy_symbol_recovery_pnl_threshold_pct: float = 50.0
    strategy_symbol_cooldown_after_penalty_seconds: int = 86400

    blacklist: Optional[BlacklistSettings] = Field(
        default=None, description="Coin blacklist for trading"
    )

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class BacktestRiskManagementSettings(BaseModel):
    maxDrawdown: float
    dailyMaxLossPercent: Optional[float] = None
    maxConsecutiveLosses: int
    maxConcurrentTrades: int
    stopLossEnabled: bool
    defaultStopLossPercent: Optional[float] = None
    maxStopDistancePct: float = Field(
        default=10.0,
        description="Maximum allowed distance to stop-loss in % of entry price",
    )
    riskPerTradePercent: Optional[float] = Field(
        default=1.0, description="Risk per trade in % of balance"
    )
    leverage: Optional[float] = Field(default=10.0, description="Leverage")
    strategySymbolAdjustmentEnabledForBacktest: bool = Field(
        default=False, description="Enable adaptive risk manager for backtests"
    )

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class ExchangePlatformSettings(BaseModel):
    enabled: bool
    api_key_name: str


class ExchangeSettings(BaseModel):
    binance: Optional[ExchangePlatformSettings] = None
    binance_futures: Optional[ExchangePlatformSettings] = None
    binance_spot: Optional[ExchangePlatformSettings] = None
    hyperliquid: Optional[ExchangePlatformSettings] = None

    model_config = ConfigDict(extra="allow")


class NotificationSettings(BaseModel):
    emailEnabled: bool
    telegramEnabled: bool
    telegramChatId: Optional[str] = None
    telegramUsername: Optional[str] = None

    # Granular Telegram notification settings (all default to True for backward compatibility)
    notifyNewPosition: bool = True
    notifyPositionClosed: bool = True
    notifyPartialTp: bool = True
    notifySlMovedToBe: bool = True
    notifyRiskAlerts: bool = True
    notifyOrderErrors: bool = True
    notifyBotErrors: bool = True
    notifyBlacklistAlerts: bool = True
    shareTelemetry: bool = False

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class TestNotificationRequest(BaseModel):
    chat_id: str


class SupportTicketCreate(BaseModel):
    subject: str
    category: str
    description: str
    context: Optional[Dict[str, Any]] = None
    screenshot: Optional[str] = None

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class SupportTicketMessageResponse(BaseModel):
    id: int
    ticket_id: str
    sender_name: str
    text: str
    image: Optional[str] = None
    is_admin: bool
    created_at: datetime

    model_config = ConfigDict(
        from_attributes=True,
        alias_generator=to_camel,
        populate_by_name=True,
    )


class SupportTicket(BaseModel):
    id: str
    subject: str
    category: str
    description: str
    status: str
    created_at: datetime
    updated_at: datetime
    context: Optional[Dict[str, Any]] = None
    screenshot: Optional[str] = None
    messages: List[SupportTicketMessageResponse] = []

    model_config = ConfigDict(
        from_attributes=True,
        alias_generator=to_camel,
        populate_by_name=True,
    )


class SupportTicketUpdate(BaseModel):
    status: Optional[str] = None
    category: Optional[str] = None

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class AdminSupportTicket(SupportTicket):
    user_email: Optional[str] = None

    model_config = ConfigDict(
        from_attributes=True,
        alias_generator=to_camel,
        populate_by_name=True,
    )


class SupportTicketMessageCreate(BaseModel):
    text: str
    sender_name: Optional[str] = None
    image: Optional[str] = None

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class SupportTicketStatusResponse(BaseModel):
    id: str
    status: str
    subject: str
    category: str
    created_at: datetime

    model_config = ConfigDict(
        from_attributes=True,
        alias_generator=to_camel,
        populate_by_name=True,
    )


class DataSourceStatus(BaseModel):
    name: str
    connected: bool
    lastSync: Optional[datetime] = None
    error: Optional[str] = None


class AppConfigBase(BaseModel):
    risk_management: Optional[RiskManagementSettings] = None
    backtest_risk_management: Optional[BacktestRiskManagementSettings] = None
    notifications: NotificationSettings
    data_sources: Dict[str, Any]
    exchange_settings: Optional[ExchangeSettings] = None
    is_mining_enabled: Optional[bool] = False


class AppConfigCreate(AppConfigBase):
    pass


class AppConfig(BaseModel):
    user_id: int  # Missing field added
    risk_management: Optional[RiskManagementSettings] = None
    backtest_risk_management: Optional[BacktestRiskManagementSettings] = None
    exchange_settings: Optional[Dict[str, Any]] = None
    notifications: Optional[Dict[str, Any]] = None
    data_sources: Optional[Dict[str, Any]] = None
    api_keys: List[ApiKey] = []
    is_mining_enabled: bool = False

    model_config = ConfigDict(
        from_attributes=True,
        alias_generator=to_camel,  # Removed to make tests pass
        populate_by_name=True,
    )


# --- Task Schemas ---
class BacktestRunRequest(BaseModel):
    name: Optional[str] = None
    strategy_name: str
    symbol: str
    start_date: str  # Keep as string for input
    end_date: str  # Keep as string for input
    market_type: Literal["spot", "futures"] = Field(
        default="futures",
        description="The market type for the backtest ('spot' or 'futures')",
    )
    min_foundation_weight_threshold: Optional[float] = Field(
        default=None,
        description="Override the minimum foundation weight threshold for this specific run.",
    )
    foundation_weights: Optional[Dict[str, float]] = Field(
        default=None,
        description="Override the foundation weights for this specific run.",
    )
    params: Optional[Dict[str, Any]] = None
    l2_storage_path: Optional[str] = Field(
        None, description="Path to L2 historical data storage for DepthSightBacktester."
    )

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )

    @model_validator(mode="after")
    def check_dates(self):
        # Ensure start_date and end_date are present, otherwise validation might have already failed for missing fields
        # This validator runs *after* individual field validation.
        if self.start_date is None or self.end_date is None:
            # This case should ideally be caught by Pydantic's own required field validation
            # if start_date and end_date are not Optional. If they are optional, this check is needed.
            # Assuming they are not Optional as per the original schema.
            return self  # Let Pydantic handle missing field errors

        start_date_str, end_date_str = self.start_date, self.end_date

        # Attempt to parse with or without 'Z' and handle potential timezone awareness
        # Pydantic v2 fromisoformat is generally quite good.
        try:
            # Remove 'Z' if present, as fromisoformat in Python < 3.11 doesn't like 'Z' directly for non-aware datetime
            # For timezone-aware, it's better to ensure 'Z' is handled as UTC.
            # If dates are expected to be timezone-naive locally:
            start_dt_naive = datetime.fromisoformat(start_date_str.replace("Z", ""))
            end_dt_naive = datetime.fromisoformat(end_date_str.replace("Z", ""))

            # If they should be timezone-aware (UTC from 'Z'):
            # start_dt_aware = datetime.fromisoformat(start_date_str) if 'Z' in start_date_str else datetime.fromisoformat(start_date_str+'+00:00')
            # end_dt_aware = datetime.fromisoformat(end_date_str) if 'Z' in end_date_str else datetime.fromisoformat(end_date_str+'+00:00')
            # For this example, let's assume naive datetime comparison or that fromisoformat handles it.
            # The key is consistent handling.
            start_dt = start_dt_naive
            end_dt = end_dt_naive

        except ValueError as e:
            raise ValueError(
                f"Invalid date format for start_date or end_date. Ensure dates are ISO 8601 strings (e.g., YYYY-MM-DDTHH:MM:SS or YYYY-MM-DDTHH:MM:SSZ). Error: {e}"
            )

        if start_dt >= end_dt:
            raise ValueError("start_date must be strictly before end_date")

        if self.params is not None:
            normalized_params = dict(self.params)
            normalized_params["backtest_engine"] = normalize_backtest_engine(
                normalized_params.get("backtest_engine"),
                default="vector",
            )
            self.params = normalized_params
        return self


class OptimizationRunRequest(BaseModel):
    strategy_name: str
    symbol: str
    start_date: str
    end_date: str
    optuna_config: Optional[Dict[str, Any]] = None


class Task(BaseModel):
    task_id: str
    status: str
    task_type: str
    submitted_at: datetime
    completed_at: Optional[datetime] = None
    results: Optional[Any] = None
    error_message: Optional[str] = None
    model_config = ConfigDict(from_attributes=True)


class TradeExecution(BaseModel):
    timestamp: datetime
    price: float
    quantity: float
    type: str  # 'ENTRY' | 'EXIT'

    model_config = ConfigDict(from_attributes=True)


# --- Trade Schema (NEW SCHEMA) ---
class Trade(BaseModel):
    id: int
    trade_uuid: str
    timestamp_close: datetime
    timestamp_entry: Optional[datetime] = None  # When position was actually opened
    timestamp_signal: Optional[datetime] = None  # When signal was generated
    symbol: str
    strategy_config_id: Optional[str] = None
    direction: str
    entry_price: Optional[float] = None  # Can be None for incomplete entries
    exit_price: Optional[float] = None  # Can be None for incomplete entries
    pnl: Optional[float] = None
    commission: Optional[float] = None
    exit_reason: Optional[str] = None
    quantity: Optional[float] = None
    trade_mode: str
    api_key_id: Optional[int] = None
    # New fields for grouping partial exits
    position_entry_id: Optional[str] = None
    exit_type: Optional[str] = None
    is_final_exit: Optional[bool] = False
    # Maximum floating profit and loss during the trade
    max_floating_profit: Optional[float] = None  # MFE - Maximum floating profit in USD
    max_floating_loss: Optional[float] = None  # MAE - Maximum floating loss in USD
    # Decision trace for foundation analysis (works for visual and genetic strategies)
    signal_details_json: Optional[Dict[str, Any]] = None
    exchange: Optional[str] = None
    tick_size: Optional[float] = None
    executions: List[TradeExecution] = []

    model_config = ConfigDict(from_attributes=True)

    @model_validator(mode="after")
    def extract_executions(self) -> "Trade":
        if not self.executions and self.signal_details_json:
            # Check both possible keys for executions
            exec_events = self.signal_details_json.get(
                "execution_events"
            ) or self.signal_details_json.get("executions")

            if exec_events and isinstance(exec_events, list):
                extracted = []
                for event in exec_events:
                    try:
                        # Handle potential string or numeric timestamps
                        timestamp = event.get("timestamp") or event.get("time")
                        price = event.get("price") or event.get("fill_price")
                        quantity = event.get("quantity") or event.get("qty")
                        exec_type = event.get("type") or event.get("execution_type")

                        if timestamp and price is not None and quantity is not None:
                            extracted.append(
                                TradeExecution(
                                    timestamp=timestamp,
                                    price=float(price),
                                    quantity=float(quantity),
                                    type=str(exec_type or "ENTRY").upper(),
                                )
                            )
                    except Exception:
                        continue
                self.executions = extracted
        return self


class TradeAnalyticsCreate(BaseModel):
    user_id: int
    source_type: str
    source_trade_id: str
    strategy_config_id: Optional[str] = None
    symbol: str
    direction: str
    timestamp_close: datetime
    pnl_usd: float
    win_rate_contribution: int
    profit_factor_gross_profit: float
    profit_factor_gross_loss: float
    used_foundations: List[
        str
    ]  # Now includes ALL entry conditions (foundations + indicators)
    used_filters: List[str]
    used_management_blocks: List[str]


# 1. Create TypeVar. This is a type variable.
DataType = TypeVar("DataType")


# 2. Modify ApiResponseData to inherit from Generic[DataType]
class ApiResponseData(BaseModel, Generic[DataType]):
    """
    Standardized API response structure with a 'data' field,
    the type of which can be anything (thanks to Generic).
    """

    data: DataType
    error: Optional[str] = None
    detail: Optional[Any] = None  # For additional error information

    model_config = {
        "from_attributes": True,
    }


class ApiResponse(BaseModel):
    """
    Simple wrapper for responses where 'data' is a dictionary
    (compatible with legacy code).
    """

    data: Dict[str, Any]


# Schemas for displaying status and progress of backtest
class ProgressInfoKpis(BaseModel):
    progress: float
    current_date: str
    balance: float
    pnl: float
    trades: int
    wins: Optional[int] = None  # Add field for wins
    losses: Optional[int] = None  # Add field for losses
    win_rate: float
    max_drawdown: float
    equity_curve_live: Optional[List[List[Any]]] = None
    live_trades: List[Trade] = []


class ProgressInfoEvent(BaseModel):
    timestamp: str
    type: str
    message: str


class ProgressInfo(BaseModel):
    kpis: ProgressInfoKpis
    events: List[ProgressInfoEvent]


# --- Add field to BacktestResults ---
class BacktestResults(BaseModel):
    total_pnl: float
    sharpe_ratio: float
    win_rate: float
    max_drawdown: float
    trades_count: int
    equity_curve: Optional[List[List[Any]]] = None
    trades: List[Trade] = []


class BacktestTrade(BaseModel):
    id: int
    direction: str
    timestamp_entry: datetime
    timestamp_exit: datetime
    entry_price: float
    exit_price: float
    quantity: float
    pnl: float
    commission: float
    exit_reason: str
    decision_trace_json: Optional[dict] = None

    executions: List[TradeExecution] = []

    symbol: str
    strategy_name: str
    tick_size: Optional[float] = None

    model_config = ConfigDict(from_attributes=True)


class PaginatedTradesResponse(BaseModel):
    total: int
    trades: List[BacktestTrade]


class BacktestRunListItem(BaseModel):
    """Lightweight schema for the backtests list."""

    id: str
    task_id: str
    strategy_name: str
    symbol: str
    status: str
    created_at: datetime
    completed_at: Optional[datetime] = None
    pnl: Optional[float] = None  # Will be extracted from KPI
    win_rate: Optional[float] = None  # Will be extracted from KPI

    model_config = ConfigDict(from_attributes=True)


class BacktestRunDetails(BacktestRunListItem):
    """Full schema for a single backtest with all details."""

    start_date: datetime  # These are for response, not input
    end_date: datetime
    initial_balance: float
    strategy_params: Dict[str, Any] = Field(alias="parameters_json")
    kpi_results_json: Optional[Dict[str, Any]] = None
    error_message: Optional[str] = None
    equity_curve_json: Optional[List[List[Any]]] = None
    analytics_report_json: Optional[Dict[str, Any]] = None
    trades: List[BacktestTrade] = []
    tick_size: Optional[float] = None
    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


# --- Schemas for Sharing Backtests ---


class ShareCreate(BaseModel):
    """Schema for creating a public backtest link request."""

    is_strategy_name_public: bool = Field(alias="isStrategyNamePublic")
    are_parameters_public: bool = Field(alias="areParametersPublic")
    publish_to_leaderboard: bool = Field(default=False, alias="publishToLeaderboard")

    model_config = ConfigDict(
        populate_by_name=True,
    )


class ShareResponseData(BaseModel):
    """Schema for the public link creation response."""

    share_url: str = Field(alias="shareUrl")
    public_slug: str = Field(alias="publicSlug")

    model_config = ConfigDict(populate_by_name=True, alias_generator=to_camel)


class SharedBacktestPeriod(BaseModel):
    start: datetime
    end: datetime


class SharedBacktestData(BaseModel):
    """Schema for the public backtest results page."""

    strategy_name: str = Field(alias="strategyName")
    symbol: str
    period: SharedBacktestPeriod
    kpis: Dict[str, Any]
    equity_curve: List[Any] = Field(alias="equityCurve")
    parameters: Optional[Dict[str, Any]] = None
    strategy_config: Optional[Dict[str, Any]] = Field(None, alias="strategyConfig")

    model_config = ConfigDict(populate_by_name=True, alias_generator=to_camel)


class TradeShareCreate(BaseModel):
    """Schema for creating a public trade link request."""

    pnl_display_mode: str = Field(
        default="PERCENT", alias="pnlDisplayMode"
    )  # "PERCENT", "USD", "BOTH"
    is_strategy_name_public: bool = Field(default=True, alias="isStrategyNamePublic")
    is_quantity_public: bool = Field(default=False, alias="isQuantityPublic")
    is_prices_public: bool = Field(default=True, alias="isPricesPublic")

    model_config = ConfigDict(populate_by_name=True)


class TradeShareResponseData(BaseModel):
    """Schema for the public trade link response."""

    share_url: str = Field(alias="shareUrl")
    public_slug: str = Field(alias="publicSlug")
    referral_code: Optional[str] = Field(None, alias="referralCode")

    model_config = ConfigDict(populate_by_name=True, alias_generator=to_camel)


class SharedTradeData(BaseModel):
    """Schema for the public trade results page & OG image."""

    id: int
    trade_uuid: str = Field(alias="tradeUuid")
    symbol: str
    direction: str
    exchange: Optional[str] = None
    market_type: Optional[str] = Field(None, alias="marketType")
    entry_price: Optional[float] = Field(None, alias="entryPrice")
    exit_price: Optional[float] = Field(None, alias="exitPrice")
    pnl: Optional[float] = None
    roi_pct: Optional[float] = Field(None, alias="roiPct")
    quantity: Optional[float] = None
    timestamp_entry: Optional[datetime] = Field(None, alias="timestampEntry")
    timestamp_close: datetime = Field(alias="timestampClose")
    duration_seconds: Optional[int] = Field(None, alias="durationSeconds")
    exit_reason: Optional[str] = Field(None, alias="exitReason")
    strategy_name: Optional[str] = Field(None, alias="strategyName")
    pnl_display_mode: str = Field(default="PERCENT", alias="pnlDisplayMode")
    max_floating_profit: Optional[float] = Field(None, alias="maxFloatingProfit")
    max_floating_loss: Optional[float] = Field(None, alias="maxFloatingLoss")
    author_username: Optional[str] = Field(None, alias="authorUsername")
    referral_code: Optional[str] = Field(None, alias="referralCode")
    bonus_tokens: int = Field(default=1000, alias="bonusTokens")

    model_config = ConfigDict(populate_by_name=True, alias_generator=to_camel)


class PortfolioBacktestRunListItem(BaseModel):
    """Lightweight schema for the portfolio backtests list."""

    id: str  # task_id will be used
    name: str
    status: str
    created_at: datetime
    completed_at: Optional[datetime] = None
    pnl: Optional[float] = None
    sharpe_ratio: Optional[float] = None

    model_config = ConfigDict(from_attributes=True)


# Modify TaskStatusResponse for backward compatibility, but new endpoints will use BacktestRun*
# --- Schemas for Optimization Progress ---
class OptimizationTrial(BaseModel):
    trial_number: int
    params: Dict[str, Any]
    value: float  # Objective function value for this trial
    datetime_start: Optional[datetime] = None
    datetime_complete: Optional[datetime] = None
    # Potentially add state like 'COMPLETE', 'FAIL', 'PRUNED' if Optuna provides it easily


class OptimizationProgressInfo(BaseModel):
    current_trial_number: (
        int  # Number of the trial currently being processed or just finished
    )
    total_trials_planned: Optional[int] = (
        None  # If known (e.g., n_trials in Optuna study)
    )
    best_trial_so_far: Optional[OptimizationTrial] = (
        None  # Details of the best trial found up to this point
    )
    recent_trials: List[
        OptimizationTrial
    ] = []  # Optional: keep a list of the last N trials
    status_message: Optional[str] = (
        None  # e.g., "Running trial 15/100", "Study optimization finished."
    )
    # Could also include study.user_attrs or other relevant Optuna study metadata if needed


class TaskStatusResponse(BaseModel):
    task_id: str
    status: str
    result_url: Optional[str] = None
    submitted_at: datetime
    request_params: Optional[Dict[str, Any]] = None
    progress_info: Optional[
        Union[ProgressInfo, OptimizationProgressInfo, "GeneticRunProgress"]
    ] = None  # MODIFIED
    completed_at: Optional[datetime] = None
    error_message: Optional[str] = None
    # Updated results to accommodate different task result types
    results: Optional[Union["BacktestResults", "PortfolioBacktestResult", Any]] = (
        None  # Forward reference with quotes
    )


class PaginatedTasksResponse(BaseModel):
    total: int
    tasks: List[TaskStatusResponse]


class PortfolioStatus(BaseModel):
    balance: float
    today_pnl: float
    is_trading_allowed: bool
    consecutive_losses: int
    timestamp_utc: datetime
    market_type: str = "all"
    total_available: float = 0.0
    total_unrealized_pnl: float = 0.0
    total_margin_used: float = 0.0
    market_breakdown: List[MarketBalanceSummary] = Field(default_factory=list)


class HedgeLaunchConfig(BaseModel):
    """Hedge (mirror) launch options: one strategy on two exchanges.

    The backend fans a hedge launch out into two START_STRATEGY commands
    (leg A trades as-is, leg B inverts signals). Each leg stays an
    independent trade with its own volume/rebate; ``exit_policy`` only
    controls whether a final exit of one leg market-closes the sibling.
    """

    enabled: bool = False
    leg_b_api_key_id: Optional[int] = Field(
        None, description="API key (account) for the mirror leg B"
    )
    side_mode: str = Field(
        "OPPOSITE", description="Only OPPOSITE (LONG+SHORT) is supported"
    )
    exit_policy: str = Field(
        "RACE_FINAL_MARKET",
        description="RACE_FINAL_MARKET (first final exit market-closes the sibling), "
        "SPREAD_PROFIT_EXIT (one-sided spread take-profit on pair PnL), "
        "SPREAD_CONVERGENCE_EXIT (close BOTH legs when the cross-exchange "
        "spread narrows back to the entry spread), "
        "INDEPENDENT (each leg to its own TP/SL), "
        "MOVE_SL_TO_BE (reserved, currently behaves as INDEPENDENT)",
    )
    size_mode: str = Field(
        "FIXED_NOTIONAL",
        description="FIXED_NOTIONAL (both legs open the same USD notional), "
        "SYNC_STEP (exact synced volumes via a shared lot step, simultaneous), "
        "or INDEPENDENT (each leg sizes by its own risk %)",
    )
    notional_usd: Optional[float] = Field(
        None,
        description="Target USD notional per leg when size_mode is "
        "FIXED_NOTIONAL or SYNC_STEP",
    )
    entry_sync_timeout_sec: float = Field(
        120.0,
        description="SYNC_STEP orphan watchdog: close a lone leg if the "
        "sibling has no entry within this many seconds (0 disables)",
    )
    spread_exit_threshold_pct: float = Field(
        0.5,
        description="Pair profit trigger for SPREAD_PROFIT_EXIT "
        "(percent of combined notional)",
    )
    spread_exit_cooldown_sec: float = Field(
        60.0,
        description="Min seconds between spread exits of one pair",
    )
    spread_convergence_ratio_pct: float = Field(
        80.0,
        description="SPREAD_CONVERGENCE_EXIT: close both legs after the "
        "spread has narrowed by this percent from the entry spread, "
        "e.g. 80 = close at 20% of entry (0 disables)",
    )
    spread_convergence_target_pct: float = Field(
        0.0,
        description="SPREAD_CONVERGENCE_EXIT: absolute spread target in "
        "percent of mid-price (0 disables)",
    )

    @field_validator("exit_policy")
    @classmethod
    def _normalize_exit_policy(cls, v: Any) -> str:
        allowed = {
            "INDEPENDENT",
            "RACE_FINAL_MARKET",
            "MOVE_SL_TO_BE",
            "SPREAD_PROFIT_EXIT",
            "SPREAD_CONVERGENCE_EXIT",
        }
        normalized = str(v or "RACE_FINAL_MARKET").strip().upper()
        if normalized not in allowed:
            raise ValueError(
                f"Invalid hedge exit_policy '{v}'. Allowed: {sorted(allowed)}."
            )
        return normalized

    @field_validator("side_mode")
    @classmethod
    def _normalize_side_mode(cls, v: Any) -> str:
        normalized = str(v or "OPPOSITE").strip().upper()
        if normalized != "OPPOSITE":
            raise ValueError("Only hedge side_mode 'OPPOSITE' is supported.")
        return normalized

    @field_validator("size_mode")
    @classmethod
    def _normalize_size_mode(cls, v: Any) -> str:
        allowed = {"FIXED_NOTIONAL", "INDEPENDENT", "SYNC_STEP"}
        normalized = str(v or "FIXED_NOTIONAL").strip().upper()
        if normalized not in allowed:
            raise ValueError(
                f"Invalid hedge size_mode '{v}'. Allowed: {sorted(allowed)}."
            )
        return normalized

    @model_validator(mode="after")
    def _validate_notional(self) -> "HedgeLaunchConfig":
        if self.enabled and self.size_mode in ("FIXED_NOTIONAL", "SYNC_STEP"):
            if self.notional_usd is None or float(self.notional_usd) <= 0:
                raise ValueError(
                    "hedge.notional_usd must be a positive USD amount "
                    f"when size_mode='{self.size_mode}'."
                )
        try:
            sync_timeout = float(self.entry_sync_timeout_sec)
        except (TypeError, ValueError):
            sync_timeout = -1.0
        if sync_timeout < 0:
            raise ValueError("hedge.entry_sync_timeout_sec must be >= 0.")
        if self.enabled and self.exit_policy == "SPREAD_PROFIT_EXIT":
            if self.size_mode not in ("FIXED_NOTIONAL", "SYNC_STEP"):
                raise ValueError(
                    "hedge.exit_policy='SPREAD_PROFIT_EXIT' requires "
                    "size_mode='FIXED_NOTIONAL' or 'SYNC_STEP' (spread deviation "
                    "maps to pair PnL only at equal notionals)."
                )
            try:
                threshold = float(self.spread_exit_threshold_pct)
            except (TypeError, ValueError):
                threshold = 0.0
            if not 0 < threshold <= 10:
                raise ValueError(
                    "hedge.spread_exit_threshold_pct must be within (0, 10]."
                )
            try:
                cooldown = float(self.spread_exit_cooldown_sec)
            except (TypeError, ValueError):
                cooldown = -1.0
            if cooldown < 0:
                raise ValueError("hedge.spread_exit_cooldown_sec must be >= 0.")
        if self.enabled and self.exit_policy == "SPREAD_CONVERGENCE_EXIT":
            if self.size_mode not in ("FIXED_NOTIONAL", "SYNC_STEP"):
                raise ValueError(
                    "hedge.exit_policy='SPREAD_CONVERGENCE_EXIT' requires "
                    "size_mode='FIXED_NOTIONAL' or 'SYNC_STEP' (pair economics "
                    "need equal legs)."
                )
            try:
                ratio = float(self.spread_convergence_ratio_pct)
            except (TypeError, ValueError):
                ratio = 0.0
            if not 0 <= ratio <= 100:
                raise ValueError(
                    "hedge.spread_convergence_ratio_pct must be within [0, 100]."
                )
            try:
                target = float(self.spread_convergence_target_pct)
            except (TypeError, ValueError):
                target = 0.0
            if not 0 <= target <= 10:
                raise ValueError(
                    "hedge.spread_convergence_target_pct must be within [0, 10]."
                )
            if ratio <= 0 and target <= 0:
                raise ValueError(
                    "hedge SPREAD_CONVERGENCE_EXIT needs at least one exit "
                    "condition: spread_convergence_ratio_pct > 0 or "
                    "spread_convergence_target_pct > 0."
                )
            try:
                conv_cooldown = float(self.spread_exit_cooldown_sec)
            except (TypeError, ValueError):
                conv_cooldown = -1.0
            if conv_cooldown < 0:
                raise ValueError("hedge.spread_exit_cooldown_sec must be >= 0.")
        return self


class StrategyStartRequest(BaseModel):
    """
    Schema for launching a saved strategy configuration request.
    Accepts config ID and optional parameters for overriding.
    """

    config_id: str
    mode: str = "paper"
    symbol_selection_mode: Optional[str] = None
    symbols: Optional[List[str]] = None
    params: Optional[Dict[str, Any]] = None  # For dynamic configuration overrides
    api_key_id: Optional[int] = None  # Subaccount ID (API key) for multi-accounts
    hedge: Optional[HedgeLaunchConfig] = Field(
        None, description="Hedge (mirror) launch on two exchanges at once"
    )


# --- Position Schemas ---
class PositionResponseItem(BaseModel):
    id: str
    symbol: str
    strategy: str
    direction: str  # 'LONG' | 'SHORT'
    size: float
    entry_price: float
    mark_price: float
    pnl: float
    pnl_percent: float
    entry_time: str  # ISO format datetime string
    stop_loss: Optional[float] = None
    take_profit: Optional[float] = None
    market_type: Optional[str] = None
    api_key_id: Optional[int] = None
    exchange: Optional[str] = None
    mode: Optional[str] = Field(None, description="Trading mode: live or paper")
    config_id: Optional[str] = Field(
        None, description="Source strategy config id (position attribution)"
    )
    signal_details_json: Optional[Dict[str, Any]] = None
    executions: Optional[List[TradeExecution]] = None
    partial_tp_orders: Optional[List[Dict[str, Any]]] = None
    dca_orders: Optional[List[Dict[str, Any]]] = None


# --- Strategy Operation Schemas (moved from depthsight_api.py) ---
class StrategyRunRequest(BaseModel):
    strategy_name: str = Field(..., json_schema_extra={"example": "VolumeBreakout"})
    symbol: str = Field(..., json_schema_extra={"example": "BTC/USDT"})
    market_type: str = Field(..., json_schema_extra={"example": "futures"})
    params: Dict[str, Any] = Field(
        ...,
        json_schema_extra={
            "example": {"candle_timeframe": "5m", "stop_loss_atr_multiplier": 1.5}
        },
    )
    # user_id will be added to payload in the endpoint, not part of request body from client directly for this schema


class StrategyInfo(StrategyRunRequest):  # For response
    id: str = Field(..., json_schema_extra={"example": "strat_8a3f-b821"})
    config_id: Optional[str] = Field(
        None, description="Source strategy config id (for multi-instance)"
    )
    status: str = Field(..., json_schema_extra={"example": "running"})
    pnl: Optional[float] = Field(
        None, json_schema_extra={"example": 123.45}
    )  # Made Optional as it might not always be present
    unrealized_pnl: Optional[float] = Field(
        None, description="Unrealized floating PnL of current open positions"
    )
    realized_pnl: Optional[float] = Field(
        None, description="Realized PnL from closed trades"
    )
    total_pnl: Optional[float] = Field(
        None, description="Total PnL (realized + unrealized)"
    )
    open_positions: Optional[int] = Field(
        None, json_schema_extra={"example": 1}
    )  # Made Optional
    started_at: Optional[datetime] = None  # Made Optional
    user_id: Optional[int] = None  # To store who started it, if available from Redis
    symbol_selection_mode: Optional[str] = Field(None, description="STATIC or DYNAMIC")
    symbols: Optional[List[str]] = Field(
        None, description="List of symbols if STATIC mode"
    )
    mode: Optional[str] = Field("paper", description="Trading mode: live or paper")
    api_key_id: Optional[int] = Field(
        None, description="ID of the API key (subaccount) running this strategy"
    )
    exchange: Optional[str] = Field(
        None, description="Exchange id (bitget, bybit, weex, okx, binance)"
    )
    name: Optional[str] = Field(
        None, description="User-defined name for the strategy instance"
    )
    hedge_group_id: Optional[str] = Field(
        None, description="Hedge (mirror) group id shared by both legs"
    )
    hedge_leg: Optional[str] = Field(
        None, description="Hedge leg role: 'A' (as-is) or 'B' (mirrored)"
    )
    hedge_exit_policy: Optional[str] = Field(
        None, description="Hedge exit coupling policy for this instance"
    )

    model_config = ConfigDict(from_attributes=True)


# --- Portfolio Backtest Schemas ---


class PortfolioContractItem(BaseModel):
    id: Optional[str] = Field(
        None,
        description="Optional client-provided unique ID for this contract configuration.",
    )
    strategy_name: str
    symbol: str
    market_type: str = Field(
        default="spot", description="e.g., 'spot', 'futures_usdtm'"
    )
    params: Dict[str, Any]
    # Optional: include exchange rules if they are to be passed per contract
    # min_qty, step_size, tick_size, min_notional etc.
    # These could also be fetched by symbol later if a central exchange_info source exists
    exchange_rules: Optional[Dict[str, Any]] = Field(
        None, description="Optional: min_qty, step_size, tick_size, min_notional"
    )


class PortfolioBacktestRunRequest(BaseModel):
    name: Optional[str] = Field(
        "Portfolio Backtest", description="A descriptive name for the run"
    )
    start_date: str  # ISO format "YYYY-MM-DDTHH:MM:SS" or "YYYY-MM-DD"
    end_date: str  # ISO format
    initial_balance: float
    contracts: List[PortfolioContractItem]
    global_risk_limits: Dict[str, Any] = Field(
        default_factory=lambda: {
            "max_total_exposure_pct": 0.5,
            "max_concurrent_positions": 10,
            "commission_pct": 0.00075,
            "risk_pct_per_trade": 0.01,
            "simple_slippage_pct": 0.0005,  # Default 0.05% slippage for kline-based fallback
        }
    )
    # Potentially add optimization_params or other specific settings later
    l2_storage_path: Optional[str] = Field(
        None, description="Path to L2 historical data storage to enable L2 simulation."
    )

    @model_validator(mode="after")
    def check_portfolio_dates(cls, values):
        # This validator runs *after* individual field validation.
        start_date_str, end_date_str = values.start_date, values.end_date
        if (
            start_date_str is None or end_date_str is None
        ):  # Should be caught by Pydantic if not Optional
            return values
        try:
            # Strip 'Z' if present, as fromisoformat handles UTC offset like +00:00 better
            # Pydantic v2 generally handles ISO strings well.
            start_dt = datetime.fromisoformat(
                start_date_str.replace("Z", "+00:00")
                if "Z" in start_date_str
                else start_date_str
            )
            end_dt = datetime.fromisoformat(
                end_date_str.replace("Z", "+00:00")
                if "Z" in end_date_str
                else end_date_str
            )

        except ValueError as e:
            raise ValueError(
                f"Invalid date format for start_date or end_date. Use ISO 8601 format (e.g., YYYY-MM-DDTHH:MM:SS or YYYY-MM-DDTHH:MM:SSZ). Error: {e}"
            )

        if start_dt >= end_dt:
            raise ValueError(
                "start_date must be strictly before end_date for portfolio backtest"
            )
        return values


class PortfolioBacktestKPIs(
    BaseModel
):  # Matches fields from PortfolioBacktester._calculate_kpis
    total_trades: int
    net_pnl_total: float
    gross_pnl_total: float
    total_commission_paid: float
    win_rate_pct: float
    num_wins: int
    num_losses: int
    profit_factor: float | None
    average_trade_pnl: float
    average_winning_trade_pnl: float
    average_losing_trade_pnl: float  # Usually positive value for avg loss
    max_drawdown_pct: float
    sharpe_ratio_simplified: float
    final_balance: float
    initial_balance: float
    profit_pct_on_initial: float
    total_entry_slippage_usd: float
    total_exit_slippage_usd: float
    total_slippage_usd: float
    avg_slippage_per_active_trade_usd: float
    avg_total_slippage_pct: float

    @field_validator("profit_factor", mode="after")
    @classmethod
    def normalize_infinite_profit_factor(cls, value):
        # A winning portfolio without losses has no finite ratio in JSON.
        return None if value == float("inf") else value


class PortfolioBacktestSliceDetail(BaseModel):  # Renamed to avoid conflict
    pnl: float
    trades: int
    win_rate: Optional[float] = None


class PortfolioBacktestSliceAnalytics(BaseModel):  # Renamed to avoid conflict
    by_strategy: Dict[str, PortfolioBacktestSliceDetail]
    by_symbol: Dict[str, PortfolioBacktestSliceDetail]
    by_strategy_symbol: Dict[
        str, PortfolioBacktestSliceDetail
    ]  # Key: "StrategyName_Symbol"


class PortfolioBacktestResult(BaseModel):
    portfolio_kpis: PortfolioBacktestKPIs
    sliced_analytics: PortfolioBacktestSliceAnalytics  # Use the renamed version
    trade_log: List[Dict[str, Any]]  # List of trade records (as dicts for now)
    equity_curve: List[Tuple[str, float]]  # List of (timestamp_iso_string, balance)


class PositionData(BaseModel):
    id: str
    symbol: str
    strategy: str
    direction: str
    size: float
    entry_price: float
    mark_price: float
    pnl: float
    pnl_percent: float
    entry_time: str  # Consider datetime if Redis stores it structured, else str
    stop_loss: Optional[float] = None
    take_profit: Optional[float] = None
    user_id: Optional[Any] = None  # Added to support authorization
    api_key_id: Optional[int] = None

    model_config = ConfigDict(from_attributes=True)


class UpdatePositionRequest(BaseModel):
    stop_loss: Optional[float] = None
    take_profit: Optional[float] = None


# --- Genetic Algorithm Schemas ---


# --- GeneticRun Schemas ---
class GeneticRunBase(BaseModel):
    config_json: Dict[str, Any] = Field(
        ..., description="Full configuration for the genetic run"
    )


class GeneticRunCreate(GeneticRunBase):
    """
    Extended schema for creating genetic runs from Command Center UI.
    All fields map to specific UI modules.
    """

    # === Universe & Data Module ===
    assets: Optional[List[str]] = Field(
        None, description="List of trading pairs (e.g., ['BTCUSDT', 'ETHUSDT'])"
    )
    train_split_pct: int = Field(
        70, ge=50, le=90, description="Time-machine slider: % for training"
    )
    trading_fee: float = Field(0.0004, description="Trading fee as decimal")
    slippage: float = Field(0.0001, description="Slippage model as decimal")
    initial_capital: float = Field(10000, description="Initial capital for backtest")

    # === DNA Architecture Module ===
    indicators: Optional[Dict[str, Dict[str, Any]]] = Field(
        None,
        description="Active indicators config: {id: {active, minPeriod, maxPeriod, timeframes}}",
    )
    filters: Optional[Dict[str, Dict[str, Any]]] = Field(
        None, description="Active filters config"
    )
    logic_tree_depth: int = Field(
        3, ge=1, le=7, description="Logic tree complexity depth"
    )
    correlation_limit: Optional[float] = Field(
        0.7, description="Max correlation between indicators"
    )
    signal_pruning: bool = Field(True, description="Remove redundant logic nodes")
    outlier_rejection: bool = Field(False, description="Ignore outlier strategies")
    diversity_penalty: bool = Field(True, description="Penalize similar strategies")

    # === Execution & Risk Module ===
    sl_range: Optional[List[float]] = Field(
        [1.5, 5.0], description="Stop loss ATR range [min, max]"
    )
    tp_range: Optional[List[float]] = Field(
        [2.0, 8.0], description="Take profit RR range [min, max]"
    )
    trailing_config: Optional[Dict[str, Any]] = Field(
        None, description="Trailing stop config"
    )
    breakeven_config: Optional[Dict[str, Any]] = Field(
        None, description="Breakeven config"
    )
    partial_tps: Optional[List[Dict[str, Any]]] = Field(
        [], description="Partial take profit configs"
    )
    time_stop_candles: int = Field(
        0, ge=0, description="Max hold time in candles (0=disabled)"
    )

    # === Fitness Lab Module ===
    fitness_weights: Optional[Dict[str, int]] = Field(
        {"pnl": 60, "drawdown": 30, "consistency": 10},
        description="Objective weights (should sum to 100)",
    )
    kill_switches: Optional[Dict[str, float]] = Field(
        {"max_dd": 20, "min_trades": 30},
        description="Hard gates for immediate rejection",
    )

    # === Evolution Parameters ===
    population_size: int = Field(100, ge=10, le=500, description="Population size")
    generations: int = Field(50, ge=5, le=200, description="Number of generations")
    crossover_probability: float = Field(0.7, ge=0.0, le=1.0)
    mutation_probability: float = Field(0.3, ge=0.0, le=1.0)

    # === Seed Strategy (for continuation/optimization) ===
    seed_config: Optional["SeedConfig"] = Field(
        None,
        description="Configuration for seeding with existing strategies (continue search or optimize)",
    )


# === Seed Strategy Config ===
class SeedConfig(BaseModel):
    """Configuration for seeding the genetic algorithm with existing strategies."""

    mode: Literal["random", "previous_run", "upload"] = Field(
        default="random",
        description="Seed mode: random (new search), previous_run (continue from old run), upload (user JSON)",
    )
    run_id: Optional[str] = Field(
        None,
        description="ID of the previous run to continue from (for 'previous_run' mode)",
    )
    strategies: Optional[List[Dict[str, Any]]] = Field(
        None, description="List of strategy JSONs to use as seeds (for 'upload' mode)"
    )
    top_n: int = Field(
        default=10, ge=1, le=50, description="Number of top strategies to use as seeds"
    )
    keep_structure: bool = Field(
        default=False,
        description="If True, only mutate numeric parameters, preserve block structure",
    )


class GeneticRunProgress(BaseModel):
    current_generation: Optional[int] = None
    total_generations: Optional[int] = None
    best_fitness_so_far: Optional[float] = None
    average_fitness_this_gen: Optional[float] = (
        None  # Corrected from run_genetic_search_task
    )
    status_message: Optional[str] = None  # General status message from the task


class GeneticRunResponse(GeneticRunBase):
    id: uuid.UUID  # Changed from str to uuid.UUID to match model
    user_id: int
    status: str
    created_at: datetime
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    progress: Optional[GeneticRunProgress] = None  # Using the sub-schema
    error_message: Optional[str] = None
    celery_task_id: Optional[str] = None  # To store the master Celery task ID

    model_config = ConfigDict(from_attributes=True)


class GeneticRunStatusResponse(BaseModel):
    run_id: uuid.UUID
    status: str
    celery_task_id: Optional[str] = None
    message: Optional[str] = None


# --- FoundStrategy Schemas ---
class FoundStrategyBase(BaseModel):
    rank: int
    strategy_json: Dict[str, Any]
    fitness_score: float
    kpis_json: Dict[str, Any]


class FoundStrategyCreate(FoundStrategyBase):
    run_id: uuid.UUID  # Changed from str to uuid.UUID


class FoundStrategyResponse(FoundStrategyBase):
    id: uuid.UUID  # Changed from str to uuid.UUID
    run_id: uuid.UUID  # Changed from str to uuid.UUID
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


# --- DatasetRun Schemas ---
class DatasetRunCreate(BaseModel):
    name: str = Field(
        ..., description="Dataset name, for example, 'My_BTC_Features_2023'"
    )
    symbols: List[str] = Field(
        ..., min_length=1, description="List of symbols to process"
    )
    start_date: str = Field(..., description="Start date in ISO 8601 format")
    end_date: str = Field(..., description="End date in ISO 8601 format")
    feature_data_types: List[str] = Field(
        ..., description="Feature data types, for example, ['kline_1m', 'aggTrade']"
    )
    target_variable: str = Field(..., description="Target variable for prediction")


class DatasetRunResponse(BaseModel):
    id: str
    name: str
    user_id: int
    celery_task_id: Optional[str] = None
    status: str
    parameters_json: Dict[str, Any]
    file_path: Optional[str] = None
    feature_list: Optional[List[str]] = None
    dataset_shape: Optional[Dict[str, int]] = None
    error_message: Optional[str] = None
    created_at: datetime
    completed_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)


# --- TrainingRun Schemas ---
class TrainingRunCreate(BaseModel):
    dataset_id: str = Field(..., description="ID of the generated dataset")
    model_type: str = Field(
        ..., description="Model type, for example, 'XGBoost', 'River HoeffdingTree'"
    )
    features_to_use: Optional[List[str]] = Field(
        None,
        description="List of features for training. If None - all from dataset are used.",
    )
    hyperparameters: Optional[Dict[str, Any]] = Field(
        None, description="JSON with model hyperparameters"
    )


class TrainingRunResponse(BaseModel):
    id: str
    user_id: int
    dataset_id: str
    celery_task_id: Optional[str] = None
    status: str
    parameters_json: Dict[str, Any]
    model_path: Optional[str] = None
    report_path: Optional[str] = None
    error_message: Optional[str] = None
    created_at: datetime
    completed_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)


class ModelTrainingReport(BaseModel):
    # This schema will reflect the structure of the JSON report generated by train_offline_model.py
    # This allows easy validation and display on the frontend.
    timestamp_utc: str
    model_save_path: str
    total_steps: int
    active_features_list: List[str]
    final_metrics: Dict[str, Any]
    feature_importance: Optional[Dict[str, float]] = None  # For tree-based models


# AI_CONTEXT_START: DynamicValues
# REFERENCE: DYNAMIC VALUES
# Some parameters in the JSON configuration may not be static values,
# but dynamic references to data available at runtime.
# This allows creating flexible conditions that adapt to the market.
#
# Dynamic reference structure:
# {
#   "source": "SOURCE_TYPE",
#   "key": "DATA_NAME",
#   "shift": SHIFT (for historical data, default 0)
# }
#
# Examples:
#
# 1. Reference to current close price:
#    {"source": "candle", "key": "close", "shift": 0}
#
# 2. Reference to the previous candle's open price:
#    {"source": "candle", "key": "open", "shift": 1}
#
# 3. Reference to RSI indicator value:
#    {"source": "indicator", "key": "RSI_14"}
#
# 4. Reference to the result of another block in the condition tree (by its ID):
#    {"source": "block_result", "block_id": "some_unique_id", "key": "detected_level"}
#
# 5. Reference to the open position state (only in position management blocks):
#    {"source": "position_state", "key": "unrealized_pnl_pct"}
#
# AI should use this structure when user request mentions
# relative or calculated values (e.g. "price above RSI", "SL 2 ATR below").
# AI_CONTEXT_END


# AI_CONTEXT_START: ConditionBlocks
# Base blocks for building the condition tree
class ConditionLeaf(BaseModel):
    """Describes a 'leaf' node in the condition tree (a specific condition)."""

    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    type: str
    params: Dict[str, Any]

    @model_validator(mode="before")
    @classmethod
    def assemble_params(cls, data: Any) -> Any:
        """
        This validator checks if the 'params' field is present.
        If not, it gathers all "extra" fields into 'params',
        making the schema resilient to "flat" JSON from AI.
        """
        if isinstance(data, dict) and "params" not in data:
            known_fields = {"id", "type", "params", "children"}
            params_dict = {}
            for key in list(data.keys()):
                if key not in known_fields:
                    params_dict[key] = data.pop(key)
            data["params"] = params_dict
        return data


class ConditionNode(BaseModel):
    """Describes a logical node (AND/OR) in the condition tree."""

    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    type: Literal["AND", "OR"]
    children: List[Union[ConditionLeaf, "ConditionNode"]]


ConditionNode.model_rebuild()  # For handling recursive dependency
# AI_CONTEXT_END


# AI_CONTEXT_START: EntryTriggerBlock
# Block for entry trigger
class EntryTrigger(BaseModel):
    type: Literal["on_candle_close", "on_tick", "on_condition_met"]
    timeframe: Optional[str] = None
    params: Dict[str, Any] = Field(default_factory=dict)


# AI_CONTEXT_END


# AI_CONTEXT_START: InitializationBlock
# Block for trade initialization
class InitializationBlock(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    type: Literal["open_position"]
    params: Dict[str, Any]


# AI_CONTEXT_END


# AI_CONTEXT_START: ManagementBlocks
# Blocks for position management
class DCAManagementBlock(BaseModel):
    """DCA (Dollar Cost Averaging) management block."""

    max_safety_orders: int = Field(5, ge=1)
    volume_multiplier: float = Field(2.0, ge=1.0)
    step_type: Literal["percentage", "custom_condition"] = "percentage"
    step_value: Union[float, Dict[str, Any]] = 1.0


class GridManagementBlock(BaseModel):
    """Grid trading (GRID) block."""

    range_type: Literal["percentage", "atr", "fixed_prices"] = "percentage"
    grid_levels: int = Field(10, ge=2)
    upper_bound: Union[float, Dict[str, Any]]
    lower_bound: Union[float, Dict[str, Any]]


class ManagementBlock(BaseModel):
    """Base class for all position management blocks."""

    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    type: str
    params: Optional[Dict[str, Any]] = None
    # Add children for conditional blocks
    children: Optional[List[Union["schemas.ConditionNode", "ManagementBlock"]]] = None
    if_conditions: Optional["schemas.ConditionNode"] = None
    then_actions: Optional[List["ManagementBlock"]] = None


# AI_CONTEXT_END


# AI_CONTEXT_START: StrategyV2ConfigDataBlock
# Main schema for 'config_data' field in the new version
class StrategyV2ConfigData(BaseModel):
    enabled: Optional[bool] = True
    strategy_name: str = Field(
        default="VisualBuilderStrategy", description="System name of the strategy"
    )
    symbol: str
    timeframe: Optional[str] = Field(
        None, description="Timeframe for the strategy (e.g. 1m, 5m, 15m, 1h)"
    )
    start_date: Optional[str] = Field(
        None, description="Start date for backtesting (YYYY-MM-DD)"
    )
    end_date: Optional[str] = Field(
        None, description="End date for backtesting (YYYY-MM-DD)"
    )
    marketType: Literal["FUTURES", "SPOT"]
    reasoning: Optional[str] = Field(
        None,
        description="Detailed explanation of why these parameters/changes were chosen, based on the previous iteration's feedback.",
    )
    signal_source: Literal["internal", "tradingview_webhook"] = "internal"
    min_foundation_weight_threshold: Optional[float] = 0.0
    foundation_weights: Optional[Dict[str, float]] = None
    filters: ConditionNode
    entryTrigger: EntryTrigger
    entryConditions: ConditionNode
    initialization: InitializationBlock
    positionManagement: List[ManagementBlock]
    unsupported_features: Optional[List[str]] = None
    oracle_regime: Optional[int] = None
    oracle_confidence: Optional[float] = None
    use_ml_confirmation: Optional[bool] = False
    breakeven_on_regime_change: Optional[bool] = False


# AI_CONTEXT_END


# NEW SCHEMAS FOR AI ASSISTANT
class GenerateStrategyRequest(BaseModel):
    text_prompt: str = Field(
        ..., description="Text description of the strategy from the user."
    )
    current_config_json: Optional[Dict[str, Any]] = Field(
        None, description="Complete current strategy configuration for modification."
    )
    context: Optional[Dict[str, Any]] = Field(
        None, description="Additional context for future improvements."
    )
    image_base64: Optional[str] = Field(
        None,
        description="Chart image in raw base64 format (JPEG/PNG/WebP). Data URL is also accepted.",
    )
    image_mime_type: Optional[str] = Field(
        None, description="MIME type of the image, e.g. 'image/jpeg'"
    )
    memory_summary: Optional[str] = Field(
        None, description="Pre-synthesized memory summary to bypass agent memory tool."
    )


class TradingViewWebhookPayloadBase(BaseModel):
    action: Literal["buy", "sell"]
    symbol: str
    api_key_id: Optional[int] = None
    event_id: Optional[str] = None
    sent_at: Optional[datetime] = None
    price: Optional[float] = None
    timeframe: Optional[str] = None
    bar_time: Optional[str] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)


class TradingViewWebhookPayload(TradingViewWebhookPayloadBase):
    strategy_id: str


class TradingViewStrategyScopedWebhookPayload(TradingViewWebhookPayloadBase):
    strategy_id: Optional[str] = None


class TradingViewWebhookTestRequest(BaseModel):
    config_id: str
    action: Literal["buy", "sell"]
    api_key_id: Optional[int] = None


class TradingViewWebhookStatus(BaseModel):
    config_id: str
    status: str
    updated_at: str
    message: Optional[str] = None
    source: Optional[str] = None
    action: Optional[str] = None
    symbol: Optional[str] = None
    event_id: Optional[str] = None
    api_key_id: Optional[int] = None
    trace: Optional[Dict[str, Any]] = None


class TradingViewWebhookInfo(BaseModel):
    url: str
    user_secret_token_masked: str
    sample_payload: Dict[str, Any]
    requires_strategy_id: bool = True
    strategy_id: Optional[str] = None
    symbol: Optional[str] = None


class AIChatRequest(BaseModel):
    text_prompt: str
    session_id: str
    backtest_id: Optional[str] = None
    history: Optional[List[Dict[str, str]]] = None
    strategy_json: Optional[Dict[str, Any]] = None
    mode: Optional[str] = (
        "advisor"  # 'advisor' or 'generator' # [{"role": "user", "content": "..."}, {"role": "assistant", "content": "..."}]
    )
    analytics_context: Optional[Dict[str, Any]] = None

    # NEW FIELDS FOR VISION
    image_base64: Optional[str] = Field(
        None,
        description="Chart image in raw base64 format (JPEG/PNG/WebP). Data URL is also accepted for backward compatibility.",
    )
    image_mime_type: Optional[str] = Field(
        None, description="MIME type of the image, e.g. 'image/jpeg'"
    )


class AIChatResponse(BaseModel):
    text_response: str
    session_id: str
    strategy_json: Optional[Dict[str, Any]] = None


class AIChatMessageBase(BaseModel):
    role: Literal["user", "assistant"]
    content: str
    image_base64: Optional[str] = None
    image_mime_type: Optional[str] = None


class AIChatMessageCreate(AIChatMessageBase):
    session_id: str


class AIChatMessage(AIChatMessageBase):
    id: str
    user_id: int
    session_id: str
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class AIChatInitSessionRequest(BaseModel):
    session_id: str
    initial_message: str


# --- END: NEW SCHEMAS FOR AI ASSISTANT ---


class AgentMemoryBase(BaseModel):
    memory_type: str
    content: str
    relevance_score: float = 1.0
    expires_at: Optional[datetime] = None
    tags: Optional[List[str]] = None
    symbol: Optional[str] = None
    strategy_type: Optional[str] = None
    outcome: Optional[str] = None
    confidence: float = 1.0
    validated_count: int = 1
    config_hash: Optional[str] = None
    visibility: str = "private"
    source_node_uuid: Optional[str] = None
    author_user_id: Optional[int] = None
    community_confirmations: int = 0


class CommunityMemorySharingUpdate(BaseModel):
    enabled: bool


class CommunityMemoryContribute(BaseModel):
    memory_type: str = "strategy_insight"
    content: str
    tags: Optional[List[str]] = None
    symbol: Optional[str] = None
    strategy_type: Optional[str] = None
    outcome: Optional[str] = None
    confidence: float = 1.0
    config_hash: Optional[str] = None


class AgentMemoryCreate(AgentMemoryBase):
    pass


class AgentMemory(AgentMemoryBase):
    id: str
    user_id: int
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


# AI_CONTEXT_START: StrategyConfigBlock
# --- StrategyConfig Schemas ---
# 1. New schema for describing a strategy template (for "Library")
class StrategyTemplate(BaseModel):
    name: str
    description: str
    default_params: Dict[str, Any]


# 2. Update existing StrategyConfig schemas
class StrategyConfigBase(BaseModel):
    name: str
    description: Optional[str] = None
    config_data: Union[StrategyV2ConfigData, Dict[str, Any]]
    symbol_selection_mode: str = "DYNAMIC"
    symbols: Optional[List[str]] = None
    use_ml_confirmation: bool = False
    foundation_weights: Optional[Dict[str, float]] = None
    oracle_regime: Optional[int] = None
    oracle_confidence: Optional[float] = None


class StrategyConfigCreate(StrategyConfigBase):
    pass


class StrategyConfigUpdate(BaseModel):  # Make all fields optional for PUT/PATCH
    name: Optional[str] = None
    description: Optional[str] = None
    config_data: Optional[Union[StrategyV2ConfigData, Dict[str, Any]]] = None
    symbol_selection_mode: Optional[str] = None
    symbols: Optional[List[str]] = None
    use_ml_confirmation: Optional[bool] = None
    foundation_weights: Optional[Dict[str, float]] = None
    oracle_regime: Optional[int] = None
    oracle_confidence: Optional[float] = None


class StrategyConfig(StrategyConfigBase):
    id: str
    user_id: int
    created_at: datetime
    updated_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)


# AI_CONTEXT_END


class QuotaStatus(BaseModel):
    name: str
    used: int
    limit: int
    period: Literal["day", "month", "week"]


class BonusInfo(BaseModel):
    """User bonuses information"""

    feature_name: str
    quantity: int
    status: str

    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, from_attributes=True
    )


class AccountStatusData(BaseModel):
    plan_name: str = Field(..., alias="planName")
    plan_expires_at: Optional[datetime] = Field(None, alias="planExpiresAt")
    quotas: List[QuotaStatus]
    bonuses: List[BonusInfo] = []
    referral_program: Optional[Dict[str, Any]] = None

    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, from_attributes=True
    )


class AppConfigUpdate(BaseModel):
    """Schema for partial application configuration update."""

    risk_management: Optional[RiskManagementSettings] = None
    backtest_risk_management: Optional[BacktestRiskManagementSettings] = None
    notifications: Optional[NotificationSettings] = None
    data_sources: Optional[Dict[str, Any]] = None
    exchange_settings: Optional[ExchangeSettings] = None
    status_message: Optional[str] = None  # For UI feedback
    is_mining_enabled: Optional[bool] = None

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


# --- Affiliate Program Schemas ---


class Commission(BaseModel):
    id: str
    affiliate_user_id: int
    referred_user_id: int = Field(
        ..., validation_alias="referred_user_id", serialization_alias="referralId"
    )
    source_payment_id: str
    amount: float = Field(
        ..., validation_alias="commission_amount_usd", serialization_alias="amount"
    )
    status: str
    description: Optional[str] = "Subscription Payment"
    created_at: datetime
    becomes_available_at: datetime

    model_config = ConfigDict(
        from_attributes=True,
        alias_generator=to_camel,
        populate_by_name=True,
    )


class AffiliateStats(BaseModel):
    referral_count: int
    paying_referral_count: int
    total_earnings: float


class AffiliateWithStats(User):
    stats: AffiliateStats


class PaginatedCommissions(BaseModel):
    total: int
    commissions: List[Commission]


class AffiliateDashboardStats(BaseModel):
    pending_amount: float
    available_amount: float
    total_paid_out: float
    clicks: int  # For now it will be 0, but serves as preparation for the future
    registrations: int
    paying_customers: int
    payout_address: Optional[str] = None

    model_config = ConfigDict(
        from_attributes=True,
        alias_generator=to_camel,
        populate_by_name=True,
    )


class AffiliateReferral(BaseModel):
    id: int
    username: str
    registered_at: datetime = Field(
        ..., validation_alias="created_at", serialization_alias="registeredAt"
    )
    is_paying: bool

    model_config = ConfigDict(
        from_attributes=True,
        alias_generator=to_camel,
        populate_by_name=True,
    )


class AdminAffiliateReferral(BaseModel):
    id: int
    username: str
    email: str
    registered_at: datetime = Field(
        ..., validation_alias="created_at", serialization_alias="registeredAt"
    )
    plan: str

    model_config = ConfigDict(
        from_attributes=True,
        alias_generator=to_camel,
        populate_by_name=True,
    )


class PaginatedAdminAffiliateReferrals(BaseModel):
    total: int
    referrals: List[AdminAffiliateReferral]


class PaginatedAffiliateReferrals(BaseModel):
    total: int
    referrals: List[AffiliateReferral]


class AffiliatePayout(BaseModel):
    id: str
    created_at: datetime
    amount: float
    status: str
    payout_address: Optional[str] = None
    transaction_id: Optional[str] = None
    processed_at: Optional[datetime] = None

    model_config = ConfigDict(
        from_attributes=True,
        alias_generator=to_camel,
        populate_by_name=True,
    )


class PaginatedAffiliatePayouts(BaseModel):
    total: int
    payouts: List[AffiliatePayout]


class AdminAffiliatePayout(BaseModel):
    id: str
    user_id: int
    username: Optional[str] = None
    email: Optional[str] = None
    amount: float
    status: str
    payout_address: Optional[str] = None
    transaction_id: Optional[str] = None
    created_at: datetime
    processed_at: Optional[datetime] = None

    model_config = ConfigDict(
        from_attributes=True,
        alias_generator=to_camel,
        populate_by_name=True,
    )


class PaginatedAdminAffiliatePayouts(BaseModel):
    total: int
    payouts: List[AdminAffiliatePayout]


class ProcessPayoutRequest(BaseModel):
    status: str = Field(..., description="'paid' or 'rejected'")
    transaction_id: Optional[str] = Field(None, alias="transactionId")
    notes: Optional[str] = None

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class PayoutDetailsPayload(BaseModel):
    usdt_trc20_address: str = Field(..., alias="usdtTrc20Address")


class UserBonusItem(BaseModel):
    id: int
    feature_name: str
    quantity: int
    status: str
    source_user_id: Optional[int] = None

    model_config = ConfigDict(
        from_attributes=True,
        alias_generator=to_camel,
        populate_by_name=True,
    )


class UserBonusesResponse(BaseModel):
    bonuses: List[UserBonusItem]


# --- Admin Schemas ---


class AdminUserUpdate(BaseModel):
    """Schema for updating user data by administrator."""

    plan: Optional[str] = None
    is_active: Optional[bool] = None
    role: Optional[str] = None
    affiliate_commission_rate: Optional[float] = None

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class AdminBonusCreate(BaseModel):
    """Schema for granting a bonus to a user."""

    feature_name: str
    quantity: int

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class DashboardStats(BaseModel):
    """Schema for the dashboard statistics response."""

    new_users_last_7_days: int
    tasks_run_last_7_days: int
    task_counts_by_type: Dict[str, int]
    # Fleet gauges, read from Redis (bot shards publish every 60s).
    # fleet_strategies is what the admission cap gates; fleet_controllers is
    # the RAM unit (one per user x API key, created at bot bootstrap).
    # Both are -1 when unreadable: "unknown" must be distinguishable from a
    # real zero, otherwise a dead bot fleet looks like an idle platform.
    fleet_strategies: int = 0
    fleet_strategy_cap: int = 0
    fleet_controllers: int = 0
    fleet_shards_reporting: int = 0

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class Bonus(BaseModel):
    id: int
    user_id: int
    feature_name: str
    quantity: int
    status: str
    source_user_id: Optional[int] = None

    model_config = ConfigDict(from_attributes=True)


class AdminUserExtendedDetails(BaseModel):
    """Schema for extended user info in admin panel."""

    user: User
    recent_tasks: List["Task"]
    paper_wallets: List[PaperWallet]

    bonuses: List[Bonus]  # Was: List[Any]

    model_config = ConfigDict(
        from_attributes=True,
        alias_generator=to_camel,
        populate_by_name=True,
    )


class AvailableBonus(BaseModel):
    """Schema for describing a bonus available for granting."""

    feature_name: str
    description: str
    default_quantity: int

    # ADD THIS BLOCK
    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,  # Allows accepting both snake_case and camelCase
    )


class FoundationStat(BaseModel):
    foundation_id: str
    count: int
    avg_win_rate_contribution: float
    total_gross_profit: float
    total_gross_loss: float
    profit_factor: float

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class MarketSentimentStat(BaseModel):
    direction: str
    total_pnl: float

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


# --- Schemas for Foundation Visualizer ---


class VisualizationLevel(BaseModel):
    time: int
    price: float
    type: str
    label: str

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class VisualizationMarker(BaseModel):
    time: int
    type: str  # Added field
    position: str
    color: str
    shape: str
    text: Optional[str] = None

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class VisualizationZone(BaseModel):
    start_time: int
    end_time: int
    type: str
    label: str

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class KlineForChart(BaseModel):
    time: int
    open: float
    high: float
    low: float
    close: float
    volume: float  # Add volume


class VisualizationsData(BaseModel):
    levels: List[VisualizationLevel]
    markers: List[VisualizationMarker]
    zones: List[VisualizationZone]
    subcharts: Dict[str, Any]


class FoundationPreviewResponse(BaseModel):
    klines: List[KlineForChart]
    visualizations: VisualizationsData


class Achievement(BaseModel):
    id: str
    name: str
    description: str
    icon: str
    xp_reward: int
    rarity: str

    model_config = ConfigDict(from_attributes=True)


class UserAchievement(BaseModel):
    id: int
    user_id: int
    achievement_id: str
    unlocked_at: datetime
    achievement: Achievement

    model_config = ConfigDict(from_attributes=True)


class LeaderboardEntry(BaseModel):
    id: str
    rank: int
    score: float
    user: User
    backtest_run_id: str
    shared_backtest_slug: str
    is_config_public: bool = False
    meta_data: Optional[Dict[str, Any]] = None

    model_config = ConfigDict(
        from_attributes=True, alias_generator=to_camel, populate_by_name=True
    )


# Genome Project Schemas


class GeneBase(BaseModel):
    id: str
    name: str
    description: Optional[str] = None
    components: List[str]
    rarity: float
    discovered_at: datetime
    metadata: Optional[Dict[str, Any]] = None

    model_config = ConfigDict(
        from_attributes=True, alias_generator=to_camel, populate_by_name=True
    )


class Gene(GeneBase):
    first_discovered_by: Optional[int] = None


class UserGeneBase(BaseModel):
    gene_id: str
    unlocked_at: datetime
    source_strategy_id: Optional[str] = None
    source_type: Optional[str] = None

    model_config = ConfigDict(
        from_attributes=True, alias_generator=to_camel, populate_by_name=True
    )


class UserGene(UserGeneBase):
    id: int
    user_id: int
    gene: Gene


class UserGenesResponse(BaseModel):
    total: int
    genes: List[UserGene]


class GeneStatsResponse(BaseModel):
    total_genes_discovered: int
    total_genes_in_system: int
    rarity_breakdown: Dict[str, int]  # COMMON, RARE, EPIC, LEGENDARY
    recent_discoveries: List[UserGene]


# Evolution Tree Schemas
class StrategyNode(BaseModel):
    id: str
    name: str
    generation: int
    source_mutation: Optional[str] = None
    created_at: Optional[str] = None
    is_current: bool = False


class StrategyEdge(BaseModel):
    from_: str = Field(alias="from")
    to: str

    model_config = ConfigDict(populate_by_name=True)


class StrategyLineageResponse(BaseModel):
    nodes: List[StrategyNode]
    edges: List[StrategyEdge]
    root_id: str


class RootStrategy(BaseModel):
    id: str
    name: str
    generation: int
    created_at: datetime
    descendants_count: Optional[int] = None

    model_config = ConfigDict(from_attributes=True)


# Strategy Breeding Schemas
class StrategyBreedRequest(BaseModel):
    parent_a_id: str
    parent_b_id: str
    mode: str  # 'entry_a_exit_b', 'entry_b_exit_a', 'filters_a_entry_b', 'filters_b_entry_a', 'balanced_merge', 'best_of_both'
    mutation_rate: Optional[float] = 0.1  # 0.0 to 1.0

    @field_validator("mutation_rate")
    @classmethod
    def validate_mutation_rate(cls, v):
        if v < 0.0 or v > 1.0:
            raise ValueError("mutation_rate must be between 0.0 and 1.0")
        return v


class StrategyBreedResponse(BaseModel):
    hybrid_config: StrategyV2ConfigData
    parent_a_name: str
    parent_b_name: str
    mode: str
    suggested_name: str


# ==============================================================================
# Phantom Trade Tracker Schemas (Post-BE Analysis)
# ==============================================================================


class PhantomTradeBase(BaseModel):
    """Base schema for a phantom trade."""

    real_trade_id: str
    symbol: str
    direction: str
    entry_price: float
    entry_time: datetime
    initial_stop_loss: float
    initial_take_profit: float
    be_trigger_time: datetime
    be_exit_price: float
    real_pnl_pct: float
    real_pnl_usd: Optional[float] = None

    model_config = ConfigDict(
        from_attributes=True,
        alias_generator=to_camel,
        populate_by_name=True,
    )


class PhantomTradeResponse(PhantomTradeBase):
    """Full schema of a phantom trade for API response."""

    id: int
    user_id: int
    strategy_config_id: Optional[str] = None
    phantom_status: str  # TRACKING, TP_HIT, SL_HIT, TIMEOUT
    phantom_exit_time: Optional[datetime] = None
    phantom_exit_price: Optional[float] = None
    phantom_pnl_pct: Optional[float] = None
    phantom_pnl_usd: Optional[float] = None
    mfe_after_be: Optional[float] = None  # Maximum Favorable Excursion
    mae_after_be: Optional[float] = None  # Maximum Adverse Excursion
    mfe_price: Optional[float] = None
    mae_price: Optional[float] = None
    candles_to_resolution: Optional[int] = None
    timeout_candles: Optional[int] = None
    created_at: datetime


class BEStatsByOutcome(BaseModel):
    """Statistics for a single outcome (TP_HIT, SL_HIT, TIMEOUT)."""

    count: int
    avg_phantom_pnl_pct: float
    total_phantom_pnl_pct: float
    avg_candles_to_resolution: Optional[float] = None


class BEAnalysisStats(BaseModel):
    """Aggregated statistics for BE-trades."""

    total_be_trades: int
    tp_would_hit: int  # BE "stole" profit
    sl_would_hit: int  # BE "saved" from loss
    timeout: int  # Reached neither TP nor SL

    # Key metrics
    be_saved_pct: float  # % of trades where BE saved from loss
    be_stolen_pct: float  # % of trades where BE stole profit

    # Average values
    avg_mfe_after_be: float  # Average MFE after BE
    avg_mae_after_be: float  # Average MAE after BE
    avg_phantom_pnl_if_tp: float  # Average potential PnL for TP_HIT
    avg_phantom_pnl_if_sl: float  # Average potential PnL for SL_HIT

    # Breakdown by outcomes
    by_outcome: Dict[str, BEStatsByOutcome]

    # Data-driven recommendations
    recommendation: Optional[str] = None

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class BEScatterDataPoint(BaseModel):
    """A single point for a scatter plot."""

    trade_id: str
    symbol: str
    direction: str
    entry_time: datetime
    phantom_status: str
    real_pnl_pct: float
    phantom_pnl_pct: Optional[float] = None
    mfe_after_be: Optional[float] = None
    mae_after_be: Optional[float] = None
    candles_to_resolution: Optional[int] = None

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class BEScatterDataResponse(BaseModel):
    """Data for scatter plots on the BE Analysis page."""

    points: List[BEScatterDataPoint]

    # Aggregates for visualization
    total_points: int
    avg_mfe: float
    avg_mae: float

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class PaginatedPhantomTradesResponse(BaseModel):
    """Paginated response with a list of phantom trades."""

    total: int
    trades: List[PhantomTradeResponse]

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class TelegramBindingLink(BaseModel):
    url: str


class BlockRestrictionsConfig(BaseModel):
    pro_only: List[str]
    kline_only: List[str]

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


# --- Federation Hub Schemas ---
class HubStrategy(BaseModel):
    name: str
    author: str
    tags: List[str]
    description: str
    strategy_json: Dict[str, Any]


class HubStrategyResponse(HubStrategy):
    id: int
    model_config = ConfigDict(from_attributes=True)


class HubNews(BaseModel):
    title: str
    date: str
    text: str
    is_pinned: Optional[bool] = False


class HubNewsResponse(HubNews):
    id: int
    likes_count: int = 0
    comments_count: int = 0
    is_pinned: bool = False
    model_config = ConfigDict(from_attributes=True)


class HubNewsCommentCreate(BaseModel):
    author_name: str = Field(..., max_length=50)
    text: str = Field(..., max_length=1000)


class HubNewsCommentResponse(BaseModel):
    id: int
    news_id: int
    author_name: str
    text: str
    created_at: datetime
    is_admin: bool = False
    model_config = ConfigDict(from_attributes=True)


class HubFeedbackCreate(BaseModel):
    category: str = Field(..., max_length=50)
    text: str
    contact_email: Optional[str] = Field(None, max_length=255)


class HubTopicCreate(BaseModel):
    topic_type: Literal["strategy", "discussion"]
    title: str = Field(..., max_length=255)
    description: str
    author_name: str = Field(..., max_length=50)
    symbol: Optional[str] = Field(None, max_length=50)
    period_start: Optional[str] = Field(None, max_length=50)
    period_end: Optional[str] = Field(None, max_length=50)
    kpis: Optional[Dict[str, Any]] = None
    equity_curve: Optional[List[Any]] = None
    strategy_json: Optional[Dict[str, Any]] = None
    tags: Optional[List[str]] = None


class HubTopicResponse(BaseModel):
    id: str
    topic_type: Literal["strategy", "discussion"]
    title: str
    description: str
    author_name: str
    symbol: Optional[str] = None
    period_start: Optional[str] = None
    period_end: Optional[str] = None
    kpis: Optional[Dict[str, Any]] = None
    equity_curve: Optional[List[Any]] = None
    strategy_json: Optional[Dict[str, Any]] = None
    likes_count: int
    comments_count: int = 0
    is_verified: bool = False
    tags: Optional[List[str]] = None
    created_at: datetime
    is_admin: bool = False

    @computed_field
    @property
    def name(self) -> str:
        return self.title

    @computed_field
    @property
    def author(self) -> str:
        return self.author_name

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class HubTopicCreateResponse(HubTopicResponse):
    delete_token: Optional[str] = None


class HubCommentCreate(BaseModel):
    author_name: str = Field(..., max_length=50)
    text: str


class HubCommentResponse(BaseModel):
    id: int
    topic_id: str
    author_name: str
    text: str
    created_at: datetime
    is_admin: bool = False

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class HubNodeRegister(BaseModel):
    node_uuid: str = Field(..., max_length=36)
    name: str = Field(..., max_length=100)
    node_secret: str = Field(..., max_length=255)
    version: Optional[str] = Field(None, max_length=50)
    referrer_code: Optional[str] = None
    weex_uid: Optional[str] = None
    # Owner's Bybit account UID. Sensitive like referrer/mining flags: only a
    # valid wallet ownership signature may bind or change it. The broker
    # verifier uses it to reject orders belonging to a different account.
    bybit_uid: Optional[str] = Field(None, max_length=32)
    okx_uid: Optional[str] = Field(None, max_length=50)
    bitget_uid: Optional[str] = Field(None, max_length=50)
    is_mining_server: Optional[bool] = None
    user_reward_share_percent: Optional[float] = None
    public_domain: Optional[str] = Field(None, max_length=255)
    # EVM wallet ownership. For wallet-bound nodes a valid owner signature is
    # required to create the node, rotate its telemetry secret, set referrer or
    # flag it as a mining server. Without it, only non-sensitive metadata may be
    # updated by the holder of the current node secret.
    wallet_address: Optional[str] = Field(None, max_length=42)
    owner_signature: Optional[str] = None
    owner_message: Optional[str] = None
    public_plans: Optional[Dict[str, Any]] = None


class HubNodePing(BaseModel):
    latency_ms: float
    version: Optional[str] = Field(None, max_length=50)
    user_reward_share_percent: Optional[float] = None
    public_domain: Optional[str] = Field(None, max_length=255)
    public_plans: Optional[Dict[str, Any]] = None
    referrer_code: Optional[str] = None


class HubNodeRevokeTelemetry(BaseModel):
    node_uuid: Optional[str] = None
    owner_signature: Optional[str] = None
    owner_message: Optional[str] = None


class HubNodeResponse(BaseModel):
    name: str
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    city: Optional[str] = None
    country: Optional[str] = None
    latency_ms: Optional[float] = None
    version: Optional[str] = None
    is_master: bool = False
    user_reward_share_percent: Optional[float] = None
    public_domain: Optional[str] = None
    uptime_percent: Optional[float] = None
    active_miners: Optional[int] = None
    total_mined: Optional[float] = None
    is_mining_server: bool = False
    created_at: Optional[str] = None
    public_plans: Optional[Dict[str, Any]] = None


class ClientConfigurationModel(BaseModel):
    risk_management: RiskManagementSettings
    exchange_settings: ExchangeSettings
    notifications: Optional[NotificationSettings] = None
    data_sources: Optional[Dict[str, Any]] = None


class TaskStatusEnum(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class TaskResponse(BaseModel):
    task_id: str = Field(
        ..., json_schema_extra={"example": "d290f1ee-6c54-4b01-90e6-d701748f0851"}
    )
    status: TaskStatusEnum = Field(..., json_schema_extra={"example": "pending"})
    message: str = Field(
        ..., json_schema_extra={"example": "Task has been queued for execution."}
    )


class ComponentStatus(BaseModel):
    name: str = Field(..., json_schema_extra={"example": "database_connection"})
    status: str = Field(..., json_schema_extra={"example": "ok"})


class SystemStatus(BaseModel):
    status: str = Field(..., json_schema_extra={"example": "ok"})
    version: str = Field(..., json_schema_extra={"example": "1.0.0"})
    timestamp_utc: datetime = Field(
        ..., json_schema_extra={"example": "2024-06-14T12:00:00Z"}
    )
    components: List[ComponentStatus]
    is_central_hub: bool = False

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class SystemMetrics(BaseModel):
    average_response_time_ms: float
    uptime_30_days_percent: float
    total_requests_24h: int
    error_rate_24h: float


class SymbolPayload(BaseModel):
    symbol: str


class RefreshTokenRequest(BaseModel):
    refresh_token: str


class AddToBlacklistPayload(BaseModel):
    """Payload for adding a coin to the blacklist."""

    symbol: str
    duration: Optional[Literal["end_of_day", "permanent", "custom"]] = "permanent"
    custom_until: Optional[datetime] = None  # Used only if duration == "custom"
    reason: Optional[str] = None

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class UpdateAutoBlacklistRulesPayload(BaseModel):
    """Payload for updating automatic block rules."""

    autoRules: List[AutoBlacklistRule] = Field(default_factory=list)


# --- Federated Telemetry & Swarm Intelligence Schemas ---
class TelemetryBlockConfig(BaseModel):
    type: str
    params: Dict[str, Any] = Field(default_factory=dict)


class TelemetryMarketContext(BaseModel):
    schema_version: Optional[int] = None
    mode: Optional[str] = None
    session: Optional[str] = None
    natr: Optional[float] = None
    adx: Optional[float] = None
    volume_ratio: Optional[float] = None
    execution: Optional[Dict[str, Any]] = None
    hedge: Optional[Dict[str, Any]] = None

    model_config = ConfigDict(extra="allow")


class TelemetryReportCreate(BaseModel):
    symbol: str
    direction: str
    entry_price: float
    exit_price: float
    pnl_percent: Optional[float] = None
    trade_duration_sec: Optional[float] = None
    exit_reason: Optional[str] = None
    trade_mode: str
    timeframe: Optional[str] = None
    max_floating_profit: Optional[float] = None
    max_floating_loss: Optional[float] = None
    strategy_blocks: List[TelemetryBlockConfig] = Field(default_factory=list)
    market_context: TelemetryMarketContext

    # Trade Mining fields
    exchange_id: Optional[str] = None
    market_type: Optional[str] = None
    broker_trade_id: Optional[str] = None
    entry_broker_trade_ids: Optional[List[str]] = Field(default_factory=list)
    close_broker_trade_ids: Optional[List[str]] = Field(default_factory=list)
    trade_volume_usdt: Optional[float] = None
    attribution_node_uuid: Optional[str] = None
    source_node_uuid: Optional[str] = None

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class TelemetryInsightItem(BaseModel):
    combo_key: str
    win_rate: float
    total_trades: int
    avg_pnl_percent: float
    best_exit_reasons: List[str] = Field(default_factory=list)

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


# --- Trade Mining Schemas ---
class MiningDailyHistoryItem(BaseModel):
    date: str
    reward: float = 0.0
    rebates: float = 0.0
    trades_count: int = 0

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class MiningStatusResponse(BaseModel):
    is_mining_enabled: bool
    eligible_exchanges: List[str]
    rebate_rates: Dict[str, float] = Field(default_factory=dict)
    exchange_multipliers: Dict[str, float] = Field(default_factory=dict)
    current_epoch_date: str
    daily_emission: float
    your_total_mined: float
    your_epoch_reward: float
    epoch_total_rebates: float
    participating_nodes: int
    node_referral_code: Optional[str] = None
    referrer_node_uuid: Optional[str] = None
    referrer_referral_code: Optional[str] = None
    has_welcome_bonus: bool = False
    total_operator_fee_collected: float = 0.0
    your_total_volume: float = 0.0
    server_total_volume: float = 0.0
    your_daily_volume: float = 0.0
    server_daily_volume: float = 0.0
    your_epoch_rebates: float = 0.0
    your_cumulative_rebates: float = 0.0
    your_volume_share: float = 0.0
    total_distributed: float = 0.0
    server_total_mined: float = 0.0
    daily_history: List[MiningDailyHistoryItem] = Field(default_factory=list)
    epoch_number: int = 1
    launch_date: Optional[str] = None
    wallet_address: Optional[str] = None
    nft_pass_type: Optional[str] = None
    nft_multiplier_bonus: float = 0.0
    nft_token_id: Optional[int] = None
    nft_contract_address: Optional[str] = None
    nft_name: Optional[str] = None

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class MiningLedgerEntry(BaseModel):
    epoch_date: str
    base_reward: float
    referral_bonus: float
    boost_multiplier: float
    total_reward: float
    verified_trades_count: int

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class MiningConfigPublic(BaseModel):
    is_mining_enabled: bool
    eligible_exchanges: List[str]
    min_trade_duration_sec: int
    min_price_movement_percent: float = 0.15
    quality_gate_operator: str = "AND"
    referral_mining_boost: float
    daily_emission_base: float = 547945.21
    rebate_rates: Dict[str, float] = Field(default_factory=dict)
    exchange_multipliers: Dict[str, float] = Field(default_factory=dict)
    launch_date: Optional[date] = None

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class MiningConfigUpdate(BaseModel):
    is_mining_enabled: Optional[bool] = None
    eligible_exchanges: Optional[List[str]] = None
    daily_emission_base: Optional[float] = None
    halving_interval_days: Optional[int] = None
    launch_date: Optional[date] = None
    min_trade_duration_sec: Optional[int] = None
    min_trade_pnl_abs: Optional[float] = None
    min_price_movement_percent: Optional[float] = None
    quality_gate_operator: Optional[str] = None
    referral_mining_boost: Optional[float] = None
    rebate_rates: Optional[Dict[str, float]] = None
    exchange_multipliers: Optional[Dict[str, float]] = None

    @field_validator("quality_gate_operator", mode="before")
    @classmethod
    def validate_quality_gate_operator(cls, v: Optional[str]) -> Optional[str]:
        if v is not None:
            val = str(v).strip().upper()
            if val not in ("AND", "OR"):
                raise ValueError("quality_gate_operator must be either 'AND' or 'OR'")
            return val
        return v

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class LocalMiningStatusResponse(BaseModel):
    is_mining_enabled: bool
    node_uuid: Optional[str] = None
    node_name: Optional[str] = None
    registered_on_hub: bool = False
    node_referral_code: Optional[str] = None
    referrer_node_uuid: Optional[str] = None
    referrer_referral_code: Optional[str] = None
    has_welcome_bonus: bool = False
    total_mined: float = 0.0
    total_distributed: float = 0.0
    config: Optional[Dict[str, Any]] = None
    stats: Optional[Dict[str, Any]] = None
    is_global_mining_enabled: bool = False
    user_reward_share_percent: float = 75.0
    user_trade_volume: float = 0.0
    user_daily_volume: float = 0.0
    user_estimated_rebate: float = 0.0
    user_cumulative_rebate: float = 0.0
    daily_history: List[MiningDailyHistoryItem] = Field(default_factory=list)
    epoch_number: int = 1
    launch_date: Optional[str] = None
    wallet_address: Optional[str] = None
    nft_pass_type: Optional[str] = None
    nft_multiplier_bonus: float = 0.0
    nft_token_id: Optional[int] = None
    nft_contract_address: Optional[str] = None
    nft_name: Optional[str] = None

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class NftRefreshResponse(BaseModel):
    success: bool = True
    wallet: Optional[str] = None
    has_nft: bool = False
    hasNft: bool = False
    token_id: Optional[int] = None
    tokenId: Optional[int] = None
    pass_type: Optional[str] = None
    passType: Optional[str] = None
    tier: Optional[str] = None
    name: Optional[str] = None
    bonus_multiplier: float = 0.0
    bonusMultiplier: float = 0.0
    balance: int = 0
    contract: Optional[str] = None
    chain_id: Optional[int] = None
    chainId: Optional[int] = None
    message: Optional[str] = None

    @model_validator(mode="before")
    @classmethod
    def sync_aliases(cls, data: Any) -> Any:
        if isinstance(data, dict):
            if "has_nft" in data and "hasNft" not in data:
                data["hasNft"] = data["has_nft"]
            elif "hasNft" in data and "has_nft" not in data:
                data["has_nft"] = data["hasNft"]
            if "token_id" in data and "tokenId" not in data:
                data["tokenId"] = data["token_id"]
            elif "tokenId" in data and "token_id" not in data:
                data["token_id"] = data["tokenId"]
            if "bonus_multiplier" in data and "bonusMultiplier" not in data:
                data["bonusMultiplier"] = data["bonus_multiplier"]
            elif "bonusMultiplier" in data and "bonus_multiplier" not in data:
                data["bonus_multiplier"] = data["bonusMultiplier"]
            if "pass_type" in data and "passType" not in data:
                data["passType"] = data["pass_type"]
            elif "passType" in data and "pass_type" not in data:
                data["pass_type"] = data["passType"]
            if "chain_id" in data and "chainId" not in data:
                data["chainId"] = data["chain_id"]
            elif "chainId" in data and "chain_id" not in data:
                data["chain_id"] = data["chainId"]
            if "tier" not in data or not data["tier"]:
                data["tier"] = data.get("pass_type") or data.get("passType")
        return data


class MiningActivatePayload(BaseModel):
    referrer_code: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("referrer_code", "referrerCode"),
    )

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class NodeMiningConfigUpdate(BaseModel):
    is_global_mining_enabled: bool
    user_reward_share_percent: float

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class MiningReferralItem(BaseModel):
    id: str
    name: str
    created_at: str
    trade_volume_usdt: float
    total_mined_depth: float
    referral_bonus_earned: float
    has_welcome_bonus: bool
    status: str
    node_uuid: Optional[str] = None
    node_linked: bool = False

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class MiningReferralsResponse(BaseModel):
    total_invited: int
    active_referrals: int
    total_referral_rewards_depth: float
    total_referral_volume_usdt: float
    referrals: List[MiningReferralItem]

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class MiningTradeItem(BaseModel):
    id: str
    user_id: Optional[int] = None
    username: Optional[str] = None
    node_uuid: str
    is_own_trade: Optional[bool] = False
    symbol: str
    direction: str
    exchange_id: Optional[str] = None
    market_type: Optional[str] = None
    trade_volume_usdt: float = 0.0
    verification_status: str = "PENDING"
    verification_error: Optional[str] = None
    verified_volume_usdt: Optional[float] = None
    is_mining_eligible: Optional[bool] = None
    score: Optional[float] = None
    reward_tokens: float = 0.0
    created_at: str

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class MiningTradesResponse(BaseModel):
    total: int
    page: int
    limit: int
    total_pages: int
    items: List[MiningTradeItem]

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


# --- Trade Mining Analytics Schemas ---
class MiningEpochAnalyticsItem(BaseModel):
    epoch_date: date
    status: str
    daily_emission: float
    total_rebate_pool: float
    total_distributed: float
    participating_nodes: int
    processed_at: Optional[datetime] = None

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class MiningExchangeBreakdownItem(BaseModel):
    exchange_id: str
    trade_count: int
    verified_count: int
    pending_count: int
    error_count: int
    total_volume_usdt: float
    verified_volume_usdt: float = 0.0
    estimated_rebate_usdt: float
    verified_rebate_usdt: float
    is_new: bool = False

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class MiningNodeBreakdownItem(BaseModel):
    node_uuid: str
    name: str
    trade_count: int
    verified_count: int
    error_count: int
    total_volume_usdt: float
    total_mined_depth: float
    last_ping: Optional[datetime] = None
    is_online: bool = False

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class MiningDailyTrendItem(BaseModel):
    date: str
    total_volume: float
    trade_count: int
    verified_count: int
    pending_count: int
    error_count: int
    volume_by_exchange: Dict[str, float] = Field(default_factory=dict)

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class MiningEpochTrendItem(BaseModel):
    epoch_date: str
    daily_emission: float
    total_distributed: float
    participating_nodes: int
    total_rebate_pool: float

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class MiningAnalyticsSummaryResponse(BaseModel):
    total_users: int
    total_nodes: int
    active_exchanges: List[str]
    is_mining_enabled: bool
    total_trades: int
    verified_count: int
    pending_count: int
    error_count: int
    gated_count: int
    verification_rate: float
    total_verified_volume_usdt: float
    total_distributed_depth: float
    epochs: List[MiningEpochAnalyticsItem] = Field(default_factory=list)
    exchange_breakdown: List[MiningExchangeBreakdownItem] = Field(default_factory=list)
    node_breakdown: List[MiningNodeBreakdownItem] = Field(default_factory=list)
    daily_trends: List[MiningDailyTrendItem] = Field(default_factory=list)
    epoch_trends: List[MiningEpochTrendItem] = Field(default_factory=list)

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class MiningAnalyticsTradeItem(BaseModel):
    id: str
    symbol: str
    direction: str
    entry_price: float
    exit_price: float
    pnl_percent: Optional[float] = None
    trade_duration_sec: Optional[int] = None
    exit_reason: Optional[str] = None
    trade_mode: str
    timeframe: Optional[str] = None
    max_floating_profit: Optional[float] = None
    max_floating_loss: Optional[float] = None
    strategy_blocks: Any = Field(default_factory=list)
    market_context: Any = Field(default_factory=dict)
    created_at: datetime
    node_uuid: Optional[str] = None
    node_name: Optional[str] = None
    source_node_uuid: Optional[str] = None
    exchange_id: Optional[str] = None
    market_type: Optional[str] = None
    broker_trade_id: Optional[str] = None
    close_broker_trade_ids: Any = None
    entry_broker_trade_ids: Any = None
    trade_volume_usdt: Optional[float] = None
    estimated_rebate_usdt: Optional[float] = None
    score: Optional[float] = None
    is_verified: bool = False
    verification_status: str = "PENDING"
    verified_at: Optional[datetime] = None
    verified_volume_usdt: Optional[float] = None
    verification_error: Optional[str] = None
    is_mining_eligible: bool = False
    mining_multiplier: float = 1.0
    reward_tokens: float = 0.0
    epoch_date: Optional[date] = None

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class MiningAnalyticsTradesResponse(BaseModel):
    total: int
    page: int
    limit: int
    total_pages: int
    items: List[MiningAnalyticsTradeItem]

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


# --- Wallet Schemas (EVM Web3 Auth) ---
class WalletNoncePayload(BaseModel):
    address: str


class WalletNonceResponse(BaseModel):
    nonce: str
    message: str


class WalletVerifyPayload(BaseModel):
    address: str
    signature: str
    nonce: str = ""
    message: Optional[str] = None
    referrer_code: Optional[str] = None


class NodeRevokeTelemetryRequest(BaseModel):
    node_uuid: str = Field(..., max_length=36)
    owner_signature: str
    owner_message: str


class WalletVerifyResponse(BaseModel):
    wallet_address: str
    node_uuid: str
    status: str = "ok"
    hub_registration_error: Optional[str] = None

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class WalletStatusResponse(BaseModel):
    wallet_address: Optional[str] = None
    node_uuid: Optional[str] = None
    wallet_configured: bool = False

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


# --- Admin Plans & AI Configuration Schemas ---
class AdminPlansConfigResponse(BaseModel):
    registration_trial: Optional[Dict[str, Any]] = None
    block_restrictions: Optional[Dict[str, Any]] = None
    billing: Optional[Dict[str, Any]] = None
    plans: Dict[str, Any]
    referral_program: Optional[Dict[str, Any]] = None
    affiliate_program: Optional[Dict[str, Any]] = None


class AdminPlansConfigUpdate(BaseModel):
    registration_trial: Optional[Dict[str, Any]] = None
    block_restrictions: Optional[Dict[str, Any]] = None
    billing: Optional[Dict[str, Any]] = None
    plans: Dict[str, Any]
    referral_program: Optional[Dict[str, Any]] = None
    affiliate_program: Optional[Dict[str, Any]] = None


class AdminAISettingsResponse(BaseModel):
    active_provider: str
    supported_providers: List[str]
    providers: Dict[str, Any]


class AdminAISettingsUpdate(BaseModel):
    active_provider: Optional[str] = None
    providers: Optional[Dict[str, Any]] = None


class AdminAITestRequest(BaseModel):
    provider: str
    config: Optional[Dict[str, Any]] = None


class AdminAITestResponse(BaseModel):
    success: bool
    provider: str
    model: Optional[str] = None
    latency_ms: float = 0.0
    response: Optional[str] = None
    error: Optional[str] = None


# --- Personal Access Token (PAT) for MCP & Programmatic Access ---
class PersonalAccessTokenCreate(BaseModel):
    name: str
    expires_days: Optional[int] = None  # None = never expires


class PersonalAccessTokenInfo(BaseModel):
    id: int
    name: str
    token_prefix: str
    is_active: bool
    created_at: datetime
    expires_at: Optional[datetime] = None
    last_used_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)


class PersonalAccessTokenCreated(PersonalAccessTokenInfo):
    token: str  # Plain token, returned ONCE upon creation!


# --- Universal Promo & Airdrop Campaign Schemas ---
class PromoQuestProgress(BaseModel):
    quest_type: str
    title: str
    description: str
    reward: float
    total_slots: int
    claimed_slots: int
    remaining_slots: int
    is_claimed: bool
    requirements: Dict[str, Any]
    all_requirements_met: bool
    reward_type: Optional[str] = "token"  # "token" | "nft"
    nft_contract_address: Optional[str] = None
    nft_chain_id: Optional[int] = None
    nft_token_id: Optional[int] = None
    nft_name: Optional[str] = None
    nft_image_url: Optional[str] = None
    nft_multiplier: Optional[str] = None
    nft_nominal: Optional[float] = None
    nft_max_supply: Optional[int] = None
    nft_color_theme: Optional[str] = None

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class PromoStatusResponse(BaseModel):
    has_active_campaign: bool
    campaign_id: Optional[str] = None
    campaign_name: Optional[str] = None
    description: Optional[str] = None
    exchange_id: Optional[str] = None
    is_active: bool = False
    is_admin_preview: bool = False
    total_pool: float = 0.0
    distributed: float = 0.0
    remaining_pool: float = 0.0
    quests: List[PromoQuestProgress] = []
    ui_config: Optional[Dict[str, Any]] = None

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class PromoClaimRequest(BaseModel):
    campaign_id: str
    quest_type: str


class PromoClaimResponse(BaseModel):
    success: bool
    message: str
    reward_amount: float
    quest_type: str
    claimed_at: datetime
    reward_type: Optional[str] = "token"
    nft_token_id: Optional[int] = None

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class PromoCampaignAdminResponse(BaseModel):
    id: str
    name: str
    description: Optional[str] = None
    exchange_id: str
    total_pool: float
    distributed: float
    admin_only: bool
    is_active: bool
    quests: List[Dict[str, Any]]
    ui_config: Optional[Dict[str, Any]] = None
    created_at: datetime
    updated_at: Optional[datetime] = None

    model_config = ConfigDict(
        from_attributes=True, alias_generator=to_camel, populate_by_name=True
    )


class PromoCampaignCreateOrUpdate(BaseModel):
    id: str
    name: str
    description: Optional[str] = None
    exchange_id: str = "bitget"
    total_pool: float
    admin_only: bool = True
    is_active: bool = False
    quests: List[Dict[str, Any]]
    ui_config: Optional[Dict[str, Any]] = None

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class PromoNodeRelinkRequest(BaseModel):
    node_uuid: str
    referrer_code: str

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class PromoNodeRelinkResponse(BaseModel):
    success: bool
    message: str
    node_uuid: str
    referrer_node_uuid: str
    previous_referrer_node_uuid: Optional[str] = None

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class PromoCampaignDeleteResponse(BaseModel):
    success: bool
    message: str

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class PromoPublicStatsResponse(BaseModel):
    volume_usdt: float = 0.0
    slots_web_taken: int = 0
    slots_pro_taken: int = 0
    slots_web_total: int = 500
    slots_pro_total: int = 175
    # Tier breakdown for Genesis Pass (Stage 1: 500 / 150 / 25 = 675)
    slots_genesis_taken: int = 0
    slots_genesis_total: int = 500
    slots_core_taken: int = 0
    slots_core_total: int = 150
    slots_apex_taken: int = 0
    slots_apex_total: int = 25
    slots_total_taken: int = 0
    slots_total_supply: int = 675
    start_iso: Optional[str] = "2026-10-20T00:00:00Z"
    end_iso: Optional[str] = "2026-11-20T00:00:00Z"
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class PromoLeaderboardEntry(BaseModel):
    rank: int
    wallet_address: str
    volume_usdt: float = 0.0
    reward_share_pct: float = 0.0
    estimated_reward_usdt: float = 0.0
    is_current_user: bool = False

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class PromoLeaderboardResponse(BaseModel):
    top: List[PromoLeaderboardEntry] = []
    total_participants: int = 0
    unlocked_pool_usdt: float = 0.0
    total_volume_usdt: float = 0.0
    tier_reached: int = 0
    min_volume_threshold: float = 1000.0
    my_entry: Optional[PromoLeaderboardEntry] = None
    volume_to_top20: Optional[float] = None
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)
