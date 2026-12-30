"""Add Paper-only execution records, funding and approval state."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261230_07"
down_revision = "20261230_06"
branch_labels = None
depends_on = None


def environment() -> sa.Column:
    return sa.Column("environment", sa.String(5), primary_key=True)


def paper_only() -> sa.CheckConstraint:
    return sa.CheckConstraint("environment = 'paper'", name="paper_only")


def upgrade() -> None:
    op.create_table(
        "paper_wallet",
        environment(),
        sa.Column("revision", sa.BigInteger, nullable=False),
        sa.Column("details", JSONB, nullable=False),
        paper_only(),
    )
    op.create_table(
        "paper_approvals",
        environment(),
        sa.Column("signal_id", sa.BigInteger, primary_key=True),
        sa.Column("mode_revision", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revision", sa.BigInteger, nullable=False),
        sa.Column("state", sa.String(12), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("terms", JSONB, nullable=False),
        sa.ForeignKeyConstraint(
            ["environment", "signal_id"],
            ["signals.environment", "signals.id"],
            name="fk_signal_id_signals",
        ),
        paper_only(),
        sa.CheckConstraint(
            "state IN ('pending', 'expired', 'approved', 'rejected')",
            name="paper_state",
        ),
    )
    op.create_table(
        "paper_positions",
        environment(),
        sa.Column("position_id", sa.BigInteger, primary_key=True),
        sa.Column("active", sa.Boolean, nullable=False),
        sa.Column("details", JSONB, nullable=False),
        sa.ForeignKeyConstraint(
            ["environment", "position_id"],
            ["positions.environment", "positions.id"],
            name="fk_position_id_positions",
        ),
        paper_only(),
    )
    op.create_index(
        "ix_paper_positions_one_active",
        "paper_positions",
        ["environment"],
        unique=True,
        postgresql_where=sa.text("active"),
    )
    op.create_table(
        "paper_journal",
        environment(),
        sa.Column("id", sa.BigInteger, sa.Identity(), primary_key=True),
        sa.Column("operation_mode", sa.String(9), nullable=False),
        sa.Column("identity", sa.String(160), nullable=False),
        sa.Column("kind", sa.String(48), nullable=False),
        sa.Column("net_pnl", sa.Numeric(38, 18)),
        sa.Column("details", JSONB, nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint("environment", "identity"),
        sa.CheckConstraint("environment IN ('paper', 'live')", name="environment"),
        paper_only(),
        sa.CheckConstraint(
            "operation_mode IN ('manual', 'automated')", name="operation_mode"
        ),
    )
    op.create_index(
        "ix_paper_journal_pnl",
        "paper_journal",
        ["created_at"],
        postgresql_where=sa.text("net_pnl IS NOT NULL"),
    )
    for table, writable in (
        ("paper_wallet", "revision, details"),
        ("paper_approvals", "revision, state, expires_at, terms"),
        ("paper_positions", "active, details"),
        ("paper_journal", None),
    ):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY runtime_environment ON {table} TO yellow_runtime "
            "USING (environment = current_setting('yellow.environment', true)) "
            "WITH CHECK (environment = current_setting('yellow.environment', true))"
        )
        op.execute(f"GRANT SELECT, INSERT ON {table} TO yellow_runtime")
        if writable:
            op.execute(f"GRANT UPDATE ({writable}) ON {table} TO yellow_runtime")


def downgrade() -> None:
    raise RuntimeError("Restore a verified backup or apply a forward repair.")
