"""Профиль стратегии: торговые параметры из таблицы strategy_profiles и правила сигнала.

Скор: composite [-1; 1] → целое от −10 до +10 (округление половины от нуля).
Сигнал считается из скора по порогам АКТИВНОГО профиля в момент использования, поэтому
изменение профиля действует со следующего запуска без пересчёта истории.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select

from .db.models import ProfileSymbolSetting, StrategyProfileRow
from .db.session import session_scope

SIGNAL_BUY = ("BUY", "STRONG BUY")
SIGNAL_SELL = ("SELL", "STRONG SELL")


class StrategyProfile(BaseModel):
    """Все проценты — в процентах: stop_loss_pct = 2 означает 2 %."""
    model_config = ConfigDict(from_attributes=True, frozen=True)

    id: Optional[int] = None
    name: str = "default"
    description: str = ""

    # сигналы
    buy_min_score: int = Field(default=3, ge=1, le=10)
    strong_buy_score: int = Field(default=5, ge=1, le=10)
    sell_max_score: int = Field(default=-3, ge=-10, le=-1)
    strong_sell_score: int = Field(default=-5, ge=-10, le=-1)
    buy_enabled: bool = True
    exit_on_sell_signal: bool = True
    require_trend: bool = True
    min_trend_score: float = Field(default=0.10, ge=0, le=1)
    min_families: int = Field(default=4, ge=1, le=5)
    max_signal_age_minutes: int = Field(default=90, gt=0, le=1440)

    # стоп-лосс и тейк-профит
    stop_mode: Literal["percent", "atr"] = "percent"
    stop_loss_pct: float = Field(default=2.0, gt=0, le=50)
    take_profit_pct: float = Field(default=4.0, gt=0, le=200)
    atr_multiplier: float = Field(default=1.5, gt=0, le=20)
    risk_reward_ratio: float = Field(default=2.0, gt=0, le=20)

    # риск и лимиты
    risk_per_trade_pct: float = Field(default=1.0, gt=0, le=2)
    max_position_pct: float = Field(default=10.0, gt=0, le=25)
    max_open_positions: int = Field(default=5, ge=1, le=20)
    max_entries_per_symbol_per_day: int = Field(default=1, ge=1, le=10)
    max_daily_drawdown_pct: float = Field(default=5.0, gt=0, lt=100)
    max_total_drawdown_pct: float = Field(default=20.0, gt=0, lt=100)

    @model_validator(mode="after")
    def _ordered(self) -> "StrategyProfile":
        if self.strong_buy_score < self.buy_min_score:
            raise ValueError("strong_buy_score должен быть >= buy_min_score")
        if self.strong_sell_score > self.sell_max_score:
            raise ValueError("strong_sell_score должен быть <= sell_max_score")
        return self


PROFILE_FIELDS = tuple(f for f in StrategyProfile.model_fields if f not in ("id",))
OVERRIDE_FIELDS = ("buy_min_score", "sell_max_score", "stop_loss_pct", "take_profit_pct")


@dataclass(frozen=True)
class RiskParams:
    """Доли (не проценты) для расчёта размера позиции и лимитов просадки."""
    risk_per_trade: float
    max_position_fraction: float
    min_position_fraction: float
    max_daily_drawdown_pct: float
    max_equity_drawdown_pct: float


def risk_params(profile: StrategyProfile, min_position_fraction: float) -> RiskParams:
    return RiskParams(
        risk_per_trade=profile.risk_per_trade_pct / 100,
        max_position_fraction=profile.max_position_pct / 100,
        min_position_fraction=min_position_fraction,
        max_daily_drawdown_pct=profile.max_daily_drawdown_pct / 100,
        max_equity_drawdown_pct=profile.max_total_drawdown_pct / 100,
    )


def score10(composite: Optional[float]) -> int:
    if composite is None:
        return 0
    value = int(Decimal(str(round(composite * 10, 6))).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    return max(-10, min(10, value))


def classify(composite: Optional[float], trend: Optional[float], families: int,
             profile: StrategyProfile) -> tuple[str, Optional[str]]:
    """(сигнал, код причины подавления: insufficient_families или against_trend)."""
    if composite is None or families < profile.min_families:
        return "NEUTRAL", "insufficient_families"
    score = score10(composite)
    if score >= profile.strong_buy_score:
        signal = "STRONG BUY"
    elif score >= profile.buy_min_score:
        signal = "BUY"
    elif score <= profile.strong_sell_score:
        signal = "STRONG SELL"
    elif score <= profile.sell_max_score:
        signal = "SELL"
    else:
        return "NEUTRAL", None
    if profile.require_trend:
        if signal in SIGNAL_BUY and (trend is None or trend < profile.min_trend_score):
            return "NEUTRAL", "against_trend"
        if signal in SIGNAL_SELL and (trend is None or trend > -profile.min_trend_score):
            return "NEUTRAL", "against_trend"
    return signal, None


def signal_of(row, profile: StrategyProfile) -> str:
    """Сигнал сохранённой строки анализа (OscillatorData) по порогам профиля."""
    composite = None if row.composite_score is None else float(row.composite_score)
    trend = None if row.trend_score is None else float(row.trend_score)
    families = int((row.details or {}).get("family_count", 0))
    return classify(composite, trend, families, profile)[0]


def stop_take(profile: StrategyProfile, price: Decimal,
              atr: Optional[Decimal]) -> Optional[tuple[Decimal, Decimal]]:
    """(стоп, тейк) для длинной позиции или None, если рассчитать нельзя."""
    if price <= 0:
        return None
    if profile.stop_mode == "percent":
        stop = price * (1 - Decimal(str(profile.stop_loss_pct)) / 100)
        take = price * (1 + Decimal(str(profile.take_profit_pct)) / 100)
    else:
        if atr is None or atr <= 0:
            return None
        stop = price - Decimal(str(profile.atr_multiplier)) * atr
        take = price + (price - stop) * Decimal(str(profile.risk_reward_ratio))
    if stop <= 0:
        return None
    quantum = Decimal("0.000000001")
    return stop.quantize(quantum), take.quantize(quantum)


@dataclass(frozen=True)
class ActiveStrategy:
    """Активный профиль и переопределения по инструментам."""
    base: StrategyProfile
    overrides: dict[str, dict]
    disabled: frozenset[str] = frozenset()

    def for_symbol(self, symbol: str) -> StrategyProfile:
        changes = self.overrides.get(symbol)
        if not changes:
            return self.base
        return StrategyProfile(**{**self.base.model_dump(), **changes})

    def entries_allowed(self, symbol: str) -> bool:
        return symbol not in self.disabled


class NoActiveProfile(RuntimeError):
    pass


async def load_strategy(name: Optional[str] = None) -> ActiveStrategy:
    """Профиль по имени или активный. Значения проверяются так же, как ограничения БД."""
    async with session_scope() as s:
        query = select(StrategyProfileRow)
        query = query.where(StrategyProfileRow.name == name) if name else query.where(
            StrategyProfileRow.is_active.is_(True))
        row = (await s.execute(query)).scalar_one_or_none()
        if row is None:
            raise NoActiveProfile(f"профиль «{name}» не найден" if name
                                  else "нет активного профиля в strategy_profiles (is_active = true)")
        base = StrategyProfile.model_validate(row)
        items = (await s.execute(select(ProfileSymbolSetting)
                                 .where(ProfileSymbolSetting.profile_id == row.id))).scalars().all()
    overrides: dict[str, dict] = {}
    disabled = set()
    for item in items:
        if not item.enabled:
            disabled.add(item.symbol)
        changes = {f: getattr(item, f) for f in OVERRIDE_FIELDS if getattr(item, f) is not None}
        if changes:
            changes = {k: (float(v) if isinstance(v, Decimal) else v) for k, v in changes.items()}
            if "buy_min_score" in changes:
                changes["strong_buy_score"] = max(base.strong_buy_score, changes["buy_min_score"])
            if "sell_max_score" in changes:
                changes["strong_sell_score"] = min(base.strong_sell_score, changes["sell_max_score"])
            overrides[item.symbol] = changes
    strategy = ActiveStrategy(base, overrides, frozenset(disabled))
    for symbol in overrides:
        strategy.for_symbol(symbol)  # ошибочное переопределение выявляется сразу
    return strategy
