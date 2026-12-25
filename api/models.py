# ruff: noqa: E402
# api/models.py
import enum
import uuid
from sqlalchemy import (
    Column,
    CheckConstraint,
    Integer,
    BigInteger,
    Numeric,
    String,
    Float,
    DateTime,
    Boolean,
    ForeignKey,
    JSON,
    Text,
    UniqueConstraint,
    Enum,
    Date,
    Index,
    text,
)
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func
from .database import Base
from datetime import datetime, timezone


class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    username = Column(String, unique=True, index=True, nullable=False)
    email = Column(String, unique=True, index=True, nullable=False)
    hashed_password = Column(String, nullable=False)
    is_active = Column(Boolean, default=False, nullable=False)
    plan = Column(String, default="free", nullable=False)
    plan_expires_at = Column(DateTime(timezone=True), nullable=True)

    # Gamification fields
    xp = Column(Integer, default=0, nullable=False, server_default="0")
    level = Column(Integer, default=1, nullable=False, server_default="1")

    # AFFILIATE PROGRAM FIELDS
    role = Column(String, nullable=False, server_default="user")  # Reverted from Enum
    affiliate_commission_rate = Column(Float, nullable=True)
    payout_address = Column(String, nullable=True)

    # ADMIN FIELDS
    admin_notes = Column(Text, nullable=True)

    # PUSH NOTIFICATIONS
    push_subscription = Column(JSON, nullable=True)

    # SYMBOL SELECTION CONFIG
    symbol_selection_config = Column(JSON, nullable=True)

    # 2FA / TOTP
    totp_secret = Column(String, nullable=True)
    is_totp_enabled = Column(
        Boolean, default=False, server_default="false", nullable=False
    )
    totp_backup_codes = Column(JSON, nullable=True)
    totp_last_used_step = Column(Integer, nullable=True)
    share_community_memories = Column(
        Boolean, default=False, server_default="false", nullable=False
    )

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    referral_code = Column(String, unique=True, index=True, nullable=True)
    tradingview_webhook_token = Column(String, unique=True, index=True, nullable=True)
    referred_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)

    # Relationships. NOTE: no lazy="selectin" here on purpose. selectin makes
    # EVERY User load (including get_user_by_username on each authenticated
    # request) emit 6 extra queries for collections the caller usually never
    # touches. Default lazy loading ("select") fetches them on first access
    # instead - one query at auth, plus one per collection actually used.
    # Add explicit selectinload() at call sites that iterate many users with
    # their collections (admin listings) to avoid N+1 there.
    config = relationship("AppConfig", back_populates="user", uselist=False)
    api_keys = relationship("ApiKey", back_populates="user")
    backtest_runs = relationship(
        "BacktestRun",
        back_populates="user",
        cascade="all, delete-orphan",
    )
    strategy_configs = relationship("StrategyConfig", back_populates="owner")
    genetic_runs = relationship(
        "GeneticRun",
        back_populates="user",
        cascade="all, delete-orphan",
    )
    bonuses = relationship(
        "Bonus",
        back_populates="user",
        foreign_keys="[Bonus.user_id]",
        cascade="all, delete-orphan",
    )
    achievements = relationship("UserAchievement", back_populates="user")
    ai_chat_messages = relationship(
        "AIChatMessage", back_populates="user", cascade="all, delete-orphan"
    )
    support_tickets = relationship(
        "SupportTicket", back_populates="user", cascade="all, delete-orphan"
    )
    agent_memories = relationship(
        "AgentMemory", back_populates="user", cascade="all, delete-orphan"
    )

    # Relationship to track who invited whom
    referrer = relationship(
        "User", remote_side=[id], foreign_keys=[referred_by_user_id]
    )

    # AFFILIATE PROGRAM RELATIONSHIPS
    referrals = relationship(
        "User", back_populates="referrer", foreign_keys=[referred_by_user_id]
    )
    commissions = relationship(
        "Commission",
        back_populates="affiliate",
        foreign_keys="[Commission.affiliate_user_id]",
    )
    affiliate_payouts = relationship(
        "AffiliatePayout",
        back_populates="user",
        foreign_keys="[AffiliatePayout.user_id]",
        cascade="all, delete-orphan",
    )


class AIChatMessage(Base):
    __tablename__ = "ai_chat_messages"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    session_id = Column(String(36), nullable=False, index=True)
    role = Column(String(10), nullable=False)  # 'user' or 'assistant'
    content = Column(Text, nullable=False)
    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )

    # Vision fields
    image_base64 = Column(Text, nullable=True)
    image_mime_type = Column(String(50), nullable=True)

    user = relationship("User", back_populates="ai_chat_messages")


class AgentMemory(Base):
    __tablename__ = "agent_memories"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    memory_type = Column(
        String(50), nullable=False
    )  # 'preference', 'strategy_insight', 'market_context', 'rule', 'observation'
    content = Column(Text, nullable=False)
    relevance_score = Column(Float, default=1.0)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    expires_at = Column(DateTime(timezone=True), nullable=True)

    # Extended Memory Fields
    tags = Column(JSON, nullable=True, server_default="[]")
    symbol = Column(String(20), nullable=True)
    strategy_type = Column(String(50), nullable=True)
    outcome = Column(String(20), nullable=True)  # 'success', 'failure'
    confidence = Column(Float, default=1.0)
    validated_count = Column(Integer, default=1)
    config_hash = Column(String(64), nullable=True)

    # Community Shared Memory fields
    visibility = Column(
        String(20),
        default="private",
        server_default="private",
        nullable=False,
        index=True,
    )
    source_node_uuid = Column(String(36), nullable=True)
    author_user_id = Column(Integer, nullable=True)
    community_confirmations = Column(
        Integer, default=0, server_default="0", nullable=False
    )

    __table_args__ = (
        Index("ix_agent_memories_visibility_symbol", "visibility", "symbol"),
    )

    user = relationship("User", back_populates="agent_memories")


