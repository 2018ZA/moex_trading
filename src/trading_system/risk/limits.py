"""Лимиты риска на уровне счёта: просадка и запреты новых входов.

Капитал — total_amount_portfolio (деньги плюс оценка позиций). Он записывается при каждом
запуске конвейера; от этих записей считаются:
- дневная просадка — от первой записи текущих московских суток;
- общая просадка — от максимума за всю историю записей.

При превышении создаётся запрет новых входов. Сопровождение открытых позиций (SL/TP)
продолжается. Дневной запрет истекает в полночь по Москве, общий снимается вручную.

Ограничение: ввод и вывод денег меняют капитал так же, как убыток. Вывод средств может
вызвать ложный запрет, ввод — скрыть реальную просадку.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional
from zoneinfo import ZoneInfo

import structlog
from sqlalchemy import func, select

from ..strategy import RiskParams
from ..db.models import AccountEquityHistory, RiskHalt
from ..db.session import session_scope

log = structlog.get_logger(__name__)

MSK = ZoneInfo("Europe/Moscow")


def moscow_day_bounds(now: datetime) -> tuple[datetime, datetime]:
    local = now.astimezone(MSK)
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return start.astimezone(timezone.utc), (start + timedelta(days=1)).astimezone(timezone.utc)


async def active_halt(account: str, now: datetime) -> Optional[RiskHalt]:
    async with session_scope() as s:
        res = await s.execute(
            select(RiskHalt)
            .where(RiskHalt.account_id == account, RiskHalt.cleared_at.is_(None),
                   (RiskHalt.expires_at.is_(None)) | (RiskHalt.expires_at > now))
            .order_by(RiskHalt.id)
            .limit(1)
        )
        return res.scalar_one_or_none()


async def update_and_check(account: str, equity: Decimal, risk: RiskParams,
                           now: Optional[datetime] = None) -> Optional[str]:
    """Записывает капитал и возвращает причину запрета новых входов или None."""
    now = now or datetime.now(timezone.utc)
    if equity <= 0:
        return "капитал счёта не положителен"

    day_start, day_end = moscow_day_bounds(now)
    async with session_scope() as s:
        prev_peak = await s.scalar(
            select(func.max(AccountEquityHistory.peak_equity))
            .where(AccountEquityHistory.account_id == account)
        )
        day_open = await s.scalar(
            select(AccountEquityHistory.equity)
            .where(AccountEquityHistory.account_id == account,
                   AccountEquityHistory.recorded_at >= day_start)
            .order_by(AccountEquityHistory.recorded_at, AccountEquityHistory.id)
            .limit(1)
        )
        peak = max(prev_peak or equity, equity)
        s.add(AccountEquityHistory(account_id=account, recorded_at=now, equity=equity,
                                   peak_equity=peak, source="portfolio"))
    day_open = day_open or equity

    halt = await active_halt(account, now)
    if halt is not None:
        return f"действует запрет {halt.kind} #{halt.id}: {halt.reason}"

    daily_dd = (day_open - equity) / day_open
    if daily_dd >= Decimal(str(risk.max_daily_drawdown_pct)):
        reason = f"дневная просадка {daily_dd:.2%} >= {risk.max_daily_drawdown_pct:.2%}"
        await _create_halt(account, "DAILY", reason, equity, day_open, expires_at=day_end)
        return reason

    total_dd = (peak - equity) / peak
    if total_dd >= Decimal(str(risk.max_equity_drawdown_pct)):
        reason = f"просадка от максимума {total_dd:.2%} >= {risk.max_equity_drawdown_pct:.2%}"
        await _create_halt(account, "TOTAL", reason, equity, peak, expires_at=None)
        return reason
    return None


async def _create_halt(account: str, kind: str, reason: str, equity: Decimal,
                       reference: Decimal, expires_at: Optional[datetime]) -> None:
    log.error("risk.halt", account=account, kind=kind, reason=reason)
    async with session_scope() as s:
        s.add(RiskHalt(account_id=account, kind=kind, reason=reason[:200], equity=equity,
                       reference_equity=reference, expires_at=expires_at))
