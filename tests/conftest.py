import os
import sys
from pathlib import Path

import pytest
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

try:
    import t_tech.invest.schemas  # noqa: F401
except ImportError:
    sys.path.insert(0, str(Path(__file__).parent / "stubs"))

# Тесты не должны читать настоящий .env: переменные окружения имеют приоритет над файлом.
for name in ("TINKOFF_PROD_TOKEN", "TINKOFF_SANDBOX_TOKEN", "TINKOFF_PROD_ACCOUNT_ID",
             "TINKOFF_SANDBOX_ACCOUNT_ID", "DB_PASSWORD"):
    os.environ[name] = "test"


@pytest.fixture
async def db(monkeypatch):
    """Чистые таблицы в отдельной тестовой базе PostgreSQL."""
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL не задан")
    # Фикстура удаляет таблицы, поэтому работает только с явно тестовой базой.
    if "test" not in (make_url(url).database or ""):
        pytest.fail("Имя базы в TEST_DATABASE_URL должно содержать 'test'")

    from trading_system.db import session
    from trading_system.db.models import Base, StrategyProfileRow

    engine = create_async_engine(url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
        # активный профиль со значениями по умолчанию, как после миграции
        await conn.execute(StrategyProfileRow.__table__.insert().values(name="default", is_active=True))
    monkeypatch.setattr(session, "_engine", engine)
    monkeypatch.setattr(session, "_session_factory",
                        async_sessionmaker(engine, expire_on_commit=False))
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()