class Payment(Base):
    __tablename__ = "payments"

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)

    bitcart_id = Column(
        "nowpayments_payment_id", String, nullable=True, index=True
    )  # Bitcart invoice ID (mapped to the old column)
    plan_name = Column(String, nullable=False)  # 'standard' or 'pro'
    amount_usd = Column(Float, nullable=False)

    # Statuses: PENDING, FINISHED, FAILED, EXPIRED
    status = Column(String, default="PENDING", nullable=False, index=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    user = relationship("User")
    commission = relationship(
        "Commission", back_populates="source_payment", uselist=False
    )


# -- AFFILIATE PROGRAM MODEL --
class Commission(Base):
    __tablename__ = "commissions"

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    affiliate_user_id = Column(
        Integer, ForeignKey("users.id"), nullable=False, index=True
    )
    referred_user_id = Column(
        Integer, ForeignKey("users.id"), nullable=False, index=True
    )
    source_payment_id = Column(
        String, ForeignKey("payments.id"), nullable=False, index=True
    )
    payout_id = Column(
        String, ForeignKey("affiliate_payouts.id"), nullable=True, index=True
    )
    commission_amount_usd = Column(Float, nullable=False)
    status = Column(
        String, nullable=False, index=True, default="pending"
    )  # pending, available, processing, paid
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    becomes_available_at = Column(DateTime(timezone=True), nullable=False)

    # Relationships
    affiliate = relationship(
        "User", foreign_keys=[affiliate_user_id], back_populates="commissions"
    )
    referred_user = relationship("User", foreign_keys=[referred_user_id])
    source_payment = relationship("Payment", back_populates="commission")
    payout = relationship("AffiliatePayout", back_populates="commissions")


class AffiliatePayout(Base):
    __tablename__ = "affiliate_payouts"

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    amount = Column(Float, nullable=False)
    status = Column(
        String, default="pending", nullable=False
    )  # pending, paid, rejected
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    processed_at = Column(DateTime(timezone=True), nullable=True)
    transaction_id = Column(String, nullable=True)
    payout_address = Column(String, nullable=True)

    user = relationship("User", back_populates="affiliate_payouts")
    commissions = relationship("Commission", back_populates="payout")


class AppConfig(Base):
    __tablename__ = "app_configs"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, unique=True)

    risk_management = Column(JSON, nullable=False)
    backtest_risk_management = Column(JSON, nullable=True)
    notifications = Column(JSON, nullable=False)
    data_sources = Column(JSON, nullable=False)
    exchange_settings = Column(JSON, nullable=True)
    is_mining_enabled = Column(
        Boolean, default=False, server_default="false", nullable=False
    )

    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    user = relationship("User", back_populates="config", lazy="selectin")


