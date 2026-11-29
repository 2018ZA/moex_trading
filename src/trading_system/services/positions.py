"""Позиции брокера: бумаги по instrument_uid и свободные рубли.

ДОПУЩЕНИЕ, требующее проверки в песочнице: balance и blocked по ценным бумагам измеряются
в штуках (контракт API единицу не указывает; в штуках явно описан только портфель).
Если это не так, сверка уйдёт в RECONCILIATION_NEEDED и ордера отправляться не будут.
"""
from decimal import Decimal

from ..infrastructure.quotation import money_value_to_decimal


def securities_balances(positions) -> dict[str, int]:
    """Штуки на счёте: свободные плюс заблокированные заявками."""
    result: dict[str, int] = {}
    for p in positions.securities:
        if p.instrument_uid:
            result[p.instrument_uid] = result.get(p.instrument_uid, 0) + p.balance + p.blocked
    return result


def available_rub(positions) -> Decimal:
    """Свободные рубли.

    ДОПУЩЕНИЕ: money — доступный остаток без заблокированного (blocked — отдельный список,
    как и у бумаг balance отдельно от blocked). Если money окажется общей суммой, брокер
    отклонит заявку сверх остатка: confirm_margin_trade = false.
    """
    return sum((money_value_to_decimal(m) for m in positions.money
                if (m.currency or "").lower() == "rub"), Decimal(0))
