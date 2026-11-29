"""Торговый календарь, загрузка только основной сессии будних дней, дневные бары."""
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace as NS

import pytest
from sqlalchemy import select

from trading_system import market
from trading_system.config import MarketConfig, get_settings
from trading_system.db.models import KlineData
from trading_system.db.session import session_scope
from trading_system.market import MSK
from trading_system.services import data_service


def msk(y, m, d, h=0, mi=0):
    return datetime(y, m, d, h, mi, tzinfo=MSK)


@pytest.mark.parametrize("moment,expected", [
    # новое расписание с 14.09.2026: бары 09:00–18:00
    (msk(2026, 11, 27, 8), False), (msk(2026, 11, 27, 9), True), (msk(2026, 11, 27, 18), True),
    (msk(2026, 11, 27, 19), False), (msk(2026, 11, 27, 23), False),
    # выходные не используются, даже если биржа торгует
    (msk(2026, 11, 28, 12), False), (msk(2026, 11, 29, 12), False),
    # до 14.09.2026 бар 09:00 — утренняя сессия
    (msk(2026, 9, 11, 9), False), (msk(2026, 9, 11, 10), True), (msk(2026, 9, 14, 9), True),
    (msk(2022, 3, 1, 18), True),
])
def test_session_bar(moment, expected):
    assert market.is_session_bar(moment) is expected
    assert market.is_session_bar(moment.astimezone(timezone.utc)) is expected


@pytest.mark.parametrize("moment,expected", [
    (msk(2026, 11, 27, 8, 59), False), (msk(2026, 11, 27, 9), True),
    (msk(2026, 11, 27, 18, 49), True), (msk(2026, 11, 27, 18, 50), False),
    (msk(2026, 11, 28, 12), False), (msk(2026, 9, 11, 9, 30), False),
    (msk(2026, 9, 11, 18, 41), False),
])
def test_order_window(moment, expected):
    assert market.in_session(moment) is expected


class Schedules:
    def __init__(self, trading, day=date(2026, 11, 27), error=False):
        self.calls = 0
        self.trading, self.day, self.error = trading, day, error
        self.instruments = NS(trading_schedules=self.trading_schedules)

    async def trading_schedules(self, *, exchange, from_, to):
        self.calls += 1
        assert exchange == get_settings().app.market.schedule_exchange
        if self.error:
            raise RuntimeError("нет связи")
        d = NS(date=datetime.combine(self.day, time(0), timezone.utc), is_trading_day=self.trading)
        return NS(exchanges=[NS(days=[d])])


@pytest.mark.parametrize("trading", [True, False])
async def test_holiday_from_exchange_schedule(monkeypatch, trading):
    monkeypatch.setattr(market, "_trading_days", {})
    api = Schedules(trading)
    now = msk(2026, 11, 27, 12)
    assert await market.market_open(api, now) is trading
    await market.market_open(api, now)
    assert api.calls == 1  # день кэшируется


async def test_schedule_outage_falls_back_to_weekday_calendar(monkeypatch):
    monkeypatch.setattr(market, "_trading_days", {})
    assert await market.market_open(Schedules(False, error=True), msk(2026, 11, 27, 12)) is True
    assert await market.market_open(Schedules(True), msk(2026, 11, 28, 12)) is False


def test_sessions_must_be_ordered():
    rules = [r.model_dump() for r in get_settings().app.market.sessions]
    with pytest.raises(ValueError):
        MarketConfig(sessions=list(reversed(rules)))


# --- загрузка ---

class CandleApi:
    """Часовые свечи круглосуточно, включая выходные; цена = номер часа с начала."""

    def __init__(self, start: datetime, hours: int):
        self.requests = []
        self.candles = []
        for i in range(hours):
            t = start + timedelta(hours=i)
            q = NS(units=100 + i, nano=0)
            high = NS(units=101 + i, nano=0)
            low = NS(units=99 + i, nano=0)
            self.candles.append(NS(time=t, open=q, high=high, low=low, close=q, volume=10,
                                   is_complete=i < hours - 1))
        self.market_data = NS(get_candles=self.get_candles)

    async def get_candles(self, *, instrument_id, from_, to, interval, candle_source_type):
        self.requests.append((from_, to, int(candle_source_type)))
        return NS(candles=[c for c in self.candles if from_ <= c.time < to])