class StrategyConfig(Base):
    __tablename__ = "strategy_configs"
    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    name = Column(String, index=True, nullable=False)
    description = Column(Text, nullable=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    config_data = Column(JSON, nullable=False)
    symbol_selection_mode = Column(String, default="DYNAMIC", nullable=False)
    symbols = Column(JSON, nullable=True)
    use_ml_confirmation = Column(Boolean, default=False, nullable=False)
    foundation_weights = Column(JSON, nullable=True, server_default="{}")

    # Oracle Filter fields
    oracle_regime = Column(Integer, nullable=True)
    oracle_confidence = Column(Float, nullable=True)

    # Genome Project fields
    parent_strategy_id = Column(
        String,
        ForeignKey("strategy_configs.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    generation = Column(Integer, default=1, nullable=False, server_default="1")
    source_mutation = Column(String, nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    owner = relationship("User", back_populates="strategy_configs")
    parent = relationship(
        "StrategyConfig",
        remote_side=[id],
        foreign_keys=[parent_strategy_id],
        lazy="selectin",
    )
    children = relationship(
        "StrategyConfig",
        back_populates="parent",
        foreign_keys=[parent_strategy_id],
        lazy="selectin",
    )


class ApiKey(Base):
    __tablename__ = "api_keys"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)

    name = Column(String, nullable=False)
    # IMPORTANT: Store keys encrypted (Fernet AES-128-CBC + HMAC)
    encrypted_api_key = Column(String, nullable=False)
    encrypted_api_secret = Column(String, nullable=False)
    # SHA-256 hash for deterministic search of duplicates
    # (Fernet encryption is non-deterministic — each encrypt() yields a different result)
    api_key_hash = Column(String(64), nullable=True, unique=True, index=True)
    key_prefix = Column(String, nullable=False)
    exchange = Column(String, nullable=False)
    status = Column(String, default="untested")
    is_active = Column(Boolean, default=True, nullable=False, server_default="true")
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    last_used = Column(DateTime(timezone=True), nullable=True)

    user = relationship("User", back_populates="api_keys", lazy="selectin")


class PersonalAccessToken(Base):
    __tablename__ = "personal_access_tokens"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)

    name = Column(String, nullable=False)
    token_prefix = Column(String(16), nullable=False)  # e.g. "ds_pat_abc12..."
    token_hash = Column(String(64), unique=True, nullable=False, index=True)  # SHA-256
    is_active = Column(Boolean, default=True, nullable=False, server_default="true")
    expires_at = Column(DateTime(timezone=True), nullable=True)  # None = never expires
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    last_used_at = Column(DateTime(timezone=True), nullable=True)

    user = relationship("User", lazy="selectin")


class Trade(Base):
    __tablename__ = "trades"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)

    trade_uuid = Column(String, unique=True, index=True, nullable=False)
    timestamp_close = Column(DateTime(timezone=True), nullable=False, index=True)
    symbol = Column(String, index=True)
    strategy_config_id = Column(
        String,
        ForeignKey("strategy_configs.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    direction = Column(String)
    entry_price = Column(Float)
    exit_price = Column(Float)
    pnl = Column(Float)
    commission = Column(Float)
    exit_reason = Column(String)
    quantity = Column(Float)
    trade_mode = Column(String(10), nullable=False, server_default="LIVE", index=True)
    api_key_id = Column(
        Integer,
        ForeignKey("api_keys.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    # New fields for grouping partial exits
    position_entry_id = Column(
        String, index=True, nullable=True
    )  # entry_client_order_id from position
    exit_type = Column(
        String, nullable=True
    )  # PARTIAL_TP, FINAL_TP, STOP_LOSS, MANUAL, etc.
    is_final_exit = Column(
        Boolean, nullable=True, server_default="false"
    )  # Final exit from position

    # Signal details with decision trace for analytics
    signal_details_json = Column(
        JSON, nullable=True
    )  # Contains decision_trace for foundation analytics

    # Timestamp of entry for accurate trade timing
    timestamp_signal = Column(
        DateTime(timezone=True), nullable=True
    )  # When signal was generated
    timestamp_entry = Column(
        DateTime(timezone=True), nullable=True
    )  # When position was actually opened

    # Maximum floating profit and loss during the trade (for analytics)
    max_floating_profit = Column(
        Float, nullable=True
    )  # MFP - Maximum floating profit in USD
    max_floating_loss = Column(
        Float, nullable=True
    )  # MFL - Maximum floating loss in USD

    strategy_config = relationship("StrategyConfig")
    api_key = relationship("ApiKey", lazy="selectin")

    @property
    def exchange(self) -> str:
        return self.api_key.exchange if self.api_key else "binance"


from sqlalchemy.types import JSON


class TradeAnalytics(Base):
    __tablename__ = "trade_analytics"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    source_type = Column(String)  # 'backtest' or 'live'
    source_trade_id = Column(String)
    strategy_config_id = Column(
        String, ForeignKey("strategy_configs.id", ondelete="SET NULL"), nullable=True
    )
    symbol = Column(String, index=True)
    direction = Column(String)
    timestamp_close = Column(DateTime(timezone=True), index=True)
    pnl_usd = Column(Float)
    win_rate_contribution = Column(Integer)
    profit_factor_gross_profit = Column(Float)
    profit_factor_gross_loss = Column(Float)
    used_foundations = Column(JSON)
    used_filters = Column(JSON)
    used_indicators = Column(JSON)  # New field for indicators
    used_management_blocks = Column(JSON)


class Task(Base):
    __tablename__ = "tasks"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)

    task_id = Column(String, unique=True, index=True, nullable=False)
    task_type = Column(String)  # 'backtest' or 'optimization'
    status = Column(String, default="PENDING")
    parameters = Column(JSON)
    results = Column(JSON, nullable=True)
    error_message = Column(String, nullable=True)
    submitted_at = Column(DateTime(timezone=True), server_default=func.now())
    completed_at = Column(DateTime(timezone=True), nullable=True)


class CloudComputeJob(Base):
    __tablename__ = "cloud_compute_jobs"

    task_id = Column(String, primary_key=True)
    user_id = Column(Integer, nullable=False, index=True)
    state = Column(String(16), nullable=False, index=True)
    request = Column(JSON, nullable=False)
    task_name = Column(String(100))
    resource_class = Column(String(16))
    parent_task_id = Column(String, index=True)
    result_artifact = Column(String)
    priority = Column(Integer, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False)
    queue_until = Column(DateTime(timezone=True), nullable=False)
    deadline = Column(DateTime(timezone=True))
    launch_config = Column(JSON)
    execution_ref = Column("task_arn", String)
    attempts = Column(Integer, nullable=False, default=0)
    claimed_at = Column(DateTime(timezone=True))
    heartbeat_at = Column(DateTime(timezone=True))
    cancel_requested = Column(Boolean, nullable=False, default=False)
    reserved_microusd = Column(Integer, nullable=False)
    spent_microusd = Column(Integer, nullable=False, default=0)
    rate_microusd_hour = Column(Integer, nullable=False)
    execution_seconds = Column(Integer, nullable=False)
    stopped_at = Column(DateTime(timezone=True), index=True)
    observed_seconds = Column(Integer)


class TradingAccountOwner(Base):
    __tablename__ = "trading_account_owners"

    api_key_id = Column(Integer, primary_key=True)
    user_id = Column(Integer, nullable=False)
    account_scope = Column(String(80), unique=True)
    worker = Column(String(64), nullable=False, index=True)
    generation = Column(Integer, nullable=False)
    token = Column(String(32))
    requested_worker = Column(String(64))
    state = Column(String(16), nullable=False)
    updated_at = Column(DateTime(timezone=True), nullable=False)
    checkpoint = Column(JSON)
    checkpoint_at = Column(DateTime(timezone=True))
    runtime_scope = Column(String(64))


class TradingHedgeLeg(Base):
    __tablename__ = "trading_hedge_legs"

    user_id = Column(Integer, primary_key=True)
    key_id = Column(Integer, primary_key=True)
    entry_id = Column(String(96), primary_key=True)
    group_ref = Column(String(64), nullable=False)
    symbol = Column(String(64), nullable=False)
    generation = Column(Integer, nullable=False)
    entered_at = Column(DateTime(timezone=True), nullable=False)
    quantity = Column(Numeric(38, 18), nullable=False)
    __table_args__ = (
        Index(
            "ix_trading_hedge_legs_group",
            "user_id",
            "key_id",
            "group_ref",
            "symbol",
            "entered_at",
        ),
    )


class TradingHedgeClose(Base):
    __tablename__ = "trading_hedge_closes"

    user_id = Column(Integer, primary_key=True)
    request_id = Column(String(32), primary_key=True)
    target_key_id = Column(Integer, nullable=False)
    payload = Column(JSON, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False)
    acknowledged_at = Column(DateTime(timezone=True))
    __table_args__ = (
        Index(
            "ix_trading_hedge_pending_target",
            "user_id",
            "target_key_id",
            postgresql_where=text("acknowledged_at IS NULL"),
        ),
    )


class TradingOrderWrite(Base):
    __tablename__ = "trading_order_writes"

    api_key_id = Column(Integer, primary_key=True)
    operation_id = Column(String(96), primary_key=True)
    user_id = Column(Integer, nullable=False)
    generation = Column(Integer, nullable=False)
    operation = Column(String(16), nullable=False)
    symbol = Column(String(64), nullable=False)
    exchange_order_ref = Column(String(64))
    client_order_ref = Column(String(64))
    is_algo = Column(Boolean, nullable=False)
    resolved_at = Column(DateTime(timezone=True))
    created_at = Column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        Index(
            "ix_trading_order_unresolved",
            "api_key_id",
            postgresql_where=text("resolved_at IS NULL"),
        ),
    )


class CloudBudgetPolicy(Base):
    __tablename__ = "cloud_budget_policy"

    id = Column(Integer, primary_key=True)
    revision = Column(Integer, nullable=False)
    global_microusd = Column(BigInteger, nullable=False)
    research_microusd = Column(BigInteger, nullable=False)
    trading_reserve_microusd = Column(BigInteger, nullable=False)
    updated_by_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"))
    updated_at = Column(DateTime(timezone=True), nullable=False)


class TradingFleetInstance(Base):
    __tablename__ = "trading_fleet_instances"

    request_id = Column(String(32), primary_key=True)
    provider_config = Column(String(256), nullable=False)
    reference = Column(String(64), unique=True)
    state = Column(String(16), nullable=False)
    attempts = Column(Integer, nullable=False)
    rate_microusd_hour = Column(Integer, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False)
    last_action_at = Column(DateTime(timezone=True), nullable=False)
    closed_at = Column(DateTime(timezone=True))


class BacktestRun(Base):
    """Stores metadata of each backtest run."""

    __tablename__ = "backtest_runs"

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    task_id = Column(String, ForeignKey("tasks.task_id"), nullable=False, index=True)

    strategy_name = Column(String, nullable=False, index=True)
    symbol = Column(String, nullable=False, index=True)
    market_type = Column(String, nullable=False, default="futures_usdtm")
    start_date = Column(DateTime(timezone=True), nullable=False)
    end_date = Column(DateTime(timezone=True), nullable=False)
    initial_balance = Column(Float, nullable=False)
    parameters_json = Column(JSON, nullable=False)

    status = Column(String, default="PENDING", index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    completed_at = Column(DateTime(timezone=True), nullable=True)

    kpi_results_json = Column(JSON, nullable=True)
    error_message = Column(String, nullable=True)
    equity_curve_json = Column(JSON, nullable=True)
    analytics_report_json = Column(JSON, nullable=True)

    user = relationship("User", back_populates="backtest_runs")
    task = relationship("Task")
    trades = relationship(
        "BacktestTrade", back_populates="backtest_run", cascade="all, delete-orphan"
    )


class BacktestTradeExecution(Base):
    """Stores a single partial execution (fill) within a trade."""

    __tablename__ = "backtest_trade_executions"

    id = Column(Integer, primary_key=True, index=True)
    trade_id = Column(
        Integer, ForeignKey("backtest_trades.id"), nullable=False, index=True
    )

    timestamp = Column(DateTime(timezone=True), nullable=False, index=True)
    # Ensure the field name is 'price', not something else.
    price = Column(Float, nullable=False)

    quantity = Column(Float, nullable=False)
    type = Column(String, nullable=False)  # 'ENTRY' or 'EXIT'

    # Relationship with BacktestTrade
    trade = relationship("BacktestTrade", back_populates="executions")


class BacktestTrade(Base):
    """Stores each individual trade from a backtest."""

    __tablename__ = "backtest_trades"

    id = Column(Integer, primary_key=True, index=True)
    backtest_run_id = Column(
        String, ForeignKey("backtest_runs.id"), nullable=False, index=True
    )
    client_order_id = Column(String, unique=True, nullable=False, index=True)

    direction = Column(String, nullable=False)
    timestamp_entry = Column(DateTime(timezone=True), nullable=False, index=True)
    timestamp_exit = Column(DateTime(timezone=True), nullable=False)

    entry_price = Column(Float)
    exit_price = Column(Float)
    quantity = Column(Float)
    pnl = Column(Float)
    commission = Column(Float)
    exit_reason = Column(String)

    # Key field for storing the decision tree
    decision_trace_json = Column(JSON)

    # New L2 detail fields
    l2_ideal_entry_price = Column(Float, nullable=True)
    l2_entry_slippage_usd = Column(Float, nullable=True)
    l2_entry_filled_quantity = Column(Float, nullable=True)
    l2_ideal_exit_price = Column(Float, nullable=True)
    l2_exit_slippage_usd = Column(Float, nullable=True)
    l2_filled_qty_at_exit = Column(Float, nullable=True)

    backtest_run = relationship("BacktestRun", back_populates="trades")
    executions = relationship(
        "BacktestTradeExecution",
        back_populates="trade",
        cascade="all, delete-orphan",
        lazy="selectin",
    )


class GeneticRun(Base):
    __tablename__ = "genetic_runs"

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    celery_task_id = Column(String, nullable=True, index=True)  # Task ID from Celery
    status = Column(
        String, index=True, nullable=False, default="PENDING"
    )  # PENDING, RUNNING, COMPLETED, FAILED, STOPPED
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    started_at = Column(DateTime(timezone=True), nullable=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)
    config_json = Column(JSON, nullable=False)  # Parameters of the run
    progress = Column(
        JSON, nullable=True
    )  # Live progress data: {current_generation, total_generations, best_fitness_so_far, average_fitness}
    error_message = Column(
        Text, nullable=True
    )  # For storing error messages if status is FAILED

    user = relationship("User", back_populates="genetic_runs")
    found_strategies = relationship(
        "FoundStrategy",
        back_populates="genetic_run",
        cascade="all, delete-orphan",
        lazy="selectin",
    )


class FoundStrategy(Base):
    __tablename__ = "found_strategies"

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    run_id = Column(String, ForeignKey("genetic_runs.id"), nullable=False, index=True)
    rank = Column(Integer, nullable=False)  # Rank in the hall of fame
    strategy_json = Column(JSON, nullable=False)  # Full configuration of the strategy
    fitness_score = Column(Float, nullable=False)
    kpis_json = Column(JSON, nullable=False)  # Full KPIs from DepthSightBacktester
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    genetic_run = relationship("GeneticRun", back_populates="found_strategies")


class DatasetRun(Base):
    """Stores metadata of the dataset generation task."""

    __tablename__ = "dataset_runs"

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    name = Column(String, nullable=False, index=True)  # Name specified by the user
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    celery_task_id = Column(String, nullable=True, index=True)

    status = Column(
        String, default="PENDING", index=True
    )  # PENDING, RUNNING, COMPLETED, FAILED
    parameters_json = Column(
        JSON, nullable=False
    )  # Parameters: symbols, period, data types, target

    file_path = Column(
        String, nullable=True
    )  # Path to the dataset file (.csv or .parquet)
    feature_list = Column(JSON, nullable=True)  # List of generated features
    dataset_shape = Column(JSON, nullable=True)  # {'rows': 10000, 'cols': 25}
    error_message = Column(Text, nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    completed_at = Column(DateTime(timezone=True), nullable=True)

    user = relationship("User")
    training_runs = relationship(
        "TrainingRun", back_populates="dataset", cascade="all, delete-orphan"
    )


class TrainingRun(Base):
    """Stores metadata and results of the model training task."""

    __tablename__ = "training_runs"

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    dataset_id = Column(
        String, ForeignKey("dataset_runs.id"), nullable=False, index=True
    )
    celery_task_id = Column(String, nullable=True, index=True)

    status = Column(
        String, default="PENDING", index=True
    )  # PENDING, RUNNING, COMPLETED, FAILED
    parameters_json = Column(
        JSON, nullable=False
    )  # Parameters: model type, selected features, hyperparameters

    model_path = Column(
        String, nullable=True
    )  # Path to the model artifact (.joblib, .pkl)
    report_path = Column(String, nullable=True)  # Path to the JSON report with metrics
    error_message = Column(Text, nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    completed_at = Column(DateTime(timezone=True), nullable=True)

    user = relationship("User")
    dataset = relationship("DatasetRun", back_populates="training_runs")


class SymbolStrategyPerformance(Base):
    __tablename__ = "symbol_strategy_performance"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    symbol = Column(String, nullable=False, index=True)
    strategy_name = Column(String, nullable=False, index=True)
    total_pnl_usd = Column(Float, nullable=False, default=0.0, server_default="0.0")

    # Data from the SymbolStrategyPerformanceStats class
    trade_results_buffer_json = Column(
        JSON, nullable=False
    )  # Store deque as JSON array
    current_risk_multiplier_index = Column(Integer, nullable=False)
    last_penalty_timestamp = Column(Float, nullable=False)
    total_trades_for_assessment = Column(Integer, nullable=False)

    # Add unique composite key
    __table_args__ = (
        UniqueConstraint(
            "user_id", "symbol", "strategy_name", name="_user_symbol_strategy_uc"
        ),
    )


class Bonus(Base):
    __tablename__ = "bonuses"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    feature_name = Column(String, nullable=False, index=True)
    quantity = Column(Integer, nullable=False)
    status = Column(String, nullable=False, index=True)  # pending, active
    source_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)

    user = relationship("User", back_populates="bonuses", foreign_keys=[user_id])
    source_user = relationship("User", foreign_keys=[source_user_id])


class PaperWallet(Base):
    __tablename__ = "paper_wallets"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    asset = Column(String(20), nullable=False)
    balance = Column(Float, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (UniqueConstraint("user_id", "asset", name="_user_asset_uc"),)


class SharedBacktest(Base):
    __tablename__ = "shared_backtests"

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    backtest_run_id = Column(
        String, ForeignKey("backtest_runs.id"), nullable=False, index=True
    )
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)

    # Unique, unpredictable identifier for public link
    public_slug = Column(
        String,
        unique=True,
        index=True,
        nullable=False,
        default=lambda: uuid.uuid4().hex[:12],
    )

    # Privacy settings
    is_strategy_name_public = Column(Boolean, default=True, nullable=False)
    are_parameters_public = Column(Boolean, default=False, nullable=False)

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    is_active = Column(
        Boolean, default=True, nullable=False
    )  # For ability to deactivate the link

    backtest_run = relationship("BacktestRun")
    user = relationship("User")


class SharedTrade(Base):
    __tablename__ = "shared_trades"

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    trade_id = Column(
        Integer, ForeignKey("trades.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id = Column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )

    # Unique, unpredictable identifier for public link
    public_slug = Column(
        String,
        unique=True,
        index=True,
        nullable=False,
        default=lambda: uuid.uuid4().hex[:12],
    )

    # Privacy and display settings: "PERCENT", "USD", "BOTH"
    pnl_display_mode = Column(String(20), default="PERCENT", nullable=False)
    is_strategy_name_public = Column(Boolean, default=True, nullable=False)
    is_quantity_public = Column(Boolean, default=False, nullable=False)
    is_prices_public = Column(Boolean, default=True, nullable=False)

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    is_active = Column(
        Boolean, default=True, nullable=False
    )  # For ability to deactivate the link

    trade = relationship("Trade")
    user = relationship("User")


# New Gamification Models


class Rarity(enum.Enum):
    COMMON = "COMMON"
    RARE = "RARE"
    EPIC = "EPIC"
    LEGENDARY = "LEGENDARY"


class Achievement(Base):
    __tablename__ = "achievements"

    id = Column(String, primary_key=True, index=True)
    name = Column(String, nullable=False)
    description = Column(String, nullable=False)
    icon = Column(String, nullable=False)
    xp_reward = Column(Integer, nullable=False)
    rarity = Column(Enum(Rarity), nullable=False)


class UserAchievement(Base):
    __tablename__ = "user_achievements"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    achievement_id = Column(String, ForeignKey("achievements.id"), nullable=False)
    unlocked_at = Column(DateTime(timezone=True), server_default=func.now())

    user = relationship("User", back_populates="achievements")
    achievement = relationship("Achievement")

    __table_args__ = (
        UniqueConstraint("user_id", "achievement_id", name="_user_achievement_uc"),
    )


class LeaderboardPeriod(enum.Enum):
    WEEKLY = "weekly"
    MONTHLY = "monthly"
    ALL_TIME = "all_time"


class LeaderboardEntry(Base):
    __tablename__ = "leaderboard_entries"

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    backtest_run_id = Column(String, ForeignKey("backtest_runs.id"), nullable=False)
    shared_backtest_slug = Column(
        String, ForeignKey("shared_backtests.public_slug"), nullable=False
    )
    period = Column(Enum(LeaderboardPeriod), nullable=False)
    category = Column(String, nullable=False)
    score = Column(Float, nullable=False)
    rank = Column(Integer, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    meta_data = Column(JSON, nullable=True)

    user = relationship("User")
    backtest_run = relationship("BacktestRun")
    shared_backtest = relationship("SharedBacktest")

    @property
    def is_config_public(self) -> bool:
        return (
            self.shared_backtest.are_parameters_public
            if self.shared_backtest
            else False
        )


# Genome Project Models


class Gene(Base):
    """Reference book of discovered genes (successful component combinations)."""

    __tablename__ = "genes"

    id = Column(String, primary_key=True, index=True)
    name = Column(String, nullable=False)
    description = Column(String, nullable=True)
    components = Column(JSON, nullable=False)
    rarity = Column(Float, nullable=False, default=100.0)

    metadata_json = Column(
        "metadata", JSON, nullable=True
    )  # Rename attribute, but keep column name in DB
    # Or, if migration has not been created yet:
    # metadata_json = Column(JSON, nullable=True) # Just rename

    first_discovered_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    discovered_at = Column(DateTime(timezone=True), server_default=func.now())

    first_discoverer = relationship("User")
    user_genes = relationship(
        "UserGene", back_populates="gene", cascade="all, delete-orphan"
    )


class UserGene(Base):
    """User's personal gene library."""

    __tablename__ = "user_genes"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    gene_id = Column(String, ForeignKey("genes.id"), nullable=False, index=True)
    unlocked_at = Column(DateTime(timezone=True), server_default=func.now())
    source_strategy_id = Column(
        String, ForeignKey("strategy_configs.id", ondelete="SET NULL"), nullable=True
    )
    source_type = Column(
        String, nullable=True
    )  # 'manual', 'discovery_lab', 'optimizer', 'hybrid'

    user = relationship("User")
    gene = relationship("Gene", back_populates="user_genes")
    source_strategy = relationship("StrategyConfig")

    __table_args__ = (UniqueConstraint("user_id", "gene_id", name="_user_gene_uc"),)


# ==============================================================================
# Phantom Trade Tracker Models
# ==============================================================================


class PhantomTrade(Base):
    """
    Stores data about 'phantom' trades — virtual positions that continue
    to be tracked after the real trade has been closed at breakeven (BE/SL_AT_BE).

    This allows analyzing:
    - How many times BE 'saved' from loss (the price would have hit initial SL later)
    - How many times BE 'stole' profit (the price would have hit initial TP later)
    """

    __tablename__ = "phantom_trades"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)

    # Relationship with real trade
    real_trade_id = Column(
        String, nullable=False, index=True
    )  # client_order_id or trade_uuid
    symbol = Column(String, nullable=False, index=True)
    direction = Column(String, nullable=False)  # LONG or SHORT
    strategy_config_id = Column(
        String, ForeignKey("strategy_configs.id", ondelete="SET NULL"), nullable=True
    )

    # Entry parameters
    entry_price = Column(Float, nullable=False)
    entry_time = Column(DateTime(timezone=True), nullable=False)

    # Initial levels (before moving to BE)
    initial_stop_loss = Column(Float, nullable=False)
    initial_take_profit = Column(Float, nullable=False)

    # BE trigger time
    be_trigger_time = Column(DateTime(timezone=True), nullable=False)
    be_exit_price = Column(Float, nullable=False)
    real_pnl_pct = Column(Float, nullable=False)  # Real PnL (usually ~0)
    real_pnl_usd = Column(Float, nullable=True)

    # Results of phantom tracking
    phantom_status = Column(
        String, nullable=False, index=True, default="TRACKING"
    )  # TRACKING, TP_HIT, SL_HIT, TIMEOUT
    phantom_exit_time = Column(DateTime(timezone=True), nullable=True)
    phantom_exit_price = Column(Float, nullable=True)
    phantom_pnl_pct = Column(
        Float, nullable=True
    )  # Potential PnL if BE was not activated
    phantom_pnl_usd = Column(Float, nullable=True)

    # MAE/MFE metrics (Maximum Adverse/Favorable Excursion)
    mfe_after_be = Column(
        Float, nullable=True
    )  # Max favorable movement after BE (in %)
    mae_after_be = Column(Float, nullable=True)  # Max adverse movement after BE (in %)
    mfe_price = Column(Float, nullable=True)  # Price at MFE time
    mae_price = Column(Float, nullable=True)  # Price at MAE time

    # Additional metrics
    candles_to_resolution = Column(
        Integer, nullable=True
    )  # Number of candles to resolution
    timeout_candles = Column(
        Integer, nullable=True
    )  # Timeout configuration for this phantom

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    # Relationships
    user = relationship("User")
    strategy_config = relationship("StrategyConfig")


class SupportTicket(Base):
    __tablename__ = "support_tickets"

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)

    subject = Column(String(255), nullable=False)
    category = Column(String(50), nullable=False)
    description = Column(Text, nullable=False)

    # Context field for app state (strategy config, etc.)
    context = Column(JSON, nullable=True)

    # Statuses: OPEN, IN_PROGRESS, RESOLVED, CLOSED
    status = Column(String(20), default="OPEN", nullable=False, index=True)

    # Base64 or URL to screenshot
    screenshot = Column(Text, nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    user = relationship("User", back_populates="support_tickets")
    messages = relationship(
        "SupportTicketMessage", back_populates="ticket", cascade="all, delete-orphan"
    )


class SupportTicketMessage(Base):
    __tablename__ = "support_ticket_messages"

    id = Column(Integer, primary_key=True, index=True)
    ticket_id = Column(
        String,
        ForeignKey("support_tickets.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    sender_name = Column(String(100), nullable=False)
    text = Column(Text, nullable=False)
    image = Column(Text, nullable=True)
    is_admin = Column(Boolean, default=False, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    ticket = relationship("SupportTicket", back_populates="messages")


class HubFeedback(Base):
    __tablename__ = "hub_feedback"
    id = Column(Integer, primary_key=True, index=True)
    category = Column(String(50), nullable=False)
    text = Column(Text, nullable=False)
    contact_email = Column(String(255), nullable=True)
    ip_address = Column(String(50), nullable=True)
    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )


class HubTopic(Base):
    __tablename__ = "hub_topics"
    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    topic_type = Column(String(20), nullable=False)  # 'strategy' or 'discussion'
    title = Column(String(255), nullable=False)
    description = Column(Text, nullable=False)
    author_name = Column(String(50), nullable=False)

    # Strategy-specific fields (nullable for 'discussion')
    symbol = Column(String(50), nullable=True)
    period_start = Column(String(50), nullable=True)
    period_end = Column(String(50), nullable=True)
    kpis = Column(JSON, nullable=True)
    equity_curve = Column(JSON, nullable=True)
    strategy_json = Column(JSON, nullable=True)

    likes_count = Column(Integer, default=0, server_default="0")
    is_verified = Column(Boolean, default=False, nullable=False, server_default="false")
    tags = Column(JSON, nullable=True)
    delete_token = Column(String(36), nullable=True)
    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )


class HubComment(Base):
    __tablename__ = "hub_comments"
    id = Column(Integer, primary_key=True, index=True)
    topic_id = Column(
        String(36), ForeignKey("hub_topics.id", ondelete="CASCADE"), nullable=False
    )
    author_name = Column(String(50), nullable=False)
    text = Column(Text, nullable=False)
    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )


class HubVerifiedStrategy(Base):
    __tablename__ = "hub_verified_strategies"
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(255), nullable=False)
    author = Column(String(100), nullable=False)
    tags = Column(JSON, nullable=False)
    description = Column(Text, nullable=False)
    strategy_json = Column(JSON, nullable=False)
    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )


class HubNewsItem(Base):
    __tablename__ = "hub_news"
    id = Column(Integer, primary_key=True, index=True)
    title = Column(String(255), nullable=False)
    date = Column(String(50), nullable=False)
    text = Column(Text, nullable=False)
    likes_count = Column(Integer, default=0, server_default="0")
    is_pinned = Column(Boolean, default=False, nullable=False, server_default="false")
    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )


class HubNewsComment(Base):
    __tablename__ = "hub_news_comments"
    id = Column(Integer, primary_key=True, index=True)
    news_id = Column(
        Integer, ForeignKey("hub_news.id", ondelete="CASCADE"), nullable=False
    )
    author_name = Column(String(50), nullable=False)
    text = Column(Text, nullable=False)
    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )


class HubNode(Base):
    __tablename__ = "hub_nodes"
    id = Column(Integer, primary_key=True, index=True)
    node_uuid = Column(String(36), unique=True, index=True, nullable=False)
    name = Column(String(100), nullable=False)
    secret_hash = Column(String(255), nullable=False)
    ip_address = Column(String(50), nullable=True)
    latitude = Column(Float, nullable=True)
    longitude = Column(Float, nullable=True)
    city = Column(String(100), nullable=True)
    country = Column(String(100), nullable=True)
    version = Column(String(50), default="1.0.0", server_default="1.0.0")
    last_ping = Column(DateTime(timezone=True), nullable=True)
    latency_ms = Column(Float, nullable=True)
    is_banned = Column(Boolean, default=False, nullable=False)
    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )

    # Trade Mining fields
    referrer_node_uuid = Column(
        String(36), ForeignKey("hub_nodes.node_uuid"), nullable=True
    )
    node_referral_code = Column(String(50), unique=True, index=True, nullable=True)
    total_mined = Column(Float, default=0.0, nullable=False, server_default="0.0")
    has_welcome_bonus = Column(
        Boolean, default=False, nullable=False, server_default="false"
    )
    weex_uid = Column(String(50), nullable=True, index=True)
    is_operator = Column(Boolean, default=False, nullable=False, server_default="false")
    # Nodes flagged as mining servers host telemetry for other miners; only these
    # nodes may act as the source_node_uuid of a telemetry report.
    is_mining_server = Column(
        Boolean, default=False, nullable=False, server_default="false"
    )
    public_domain = Column(String(255), nullable=True)
    wallet_address = Column(String(42), unique=True, nullable=True, index=True)
    # Exchange-account binding used by the broker verifier to prove that a
    # reported trade belongs to THIS node (attribution-theory protection).
    # Weex, OKX, Bitget, and Bybit UIDs resolve dynamically from user API keys.
    bybit_uid = Column(String(32), nullable=True, index=True)
    okx_uid = Column(String(50), nullable=True, index=True)
    bitget_uid = Column(String(50), nullable=True, index=True)
    public_plans = Column(JSON, nullable=True)


class HubTelemetryReport(Base):
    __tablename__ = "hub_telemetry_reports"
    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    symbol = Column(String(20), nullable=False, index=True)
    direction = Column(String(10), nullable=False)
    entry_price = Column(Float, nullable=False)
    exit_price = Column(Float, nullable=False)
    pnl_percent = Column(Float, nullable=True)
    trade_duration_sec = Column(Integer, nullable=True)
    exit_reason = Column(String(50), nullable=True)
    trade_mode = Column(String(20), nullable=False)
    timeframe = Column(String(10), nullable=True)
    max_floating_profit = Column(Float, nullable=True)  # MFP / MFE in USD
    max_floating_loss = Column(Float, nullable=True)  # MFL / MAE in USD
    strategy_blocks = Column(JSON, nullable=False, server_default="[]")
    market_context = Column(JSON, nullable=False, server_default="{}")
    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
        index=True,
    )

    # Trade Mining fields
    node_uuid = Column(
        String(36), ForeignKey("hub_nodes.node_uuid"), nullable=True, index=True
    )
    # The server node through which this trade was mined (commission is routed to
    # this server's operator). NULL means the central hub itself.
    source_node_uuid = Column(
        String(36), ForeignKey("hub_nodes.node_uuid"), nullable=True, index=True
    )
    exchange_id = Column(String(30), nullable=True, index=True)
    market_type = Column(String(20), nullable=True)
    broker_trade_id = Column(String(100), nullable=True, unique=True)
    close_broker_trade_ids = Column(JSON, nullable=True)
    entry_broker_trade_ids = Column(JSON, nullable=True)
    trade_volume_usdt = Column(Float, nullable=True)
    estimated_rebate_usdt = Column(Float, nullable=True)

    # Scoring / verification
    score = Column(Float, nullable=True)
    is_verified = Column(
        Boolean, default=False, nullable=False
    )  # Kept for backward compatibility
    verification_status = Column(
        String(20),
        default="PENDING",
        nullable=False,
        server_default="PENDING",
        index=True,
    )
    verified_at = Column(DateTime(timezone=True), nullable=True)
    verified_volume_usdt = Column(Float, nullable=True)
    verification_error = Column(String(255), nullable=True)
    is_mining_eligible = Column(Boolean, default=False, nullable=False)

    # Mining reward
    mining_multiplier = Column(Float, default=1.0, nullable=False, server_default="1.0")
    reward_tokens = Column(Float, default=0.0, nullable=False)
    epoch_date = Column(Date, nullable=True, index=True)


class NativePerpFeeReceipt(Base):
    """Append-only builder cashflow independently linked to one executed fill."""

    __tablename__ = "native_perp_fee_receipts"
    payment_id = Column(String(64), primary_key=True)
    trade_id = Column(String(64), nullable=False)
    report_id = Column(
        String(36), ForeignKey("hub_telemetry_reports.id"), nullable=False
    )
    venue = Column(String(15), nullable=False)
    network = Column(String(12), nullable=False)
    asset = Column(String(70), nullable=False)
    amount_usdc = Column(Numeric(36, 18), nullable=False)
    amount_usdt_equiv = Column(Numeric(36, 18), nullable=False)
    fx_provenance = Column(String(200), nullable=False)
    created_at = Column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    __table_args__ = (
        UniqueConstraint("trade_id", name="uq_native_perp_fee_receipts_trade"),
        CheckConstraint(
            "network = 'mainnet'", name="ck_native_perp_fee_receipts_mainnet"
        ),
        CheckConstraint(
            "amount_usdc > 0 AND amount_usdt_equiv > 0",
            name="ck_native_perp_fee_receipts_positive",
        ),
        Index("ix_native_perp_fee_receipts_report", "report_id"),
    )


class MiningLedger(Base):
    __tablename__ = "mining_ledger"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    node_uuid = Column(
        String(36), ForeignKey("hub_nodes.node_uuid"), nullable=False, index=True
    )
    epoch_date = Column(Date, nullable=False, index=True)

    # Rewards breakdown
    base_reward = Column(Float, default=0.0, nullable=False)
    referral_bonus = Column(Float, default=0.0, nullable=False)
    welcome_bonus = Column(Float, default=0.0, nullable=False)
    boost_multiplier = Column(Float, default=1.0, nullable=False)
    total_reward = Column(Float, default=0.0, nullable=False)

    # Audit trail
    total_rebate_usdt = Column(Float, default=0.0, nullable=False)
    verified_trades_count = Column(Integer, default=0, nullable=False)

    created_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        UniqueConstraint("node_uuid", "epoch_date", name="uix_ledger_node_epoch"),
    )


