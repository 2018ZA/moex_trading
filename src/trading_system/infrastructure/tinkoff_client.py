"""Обёртка над AsyncClient T-Invest SDK с переключением sandbox/production."""
from contextlib import asynccontextmanager
from typing import AsyncIterator

from t_tech.invest import AsyncClient
from t_tech.invest.constants import INVEST_GRPC_API, INVEST_GRPC_API_SANDBOX

from ..config import get_settings


def _target_and_token() -> tuple[str, str]:
    cfg = get_settings()
    if cfg.app.environment.mode == "production":
        return INVEST_GRPC_API, cfg.secrets.tinkoff_prod_token.get_secret_value()
    return INVEST_GRPC_API_SANDBOX, cfg.secrets.tinkoff_sandbox_token.get_secret_value()


def account_id() -> str:
    cfg = get_settings()
    return (
        cfg.secrets.tinkoff_prod_account_id
        if cfg.app.environment.mode == "production"
        else cfg.secrets.tinkoff_sandbox_account_id
    )


@asynccontextmanager
async def tinkoff_client() -> AsyncIterator[AsyncClient]:
    target, token = _target_and_token()
    async with AsyncClient(token, target=target) as client:
        yield client
