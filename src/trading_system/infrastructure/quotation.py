"""Конвертация Quotation/MoneyValue из T-Invest API в Decimal."""
from decimal import Decimal
from t_tech.invest.schemas import MoneyValue, Quotation

NANO = Decimal("1000000000")


def quotation_to_decimal(q: Quotation) -> Decimal:
    """Quotation → Decimal (units + nano/1e9)."""
    return Decimal(q.units) + Decimal(q.nano) / NANO if q else Decimal("0")


def money_value_to_decimal(mv: MoneyValue) -> Decimal:
    """MoneyValue → Decimal."""
    return Decimal(mv.units) + Decimal(mv.nano) / NANO if mv else Decimal("0")
