"""Гибридная конфигурация: YAML (бизнес) + .env (секреты)."""
from __future__ import annotations
from datetime import date, time
from typing import Literal
import yaml
from pydantic import BaseModel, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class EnvironmentConfig(BaseModel):
    mode: Literal["sandbox", "production"] = "sandbox"
    endpoints: dict[str, dict[str, str]]


class InstrumentConfig(BaseModel):
    symbol: str
    lot_size: int = Field(gt=0)


# Ограничения GetCandles по контракту API: максимальный период часового запроса и число свечей.
HOUR_MAX_DAYS = 90
CANDLE_LIMIT_PER_REQUEST = 2400


class RetryConfig(BaseModel):
    max_attempts: int = Field(default=3, ge=1)
    backoff_seconds: float = Field(default=2.0, ge=0)
    backoff_multiplier: float = Field(default=2.0, ge=1)


class DataServiceConfig(BaseModel):
    """Из API грузятся только часовые биржевые свечи; в БД остаются бары основной сессии
    будних дней, дневные бары (interval='1d') собираются из них."""
    candle_source: Literal["CANDLE_SOURCE_EXCHANGE"] = "CANDLE_SOURCE_EXCHANGE"
    history_days: int = Field(default=1890, gt=0)
    chunk_days: int = Field(default=HOUR_MAX_DAYS, gt=0, le=HOUR_MAX_DAYS)
    # Пауза между запросами свечей: лимит песочницы 200 запросов в минуту.
    request_pause_seconds: float = Field(default=0.4, ge=0)
    integrity_lookback_days: int = Field(default=7, gt=0)
    retry: RetryConfig = RetryConfig()


class SessionRule(BaseModel):
    """Расписание основной сессии, действующее с даты valid_from (время МСК)."""
    valid_from: date
    # Окно, в котором отправляются ордера (вход, SL/TP, выход по сигналу).
    open: time
    close: time
    # Часовые бары с часом открытия first_bar_hour..last_bar_hour относятся к основной сессии.
    first_bar_hour: int = Field(ge=0, le=23)
    last_bar_hour: int = Field(ge=0, le=23)

    @model_validator(mode="after")
    def _ordered(self) -> "SessionRule":
        if not (self.open < self.close and self.first_bar_hour <= self.last_bar_hour):
            raise ValueError("Сессия: open < close и first_bar_hour <= last_bar_hour")
        return self


class MarketConfig(BaseModel):
    # Площадка для trading_schedules (выходные и праздничные дни биржи).
    schedule_exchange: str = "MOEX_MRNG_EVNG_E_WKND_DLR"
    sessions: list[SessionRule] = Field(min_length=1)

    @model_validator(mode="after")
    def _sorted(self) -> "MarketConfig":
        starts = [r.valid_from for r in self.sessions]
        if starts != sorted(set(starts)):
            raise ValueError("market.sessions: valid_from по возрастанию и без повторов")
        return self


class BacktestConfig(BaseModel):
    initial_capital: float = Field(default=1_000_000, gt=0)
    commission_pct: float = Field(default=0.05, ge=0, lt=5)  # % за сторону (песочница — 0.05)
    slippage_pct: float = Field(default=0.05, ge=0, lt=5)    # % к цене рыночной заявки


class PivotHorizonConfig(BaseModel):
    name: str
    bars: int | None = Field(default=None, gt=0)
    days: int | None = Field(default=None, gt=0)
    weight: float = Field(default=1.0, ge=0)

    @model_validator(mode="after")
    def _one_unit(self) -> "PivotHorizonConfig":
        if (self.bars is None) == (self.days is None):
            raise ValueError(f"{self.name}: укажите ровно одно из bars или days")
        return self


class PivotConfig(BaseModel):
    vote_method: Literal["classic", "fibonacci", "camarilla", "woodie", "demark"] = "classic"
    daily_max_staleness_days: int = Field(default=5, gt=0)
    horizons: list[PivotHorizonConfig]


class AnalysisConfig(BaseModel):
    bars_required: int = Field(default=600, gt=0)
    bars_minimum: int = Field(default=260, gt=0)
    daily_bars_required: int = Field(default=400, gt=0)
    family_weights: dict[Literal["trend", "momentum", "oscillators", "volume", "pivots"], float]
    indicators: dict[str, dict] = {}
    pivots: PivotConfig

    @model_validator(mode="after")
    def _check(self) -> "AnalysisConfig":
        from .services.analysis.catalog import resolve

        if self.bars_minimum > self.bars_required:
            raise ValueError("bars_minimum больше bars_required")
        if any(w < 0 for w in self.family_weights.values()) or not any(
                self.family_weights.values()):
            raise ValueError("Веса семейств должны быть неотрицательны и не все нулевые")
        resolve(self.indicators)  # проверка имён и параметров
        return self


class RiskConfig(BaseModel):
    """Технические параметры риска. Торговые (SL/TP, риск, лимиты, пороги сигналов) — в таблице
    strategy_profiles."""
    min_position_fraction: float = 0.001
    # Больше одной сделки на символ сверка с позицией брокера не поддерживает.
    max_positions_per_symbol: int = Field(default=1, ge=1, le=1)
    # Запас денег на комиссию и проскальзывание рыночного ордера.
    cash_buffer_pct: float = Field(default=0.005, ge=0, lt=0.1)


class TradingConfig(BaseModel):
    # Цепочка ордеров рассчитана на рыночные заявки: лимитная может не исполниться без снятия.
    order_type: Literal["ORDER_TYPE_MARKET"] = "ORDER_TYPE_MARKET"
    time_in_force: Literal["TIME_IN_FORCE_DAY"] = "TIME_IN_FORCE_DAY"
    confirm_margin_trade: bool = False
    slippage_threshold_pct: float = 0.005
    order_state_poll_interval_sec: float = 2.0
    order_state_timeout_sec: float = 30.0
    idempotency_key_prefix: str = "tsys"


class AppConfig(BaseModel):
    environment: EnvironmentConfig
    instruments: list[InstrumentConfig]
    schedule: dict[str, str]
    market: MarketConfig
    data_service: DataServiceConfig
    backtest: BacktestConfig = BacktestConfig()
    analysis: AnalysisConfig
    risk: RiskConfig
    trading: TradingConfig
    trade_service: dict
    logging: dict
    features: dict


class Secrets(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    # Обязательны только секреты активного режима (environment.mode):
    # для песочницы prod-токен не нужен, и наоборот. Проверка — в tinkoff_client.
    tinkoff_prod_token: SecretStr | None = None
    tinkoff_sandbox_token: SecretStr | None = None
    tinkoff_prod_account_id: str = ""
    tinkoff_sandbox_account_id: str = ""
    db_host: str = "127.0.0.1"
    db_port: int = 5432
    db_name: str = "trading_system_moex"
    db_user: str = "trading_app"
    db_password: SecretStr

    @property
    def database_url(self) -> str:
        pwd = self.db_password.get_secret_value()
        return f"postgresql+asyncpg://{self.db_user}:{pwd}@{self.db_host}:{self.db_port}/{self.db_name}"


class RootSettings(BaseModel):
    app: AppConfig
    secrets: Secrets

    @classmethod
    def load(cls, yaml_path: str = "config/base.yaml") -> "RootSettings":
        with open(yaml_path, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        return cls(app=AppConfig(**data), secrets=Secrets())


_settings: RootSettings | None = None


def get_settings(yaml_path: str = "config/base.yaml") -> RootSettings:
    global _settings
    if _settings is None:
        _settings = RootSettings.load(yaml_path)
    return _settings
