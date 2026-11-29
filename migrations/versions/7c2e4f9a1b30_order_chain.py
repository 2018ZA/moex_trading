"""order chain: идентификаторы инструмента и ордеров, статусы сделки

Revision ID: 7c2e4f9a1b30
Revises: 1a25309519c7
"""
from alembic import op
import sqlalchemy as sa


revision = "7c2e4f9a1b30"
down_revision = "1a25309519c7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("open_trades", "status", existing_type=sa.String(20),
                    type_=sa.String(32), existing_nullable=False)
    op.alter_column("open_trades", "exchange_order_id", existing_type=sa.String(36),
                    type_=sa.String(64), existing_nullable=True)
    op.add_column("open_trades", sa.Column("instrument_uid", sa.String(36), nullable=True))
    op.add_column("open_trades", sa.Column("lot_size", sa.Integer(), nullable=True))
    op.add_column("open_trades", sa.Column("client_order_id", sa.String(36), nullable=True))
    op.add_column("open_trades", sa.Column("close_client_order_id", sa.String(36), nullable=True))
    op.add_column("open_trades", sa.Column("close_exchange_order_id", sa.String(64), nullable=True))
    op.add_column("open_trades",
                  sa.Column("close_requested_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("open_trades",
                  sa.Column("close_attempt", sa.Integer(), server_default="0", nullable=False))
    op.add_column("open_trades",
                  sa.Column("closed_lots", sa.BigInteger(), server_default="0", nullable=False))
    # Старый статус не имеет аналога: такие строки требуют ручной сверки.
    op.execute("UPDATE open_trades SET status = 'RECONCILIATION_NEEDED' "
               "WHERE status = 'PARTIALLY_FILLED'")
    op.create_unique_constraint("uq_open_trades_client_order_id", "open_trades",
                                ["client_order_id"])
    op.create_index("uq_open_trades_active_symbol", "open_trades", ["symbol"], unique=True,
                    postgresql_where=sa.text("status NOT IN ('CLOSED', 'REJECTED')"))


def downgrade() -> None:
    # Упадёт, если в данных есть значения длиннее старых колонок: молча их не обрезаем.
    op.drop_index("uq_open_trades_active_symbol", table_name="open_trades")
    op.drop_constraint("uq_open_trades_client_order_id", "open_trades", type_="unique")
    for column in ("closed_lots", "close_attempt", "close_requested_at", "close_exchange_order_id",
                   "close_client_order_id", "client_order_id", "lot_size", "instrument_uid"):
        op.drop_column("open_trades", column)
    op.alter_column("open_trades", "exchange_order_id", existing_type=sa.String(64),
                    type_=sa.String(36), existing_nullable=True)
    op.alter_column("open_trades", "status", existing_type=sa.String(32),
                    type_=sa.String(20), existing_nullable=False)
