"""Create public market data and scanner storage.

Revision ID: 20261230_04
Revises: 20261229_03
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261230_04"
down_revision = "20261229_03"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "market_candles",
        sa.Column("instrument_id", sa.BigInteger(), nullable=False),
        sa.Column("interval", sa.String(length=3), nullable=False),
        sa.Column("opened_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("open", sa.Numeric(precision=38, scale=18), nullable=False),
        sa.Column("high", sa.Numeric(precision=38, scale=18), nullable=False),
        sa.Column("low", sa.Numeric(precision=38, scale=18), nullable=False),
        sa.Column("close", sa.Numeric(precision=38, scale=18), nullable=False),
        sa.Column("volume", sa.Numeric(precision=38, scale=18), nullable=False),
        sa.Column("quote_volume", sa.Numeric(precision=38, scale=18), nullable=False),
        sa.CheckConstraint(
            "interval IN ('1m', '5m', '15m', '1h', '4h', '1d')",
            name=op.f("ck_market_candles_interval"),
        ),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["market_instruments.id"],
            name=op.f("fk_market_candles_instrument_id_market_instruments"),
        ),
        sa.PrimaryKeyConstraint(
            "instrument_id", "interval", "opened_at", name=op.f("pk_market_candles")
        ),
    )
    op.create_table(
        "market_candle_progress",
        sa.Column("instrument_id", sa.BigInteger(), nullable=False),
        sa.Column("interval", sa.String(length=3), nullable=False),
        sa.Column("through_opened_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "interval IN ('1m', '5m', '15m', '1h', '4h')",
            name=op.f("ck_market_candle_progress_interval"),
        ),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["market_instruments.id"],
            name=op.f("fk_market_candle_progress_instrument_id_market_instruments"),
        ),
        sa.PrimaryKeyConstraint(
            "instrument_id", "interval", name=op.f("pk_market_candle_progress")
        ),
    )
    op.create_table(
        "market_observations",
        sa.Column("instrument_id", sa.BigInteger(), nullable=False),
        sa.Column("observed_minute", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ticker_price", sa.Numeric(precision=38, scale=18), nullable=True),
        sa.Column("trade_id", sa.BigInteger(), nullable=True),
        sa.Column("trade_price", sa.Numeric(precision=38, scale=18), nullable=True),
        sa.Column("trade_quantity", sa.Numeric(precision=38, scale=18), nullable=True),
        sa.Column("spread_bps", sa.Numeric(precision=38, scale=18), nullable=True),
        sa.Column("bid_depth", sa.Numeric(precision=38, scale=18), nullable=True),
        sa.Column("ask_depth", sa.Numeric(precision=38, scale=18), nullable=True),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["market_instruments.id"],
            name=op.f("fk_market_observations_instrument_id_market_instruments"),
        ),
        sa.PrimaryKeyConstraint(
            "instrument_id", "observed_minute", name=op.f("pk_market_observations")
        ),
    )
    op.create_table(
        "market_universes",
        sa.Column("utc_date", sa.Date(), nullable=False),
        sa.Column(
            "published_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("pairs", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("evidence", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.CheckConstraint(
            "jsonb_array_length(pairs) <= 20", name=op.f("ck_market_universes_capacity")
        ),
        sa.PrimaryKeyConstraint("utc_date", name=op.f("pk_market_universes")),
    )
    op.create_table(
        "market_worker_status",
        sa.Column(
            "id",
            sa.SmallInteger(),
            server_default="1",
            autoincrement=False,
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("connection", sa.String(length=12), nullable=False),
        sa.CheckConstraint(
            "connection IN ('starting', 'connected', 'reconnecting')",
            name=op.f("ck_market_worker_status_connection"),
        ),
        sa.CheckConstraint("id = 1", name=op.f("ck_market_worker_status_singleton")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_market_worker_status")),
    )
    op.create_table(
        "market_pair_status",
        sa.Column("instrument_id", sa.BigInteger(), nullable=False),
        sa.Column("utc_date", sa.Date(), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_trade_id", sa.BigInteger(), nullable=True),
        sa.Column("reason", sa.String(length=160), nullable=True),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["market_instruments.id"],
            name=op.f("fk_market_pair_status_instrument_id_market_instruments"),
        ),
        sa.PrimaryKeyConstraint("instrument_id", name=op.f("pk_market_pair_status")),
    )

    op.execute("GRANT INSERT ON market_instruments TO yellow_runtime")
    op.execute("GRANT USAGE ON SEQUENCE market_instruments_id_seq TO yellow_runtime")
    op.execute(
        "GRANT SELECT, INSERT ON market_universes, market_candles TO yellow_runtime"
    )
    op.execute(
        "GRANT SELECT, INSERT, UPDATE ON market_observations, market_worker_status, "
        "market_pair_status TO yellow_runtime"
    )
    op.execute("GRANT SELECT, INSERT ON market_candle_progress TO yellow_runtime")
    op.execute(
        "GRANT UPDATE (through_opened_at) ON market_candle_progress TO yellow_runtime"
    )


def downgrade() -> None:
    raise RuntimeError("Restore a verified backup or apply a forward repair.")
