"""Add scoped Binance Spot Live Manual execution records."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261230_09"
down_revision = "20261230_08"
branch_labels = None
depends_on = None


def scope(*, primary_key: bool = False) -> tuple[sa.Column, sa.Column]:
    return (
        sa.Column("target", sa.String(10), nullable=False, primary_key=primary_key),
        sa.Column("account", sa.String(32), nullable=False, primary_key=primary_key),
    )


def binding() -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["target", "account"], ["live_account.target", "live_account.account"]
    )


def upgrade() -> None:
    op.create_table(
        "live_account",
        sa.Column("id", sa.SmallInteger, primary_key=True, server_default="1"),
        *scope(),
        sa.Column("starting_usdt", sa.Numeric(38, 18), nullable=False),
        sa.Column("high_water_usdt", sa.Numeric(38, 18), nullable=False),
        sa.Column("snapshot", postgresql.JSONB, nullable=False),
        sa.Column(
            "checked_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint("id = 1", name="singleton"),
        sa.CheckConstraint(
            "target IN ('testnet','production')", name="approved_target"
        ),
        sa.UniqueConstraint("target", "account", name="uq_live_account_binding"),
    )
    op.create_table(
        "live_proposals",
        *scope(primary_key=True),
        sa.Column("signal_id", sa.BigInteger, primary_key=True),
        sa.Column("revision", sa.Uuid, nullable=False),
        sa.Column("mode_revision", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("terms", postgresql.JSONB, nullable=False),
        binding(),
    )
    op.create_table(
        "live_trades",
        *scope(primary_key=True),
        sa.Column("id", sa.Uuid, primary_key=True),
        sa.Column("candidate", sa.String(120), nullable=False),
        sa.Column("signal_id", sa.BigInteger, nullable=False),
        sa.Column("approval_revision", sa.Uuid, nullable=False),
        sa.Column(
            "instrument_id",
            sa.BigInteger,
            sa.ForeignKey("market_instruments.id"),
            nullable=False,
        ),
        sa.Column("symbol", sa.String(32), nullable=False),
        sa.Column("active", sa.Boolean, nullable=False),
        sa.Column("state", postgresql.JSONB, nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("settled_at", sa.DateTime(timezone=True)),
        sa.Column("net_usdt", sa.Numeric(38, 18)),
        binding(),
        sa.UniqueConstraint(
            "target", "account", "candidate", name="uq_live_trade_candidate"
        ),
    )
    op.create_index(
        "ix_live_trades_one_active",
        "live_trades",
        ["target", "account"],
        unique=True,
        postgresql_where=sa.text("active"),
    )
    op.create_index(
        "ix_live_trade_settlement",
        "live_trades",
        ["target", "account", "settled_at"],
        postgresql_where=sa.text("net_usdt IS NOT NULL"),
    )
    op.create_table(
        "live_orders",
        *scope(primary_key=True),
        sa.Column("client_id", sa.String(36), primary_key=True),
        sa.Column("trade_id", sa.Uuid, nullable=False),
        sa.Column("symbol", sa.String(32), nullable=False),
        sa.Column("role", sa.String(8), nullable=False),
        sa.Column("quantity", sa.Numeric(38, 18), nullable=False),
        sa.Column("price", sa.Numeric(38, 18)),
        sa.Column("exchange_id", sa.String(32)),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column(
            "evidence",
            postgresql.JSONB,
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.ForeignKeyConstraint(
            ["target", "account", "trade_id"],
            ["live_trades.target", "live_trades.account", "live_trades.id"],
        ),
        sa.CheckConstraint("role IN ('entry','stop','exit')", name="role"),
        sa.CheckConstraint("quantity > 0", name="quantity"),
        sa.UniqueConstraint(
            "target", "account", "symbol", "exchange_id", name="uq_live_exchange_order"
        ),
    )
    op.create_index(
        "ix_live_orders_trade", "live_orders", ["target", "account", "trade_id"]
    )
    op.create_index(
        "ix_live_orders_one_working",
        "live_orders",
        ["target", "account", "trade_id"],
        unique=True,
        postgresql_where=sa.text(
            "role <> 'entry' AND status IN ('SUBMITTED','NEW','PARTIALLY_FILLED',"
            "'PENDING_CANCEL','PENDING_NEW')"
        ),
    )
    op.create_index(
        "ix_live_orders_one_entry",
        "live_orders",
        ["target", "account", "trade_id"],
        unique=True,
        postgresql_where=sa.text("role = 'entry'"),
    )

    for table, writable in (
        ("live_account", "high_water_usdt, snapshot, checked_at"),
        ("live_proposals", "revision, mode_revision, expires_at, terms"),
        ("live_trades", "active, state, settled_at, net_usdt"),
        ("live_orders", "exchange_id, status, evidence"),
    ):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        environment = "current_setting('yellow.environment', true) = 'live'"
        scope_check = (
            f"{environment} AND target = current_setting('yellow.live_target', true) "
            "AND account = current_setting('yellow.live_account', true)"
        )
        readable = environment if table == "live_account" else scope_check
        op.execute(
            f"CREATE POLICY live_read ON {table} FOR SELECT TO yellow_runtime "
            f"USING ({readable})"
        )
        op.execute(
            f"CREATE POLICY live_insert ON {table} FOR INSERT TO yellow_runtime "
            f"WITH CHECK ({scope_check})"
        )
        op.execute(
            f"CREATE POLICY live_update ON {table} FOR UPDATE TO yellow_runtime "
            f"USING ({scope_check}) WITH CHECK ({scope_check})"
        )
        op.execute(f"GRANT SELECT, INSERT ON {table} TO yellow_runtime")
        op.execute(f"GRANT UPDATE ({writable}) ON {table} TO yellow_runtime")


def downgrade() -> None:
    raise RuntimeError("Restore a verified backup or apply a forward repair.")
