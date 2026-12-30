from app.db.metadata import metadata
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    SmallInteger,
    String,
    Table,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB

TIMESTAMP = DateTime(timezone=True)
AMOUNT = Numeric(38, 18, asdecimal=True)
EMPTY_OBJECT = text("'{}'::jsonb")


def timestamp(name: str = "created_at") -> Column:
    return Column(name, TIMESTAMP, nullable=False, server_default=func.now())


def singleton() -> Column:
    return Column(
        "id", SmallInteger, primary_key=True, autoincrement=False, server_default="1"
    )


owners = Table(
    "owners",
    metadata,
    singleton(),
    Column("email", String(254), nullable=False),
    Column("password_hash", Text, nullable=False),
    timestamp(),
    CheckConstraint("id = 1", name="single_owner"),
    CheckConstraint("email = lower(btrim(email))", name="normalized_email"),
    CheckConstraint("password_hash LIKE '$argon2id$%'", name="argon2id"),
)

sessions = Table(
    "sessions",
    metadata,
    Column("verifier", LargeBinary, primary_key=True),
    Column("owner_id", SmallInteger, ForeignKey("owners.id"), nullable=False),
    timestamp(),
    timestamp("last_activity_at"),
    Column("revoked_at", TIMESTAMP),
    CheckConstraint("octet_length(verifier) = 32", name="verifier_length"),
    CheckConstraint("last_activity_at >= created_at", name="activity_order"),
)

auth_throttles = Table(
    "auth_throttles",
    metadata,
    Column("purpose", String(20), primary_key=True),
    Column("failures", ARRAY(TIMESTAMP), nullable=False, server_default="{}"),
    Column("locked_until", TIMESTAMP),
    CheckConstraint("purpose IN ('login', 'reauthentication')", name="purpose"),
    CheckConstraint("cardinality(failures) <= 5", name="failure_count"),
)

app_settings = Table(
    "app_settings",
    metadata,
    singleton(),
    Column("environment", String(5), nullable=False, server_default="paper"),
    Column("operation_mode", String(9), nullable=False, server_default="manual"),
    timestamp("updated_at"),
    CheckConstraint("id = 1", name="singleton"),
    CheckConstraint("environment IN ('paper', 'live')", name="environment"),
    CheckConstraint("operation_mode IN ('manual', 'automated')", name="operation_mode"),
)

market_instruments = Table(
    "market_instruments",
    metadata,
    Column("id", BigInteger, Identity(), primary_key=True),
    Column("symbol", String(32), nullable=False, unique=True),
    Column("base_asset", String(20), nullable=False),
    Column("quote_asset", String(20), nullable=False),
)

market_candles = Table(
    "market_candles",
    metadata,
    Column(
        "instrument_id",
        BigInteger,
        ForeignKey("market_instruments.id"),
        primary_key=True,
    ),
    Column("interval", String(3), primary_key=True),
    Column("opened_at", TIMESTAMP, primary_key=True),
    Column("open", AMOUNT, nullable=False),
    Column("high", AMOUNT, nullable=False),
    Column("low", AMOUNT, nullable=False),
    Column("close", AMOUNT, nullable=False),
    Column("volume", AMOUNT, nullable=False),
    Column("quote_volume", AMOUNT, nullable=False),
    Column("taker_buy_quote", AMOUNT),
    CheckConstraint(
        "interval IN ('1m', '5m', '15m', '1h', '4h', '1d')", name="interval"
    ),
)

market_candle_progress = Table(
    "market_candle_progress",
    metadata,
    Column(
        "instrument_id",
        BigInteger,
        ForeignKey("market_instruments.id"),
        primary_key=True,
    ),
    Column("interval", String(3), primary_key=True),
    Column("through_opened_at", TIMESTAMP, nullable=False),
    CheckConstraint("interval IN ('1m', '5m', '15m', '1h', '4h')", name="interval"),
)

market_observations = Table(
    "market_observations",
    metadata,
    Column(
        "instrument_id",
        BigInteger,
        ForeignKey("market_instruments.id"),
        primary_key=True,
    ),
    Column("observed_minute", TIMESTAMP, primary_key=True),
    Column("ticker_price", AMOUNT),
    Column("trade_id", BigInteger),
    Column("trade_price", AMOUNT),
    Column("trade_quantity", AMOUNT),
    Column("spread_bps", AMOUNT),
    Column("bid_depth", AMOUNT),
    Column("ask_depth", AMOUNT),
)

