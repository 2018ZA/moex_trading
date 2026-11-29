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


@asynccontextmanager
async def tinkoff_client() -> AsyncIterator[AsyncClient]:
    # SDK 1.51.0 сам передаёт gRPC корень Минцифры (t_tech/invest/certs/RussianTrustedRootCA.pem),
    # пока SSL_TBANK_VERIFY не равен "false". Отключённая проверка TLS недопустима.
    if os.getenv("SSL_TBANK_VERIFY", "true").lower() != "true":
        raise RuntimeError("SSL_TBANK_VERIFY отключает проверку TLS-сертификата брокера — уберите его")
    target, token = _target_and_token()
    async with AsyncClient(token, target=target) as client:
        yield client