class MiningEpoch(Base):
    __tablename__ = "mining_epochs"

    epoch_date = Column(Date, primary_key=True)
    daily_emission = Column(Float, nullable=False)
    total_rebate_pool = Column(Float, default=0.0, nullable=False)
    total_distributed = Column(Float, default=0.0, nullable=False)
    participating_nodes = Column(Integer, default=0, nullable=False)
    status = Column(String(20), default="open", nullable=False)
    processed_at = Column(DateTime(timezone=True), nullable=True)


class MiningConfig(Base):
    __tablename__ = "mining_config"

    id = Column(Integer, primary_key=True)
    is_mining_enabled = Column(Boolean, default=False, nullable=False)
    eligible_exchanges = Column(JSON, default=list, nullable=False, server_default="[]")
    daily_emission_base = Column(Float, default=547945.21, nullable=False)
    halving_interval_days = Column(Integer, default=365, nullable=False)
    launch_date = Column(Date, nullable=True)
    min_trade_duration_sec = Column(Integer, default=30, nullable=False)
    # RESERVED FOR ANALYTICS FILTERS ONLY — intentionally NOT a payout gate:
    # unprofitable trades mine fully. Nothing in the reward path reads this.
    min_trade_pnl_abs = Column(Float, default=0.0, nullable=False)
    # Anti-instant-exit gate: minimum absolute price movement,
    # |exit - entry| / entry * 100 (%), required for a trade to mine.
    # Enforced at submission (_score_trade) and re-checked against REAL
    # exchange order prices in the broker verifier. 0 disables the check.
    min_price_movement_percent = Column(
        Float, default=0.15, nullable=False, server_default="0.15"
    )
    # Quality gate condition operator: "AND" (both duration & movement required)
    # or "OR" (at least one condition must be met).
    quality_gate_operator = Column(
        String(10), default="AND", nullable=False, server_default="AND"
    )
    referral_mining_boost = Column(Float, default=0.10, nullable=False)
    rebate_rates = Column(JSON, default=dict, nullable=False, server_default="{}")
    exchange_multipliers = Column(
        JSON, default=dict, nullable=False, server_default="{}"
    )
    total_operator_fee_collected = Column(
        Float, default=0.0, nullable=False, server_default="0.0"
    )
    updated_at = Column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class NodeMiningConfig(Base):
    __tablename__ = "node_mining_config"

    id = Column(Integer, primary_key=True, default=1)
    is_global_mining_enabled = Column(
        Boolean, default=False, nullable=False, server_default="false"
    )
    user_reward_share_percent = Column(
        Float, default=75.0, nullable=False, server_default="75.0"
    )
    updated_at = Column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class LocalUserMiningStats(Base):
    __tablename__ = "local_user_mining_stats"

    user_id = Column(Integer, ForeignKey("users.id"), primary_key=True)
    total_trade_volume_usdt = Column(
        Float, default=0.0, nullable=False, server_default="0.0"
    )
    estimated_rebate_usdt = Column(
        Float, default=0.0, nullable=False, server_default="0.0"
    )
    updated_at = Column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    user = relationship("User", lazy="selectin")