market_universes = Table(
    "market_universes",
    metadata,
    Column("utc_date", Date, primary_key=True),
    timestamp("published_at"),
    Column("pairs", JSONB, nullable=False),
    Column("evidence", JSONB, nullable=False),
    CheckConstraint("jsonb_array_length(pairs) <= 20", name="capacity"),
)

market_worker_status = Table(
    "market_worker_status",
    metadata,
    singleton(),
    timestamp("updated_at"),
    Column("snapshot_id", BigInteger),
    Column("connection", String(12), nullable=False),
    CheckConstraint("id = 1", name="singleton"),
    CheckConstraint(
        "connection IN ('starting', 'connected', 'reconnecting')",
        name="connection",
    ),
)

market_pair_status = Table(
    "market_pair_status",
    metadata,
    Column(
        "instrument_id",
        BigInteger,
        ForeignKey("market_instruments.id"),
        primary_key=True,
    ),
    Column("utc_date", Date, nullable=False),
    Column("observed_at", TIMESTAMP),
    Column("last_trade_id", BigInteger),
    Column("reason", String(160)),
    Column("risk_evidence", JSONB),
)

market_risk_status = Table(
    "market_risk_status",
    metadata,
    singleton(),
    Column("published_at", TIMESTAMP, nullable=False),
    Column("observed_at", TIMESTAMP, nullable=False),
    Column("snapshot_id", BigInteger, nullable=False),
    Column("assessment", JSONB, nullable=False),
    CheckConstraint("id = 1", name="singleton"),
)

risk_settings = Table(
    "risk_settings",
    metadata,
    Column("environment", String(5), primary_key=True),
    Column("revision", BigInteger, nullable=False, server_default="0"),
    Column("policy", JSONB, nullable=False, server_default=EMPTY_OBJECT),
    Column("funding_fx", JSONB),
    CheckConstraint("environment IN ('paper', 'live')", name="environment"),
)

risk_control = Table(
    "risk_control",
    metadata,
    Column("environment", String(5), primary_key=True),
    Column("protection", JSONB, nullable=False, server_default=EMPTY_OBJECT),
    Column("last_reasons", JSONB, nullable=False, server_default=text("'[]'::jsonb")),
    Column("last_decisions", JSONB, nullable=False, server_default=EMPTY_OBJECT),
    CheckConstraint("environment IN ('paper', 'live')", name="environment"),
)

strategy_definitions = Table(
    "strategy_definitions",
    metadata,
    Column("id", BigInteger, Identity(), primary_key=True),
    Column("name", String(100), nullable=False, unique=True),
    timestamp(),
)

strategy_versions = Table(
    "strategy_versions",
    metadata,
    Column("id", BigInteger, Identity(), primary_key=True),
    Column(
        "strategy_id", BigInteger, ForeignKey("strategy_definitions.id"), nullable=False
    ),
    Column("version", Integer, nullable=False),
    Column("parameters", JSONB, nullable=False, server_default=EMPTY_OBJECT),
    Column("scanner_strategy", String(32)),
    timestamp(),
    UniqueConstraint("strategy_id", "version"),
    UniqueConstraint(
        "scanner_strategy", "version", name="uq_strategy_versions_scanner_version"
    ),
    CheckConstraint("version > 0", name="positive_version"),
)


def scoped_table(
    name: str,
    *elements: Column | ForeignKeyConstraint | UniqueConstraint | CheckConstraint,
) -> Table:
    return Table(
        name,
        metadata,
        Column("environment", String(5), primary_key=True),
        Column("id", BigInteger, Identity(), primary_key=True),
        *elements,
        timestamp(),
        CheckConstraint("environment IN ('paper', 'live')", name="environment"),
    )


def instrument() -> Column:
    return Column(
        "instrument_id", BigInteger, ForeignKey("market_instruments.id"), nullable=False
    )


def operation_mode() -> Column:
    return Column("operation_mode", String(9), nullable=False)


def valid_mode() -> CheckConstraint:
    return CheckConstraint(
        "operation_mode IN ('manual', 'automated')", name="operation_mode"
    )


