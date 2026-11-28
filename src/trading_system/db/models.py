from __future__ import annotations
from datetime import datetime
from decimal import Decimal
from typing import Optional
from sqlalchemy import (
    BigInteger, Boolean, DateTime, ForeignKey, Index, Numeric, SmallInteger,
    String, UniqueConstraint, func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class KlineData(Base):
    __tablename__ = "kline_data"
    __table_args__ = (
        UniqueConstraint("symbol", "open_time", name="uq_kline_symbol_time"),
        Index("ix_kline_symbol_time", "symbol", "open_time"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(30), nullable=False)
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
    __tablename__ = "oscillator_data"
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
    kline: Mapped[KlineData] = relationship(back_populates="oscillators")


class OpenTrade(Base):
    __tablename__ = "open_trades"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(30), nullable=False)
    side: Mapped[str] = mapped_column(String(10), nullable=False)
    quantity_lots: Mapped[int] = mapped_column(BigInteger, nullable=False)
    entry_price: Mapped[Decimal] = mapped_column(Numeric(20, 9), nullable=False)
    stop_loss: Mapped[Optional[Decimal]] = mapped_column(Numeric(20, 9), nullable=True)
    take_profit: Mapped[Optional[Decimal]] = mapped_column(Numeric(20, 9), nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="OPEN")
    exchange_order_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    position_fraction_used: Mapped[Decimal] = mapped_column(Numeric(10, 6), nullable=False)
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