@pytest.fixture
def loader(monkeypatch):
    monkeypatch.setattr(data_service, "_depth_checked", set())
    monkeypatch.setattr(get_settings().app.data_service, "request_pause_seconds", 0)


async def rows(label):
    async with session_scope() as s:
        return (await s.execute(select(KlineData).where(KlineData.interval == label)
                                .order_by(KlineData.open_time))).scalars().all()


async def test_only_weekday_main_session_is_stored(db, loader):
    now = msk(2026, 11, 30, 12)  # понедельник
    api = CandleApi(msk(2026, 11, 23), int((now - msk(2026, 11, 23)) / timedelta(hours=1)) + 1)
    await data_service.sync_symbol(api, "SBER_TQBR", now=now, history_days=10)
    assert all(source == 1 for _, _, source in api.requests)  # только биржевые свечи
    hourly = await rows("1h")
    assert all(market.is_session_bar(r.open_time) for r in hourly)
    # 5 будних дней по 10 баров + понедельник 30.11 до 12:00 (09, 10, 11)
    assert len(hourly) == 5 * 10 + 3

    daily = await rows("1d")
    days = [r.open_time.astimezone(MSK).date() for r in daily]
    # сегодняшний незавершённый день и выходные в дневные бары не входят
    assert days == [date(2026, 11, d) for d in range(23, 28)]
    monday = daily[0]
    session = [r for r in hourly if r.open_time.astimezone(MSK).date() == date(2026, 11, 23)]
    assert monday.open_price == session[0].open_price
    assert monday.close_price == session[-1].close_price
    assert monday.high_price == max(r.high_price for r in session)
    assert monday.low_price == min(r.low_price for r in session)
    assert monday.volume == 100
    assert monday.close_time - monday.open_time == timedelta(days=1)


async def test_day_is_added_after_session_end_and_not_duplicated(db, loader):
    start = msk(2026, 11, 27)
    api = CandleApi(start, 24)
    await data_service.sync_symbol(api, "SBER_TQBR", now=msk(2026, 11, 27, 18, 59), history_days=2)
    assert await rows("1d") == []
    await data_service.sync_symbol(api, "SBER_TQBR", now=msk(2026, 11, 27, 19, 1), history_days=2)
    await data_service.sync_symbol(api, "SBER_TQBR", now=msk(2026, 11, 27, 20), history_days=2)
    assert len(await rows("1d")) == 1 and len(await rows("1h")) == 10


async def test_chunks_and_depth_backfill(db, loader, monkeypatch):
    monkeypatch.setattr(get_settings().app.data_service, "chunk_days", 5)
    now = msk(2026, 11, 27, 12)
    api = CandleApi(now - timedelta(days=60), 60 * 24)
    await data_service.sync_symbol(api, "SBER_TQBR", now=now, history_days=10)
    assert all(to - frm <= timedelta(days=5) for frm, to, _ in api.requests)
    short = len(await rows("1h"))
    data_service._depth_checked.clear()  # как после перезапуска с большей глубиной
    await data_service.sync_symbol(api, "SBER_TQBR", now=now, history_days=50)
    assert len(await rows("1h")) > short * 4
    calls = len(api.requests)
    await data_service.sync_symbol(api, "SBER_TQBR", now=now)  # глубина по конфигу проверена
    assert len(api.requests) - calls <= 2  # только окно пересверки


def test_daily_aggregation_prices_are_decimal():
    bars = [NS(open_time=msk(2026, 11, 27, h), open_price=Decimal(h), high_price=Decimal(h + 1),
               low_price=Decimal(h - 1), close_price=Decimal(h), volume=h) for h in (11, 9, 10)]
    (row,) = data_service.aggregate_daily("X", bars, msk(2026, 11, 27, 19))
    assert (row["open_price"], row["close_price"], row["volume"]) == (Decimal(9), Decimal(11), 30)
    assert (row["high_price"], row["low_price"]) == (Decimal(12), Decimal(8))
