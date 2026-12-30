"""Add public risk evidence and environment-scoped risk policy and controls."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261230_06"
down_revision = "20261230_05"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("market_candles", sa.Column("taker_buy_quote", sa.Numeric(38, 18)))
    op.execute("GRANT UPDATE (taker_buy_quote) ON market_candles TO yellow_runtime")
    op.add_column("market_pair_status", sa.Column("risk_evidence", JSONB))
    op.add_column("market_worker_status", sa.Column("snapshot_id", sa.BigInteger()))
    op.create_table(
        "market_risk_status",
        sa.Column(
            "id",
            sa.SmallInteger,
            primary_key=True,
            autoincrement=False,
            server_default="1",
        ),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("snapshot_id", sa.BigInteger, nullable=False),
        sa.Column("assessment", JSONB, nullable=False),
        sa.CheckConstraint("id = 1", name="singleton"),
    )
    op.execute("GRANT SELECT, INSERT, UPDATE ON market_risk_status TO yellow_runtime")
    op.create_table(
        "risk_settings",
        sa.Column("environment", sa.String(5), primary_key=True),
        sa.Column("revision", sa.BigInteger, nullable=False, server_default="0"),
        sa.Column(
            "policy", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        sa.Column("funding_fx", JSONB),
        sa.CheckConstraint("environment IN ('paper', 'live')", name="environment"),
    )
    op.create_table(
        "risk_control",
        sa.Column("environment", sa.String(5), primary_key=True),
        sa.Column(
            "protection", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        sa.Column(
            "last_reasons", JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")
        ),
        sa.Column(
            "last_decisions",
            JSONB,
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.CheckConstraint("environment IN ('paper', 'live')", name="environment"),
    )
    for table, columns in (
        ("risk_settings", "revision, policy, funding_fx"),
        ("risk_control", "protection, last_reasons, last_decisions"),
    ):
        op.execute(f"INSERT INTO {table} (environment) VALUES ('paper'), ('live')")
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY runtime_environment ON {table} TO yellow_runtime "
            "USING (environment = current_setting('yellow.environment', true)) "
            "WITH CHECK (environment = current_setting('yellow.environment', true))"
        )
        op.execute(f"GRANT SELECT, UPDATE ({columns}) ON {table} TO yellow_runtime")


def downgrade() -> None:
    raise RuntimeError("Restore a verified backup or apply a forward repair.")
