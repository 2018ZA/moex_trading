"""trade outcome: цена и причина выхода, время открытия/закрытия, комиссия

Revision ID: b3f6a1d9e2c4
Revises: 9d41b7e2c5a8
"""
from alembic import op
import sqlalchemy as sa


revision = "b3f6a1d9e2c4"
down_revision = "9d41b7e2c5a8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("open_trades", sa.Column("opened_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("open_trades", sa.Column("exit_price", sa.Numeric(20, 9), nullable=True))
    op.add_column("open_trades", sa.Column("exit_reason", sa.String(16), nullable=True))
    op.add_column("open_trades", sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("open_trades", sa.Column("commission", sa.Numeric(20, 9),
                                           server_default="0", nullable=False))
    # Уже закрытые сделки: время закрытия неизвестно точно, лучшая оценка — последнее изменение.
    op.execute("UPDATE open_trades SET closed_at = updated_at WHERE status = 'CLOSED'")
    op.execute("UPDATE open_trades SET opened_at = created_at "
               "WHERE status IN ('OPEN', 'PENDING_CLOSE', 'CLOSED', 'RECONCILIATION_NEEDED')")


def downgrade() -> None:
    for column in ("commission", "closed_at", "exit_reason", "exit_price", "opened_at"):
        op.drop_column("open_trades", column)
