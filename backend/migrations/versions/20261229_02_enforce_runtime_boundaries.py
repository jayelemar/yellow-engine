"""Initialize the Phase 2 settings and enforce runtime boundaries.

Revision ID: 20261229_02
Revises: 20261229_01
"""

import sqlalchemy as sa
from alembic import op

revision = "20261229_02"
down_revision = "20261229_01"
branch_labels = None
depends_on = None

SCOPED_TABLES = (
    "watchlist",
    "signals",
    "trade_plans",
    "orders",
    "fills",
    "positions",
    "risk_events",
    "reports",
)
ENVIRONMENT_MATCH = "environment = current_setting('yellow.environment', true)"


def upgrade() -> None:
    op.bulk_insert(
        sa.table("app_settings", sa.column("id", sa.SmallInteger)), [{"id": 1}]
    )
    op.bulk_insert(
        sa.table("auth_throttles", sa.column("purpose", sa.String)),
        [{"purpose": "login"}, {"purpose": "reauthentication"}],
    )

    op.execute(
        "GRANT SELECT ON owners, app_settings, market_instruments, "
        "strategy_definitions, strategy_versions TO yellow_runtime"
    )
    op.execute(
        "GRANT SELECT, INSERT (verifier, owner_id, created_at, last_activity_at), "
        "UPDATE (last_activity_at, revoked_at) ON sessions TO yellow_runtime"
    )
    op.execute(
        "GRANT SELECT, UPDATE (failures, locked_until) "
        "ON auth_throttles TO yellow_runtime"
    )

    # Identifiers and policy expressions are fixed by this revision.
    for table in SCOPED_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY runtime_environment ON {table} TO yellow_runtime "
            f"USING ({ENVIRONMENT_MATCH}) WITH CHECK ({ENVIRONMENT_MATCH})"
        )
        op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO yellow_runtime")

    op.execute("ALTER TABLE audit_events ENABLE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY runtime_append ON audit_events FOR INSERT TO yellow_runtime "
        f"WITH CHECK ((category = 'security' AND environment IS NULL) "
        f"OR ({ENVIRONMENT_MATCH}))"
    )
    op.execute(
        "GRANT INSERT (id, actor_id, environment, category, action, target, outcome, "
        "correlation_id, details) ON audit_events TO yellow_runtime"
    )


def downgrade() -> None:
    raise RuntimeError("Restore a verified backup or apply a forward repair.")