def scoped_link(column: str, parent: str) -> ForeignKeyConstraint:
    return ForeignKeyConstraint(
        ["environment", column],
        [f"{parent}.environment", f"{parent}.id"],
        name=f"fk_{column}_{parent}",
    )


watchlist = scoped_table(
    "watchlist", instrument(), UniqueConstraint("environment", "instrument_id")
)

signals = scoped_table(
    "signals",
    instrument(),
    Column(
        "strategy_version_id",
        BigInteger,
        ForeignKey("strategy_versions.id"),
        nullable=False,
    ),
    operation_mode(),
    Column("state", String(32), nullable=False),
    Column("details", JSONB, nullable=False, server_default=EMPTY_OBJECT),
    Column("evaluation_identity", String(120)),
    UniqueConstraint(
        "environment",
        "instrument_id",
        "strategy_version_id",
        "evaluation_identity",
        name="uq_signals_evaluation_identity",
    ),
    valid_mode(),
)

trade_plans = scoped_table(
    "trade_plans",
    Column("signal_id", BigInteger, nullable=False),
    operation_mode(),
    Column("entry_price", AMOUNT, nullable=False),
    Column("quantity", AMOUNT, nullable=False),
    Column("stop_price", AMOUNT, nullable=False),
    Column("target_price", AMOUNT),
    scoped_link("signal_id", "signals"),
    valid_mode(),
)

positions = scoped_table(
    "positions",
    instrument(),
    Column("trade_plan_id", BigInteger),
    operation_mode(),
    Column("quantity", AMOUNT, nullable=False),
    Column("average_entry_price", AMOUNT, nullable=False),
    Column("closed_at", TIMESTAMP),
    scoped_link("trade_plan_id", "trade_plans"),
    valid_mode(),
)

orders = scoped_table(
    "orders",
    instrument(),
    Column("trade_plan_id", BigInteger),
    Column("position_id", BigInteger),
    operation_mode(),
    Column("side", String(4), nullable=False),
    Column("state", String(32), nullable=False),
    Column("quantity", AMOUNT, nullable=False),
    Column("limit_price", AMOUNT),
    scoped_link("trade_plan_id", "trade_plans"),
    scoped_link("position_id", "positions"),
    valid_mode(),
    CheckConstraint("side IN ('buy', 'sell')", name="side"),
)

fills = scoped_table(
    "fills",
    Column("order_id", BigInteger, nullable=False),
    Column("quantity", AMOUNT, nullable=False),
    Column("price", AMOUNT, nullable=False),
    Column("fee_amount", AMOUNT, nullable=False),
    Column("fee_asset", String(20), nullable=False),
    Column("executed_at", TIMESTAMP, nullable=False),
    scoped_link("order_id", "orders"),
)

risk_events = scoped_table(
    "risk_events",
    Column("position_id", BigInteger),
    Column("order_id", BigInteger),
    operation_mode(),
    Column("kind", String(64), nullable=False),
    Column("details", JSONB, nullable=False, server_default=EMPTY_OBJECT),
    scoped_link("position_id", "positions"),
    scoped_link("order_id", "orders"),
    valid_mode(),
)

reports = scoped_table(
    "reports",
    Column("kind", String(64), nullable=False),
    Column("period_start", TIMESTAMP, nullable=False),
    Column("period_end", TIMESTAMP, nullable=False),
    Column("details", JSONB, nullable=False, server_default=EMPTY_OBJECT),
    CheckConstraint("period_end > period_start", name="period_order"),
)

paper_wallet = Table(
    "paper_wallet",
    metadata,
    Column("environment", String(5), primary_key=True),
    Column("revision", BigInteger, nullable=False),
    Column("details", JSONB, nullable=False),
    CheckConstraint("environment = 'paper'", name="paper_only"),
)

paper_approvals = Table(
    "paper_approvals",
    metadata,
    Column("environment", String(5), primary_key=True),
    Column("signal_id", BigInteger, primary_key=True),
    Column("mode_revision", TIMESTAMP, nullable=False),
    Column("revision", BigInteger, nullable=False),
    Column("state", String(12), nullable=False),
    Column("expires_at", TIMESTAMP, nullable=False),
    Column("terms", JSONB, nullable=False),
    scoped_link("signal_id", "signals"),
    CheckConstraint("environment = 'paper'", name="paper_only"),
    CheckConstraint(
        "state IN ('pending', 'expired', 'approved', 'rejected')", name="paper_state"
    ),
)

