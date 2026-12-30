"""Allocate pooled Paper sell fills and index the current exposure scan."""

import sqlalchemy as sa
from alembic import op

revision = "20261230_08"
down_revision = "20261230_07"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "paper_fill_allocations",
        sa.Column("environment", sa.String(5), primary_key=True),
        sa.Column("fill_id", sa.BigInteger, primary_key=True),
        sa.Column("position_id", sa.BigInteger, primary_key=True),
        sa.Column("quantity", sa.Numeric(38, 18), nullable=False),
        sa.Column("gross", sa.Numeric(38, 18), nullable=False),
        sa.Column("fee", sa.Numeric(38, 18), nullable=False),
        sa.ForeignKeyConstraint(
            ["environment", "fill_id"],
            ["fills.environment", "fills.id"],
            name="fk_fill_id_fills",
        ),
        sa.ForeignKeyConstraint(
            ["environment", "position_id"],
            ["positions.environment", "positions.id"],
            name="fk_position_id_positions",
        ),
        sa.CheckConstraint("environment = 'paper'", name="paper_only"),
        sa.CheckConstraint("quantity > 0 AND gross >= 0 AND fee >= 0", name="amounts"),
    )
    op.execute("ALTER TABLE paper_fill_allocations ENABLE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY runtime_environment ON paper_fill_allocations TO yellow_runtime "
        "USING (environment = current_setting('yellow.environment', true)) "
        "WITH CHECK (environment = current_setting('yellow.environment', true))"
    )
    op.execute("GRANT SELECT, INSERT ON paper_fill_allocations TO yellow_runtime")
    op.create_index(
        "ix_positions_exposure",
        "positions",
        ["environment", "id"],
        postgresql_where=sa.text("quantity > 0 OR closed_at IS NULL"),
    )
    op.create_index(
        "ix_orders_unresolved",
        "orders",
        ["environment", "id"],
        postgresql_where=sa.text(
            "state NOT IN ('filled','canceled','cancelled','rejected','expired')"
        ),
    )


def downgrade() -> None:
    raise RuntimeError("Restore a verified backup or apply a forward repair.")
