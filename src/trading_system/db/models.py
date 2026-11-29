from __future__ import annotations
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Optional
from sqlalchemy import (
    BigInteger, Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, Numeric, SmallInteger,
    String, UniqueConstraint, func, text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class KlineData(Base):
    __tablename__ = "kline_data"
    __table_args__ = (
        UniqueConstraint("symbol", "interval", "open_time", name="uq_kline_symbol_interval_time"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(30), nullable=False)
    # "1h" или "1d". Объём — в лотах, как его отдаёт API.
    interval: Mapped[str] = mapped_column(String(8), nullable=False, server_default="1h")
    open_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    close_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    open_price: Mapped[Decimal] = mapped_column(Numeric(20, 9), nullable=False)
    high_price: Mapped[Decimal] = mapped_column(Numeric(20, 9), nullable=False)
    low_price: Mapped[Decimal] = mapped_column(Numeric(20, 9), nullable=False)
    close_price: Mapped[Decimal] = mapped_column(Numeric(20, 9), nullable=False)
    volume: Mapped[int] = mapped_column(BigInteger, nullable=False)
    is_complete: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    oscillators: Mapped[list["OscillatorData"]] = relationship(back_populates="kline")


class OscillatorData(Base):
    """Результат анализа закрытого часового бара. Один бар — одна строка (повтор обновляет её).

    Колонки rsi … bb_signal сохранены для совместимости; полный набор индикаторов, баллы
    семейств и пивоты по горизонтам — в details и pivots.
    """
    __tablename__ = "oscillator_data"
    __table_args__ = (
        UniqueConstraint("symbol", "timestamp", name="uq_oscillator_symbol_time"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    kline_id: Mapped[int] = mapped_column(ForeignKey("kline_data.id"), nullable=False)
    symbol: Mapped[str] = mapped_column(String(30), nullable=False)
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    rsi: Mapped[Decimal] = mapped_column(Numeric(10, 4), nullable=False)
    rsi_signal: Mapped[str] = mapped_column(String(20), nullable=False)
    macd_line: Mapped[Decimal] = mapped_column(Numeric(20, 9), nullable=False)
    macd_signal: Mapped[str] = mapped_column(String(20), nullable=False)
    stoch_k: Mapped[Decimal] = mapped_column(Numeric(10, 4), nullable=False)
    stoch_signal: Mapped[str] = mapped_column(String(20), nullable=False)
    cci: Mapped[Decimal] = mapped_column(Numeric(10, 4), nullable=False)
    cci_signal: Mapped[str] = mapped_column(String(20), nullable=False)
    williams_r: Mapped[Decimal] = mapped_column(Numeric(10, 4), nullable=False)
    wr_signal: Mapped[str] = mapped_column(String(20), nullable=False)
    mfi: Mapped[Decimal] = mapped_column(Numeric(10, 4), nullable=False)
    mfi_signal: Mapped[str] = mapped_column(String(20), nullable=False)
    uo: Mapped[Decimal] = mapped_column(Numeric(10, 4), nullable=False)
    uo_signal: Mapped[str] = mapped_column(String(20), nullable=False)
    bb_position: Mapped[str] = mapped_column(String(20), nullable=False)
    bb_signal: Mapped[str] = mapped_column(String(20), nullable=False)
    # скор −10…+10 (composite_score × 10)
    overall_score: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    overall_signal: Mapped[str] = mapped_column(String(20), nullable=False)
    close_price: Mapped[Optional[Decimal]] = mapped_column(Numeric(20, 9), nullable=True)
    atr: Mapped[Optional[Decimal]] = mapped_column(Numeric(20, 9), nullable=True)
    composite_score: Mapped[Optional[Decimal]] = mapped_column(Numeric(8, 4), nullable=True)
    trend_score: Mapped[Optional[Decimal]] = mapped_column(Numeric(8, 4), nullable=True)
    details: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    pivots: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    kline: Mapped[KlineData] = relationship(back_populates="oscillators")


class TradeStatus(StrEnum):
    PENDING_OPEN = "PENDING_OPEN"  # намерение сохранено, итог ордера на вход неизвестен
    OPEN = "OPEN"
    PENDING_CLOSE = "PENDING_CLOSE"  # закрывающий ордер ещё не получил финальный статус
    CLOSED = "CLOSED"
    REJECTED = "REJECTED"  # вход не исполнен ни на один лот
    RECONCILIATION_NEEDED = "RECONCILIATION_NEEDED"


FINAL_STATUSES = (TradeStatus.CLOSED, TradeStatus.REJECTED)
STATUS_LENGTH = 32


class OpenTrade(Base):
    __tablename__ = "open_trades"
    __table_args__ = (
        UniqueConstraint("client_order_id", name="uq_open_trades_client_order_id"),
        # Не более одной незавершённой сделки на инструмент: иначе сверка с позицией невозможна.
        Index(
            "uq_open_trades_active_symbol", "symbol", unique=True,
            postgresql_where=text("status NOT IN ('CLOSED', 'REJECTED')"),
        ),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(30), nullable=False)
    side: Mapped[str] = mapped_column(String(10), nullable=False)
    quantity_lots: Mapped[int] = mapped_column(BigInteger, nullable=False)
    entry_price: Mapped[Decimal] = mapped_column(Numeric(20, 9), nullable=False)
    stop_loss: Mapped[Optional[Decimal]] = mapped_column(Numeric(20, 9), nullable=True)
    take_profit: Mapped[Optional[Decimal]] = mapped_column(Numeric(20, 9), nullable=True)
    status: Mapped[str] = mapped_column(String(STATUS_LENGTH), nullable=False, default="OPEN")
    instrument_uid: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    lot_size: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # client_*: наш ключ идемпотентности (UUID); exchange_*: идентификатор, выданный биржей.
    client_order_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    exchange_order_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    close_client_order_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    close_exchange_order_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    close_requested_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    close_attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    closed_lots: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    position_fraction_used: Mapped[Decimal] = mapped_column(Numeric(10, 6), nullable=False)
    # Итог сделки для статистики. exit_price — средняя цена за 1 бумагу по всем закрывающим
    # ордерам (взвешенная по лотам); commission — сумма executed_commission входа и выхода, RUB.
    opened_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    exit_price: Mapped[Optional[Decimal]] = mapped_column(Numeric(20, 9), nullable=True)
    exit_reason: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)  # SL / TP / SIGNAL
    closed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    commission: Mapped[Decimal] = mapped_column(Numeric(20, 9), nullable=False, default=0,
                                                server_default="0")
    # Профиль и его параметры на момент открытия: изменение профиля не переписывает историю.
    profile_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("strategy_profiles.id", ondelete="SET NULL"), nullable=True)
    profile_snapshot: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class AccountEquityHistory(Base):
    __tablename__ = "account_equity_history"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    account_id: Mapped[str] = mapped_column(String(36), nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    equity: Mapped[Decimal] = mapped_column(Numeric(20, 9), nullable=False)
    peak_equity: Mapped[Decimal] = mapped_column(Numeric(20, 9), nullable=False)
    source: Mapped[str] = mapped_column(String(10), nullable=False)


class RiskHalt(Base):
    """Запрет новых входов после превышения лимита просадки.

    DAILY снимается сам в expires_at (полночь по Москве). TOTAL снимается только вручную:
    UPDATE risk_halts SET cleared_at = now() WHERE id = ...
    """
    __tablename__ = "risk_halts"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    account_id: Mapped[str] = mapped_column(String(36), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    reason: Mapped[str] = mapped_column(String(200), nullable=False)
    equity: Mapped[Decimal] = mapped_column(Numeric(20, 9), nullable=False)
    reference_equity: Mapped[Decimal] = mapped_column(Numeric(20, 9), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    cleared_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


# Ограничения повторяют проверки strategy.StrategyProfile: ошибочная правка в DBeaver не сохранится.
PROFILE_CHECKS = {
    "buy_scores": "buy_min_score BETWEEN 1 AND 10 AND strong_buy_score BETWEEN buy_min_score AND 10",
    "sell_scores": "sell_max_score BETWEEN -10 AND -1 AND strong_sell_score BETWEEN -10 AND sell_max_score",
    "trend": "min_trend_score BETWEEN 0 AND 1",
    "families": "min_families BETWEEN 1 AND 5",
    "signal_age": "max_signal_age_minutes BETWEEN 1 AND 1440",
    "stop_mode": "stop_mode IN ('percent', 'atr')",
    "stop_take_pct": "stop_loss_pct > 0 AND stop_loss_pct <= 50 AND take_profit_pct > 0 AND take_profit_pct <= 200",
    "stop_take_atr": "atr_multiplier > 0 AND atr_multiplier <= 20 AND risk_reward_ratio > 0 AND risk_reward_ratio <= 20",
    "risk": "risk_per_trade_pct > 0 AND risk_per_trade_pct <= 2 AND max_position_pct > 0 AND max_position_pct <= 25",
    "limits": "max_open_positions BETWEEN 1 AND 20 AND max_entries_per_symbol_per_day BETWEEN 1 AND 10",
    "drawdown": "max_daily_drawdown_pct > 0 AND max_daily_drawdown_pct < 100 AND max_total_drawdown_pct > 0 AND max_total_drawdown_pct < 100",
}


class StrategyProfileRow(Base):
    """Торговые параметры. Один профиль активен; значения читаются при каждом запуске задач."""
    __tablename__ = "strategy_profiles"
    __table_args__ = (
        UniqueConstraint("name", name="uq_strategy_profiles_name"),
        Index("uq_strategy_profiles_active", "is_active", unique=True,
              postgresql_where=text("is_active")),
        *(CheckConstraint(sql, name=f"ck_profile_{key}") for key, sql in PROFILE_CHECKS.items()),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(50), nullable=False)
    description: Mapped[str] = mapped_column(String(300), nullable=False, default="", server_default="")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    buy_min_score: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=3, server_default=text("3"))
    strong_buy_score: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=5, server_default=text("5"))
    sell_max_score: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=-3, server_default=text("-3"))
    strong_sell_score: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=-5, server_default=text("-5"))
    buy_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    exit_on_sell_signal: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    require_trend: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    min_trend_score: Mapped[float] = mapped_column(Numeric(4, 2, asdecimal=False), nullable=False, default=0.10, server_default=text("0.10"))
    min_families: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=4, server_default=text("4"))
    max_signal_age_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=90, server_default=text("90"))
    stop_mode: Mapped[str] = mapped_column(String(8), nullable=False, default="percent", server_default=text("'percent'"))
    stop_loss_pct: Mapped[float] = mapped_column(Numeric(6, 3, asdecimal=False), nullable=False, default=2.0, server_default=text("2.0"))
    take_profit_pct: Mapped[float] = mapped_column(Numeric(6, 3, asdecimal=False), nullable=False, default=4.0, server_default=text("4.0"))
    atr_multiplier: Mapped[float] = mapped_column(Numeric(5, 2, asdecimal=False), nullable=False, default=1.5, server_default=text("1.5"))
    risk_reward_ratio: Mapped[float] = mapped_column(Numeric(5, 2, asdecimal=False), nullable=False, default=2.0, server_default=text("2.0"))
    risk_per_trade_pct: Mapped[float] = mapped_column(Numeric(5, 2, asdecimal=False), nullable=False, default=1.0, server_default=text("1.0"))
    max_position_pct: Mapped[float] = mapped_column(Numeric(5, 2, asdecimal=False), nullable=False, default=10.0, server_default=text("10.0"))
    max_open_positions: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=5, server_default=text("5"))
    max_entries_per_symbol_per_day: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=1, server_default=text("1"))
    max_daily_drawdown_pct: Mapped[float] = mapped_column(Numeric(5, 2, asdecimal=False), nullable=False, default=5.0, server_default=text("5.0"))
    max_total_drawdown_pct: Mapped[float] = mapped_column(Numeric(5, 2, asdecimal=False), nullable=False, default=20.0, server_default=text("20.0"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class ProfileSymbolSetting(Base):
    """Переопределения профиля для инструмента. NULL — значение из профиля."""
    __tablename__ = "profile_symbol_settings"
    __table_args__ = (
        UniqueConstraint("profile_id", "symbol", name="uq_profile_symbol"),
        CheckConstraint("buy_min_score IS NULL OR buy_min_score BETWEEN 1 AND 10", name="ck_override_buy"),
        CheckConstraint("sell_max_score IS NULL OR sell_max_score BETWEEN -10 AND -1", name="ck_override_sell"),
        CheckConstraint("stop_loss_pct IS NULL OR (stop_loss_pct > 0 AND stop_loss_pct <= 50)", name="ck_override_sl"),
        CheckConstraint("take_profit_pct IS NULL OR (take_profit_pct > 0 AND take_profit_pct <= 200)", name="ck_override_tp"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    profile_id: Mapped[int] = mapped_column(ForeignKey("strategy_profiles.id", ondelete="CASCADE"), nullable=False)
    symbol: Mapped[str] = mapped_column(String(30), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    buy_min_score: Mapped[Optional[int]] = mapped_column(SmallInteger, nullable=True)
    sell_max_score: Mapped[Optional[int]] = mapped_column(SmallInteger, nullable=True)
    stop_loss_pct: Mapped[Optional[float]] = mapped_column(Numeric(6, 3, asdecimal=False), nullable=True)
    take_profit_pct: Mapped[Optional[float]] = mapped_column(Numeric(6, 3, asdecimal=False), nullable=True)


class BacktestRun(Base):
    """Результат прогона стратегии по истории. Не связан с open_trades: реальных сделок нет."""
    __tablename__ = "backtest_runs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    profile_name: Mapped[str] = mapped_column(String(50), nullable=False)
    date_from: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    date_to: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    params: Mapped[dict] = mapped_column(JSONB, nullable=False)
    metrics: Mapped[dict] = mapped_column(JSONB, nullable=False)


class BacktestTrade(Base):
    __tablename__ = "backtest_trades"
    __table_args__ = (Index("ix_backtest_trades_run", "run_id"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("backtest_runs.id", ondelete="CASCADE"), nullable=False)
    symbol: Mapped[str] = mapped_column(String(30), nullable=False)
    signal_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    score: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    entry_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    entry_price: Mapped[Decimal] = mapped_column(Numeric(20, 9), nullable=False)
    stop_loss: Mapped[Decimal] = mapped_column(Numeric(20, 9), nullable=False)
    take_profit: Mapped[Decimal] = mapped_column(Numeric(20, 9), nullable=False)
    exit_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    exit_price: Mapped[Decimal] = mapped_column(Numeric(20, 9), nullable=False)
    exit_reason: Mapped[str] = mapped_column(String(16), nullable=False)
    lots: Mapped[int] = mapped_column(BigInteger, nullable=False)
    lot_size: Mapped[int] = mapped_column(Integer, nullable=False)
    pnl: Mapped[Decimal] = mapped_column(Numeric(20, 2), nullable=False)  # нетто, RUB
    commission: Mapped[Decimal] = mapped_column(Numeric(20, 2), nullable=False)
    r_multiple: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 3), nullable=True)
