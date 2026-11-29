"""профили стратегии, бэктест, очистка свечей всех сессий

Revision ID: c4e8b2a7f915
Revises: b3f6a1d9e2c4

ВНИМАНИЕ: удаляет kline_data и oscillator_data. Прежние свечи включали выходные и дилерские
торги, утреннюю и вечернюю сессии, а дневные свечи строились по всему дню. Данные
перезагружаются из API первым запуском конвейера (или moexctl history load). Таблицы сделок,
капитала и блокировок не меняются. deploy/install.sh делает резервную копию перед миграцией.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from trading_system.db.models import PROFILE_CHECKS

revision = "c4e8b2a7f915"
down_revision = "b3f6a1d9e2c4"
branch_labels = None
depends_on = None


def _num(p, s=2):
    return sa.Numeric(p, s)


def _col(name, type_, default):
    return sa.Column(name, type_, nullable=False, server_default=sa.text(default))


def _timestamps():
    return sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(),
                     nullable=False)


SEED = [
    # name, is_active, описание, изменения относительно значений по умолчанию
    ("default", True, "Стоп 2 %, тейк 4 %; покупка при скоре от +3, выход при скоре до −3", {}),
    ("atr", False, "Стоп 1.5×ATR, тейк 2×стоп (прежняя логика)", {"stop_mode": "atr"}),
    ("conservative", False, "Покупка только от +5, риск 0.5 %, стоп 1.5 %, тейк 3 %",
     {"buy_min_score": 5, "strong_buy_score": 7, "stop_loss_pct": 1.5, "take_profit_pct": 3.0,
      "risk_per_trade_pct": 0.5, "max_open_positions": 3}),
]


def upgrade() -> None:
    op.create_table(
        "strategy_profiles",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("name", sa.String(50), nullable=False),
        sa.Column("description", sa.String(300), server_default="", nullable=False),
        _col("is_active", sa.Boolean(), "false"),
        _col("buy_min_score", sa.SmallInteger(), "3"),
        _col("strong_buy_score", sa.SmallInteger(), "5"),
        _col("sell_max_score", sa.SmallInteger(), "-3"),
        _col("strong_sell_score", sa.SmallInteger(), "-5"),
        _col("buy_enabled", sa.Boolean(), "true"),
        _col("exit_on_sell_signal", sa.Boolean(), "true"),
        _col("require_trend", sa.Boolean(), "true"),
        _col("min_trend_score", _num(4), "0.10"),
        _col("min_families", sa.SmallInteger(), "4"),
        _col("max_signal_age_minutes", sa.Integer(), "90"),
        _col("stop_mode", sa.String(8), "'percent'"),
        _col("stop_loss_pct", _num(6, 3), "2.0"),
        _col("take_profit_pct", _num(6, 3), "4.0"),
        _col("atr_multiplier", _num(5), "1.5"),
        _col("risk_reward_ratio", _num(5), "2.0"),
        _col("risk_per_trade_pct", _num(5), "1.0"),
        _col("max_position_pct", _num(5), "10.0"),
        _col("max_open_positions", sa.SmallInteger(), "5"),
        _col("max_entries_per_symbol_per_day", sa.SmallInteger(), "1"),
        _col("max_daily_drawdown_pct", _num(5), "5.0"),
        _col("max_total_drawdown_pct", _num(5), "20.0"),
        _timestamps(),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(),
                  nullable=False),
        sa.UniqueConstraint("name", name="uq_strategy_profiles_name"),
        *(sa.CheckConstraint(sql, name=f"ck_profile_{key}") for key, sql in PROFILE_CHECKS.items()),
    )
    op.create_index("uq_strategy_profiles_active", "strategy_profiles", ["is_active"], unique=True,
                    postgresql_where=sa.text("is_active"))
    # updated_at обновляется и при правке из DBeaver
    op.execute("""
        CREATE FUNCTION set_updated_at() RETURNS trigger AS $$
        BEGIN NEW.updated_at = now(); RETURN NEW; END $$ LANGUAGE plpgsql""")
    op.execute("CREATE TRIGGER trg_strategy_profiles_updated BEFORE UPDATE ON strategy_profiles "
               "FOR EACH ROW EXECUTE FUNCTION set_updated_at()")
    table = sa.table("strategy_profiles", sa.column("name"), sa.column("is_active"),
                     sa.column("description"))
    for name, active, description, changes in SEED:
        op.execute(table.insert().values(name=name, is_active=active, description=description))
        if changes:
            sets = ", ".join(f"{k} = :{k}" for k in changes)
            op.execute(sa.text(f"UPDATE strategy_profiles SET {sets} WHERE name = :profile")
                       .bindparams(profile=name, **changes))

    op.create_table(
        "profile_symbol_settings",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("profile_id", sa.Integer(),
                  sa.ForeignKey("strategy_profiles.id", ondelete="CASCADE"), nullable=False),
        sa.Column("symbol", sa.String(30), nullable=False),
        _col("enabled", sa.Boolean(), "true"),
        sa.Column("buy_min_score", sa.SmallInteger(), nullable=True),
        sa.Column("sell_max_score", sa.SmallInteger(), nullable=True),
        sa.Column("stop_loss_pct", _num(6, 3), nullable=True),
        sa.Column("take_profit_pct", _num(6, 3), nullable=True),
        sa.UniqueConstraint("profile_id", "symbol", name="uq_profile_symbol"),
        sa.CheckConstraint("buy_min_score IS NULL OR buy_min_score BETWEEN 1 AND 10",
                           name="ck_override_buy"),
        sa.CheckConstraint("sell_max_score IS NULL OR sell_max_score BETWEEN -10 AND -1",
                           name="ck_override_sell"),
        sa.CheckConstraint("stop_loss_pct IS NULL OR (stop_loss_pct > 0 AND stop_loss_pct <= 50)",
                           name="ck_override_sl"),
        sa.CheckConstraint(
            "take_profit_pct IS NULL OR (take_profit_pct > 0 AND take_profit_pct <= 200)",
            name="ck_override_tp"),
    )

    op.add_column("open_trades", sa.Column("profile_id", sa.Integer(), nullable=True))
    op.add_column("open_trades", sa.Column("profile_snapshot", postgresql.JSONB(), nullable=True))
    op.create_foreign_key("fk_open_trades_profile", "open_trades", "strategy_profiles",
                          ["profile_id"], ["id"], ondelete="SET NULL")

    op.create_table(
        "backtest_runs",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        _timestamps(),
        sa.Column("profile_name", sa.String(50), nullable=False),
        sa.Column("date_from", sa.DateTime(timezone=True), nullable=False),
        sa.Column("date_to", sa.DateTime(timezone=True), nullable=False),
        sa.Column("params", postgresql.JSONB(), nullable=False),
        sa.Column("metrics", postgresql.JSONB(), nullable=False),
    )
    op.create_table(
        "backtest_trades",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("run_id", sa.Integer(),
                  sa.ForeignKey("backtest_runs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("symbol", sa.String(30), nullable=False),
        sa.Column("signal_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("score", sa.SmallInteger(), nullable=False),
        sa.Column("entry_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("entry_price", _num(20, 9), nullable=False),
        sa.Column("stop_loss", _num(20, 9), nullable=False),
        sa.Column("take_profit", _num(20, 9), nullable=False),
        sa.Column("exit_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("exit_price", _num(20, 9), nullable=False),
        sa.Column("exit_reason", sa.String(16), nullable=False),
        sa.Column("lots", sa.BigInteger(), nullable=False),
        sa.Column("lot_size", sa.Integer(), nullable=False),
        sa.Column("pnl", _num(20), nullable=False),
        sa.Column("commission", _num(20), nullable=False),
        sa.Column("r_multiple", _num(10, 3), nullable=True),
    )
    op.create_index("ix_backtest_trades_run", "backtest_trades", ["run_id"])

    # Свечи всех сессий и построенный по ним анализ удаляются (см. описание миграции).
    op.execute("DELETE FROM oscillator_data")
    op.execute("DELETE FROM kline_data")


def downgrade() -> None:
    op.drop_table("backtest_trades")
    op.drop_table("backtest_runs")
    op.drop_constraint("fk_open_trades_profile", "open_trades", type_="foreignkey")
    op.drop_column("open_trades", "profile_snapshot")
    op.drop_column("open_trades", "profile_id")
    op.drop_table("profile_symbol_settings")
    op.drop_table("strategy_profiles")
    op.execute("DROP FUNCTION set_updated_at()")
