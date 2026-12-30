"""Index scoped keyset pagination for retained Live residuals."""

import sqlalchemy as sa
from alembic import op

revision = "20261230_10"
down_revision = "20261230_09"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_live_trade_residual_history",
        "live_trades",
        ["target", "account", "created_at", "id"],
        postgresql_where=sa.text("(state ->> 'status') = 'residual'"),
    )


def downgrade() -> None:
    raise RuntimeError("Restore a verified backup or apply a forward repair.")
