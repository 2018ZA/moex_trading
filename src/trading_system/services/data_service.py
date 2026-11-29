"""Загрузка часовых и дневных свечей.

Каждый запуск по каждому инструменту и интервалу:
- если истории меньше history_days, недостающая глубина догружается (один раз за процесс:
  у недавно размещённых бумаг более ранних свечей нет, и спрашивать их каждый раз незачем);
- перезапрашивается окно integrity_lookback_days. Пропуски внутри окна закрываются вставкой
  без дублей, поэтому календарь торгов не нужен и ложных «пропусков» по ночам нет.

Запросы режутся на куски chunk_days в пределах лимитов GetCandles (период и 2400 свечей).
Сохраняются только завершённые свечи.
"""
import asyncio
from datetime import datetime, timedelta, timezone

import structlog
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from t_tech.invest import CandleInterval

from ..config import CandleSeriesConfig, get_settings
from ..db.models import KlineData
from ..db.session import session_scope
from ..infrastructure.quotation import quotation_to_decimal
from ..infrastructure.tinkoff_client import tinkoff_client

log = structlog.get_logger(__name__)

BAR_DURATION = {"1h": timedelta(hours=1), "1d": timedelta(days=1)}
# Ранняя граница истории может отстоять от желаемой на выходные и праздники.
_DEPTH_SLACK = timedelta(days=7)
_depth_checked: set[tuple[str, str]] = set()


async def ensure_integrity() -> None:
    cfg = get_settings()
    async with tinkoff_client() as client:
        for inst in cfg.app.instruments:
            for label, series in cfg.app.data_service.series.items():
                try:
                    await sync_series(client, inst.symbol, label, series)
                except Exception as e:
                    log.error("data.error", symbol=inst.symbol, interval=label, error=repr(e))


async def sync_series(client, symbol: str, label: str, series: CandleSeriesConfig,
                      now: datetime | None = None) -> int:
    now = now or datetime.now(timezone.utc)
    lookback = timedelta(days=get_settings().app.data_service.integrity_lookback_days)
    desired = now - timedelta(days=series.history_days)
    earliest, latest = await _bounds(symbol, label)

    key = (symbol, label)
    ranges: list[tuple[datetime, datetime]] = []
    if earliest is None or latest is None:
        ranges.append((desired, now))
    else:
        if key not in _depth_checked and earliest > desired + _DEPTH_SLACK:
            ranges.append((desired, earliest))
        ranges.append((min(latest, now - lookback), now))

    saved = 0
    for start, end in ranges:
        saved += await _fetch_range(client, symbol, label, series, start, end)
    _depth_checked.add(key)
    log.info("data.synced", symbol=symbol, interval=label, saved=saved)
    return saved


async def _bounds(symbol: str, label: str):
    async with session_scope() as s:
        res = await s.execute(
            select(func.min(KlineData.open_time), func.max(KlineData.open_time))
            .where(KlineData.symbol == symbol, KlineData.interval == label)
        )
        return res.one()


async def _fetch_range(client, symbol: str, label: str, series: CandleSeriesConfig,
                       start: datetime, end: datetime) -> int:
    chunk = timedelta(days=series.chunk_days)
    saved = 0
    cursor = start
    while cursor < end:
        upper = min(cursor + chunk, end)
        candles = await _get_candles(client, symbol, series, cursor, upper)
        complete = [c for c in candles if c.is_complete]
        if complete:
            await _persist(symbol, label, complete)
            saved += len(complete)
        cursor = upper
    return saved


async def _get_candles(client, symbol: str, series: CandleSeriesConfig,
                       start: datetime, end: datetime):
    retry = get_settings().app.data_service.retry
    interval = CandleInterval[series.candle_interval]
    for attempt in range(1, retry.max_attempts + 1):
        try:
            resp = await client.market_data.get_candles(
                instrument_id=symbol, from_=start, to=end, interval=interval,
            )
            return resp.candles
        except Exception as e:
            log.warning("data.request.retry", symbol=symbol, attempt=attempt, error=repr(e))
            if attempt == retry.max_attempts:
                raise
            await asyncio.sleep(retry.backoff_seconds * retry.backoff_multiplier ** (attempt - 1))
    return []


async def _persist(symbol: str, label: str, candles) -> None:
    step = BAR_DURATION[label]
    rows = [
        {
            "symbol": symbol,
            "interval": label,
            "open_time": c.time,
            "close_time": c.time + step,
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
        index_elements=["symbol", "interval", "open_time"]
    )
    async with session_scope() as s:
        await s.execute(stmt)
