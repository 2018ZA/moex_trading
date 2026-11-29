"""analysis v2: дневные свечи, уникальный анализ бара, детали индикаторов, блокировки риска

Revision ID: 9d41b7e2c5a8
Revises: 7c2e4f9a1b30
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "9d41b7e2c5a8"
down_revision = "7c2e4f9a1b30"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Свечи: часовые и дневные в одной таблице.
    op.add_column("kline_data",
                  sa.Column("interval", sa.String(8), server_default="1h", nullable=False))
    op.drop_index("ix_kline_symbol_time", table_name="kline_data")
    op.drop_constraint("uq_kline_symbol_time", "kline_data", type_="unique")
    op.create_unique_constraint("uq_kline_symbol_interval_time", "kline_data",
                                ["symbol", "interval", "open_time"])

    # Повторный анализ одного бара раньше создавал дубликаты: оставляем последнюю строку.
    op.execute("""
        DELETE FROM oscillator_data o
        USING oscillator_data newer
        WHERE o.symbol = newer.symbol AND o.timestamp = newer.timestamp AND o.id < newer.id
    """)
    op.create_unique_constraint("uq_oscillator_symbol_time", "oscillator_data",
                                ["symbol", "timestamp"])
    op.add_column("oscillator_data", sa.Column("close_price", sa.Numeric(20, 9), nullable=True))
    op.add_column("oscillator_data", sa.Column("atr", sa.Numeric(20, 9), nullable=True))
    op.add_column("oscillator_data", sa.Column("composite_score", sa.Numeric(8, 4), nullable=True))
    op.add_column("oscillator_data", sa.Column("trend_score", sa.Numeric(8, 4), nullable=True))
    op.add_column("oscillator_data",
                  sa.Column("details", postgresql.JSONB(astext_type=sa.Text()), nullable=True))
    op.add_column("oscillator_data",
                  sa.Column("pivots", postgresql.JSONB(astext_type=sa.Text()), nullable=True))

    op.create_table(
        "risk_halts",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("account_id", sa.String(36), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("reason", sa.String(200), nullable=False),
        sa.Column("equity", sa.Numeric(20, 9), nullable=False),
        sa.Column("reference_equity", sa.Numeric(20, 9), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"),
                  nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cleared_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )


def downgrade() -> None:
    op.drop_table("risk_halts")
    for column in ("pivots", "details", "trend_score", "composite_score", "atr", "close_price"):
        op.drop_column("oscillator_data", column)
    op.drop_constraint("uq_oscillator_symbol_time", "oscillator_data", type_="unique")

    # Старая схема хранит только часовые свечи. Дневные удаляются вместе с их анализом:
    # иначе их время открытия может совпасть с часовыми и нарушить уникальность.
    op.execute("DELETE FROM oscillator_data WHERE kline_id IN "
               "(SELECT id FROM kline_data WHERE interval <> '1h')")
    op.execute("DELETE FROM kline_data WHERE interval <> '1h'")
    op.drop_constraint("uq_kline_symbol_interval_time", "kline_data", type_="unique")
    op.create_unique_constraint("uq_kline_symbol_time", "kline_data", ["symbol", "open_time"])
    op.create_index("ix_kline_symbol_time", "kline_data", ["symbol", "open_time"], unique=False)
    op.drop_column("kline_data", "interval")