paper_positions = Table(
    "paper_positions",
    metadata,
    Column("environment", String(5), primary_key=True),
    Column("position_id", BigInteger, primary_key=True),
    Column("active", Boolean, nullable=False),
    Column("details", JSONB, nullable=False),
    scoped_link("position_id", "positions"),
    CheckConstraint("environment = 'paper'", name="paper_only"),
)
Index(
    "ix_paper_positions_one_active",
    paper_positions.c.environment,
    unique=True,
    postgresql_where=paper_positions.c.active,
)

paper_journal = scoped_table(
    "paper_journal",
    operation_mode(),
    Column("identity", String(160), nullable=False),
    Column("kind", String(48), nullable=False),
    Column("net_pnl", AMOUNT),
    Column("details", JSONB, nullable=False),
    UniqueConstraint("environment", "identity"),
    CheckConstraint("environment = 'paper'", name="paper_only"),
    valid_mode(),
)

paper_fill_allocations = Table(
    "paper_fill_allocations",
    metadata,
    Column("environment", String(5), primary_key=True),
    Column("fill_id", BigInteger, primary_key=True),
    Column("position_id", BigInteger, primary_key=True),
    Column("quantity", AMOUNT, nullable=False),
    Column("gross", AMOUNT, nullable=False),
    Column("fee", AMOUNT, nullable=False),
    scoped_link("fill_id", "fills"),
    scoped_link("position_id", "positions"),
    CheckConstraint("environment = 'paper'", name="paper_only"),
    CheckConstraint("quantity > 0 AND gross >= 0 AND fee >= 0", name="amounts"),
)
Index(
    "ix_positions_exposure",
    positions.c.environment,
    positions.c.id,
    postgresql_where=text("quantity > 0 OR closed_at IS NULL"),
)
Index(
    "ix_orders_unresolved",
    orders.c.environment,
    orders.c.id,
    postgresql_where=text(
        "state NOT IN ('filled','canceled','cancelled','rejected','expired')"
    ),
)
Index(
    "ix_paper_journal_pnl",
    paper_journal.c.created_at,
    postgresql_where=paper_journal.c.net_pnl.is_not(None),
)

live_account = Table(
    "live_account",
    metadata,
    singleton(),
    Column("target", String(10), nullable=False),
    Column("account", String(32), nullable=False),
    Column("starting_usdt", AMOUNT, nullable=False),
    Column("high_water_usdt", AMOUNT, nullable=False),
    Column("snapshot", JSONB, nullable=False),
    timestamp("checked_at"),
    CheckConstraint("id = 1", name="singleton"),
    CheckConstraint("target IN ('testnet','production')", name="approved_target"),
    UniqueConstraint("target", "account", name="uq_live_account_binding"),
)

live_proposals = Table(
    "live_proposals",
    metadata,
    Column("target", String(10), primary_key=True),
    Column("account", String(32), primary_key=True),
    Column("signal_id", BigInteger, primary_key=True),
    Column("revision", Uuid, nullable=False),
    Column("mode_revision", TIMESTAMP, nullable=False),
    Column("expires_at", TIMESTAMP, nullable=False),
    Column("terms", JSONB, nullable=False),
    ForeignKeyConstraint(
        ["target", "account"], ["live_account.target", "live_account.account"]
    ),
)

