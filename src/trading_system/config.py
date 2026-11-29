"""Гибридная конфигурация: YAML (бизнес) + .env (секреты)."""
from __future__ import annotations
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


# Ограничения GetCandles по контракту API: максимальный период запроса и число свечей.
CANDLE_API_LIMITS = {
    "CANDLE_INTERVAL_HOUR": {"max_days": 90, "bars_per_day": 24},
    "CANDLE_INTERVAL_DAY": {"max_days": 6 * 365, "bars_per_day": 1},
}
CANDLE_LIMIT_PER_REQUEST = 2400


class CandleSeriesConfig(BaseModel):
    candle_interval: Literal["CANDLE_INTERVAL_HOUR", "CANDLE_INTERVAL_DAY"]
    history_days: int = Field(gt=0)
    chunk_days: int = Field(gt=0)

    @model_validator(mode="after")
    def _within_api_limits(self) -> "CandleSeriesConfig":
        limit = CANDLE_API_LIMITS[self.candle_interval]
        if self.chunk_days > limit["max_days"]:
            raise ValueError(f"chunk_days > {limit['max_days']} для {self.candle_interval}")
        if self.chunk_days * limit["bars_per_day"] > CANDLE_LIMIT_PER_REQUEST:
            raise ValueError("chunk_days даёт больше 2400 свечей в одном запросе")
        return self


class RetryConfig(BaseModel):
    max_attempts: int = Field(default=3, ge=1)
    backoff_seconds: float = Field(default=2.0, ge=0)
    backoff_multiplier: float = Field(default=2.0, ge=1)


class DataServiceConfig(BaseModel):
    # Ключ — метка интервала в kline_data.interval.
    series: dict[Literal["1h", "1d"], CandleSeriesConfig]
    integrity_lookback_days: int = Field(default=7, gt=0)
    retry: RetryConfig = RetryConfig()

    @model_validator(mode="after")
    def _expected_intervals(self) -> "DataServiceConfig":
        expected = {"1h": "CANDLE_INTERVAL_HOUR", "1d": "CANDLE_INTERVAL_DAY"}
        for label, item in self.series.items():
            if item.candle_interval != expected[label]:
                raise ValueError(f"series.{label} должен использовать {expected[label]}")
        if set(self.series) != set(expected):
            raise ValueError("Нужны обе серии свечей: 1h и 1d")
        return self


class ScoreThresholds(BaseModel):
    strong_buy: float
    buy: float
    sell: float
    strong_sell: float

    @model_validator(mode="after")
    def _ordered(self) -> "ScoreThresholds":
        if not (1 >= self.strong_buy >= self.buy > 0 > self.sell >= self.strong_sell >= -1):
            raise ValueError("Пороги: 1 >= strong_buy >= buy > 0 > sell >= strong_sell >= -1")
        return self


class TrendFilterConfig(BaseModel):
    enabled: bool = True
    # BUY только при балле тренда >= порога, SELL — при <= −порога.
    min_trend_score: float = Field(default=0.1, ge=0, le=1)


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
    min_families: int = Field(default=4, ge=1, le=5)
    family_weights: dict[Literal["trend", "momentum", "oscillators", "volume", "pivots"], float]
    score_thresholds: ScoreThresholds
    trend_filter: TrendFilterConfig = TrendFilterConfig()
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
    risk_per_trade: float = Field(gt=0, le=0.02)
    max_position_fraction: float = Field(gt=0, le=0.25)
    min_position_fraction: float = 0.001
    atr_multiplier_stop: float = Field(default=1.5, gt=0)
    risk_reward_ratio: float = Field(default=2.0, gt=0)
    max_open_positions: int = Field(default=5, ge=1)
    # Больше одной сделки на символ сверка с позицией брокера не поддерживает.
    max_positions_per_symbol: int = Field(default=1, ge=1, le=1)
    max_daily_drawdown_pct: float = Field(default=0.05, gt=0, lt=1)
    max_equity_drawdown_pct: float = Field(default=0.20, gt=0, lt=1)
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
    max_signal_age_minutes: int = Field(default=90, gt=0)


class AppConfig(BaseModel):
    environment: EnvironmentConfig
    instruments: list[InstrumentConfig]
    schedule: dict[str, str]
    data_service: DataServiceConfig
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
    # gRPC не читает системное хранилище сертификатов, а API T-Bank подписан
    # Russian Trusted Root CA (Минцифры). Путь к bundle с этим корнем, напр.
    # /etc/ssl/certs/ca-certificates.crt после deploy/install.sh.
    grpc_default_ssl_roots_file_path: str = ""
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