class HubServerConfig(Base):
    """Per-server reward-share config for mining servers (keyed by the server's
    HubNode.node_uuid). The hub uses it to apply each server's commission to the
    telemetry reports that identify it as their source_node_uuid."""

    __tablename__ = "hub_server_configs"

    node_uuid = Column(String(36), ForeignKey("hub_nodes.node_uuid"), primary_key=True)
    user_reward_share_percent = Column(
        Float, default=75.0, nullable=False, server_default="75.0"
    )
    updated_at = Column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class UsedOwnershipMessage(Base):
    """Single-use registry of wallet ownership signatures (replay protection).

    Each successfully consumed ownership message (bind / re-key / revoke /
    local verify) is recorded here by the sha256 hash of its full text. A
    second submission of the same signed message is rejected even within its
    TTL window."""

    __tablename__ = "used_ownership_messages"

    message_hash = Column(String(64), primary_key=True)
    expires_at = Column(BigInteger, nullable=False, index=True)
    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )


class SystemSetting(Base):
    """Dynamic system-wide settings (e.g. plans_config, ai_settings)."""

    __tablename__ = "system_settings"

    key = Column(String(100), primary_key=True, index=True)
    value = Column(JSON, nullable=False)
    description = Column(Text, nullable=True)
    updated_at = Column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )
    updated_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)

    updated_by = relationship(
        "User", foreign_keys=[updated_by_user_id], lazy="selectin"
    )


