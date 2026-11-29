from __future__ import annotations
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Optional
from sqlalchemy import (
    BigInteger, Boolean, DateTime, ForeignKey, Index, Integer, Numeric, SmallInteger,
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
    exit_reason: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)  # SL / TP
    closed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    commission: Mapped[Decimal] = mapped_column(Numeric(20, 9), nullable=False, default=0,
                                                server_default="0")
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