live_trades = Table(
    "live_trades",
    metadata,
    Column("target", String(10), primary_key=True),
    Column("account", String(32), primary_key=True),
    Column("id", Uuid, primary_key=True),
    Column("candidate", String(120), nullable=False),
    Column("signal_id", BigInteger, nullable=False),
    Column("approval_revision", Uuid, nullable=False),
    Column(
        "instrument_id", BigInteger, ForeignKey("market_instruments.id"), nullable=False
    ),
    Column("symbol", String(32), nullable=False),
    Column("active", Boolean, nullable=False),
    Column("state", JSONB, nullable=False),
    timestamp(),
    Column("settled_at", TIMESTAMP),
    Column("net_usdt", AMOUNT),
    ForeignKeyConstraint(
        ["target", "account"], ["live_account.target", "live_account.account"]
    ),
    UniqueConstraint("target", "account", "candidate", name="uq_live_trade_candidate"),
)
Index(
    "ix_live_trades_one_active",
    live_trades.c.target,
    live_trades.c.account,
    unique=True,
    postgresql_where=live_trades.c.active,
)
Index(
    "ix_live_trade_settlement",
    live_trades.c.target,
    live_trades.c.account,
    live_trades.c.settled_at,
    postgresql_where=live_trades.c.net_usdt.is_not(None),
)
Index(
    "ix_live_trade_residual_history",
    live_trades.c.target,
    live_trades.c.account,
    live_trades.c.created_at,
    live_trades.c.id,
    postgresql_where=text("(state ->> 'status') = 'residual'"),
)

live_orders = Table(
    "live_orders",
    metadata,
    Column("target", String(10), primary_key=True),
    Column("account", String(32), primary_key=True),
    Column("client_id", String(36), primary_key=True),
    Column("trade_id", Uuid, nullable=False),
    Column("symbol", String(32), nullable=False),
    Column("role", String(8), nullable=False),
    Column("quantity", AMOUNT, nullable=False),
    Column("price", AMOUNT),
    Column("exchange_id", String(32)),
    Column("status", String(24), nullable=False),
    Column("evidence", JSONB, nullable=False, server_default=EMPTY_OBJECT),
    timestamp(),
    ForeignKeyConstraint(
        ["target", "account", "trade_id"],
        ["live_trades.target", "live_trades.account", "live_trades.id"],
    ),
    CheckConstraint("role IN ('entry','stop','exit')", name="role"),
    CheckConstraint("quantity > 0", name="quantity"),
    UniqueConstraint(
        "target", "account", "symbol", "exchange_id", name="uq_live_exchange_order"
    ),
)
Index(
    "ix_live_orders_trade",
    live_orders.c.target,
    live_orders.c.account,
    live_orders.c.trade_id,
)
Index(
    "ix_live_orders_one_working",
    live_orders.c.target,
    live_orders.c.account,
    live_orders.c.trade_id,
    unique=True,
    postgresql_where=text(
        "role <> 'entry' AND status IN ('SUBMITTED','NEW','PARTIALLY_FILLED',"
        "'PENDING_CANCEL','PENDING_NEW')"
    ),
)
Index(
    "ix_live_orders_one_entry",
    live_orders.c.target,
    live_orders.c.account,
    live_orders.c.trade_id,
    unique=True,
    postgresql_where=text("role = 'entry'"),
)

audit_events = Table(
    "audit_events",
    metadata,
    Column("id", Uuid, primary_key=True),
    timestamp("occurred_at"),
    Column("actor_id", SmallInteger, ForeignKey("owners.id")),
    Column("environment", String(5)),
    Column("category", String(12), nullable=False),
    Column("action", String(40), nullable=False),
    Column("target", String(40), nullable=False),
    Column("outcome", String(20), nullable=False),
    Column("correlation_id", Uuid, nullable=False),
    Column("details", JSONB, nullable=False, server_default=EMPTY_OBJECT),
    CheckConstraint(
        "(category = 'security' AND environment IS NULL) OR "
        "(category IN ('mode', 'decision', 'order', 'risk') "
        "AND environment IS NOT NULL AND environment IN ('paper', 'live'))",
        name="category_environment",
    ),
)

Index(
    "ix_trade_plans_environment_signal",
    trade_plans.c.environment,
    trade_plans.c.signal_id,
)
Index(
    "ix_positions_environment_plan", positions.c.environment, positions.c.trade_plan_id
)
Index("ix_orders_environment_plan", orders.c.environment, orders.c.trade_plan_id)
Index("ix_orders_environment_position", orders.c.environment, orders.c.position_id)
Index("ix_fills_environment_order", fills.c.environment, fills.c.order_id)
Index(
    "ix_risk_events_environment_order",
    risk_events.c.environment,
    risk_events.c.order_id,
)
Index(
    "ix_risk_events_environment_position",
    risk_events.c.environment,
    risk_events.c.position_id,
)
Index(
    "ix_audit_events_category_time", audit_events.c.category, audit_events.c.occurred_at
)
