"""Allow the runtime to persist environment and trading mode transitions.

Revision ID: 20261229_03
Revises: 20261229_02
"""

from alembic import op

revision = "20261229_03"
down_revision = "20261229_02"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "GRANT UPDATE (environment, operation_mode, updated_at) "
        "ON app_settings TO yellow_runtime"
    )


def downgrade() -> None:
    raise RuntimeError("Restore a verified backup or apply a forward repair.")
