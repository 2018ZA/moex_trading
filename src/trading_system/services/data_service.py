"""Загрузка свечей: только основная сессия будних дней.

Из API берутся часовые биржевые свечи (CANDLE_SOURCE_EXCHANGE, без дилерских свечей выходного
дня). Сохраняются только завершённые бары основной сессии (market.sessions). Дневные бары
API не используются: они включают утреннюю и вечернюю сессии. Дневной бар (interval='1d')
собирается из часовых после окончания основной сессии дня.

Каждый запуск по каждому инструменту:
- если часовой истории меньше history_days, недостающая глубина догружается (один раз за
  процесс: у недавно размещённых бумаг более ранних свечей нет);
- перезапрашивается окно integrity_lookback_days. Пропуски внутри окна закрываются без дублей.

Запросы режутся на куски chunk_days (лимит GetCandles — 3 месяца) с паузой между ними.
"""
import asyncio
from collections import defaultdict
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal

import structlog
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from t_tech.invest import CandleInterval
from t_tech.invest.schemas import CandleSource

from ..config import get_settings
from ..db.models import KlineData
from ..db.session import session_scope
from ..infrastructure.quotation import quotation_to_decimal
from ..infrastructure.tinkoff_client import tinkoff_client
from ..market import MSK, day_end, is_session_bar

log = structlog.get_logger(__name__)

HOUR = timedelta(hours=1)
# Ранняя граница истории может отстоять от желаемой на выходные и праздники.
_DEPTH_SLACK = timedelta(days=14)
_INSERT_BATCH = 1000
_depth_checked: set[str] = set()


async def ensure_integrity() -> None:
    cfg = get_settings()
    async with tinkoff_client() as client:
        for inst in cfg.app.instruments:
            try:
                await sync_symbol(client, inst.symbol)
            except Exception as e:
                log.error("data.error", symbol=inst.symbol, error=repr(e))


async def sync_symbol(client, symbol: str, now: datetime | None = None,
                      history_days: int | None = None) -> int:
    """Догружает часовые свечи и пересобирает дневные. Возвращает число полученных баров."""
    cfg = get_settings().app.data_service
    now = now or datetime.now(timezone.utc)
    lookback = timedelta(days=cfg.integrity_lookback_days)
    desired = now - timedelta(days=history_days or cfg.history_days)
    earliest, latest = await _bounds(symbol)

    ranges: list[tuple[datetime, datetime]] = []
    if earliest is None or latest is None:
        ranges.append((desired, now))
    else:
        if (symbol not in _depth_checked or history_days) and earliest > desired + _DEPTH_SLACK:
            ranges.append((desired, earliest))
        ranges.append((min(latest, now - lookback), now))

    saved = 0
    try:
        for start, end in ranges:
            saved += await _fetch_range(client, symbol, start, end)
    finally:
        # дневные бары пересобираются и после частичной загрузки
        since = min(start for start, _ in ranges)
        days = await rebuild_daily(symbol, since - timedelta(days=1), now)
    _depth_checked.add(symbol)
    log.info("data.synced", symbol=symbol, interval="1h", saved=saved, daily_bars=days)
    return saved


async def _bounds(symbol: str):
    async with session_scope() as s:
        res = await s.execute(
            select(func.min(KlineData.open_time), func.max(KlineData.open_time))
            .where(KlineData.symbol == symbol, KlineData.interval == "1h")
        )
        return res.one()


async def _fetch_range(client, symbol: str, start: datetime, end: datetime) -> int:
    cfg = get_settings().app.data_service
    chunk = timedelta(days=cfg.chunk_days)
    saved = 0
    cursor = start
    while cursor < end:
        upper = min(cursor + chunk, end)
        candles = await _get_candles(client, symbol, cursor, upper)
        kept = [c for c in candles if c.is_complete and is_session_bar(c.time)]
        if kept:
            await _persist(symbol, kept)
            saved += len(kept)
        cursor = upper
        if cfg.request_pause_seconds:
            await asyncio.sleep(cfg.request_pause_seconds)
    return saved


async def _get_candles(client, symbol: str, start: datetime, end: datetime):
    cfg = get_settings().app.data_service
    retry = cfg.retry
    for attempt in range(1, retry.max_attempts + 1):
        try:
            resp = await client.market_data.get_candles(
                instrument_id=symbol, from_=start, to=end,
                interval=CandleInterval.CANDLE_INTERVAL_HOUR,
                candle_source_type=CandleSource[cfg.candle_source],
            )
            return resp.candles
        except Exception as e:
            log.warning("data.request.retry", symbol=symbol, attempt=attempt, error=repr(e))
            if attempt == retry.max_attempts:
                raise
            await asyncio.sleep(retry.backoff_seconds * retry.backoff_multiplier ** (attempt - 1))
    return []


async def _persist(symbol: str, candles) -> None:
    rows = [
        {
            "symbol": symbol,
            "interval": "1h",
            "open_time": c.time,
            "close_time": c.time + HOUR,
            "open_price": quotation_to_decimal(c.open),
            "high_price": quotation_to_decimal(c.high),
            "low_price": quotation_to_decimal(c.low),
            "close_price": quotation_to_decimal(c.close),
            "volume": c.volume,
            "is_complete": True,
        }
        for c in candles
    ]
    async with session_scope() as s:
        for i in range(0, len(rows), _INSERT_BATCH):
            await s.execute(pg_insert(KlineData).values(rows[i:i + _INSERT_BATCH])
                            .on_conflict_do_nothing(
                                index_elements=["symbol", "interval", "open_time"]))


def aggregate_daily(symbol: str, hourly: list, now: datetime) -> list[dict]:
    """Дневные бары основной сессии из часовых; только завершённые дни.

    open_time — полночь дня по МСК, close_time — +1 день (как у дневных свечей API), чтобы
    окна пивотов считались по календарным дням.
    """
    days: dict = defaultdict(list)
    for bar in hourly:
        days[bar.open_time.astimezone(MSK).date()].append(bar)
    rows = []
    for day, bars in sorted(days.items()):
        if now < day_end(day):
            continue
        bars.sort(key=lambda b: b.open_time)
        opened = datetime.combine(day, time(0), MSK)
        rows.append({
            "symbol": symbol, "interval": "1d",
            "open_time": opened, "close_time": opened + timedelta(days=1),
            "open_price": bars[0].open_price,
            "high_price": max(Decimal(b.high_price) for b in bars),
            "low_price": min(Decimal(b.low_price) for b in bars),
            "close_price": bars[-1].close_price,
            "volume": sum(b.volume for b in bars), "is_complete": True,
        })
    return rows


async def rebuild_daily(symbol: str, since: datetime, now: datetime) -> int:
    """Пересобирает дневные бары начиная с дня since (по МСК). Возвращает их число."""
    start = datetime.combine(since.astimezone(MSK).date(), time(0), MSK)
    async with session_scope() as s:
        hourly = (await s.execute(
            select(KlineData).where(KlineData.symbol == symbol, KlineData.interval == "1h",
                                    KlineData.open_time >= start)
        )).scalars().all()
        rows = aggregate_daily(symbol, list(hourly), now)
        for i in range(0, len(rows), _INSERT_BATCH):
            stmt = pg_insert(KlineData).values(rows[i:i + _INSERT_BATCH])
            await s.execute(stmt.on_conflict_do_update(
                index_elements=["symbol", "interval", "open_time"],
                set_={k: stmt.excluded[k] for k in
                      ("close_time", "open_price", "high_price", "low_price",
                       "close_price", "volume")},
            ))
    return len(rows)
