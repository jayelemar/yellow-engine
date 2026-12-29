"""create Phase 2 schema

Revision ID: 20261229_01
Revises:
Create Date: 2026-12-29 15:51:32.461430

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "20261229_01"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "app_settings",
        sa.Column(
            "id",
            sa.SmallInteger(),
            server_default="1",
            autoincrement=False,
            nullable=False,
        ),
        sa.Column(
            "environment", sa.String(length=5), server_default="paper", nullable=False
        ),
        sa.Column(
            "operation_mode",
            sa.String(length=9),
            server_default="manual",
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "environment IN ('paper', 'live')", name=op.f("ck_app_settings_environment")
        ),
        sa.CheckConstraint(
            "operation_mode IN ('manual', 'automated')",
            name=op.f("ck_app_settings_operation_mode"),
        ),
        sa.CheckConstraint("id = 1", name=op.f("ck_app_settings_singleton")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_app_settings")),
    )
    op.create_table(
        "auth_throttles",
        sa.Column("purpose", sa.String(length=20), nullable=False),
        sa.Column(
            "failures",
            postgresql.ARRAY(sa.DateTime(timezone=True)),
            server_default="{}",
            nullable=False,
        ),
        sa.Column("locked_until", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "purpose IN ('login', 'reauthentication')",
            name=op.f("ck_auth_throttles_purpose"),
        ),
        sa.CheckConstraint(
            "cardinality(failures) <= 5", name=op.f("ck_auth_throttles_failure_count")
        ),
        sa.PrimaryKeyConstraint("purpose", name=op.f("pk_auth_throttles")),
    )
    op.create_table(
        "market_instruments",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("symbol", sa.String(length=32), nullable=False),
        sa.Column("base_asset", sa.String(length=20), nullable=False),
        sa.Column("quote_asset", sa.String(length=20), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_market_instruments")),
        sa.UniqueConstraint("symbol", name=op.f("uq_market_instruments_symbol")),
    )
    op.create_table(
        "owners",
        sa.Column(
            "id",
            sa.SmallInteger(),
            server_default="1",
            autoincrement=False,
            nullable=False,
        ),
        sa.Column("email", sa.String(length=254), nullable=False),
        sa.Column("password_hash", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "password_hash LIKE '$argon2id$%'", name=op.f("ck_owners_argon2id")
        ),
        sa.CheckConstraint(
            "email = lower(btrim(email))", name=op.f("ck_owners_normalized_email")
        ),
        sa.CheckConstraint("id = 1", name=op.f("ck_owners_single_owner")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_owners")),
    )
    op.create_table(
        "reports",
        sa.Column("environment", sa.String(length=5), nullable=False),
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("kind", sa.String(length=64), nullable=False),
        sa.Column("period_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("period_end", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "details",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "environment IN ('paper', 'live')", name=op.f("ck_reports_environment")
        ),
        sa.CheckConstraint(
            "period_end > period_start", name=op.f("ck_reports_period_order")
        ),
        sa.PrimaryKeyConstraint("environment", "id", name=op.f("pk_reports")),
    )
    op.create_table(
        "strategy_definitions",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_strategy_definitions")),
        sa.UniqueConstraint("name", name=op.f("uq_strategy_definitions_name")),
    )
    op.create_table(
        "audit_events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "occurred_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("actor_id", sa.SmallInteger(), nullable=True),
        sa.Column("environment", sa.String(length=5), nullable=True),
        sa.Column("category", sa.String(length=12), nullable=False),
        sa.Column("action", sa.String(length=40), nullable=False),
        sa.Column("target", sa.String(length=40), nullable=False),
        sa.Column("outcome", sa.String(length=20), nullable=False),
        sa.Column("correlation_id", sa.Uuid(), nullable=False),
        sa.Column(
            "details",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "(category = 'security' AND environment IS NULL) OR "
            "(category IN ('mode', 'decision', 'order', 'risk') "
            "AND environment IS NOT NULL AND environment IN ('paper', 'live'))",
            name=op.f("ck_audit_events_category_environment"),
        ),
        sa.ForeignKeyConstraint(
            ["actor_id"], ["owners.id"], name=op.f("fk_audit_events_actor_id_owners")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_audit_events")),
    )
    op.create_index(
        "ix_audit_events_category_time",
        "audit_events",
        ["category", "occurred_at"],
        unique=False,
    )
    op.create_table(
        "sessions",
        sa.Column("verifier", sa.LargeBinary(), nullable=False),
        sa.Column("owner_id", sa.SmallInteger(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "last_activity_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "last_activity_at >= created_at", name=op.f("ck_sessions_activity_order")
        ),
        sa.CheckConstraint(
            "octet_length(verifier) = 32", name=op.f("ck_sessions_verifier_length")
        ),
        sa.ForeignKeyConstraint(
            ["owner_id"], ["owners.id"], name=op.f("fk_sessions_owner_id_owners")
        ),
        sa.PrimaryKeyConstraint("verifier", name=op.f("pk_sessions")),
    )
    op.create_table(
        "strategy_versions",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("strategy_id", sa.BigInteger(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column(
            "parameters",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "version > 0", name=op.f("ck_strategy_versions_positive_version")
        ),
        sa.ForeignKeyConstraint(
            ["strategy_id"],
            ["strategy_definitions.id"],
            name=op.f("fk_strategy_versions_strategy_id_strategy_definitions"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_strategy_versions")),
        sa.UniqueConstraint(
            "strategy_id", "version", name=op.f("uq_strategy_versions_strategy_id")
        ),
    )
    op.create_table(
        "watchlist",
        sa.Column("environment", sa.String(length=5), nullable=False),
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("instrument_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "environment IN ('paper', 'live')", name=op.f("ck_watchlist_environment")
        ),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["market_instruments.id"],
            name=op.f("fk_watchlist_instrument_id_market_instruments"),
        ),
        sa.PrimaryKeyConstraint("environment", "id", name=op.f("pk_watchlist")),
        sa.UniqueConstraint(
            "environment", "instrument_id", name=op.f("uq_watchlist_environment")
        ),
    )
    op.create_table(
        "signals",
        sa.Column("environment", sa.String(length=5), nullable=False),
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("instrument_id", sa.BigInteger(), nullable=False),
        sa.Column("strategy_version_id", sa.BigInteger(), nullable=False),
        sa.Column("operation_mode", sa.String(length=9), nullable=False),
        sa.Column("state", sa.String(length=32), nullable=False),
        sa.Column(
            "details",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "environment IN ('paper', 'live')", name=op.f("ck_signals_environment")
        ),
        sa.CheckConstraint(
            "operation_mode IN ('manual', 'automated')",
            name=op.f("ck_signals_operation_mode"),
        ),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["market_instruments.id"],
            name=op.f("fk_signals_instrument_id_market_instruments"),
        ),
        sa.ForeignKeyConstraint(
            ["strategy_version_id"],
            ["strategy_versions.id"],
            name=op.f("fk_signals_strategy_version_id_strategy_versions"),
        ),
        sa.PrimaryKeyConstraint("environment", "id", name=op.f("pk_signals")),
    )
    op.create_table(
        "trade_plans",
        sa.Column("environment", sa.String(length=5), nullable=False),
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("signal_id", sa.BigInteger(), nullable=False),
        sa.Column("operation_mode", sa.String(length=9), nullable=False),
        sa.Column("entry_price", sa.Numeric(precision=38, scale=18), nullable=False),
        sa.Column("quantity", sa.Numeric(precision=38, scale=18), nullable=False),
        sa.Column("stop_price", sa.Numeric(precision=38, scale=18), nullable=False),
        sa.Column("target_price", sa.Numeric(precision=38, scale=18), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "environment IN ('paper', 'live')", name=op.f("ck_trade_plans_environment")
        ),
        sa.CheckConstraint(
            "operation_mode IN ('manual', 'automated')",
            name=op.f("ck_trade_plans_operation_mode"),
        ),
        sa.ForeignKeyConstraint(
            ["environment", "signal_id"],
            ["signals.environment", "signals.id"],
            name="fk_signal_id_signals",
        ),
        sa.PrimaryKeyConstraint("environment", "id", name=op.f("pk_trade_plans")),
    )
    op.create_index(
        "ix_trade_plans_environment_signal",
        "trade_plans",
        ["environment", "signal_id"],
        unique=False,
    )
    op.create_table(
        "positions",
        sa.Column("environment", sa.String(length=5), nullable=False),
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("instrument_id", sa.BigInteger(), nullable=False),
        sa.Column("trade_plan_id", sa.BigInteger(), nullable=True),
        sa.Column("operation_mode", sa.String(length=9), nullable=False),
        sa.Column("quantity", sa.Numeric(precision=38, scale=18), nullable=False),
        sa.Column(
            "average_entry_price", sa.Numeric(precision=38, scale=18), nullable=False
        ),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "environment IN ('paper', 'live')", name=op.f("ck_positions_environment")
        ),
        sa.CheckConstraint(
            "operation_mode IN ('manual', 'automated')",
            name=op.f("ck_positions_operation_mode"),
        ),
        sa.ForeignKeyConstraint(
            ["environment", "trade_plan_id"],
            ["trade_plans.environment", "trade_plans.id"],
            name="fk_trade_plan_id_trade_plans",
        ),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["market_instruments.id"],
            name=op.f("fk_positions_instrument_id_market_instruments"),
        ),
        sa.PrimaryKeyConstraint("environment", "id", name=op.f("pk_positions")),
    )
    op.create_index(
        "ix_positions_environment_plan",
        "positions",
        ["environment", "trade_plan_id"],
        unique=False,
    )
    op.create_table(
        "orders",
        sa.Column("environment", sa.String(length=5), nullable=False),
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("instrument_id", sa.BigInteger(), nullable=False),
        sa.Column("trade_plan_id", sa.BigInteger(), nullable=True),
        sa.Column("position_id", sa.BigInteger(), nullable=True),
        sa.Column("operation_mode", sa.String(length=9), nullable=False),
        sa.Column("side", sa.String(length=4), nullable=False),
        sa.Column("state", sa.String(length=32), nullable=False),
        sa.Column("quantity", sa.Numeric(precision=38, scale=18), nullable=False),
        sa.Column("limit_price", sa.Numeric(precision=38, scale=18), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "environment IN ('paper', 'live')", name=op.f("ck_orders_environment")
        ),
        sa.CheckConstraint(
            "operation_mode IN ('manual', 'automated')",
            name=op.f("ck_orders_operation_mode"),
        ),
        sa.CheckConstraint("side IN ('buy', 'sell')", name=op.f("ck_orders_side")),
        sa.ForeignKeyConstraint(
            ["environment", "position_id"],
            ["positions.environment", "positions.id"],
            name="fk_position_id_positions",
        ),
        sa.ForeignKeyConstraint(
            ["environment", "trade_plan_id"],
            ["trade_plans.environment", "trade_plans.id"],
            name="fk_trade_plan_id_trade_plans",
        ),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["market_instruments.id"],
            name=op.f("fk_orders_instrument_id_market_instruments"),
        ),
        sa.PrimaryKeyConstraint("environment", "id", name=op.f("pk_orders")),
    )
    op.create_index(
        "ix_orders_environment_plan",
        "orders",
        ["environment", "trade_plan_id"],
        unique=False,
    )
    op.create_index(
        "ix_orders_environment_position",
        "orders",
        ["environment", "position_id"],
        unique=False,
    )
    op.create_table(
        "fills",
        sa.Column("environment", sa.String(length=5), nullable=False),
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("order_id", sa.BigInteger(), nullable=False),
        sa.Column("quantity", sa.Numeric(precision=38, scale=18), nullable=False),
        sa.Column("price", sa.Numeric(precision=38, scale=18), nullable=False),
        sa.Column("fee_amount", sa.Numeric(precision=38, scale=18), nullable=False),
        sa.Column("fee_asset", sa.String(length=20), nullable=False),
        sa.Column("executed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "environment IN ('paper', 'live')", name=op.f("ck_fills_environment")
        ),
        sa.ForeignKeyConstraint(
            ["environment", "order_id"],
            ["orders.environment", "orders.id"],
            name="fk_order_id_orders",
        ),
        sa.PrimaryKeyConstraint("environment", "id", name=op.f("pk_fills")),
    )
    op.create_index(
        "ix_fills_environment_order", "fills", ["environment", "order_id"], unique=False
    )
    op.create_table(
        "risk_events",
        sa.Column("environment", sa.String(length=5), nullable=False),
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("position_id", sa.BigInteger(), nullable=True),
        sa.Column("order_id", sa.BigInteger(), nullable=True),
        sa.Column("operation_mode", sa.String(length=9), nullable=False),
        sa.Column("kind", sa.String(length=64), nullable=False),
        sa.Column(
            "details",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "environment IN ('paper', 'live')", name=op.f("ck_risk_events_environment")
        ),
        sa.CheckConstraint(
            "operation_mode IN ('manual', 'automated')",
            name=op.f("ck_risk_events_operation_mode"),
        ),
        sa.ForeignKeyConstraint(
            ["environment", "order_id"],
            ["orders.environment", "orders.id"],
            name="fk_order_id_orders",
        ),
        sa.ForeignKeyConstraint(
            ["environment", "position_id"],
            ["positions.environment", "positions.id"],
            name="fk_position_id_positions",
        ),
        sa.PrimaryKeyConstraint("environment", "id", name=op.f("pk_risk_events")),
    )
    op.create_index(
        "ix_risk_events_environment_order",
        "risk_events",
        ["environment", "order_id"],
        unique=False,
    )
    op.create_index(
        "ix_risk_events_environment_position",
        "risk_events",
        ["environment", "position_id"],
        unique=False,
    )


def downgrade() -> None:
    raise RuntimeError("Restore a verified backup or apply a forward repair.")