class PromoCampaign(Base):
    __tablename__ = "promo_campaigns"

    id = Column(String(50), primary_key=True)  # e.g. "bitget_launch_2026"
    name = Column(String(200), nullable=False)
    description = Column(Text, nullable=True)
    exchange_id = Column(
        String(200), default="bitget", nullable=False, server_default="bitget"
    )
    total_pool = Column(Float, nullable=False)
    distributed = Column(Float, default=0.0, nullable=False, server_default="0.0")
    admin_only = Column(Boolean, default=True, nullable=False, server_default="true")
    is_active = Column(Boolean, default=False, nullable=False, server_default="false")
    quests = Column(JSON, nullable=False)
    ui_config = Column(JSON, nullable=True)
    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )
    updated_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
        onupdate=func.now(),
    )


class PromoClaim(Base):
    __tablename__ = "promo_claims"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    campaign_id = Column(
        String(50), ForeignKey("promo_campaigns.id"), nullable=False, index=True
    )
    quest_type = Column(String(50), nullable=False)  # "api_volume" | "node_runner"
    node_uuid = Column(String(36), ForeignKey("hub_nodes.node_uuid"), nullable=False)
    exchange_uid = Column(String(50), nullable=False, index=True)
    wallet_address = Column(String(42), nullable=False, index=True)
    reward_amount = Column(Float, nullable=False)
    verified_volume = Column(Float, default=0.0, nullable=False, server_default="0.0")
    status = Column(
        String(20), default="credited", nullable=False, server_default="credited"
    )
    claimed_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )

    __table_args__ = (
        UniqueConstraint(
            "campaign_id", "quest_type", "exchange_uid", name="uix_promo_quest_uid"
        ),
        UniqueConstraint(
            "campaign_id", "quest_type", "wallet_address", name="uix_promo_quest_wallet"
        ),
    )
