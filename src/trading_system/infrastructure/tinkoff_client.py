"""Обёртка над AsyncClient T-Invest SDK с переключением sandbox/production."""
import os
from contextlib import asynccontextmanager
from typing import AsyncIterator

from t_tech.invest import AsyncClient
from t_tech.invest.constants import INVEST_GRPC_API, INVEST_GRPC_API_SANDBOX

from ..config import get_settings


def _target_and_token() -> tuple[str, str]:
    cfg = get_settings()
    if cfg.app.environment.mode == "production":
        target, token, name = INVEST_GRPC_API, cfg.secrets.tinkoff_prod_token, "TINKOFF_PROD_TOKEN"
    else:
        target, token, name = (
            INVEST_GRPC_API_SANDBOX, cfg.secrets.tinkoff_sandbox_token, "TINKOFF_SANDBOX_TOKEN"
        )
    if token is None or not token.get_secret_value():
        raise RuntimeError(f"{name} не задан в .env для режима {cfg.app.environment.mode}")
    return target, token.get_secret_value()


def account_id() -> str:
    cfg = get_settings()
    prod = cfg.app.environment.mode == "production"
    value = cfg.secrets.tinkoff_prod_account_id if prod else cfg.secrets.tinkoff_sandbox_account_id
    if not value:
        name = "TINKOFF_PROD_ACCOUNT_ID" if prod else "TINKOFF_SANDBOX_ACCOUNT_ID"
        raise RuntimeError(f"{name} не задан в .env")
    return value


def _configure_grpc_roots() -> None:
    """Передать gRPC bundle с корнем Минцифры, если он задан в .env.

    gRPC читает GRPC_DEFAULT_SSL_ROOTS_FILE_PATH при создании первого канала, поэтому
    переменная окружения процесса (systemd EnvironmentFile) имеет приоритет.
    """
    path = get_settings().secrets.grpc_default_ssl_roots_file_path
    if path:
        if not os.path.isfile(path):
            raise RuntimeError(f"GRPC_DEFAULT_SSL_ROOTS_FILE_PATH: файл не найден: {path}")
        os.environ.setdefault("GRPC_DEFAULT_SSL_ROOTS_FILE_PATH", path)


@asynccontextmanager
async def tinkoff_client() -> AsyncIterator[AsyncClient]:
    _configure_grpc_roots()
    target, token = _target_and_token()
    async with AsyncClient(token, target=target) as client:
        yield client
