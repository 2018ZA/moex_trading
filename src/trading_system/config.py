"""Гибридная конфигурация: YAML (бизнес) + .env (секреты)."""
from __future__ import annotations
from typing import Literal
import yaml
from pydantic import BaseModel, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class EnvironmentConfig(BaseModel):
    mode: Literal["sandbox", "production"] = "sandbox"
    endpoints: dict[str, dict[str, str]]


class InstrumentConfig(BaseModel):
    symbol: str
    lot_size: int = Field(gt=0)


class DataServiceConfig(BaseModel):
    candle_interval: str = "CANDLE_INTERVAL_HOUR"
    candle_limit_per_request: int = Field(default=2400, le=2400)
    max_period_days: int = Field(default=90, le=90)
    integrity_lookback_days: int = 7
    retry: dict = {"max_attempts": 3, "backoff_seconds": 2.0, "backoff_multiplier": 2.0}


class RiskConfig(BaseModel):
    risk_per_trade: float = Field(gt=0, le=0.02)
    max_position_fraction: float = Field(gt=0, le=0.25)
    min_position_fraction: float = 0.001
    atr_multiplier_stop: float = 1.5
    risk_reward_ratio: float = 2.0
    max_open_positions: int = 5
    max_positions_per_symbol: int = 1
    max_daily_drawdown_pct: float = 0.05
    max_equity_drawdown_pct: float = 0.20


class TradingConfig(BaseModel):
    order_type: str = "ORDER_TYPE_MARKET"
    time_in_force: str = "TIME_IN_FORCE_DAY"
    confirm_margin_trade: bool = False
    slippage_threshold_pct: float = 0.005
    order_state_poll_interval_sec: float = 2.0
    order_state_timeout_sec: float = 30.0
    idempotency_key_prefix: str = "tsys"


class AppConfig(BaseModel):
    environment: EnvironmentConfig
    instruments: list[InstrumentConfig]
    schedule: dict[str, str]
    data_service: DataServiceConfig
    analysis: dict
    risk: RiskConfig
    trading: TradingConfig
    trade_service: dict
    logging: dict
    features: dict


class Secrets(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    tinkoff_prod_token: SecretStr
    tinkoff_sandbox_token: SecretStr
    tinkoff_prod_account_id: str
    tinkoff_sandbox_account_id: str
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
