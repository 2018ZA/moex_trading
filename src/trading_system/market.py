"""Торговый календарь Мосбиржи: основная сессия будних дней (время МСК).

Расписание сессии зависит от даты (market.sessions в конфиге). Суббота и воскресенье не
используются, даже если биржа торгует. Праздники и нерабочие дни в реальном времени берутся
из API trading_schedules.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import structlog

from .config import SessionRule, get_settings

log = structlog.get_logger(__name__)

MSK = ZoneInfo("Europe/Moscow")
_trading_days: dict[date, bool] = {}


def rule_for(day: date) -> SessionRule:
    rules = get_settings().app.market.sessions
    active = [r for r in rules if r.valid_from <= day]
    return active[-1] if active else rules[0]


def is_weekday(day: date) -> bool:
    return day.weekday() < 5


def is_session_bar(open_time: datetime) -> bool:
    """Часовой бар основной сессии буднего дня."""
    local = open_time.astimezone(MSK)
    if not is_weekday(local.date()):
        return False
    rule = rule_for(local.date())
    return rule.first_bar_hour <= local.hour <= rule.last_bar_hour


def day_end(day: date) -> datetime:
    """Момент, после которого дневной бар основной сессии завершён."""
    rule = rule_for(day)
    return datetime.combine(day, time(0), MSK) + timedelta(hours=rule.last_bar_hour + 1)


def in_session(now: datetime) -> bool:
    """Окно отправки ордеров по локальному календарю (без учёта праздников)."""
    local = now.astimezone(MSK)
    if not is_weekday(local.date()):
        return False
    rule = rule_for(local.date())
    return rule.open <= local.time() < rule.close


async def _is_trading_day(client, now: datetime) -> bool:
    day = now.astimezone(MSK).date()
    if day in _trading_days:
        return _trading_days[day]
    exchange = get_settings().app.market.schedule_exchange
    try:
        resp = await client.instruments.trading_schedules(
            exchange=exchange, from_=now, to=now + timedelta(days=1))
        for item in resp.exchanges:
            for d in item.days:
                if d.date.astimezone(MSK).date() == day:
                    _trading_days[day] = bool(d.is_trading_day)
                    return _trading_days[day]
        raise LookupError(f"в расписании {exchange} нет даты {day}")
    except Exception as e:
        # Расписание недоступно: действует локальный календарь будней. В нерабочий день
        # брокер отклонит ордер сам, а остановить стоп-лоссы из-за сбоя расписания опаснее.
        log.warning("market.schedule_unavailable", error=repr(e))
        return True


async def market_open(client, now: datetime | None = None) -> bool:
    """Можно ли сейчас отправлять ордера."""
    now = now or datetime.now(timezone.utc)
    return in_session(now) and await _is_trading_day(client, now)
