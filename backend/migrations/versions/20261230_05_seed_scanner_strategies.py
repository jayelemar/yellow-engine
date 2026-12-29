"""Add Phase 5 evaluation identity and seed immutable v1 strategy versions.

Revision ID: 20261230_05
Revises: 20261230_04
"""

import sqlalchemy as sa
from alembic import op

revision = "20261230_05"
down_revision = "20261230_04"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("signals", sa.Column("evaluation_identity", sa.String(120)))
    op.create_unique_constraint(
        "uq_signals_evaluation_identity",
        "signals",
        ["environment", "instrument_id", "strategy_version_id", "evaluation_identity"],
    )
    op.add_column("strategy_versions", sa.Column("scanner_strategy", sa.String(32)))
    op.create_unique_constraint(
        "uq_strategy_versions_scanner_version",
        "strategy_versions",
        ["scanner_strategy", "version"],
    )
    # Phase 4 permits arbitrary definition names and versions. Allocate new
    # definitions even when a pre-existing name uses the scanner namespace.
    op.execute("""
        DO $scanner$
        DECLARE
            strategy_code text;
            base_name text;
            catalog_name text;
            suffix integer;
            definition_id bigint;
        BEGIN
            FOREACH strategy_code IN ARRAY
                ARRAY['trend_following', 'breakout', 'mean_reversion']
            LOOP
                base_name := 'phase-five/' || strategy_code;
                catalog_name := base_name;
                suffix := 1;
                LOOP
                    INSERT INTO strategy_definitions(name) VALUES (catalog_name)
                    ON CONFLICT (name) DO NOTHING RETURNING id INTO definition_id;
                    EXIT WHEN definition_id IS NOT NULL;
                    suffix := suffix + 1;
                    catalog_name := base_name || '/' || suffix;
                END LOOP;
                INSERT INTO strategy_versions(
                    strategy_id, version, scanner_strategy, parameters
                )
                VALUES (
                    definition_id, 1, strategy_code, jsonb_build_object(
                        'implementation', 'phase_five_spot_v1',
                        'strategy', strategy_code,
                        'intervals', jsonb_build_array('4h', '1h', '15m'),
                        'window', 100,
                        'scenario', jsonb_build_object(
                            'notional_cap', '10', 'loss_cap', '0.10',
                            'fee_bps', '10', 'slippage_bps', '5'
                        )
                    )
                );
            END LOOP;
        END
        $scanner$
    """)


def downgrade() -> None:
    raise RuntimeError("Restore a verified backup or apply a forward repair.")
