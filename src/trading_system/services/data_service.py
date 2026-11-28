"""Загрузка часовых свечей с восстановлением пропусков."""
import asyncio
from datetime import datetime, timedelta, timezone

import structlog
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from t_tech.invest import CandleInterval

from ..config import get_settings
from ..db.models import KlineData
from ..db.session import session_scope
from ..infrastructure.quotation import quotation_to_decimal
from ..infrastructure.tinkoff_client import tinkoff_client

log = structlog.get_logger(__name__)


async def ensure_integrity() -> None:
    for inst in get_settings().app.instruments:
        await _ensure_symbol(inst.symbol)


async def _ensure_symbol(symbol: str) -> None:
    cfg = get_settings()
    since = datetime.now(timezone.utc) - timedelta(days=cfg.app.data_service.integrity_lookback_days)
    async with session_scope() as s:
        res = await s.execute(
            select(KlineData.open_time).where(
                KlineData.symbol == symbol, KlineData.open_time >= since
            )
        )
        existing = {r[0] for r in res.all()}
    expected = _expected_hours(since)
    missing = sorted(set(expected) - existing)
    if not missing:
        log.info("data.integrity.ok", symbol=symbol)
        return
    log.warning("data.integrity.missing", symbol=symbol, count=len(missing))
    await _backfill(symbol, missing[0], datetime.now(timezone.utc))


def _expected_hours(since: datetime) -> list[datetime]:
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    cur = since.replace(minute=0, second=0, microsecond=0)
    out = []
    while cur <= now:
        out.append(cur)
        cur += timedelta(hours=1)
    return out


async def _backfill(symbol: str, start: datetime, end: datetime) -> None:
    cfg = get_settings()
    retry = cfg.app.data_service.retry
    interval = getattr(CandleInterval, cfg.app.data_service.candle_interval)

    async with tinkoff_client() as client:
        for attempt in range(1, retry["max_attempts"] + 1):
            try:
                resp = await client.market_data.get_candles(
                    instrument_id=symbol, from_=start, to=end,
                    interval=interval,
                )
                candles = [c for c in resp.candles if c.is_complete]
                if candles:
                    await _persist(symbol, candles)
                log.info("data.backfill.done", symbol=symbol, count=len(candles))
                return
            except Exception as e:
                log.warning("data.backfill.retry", symbol=symbol, attempt=attempt, error=str(e))
                if attempt == retry["max_attempts"]:
                    raise
                await asyncio.sleep(retry["backoff_seconds"] * retry["backoff_multiplier"] ** (attempt - 1))


async def _persist(symbol: str, candles) -> None:
    rows = [
        {
            "symbol": symbol,
            "open_time": c.time,
            "close_time": c.time + timedelta(hours=1),
            "open_price": quotation_to_decimal(c.open),
            "high_price": quotation_to_decimal(c.high),
            "low_price": quotation_to_decimal(c.low),
            "close_price": quotation_to_decimal(c.close),
            "volume": c.volume,
            "is_complete": True,
        }
        for c in candles
    ]
    stmt = pg_insert(KlineData).values(rows).on_conflict_do_nothing(
        index_elements=["symbol", "open_time"]
    )
    async with session_scope() as s:
        await s.execute(stmt)
