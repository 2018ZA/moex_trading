"""Риск-ориентированный размер позиции с компаундингом от текущего баланса."""
from dataclasses import dataclass
from decimal import Decimal
from ..strategy import RiskParams


@dataclass(frozen=True)
class PositionSize:
    fraction: Decimal
    size_currency: Decimal
    quantity_lots: int


def calculate_position_size(*, equity: Decimal, entry_price: Decimal, stop_price: Decimal,
                            lot_size: int, risk: RiskParams) -> PositionSize | None:
    if equity <= 0 or entry_price <= 0 or lot_size <= 0:
        return None
    dist = abs(entry_price - stop_price) / entry_price
    if dist == 0:
        return None
    risk_amt = equity * Decimal(str(risk.risk_per_trade))
    f_base = risk_amt / (equity * dist)
    f = min(f_base, Decimal(str(risk.max_position_fraction)))
    if f < Decimal(str(risk.min_position_fraction)):
        return None
    size_cur = equity * f
    qty = int(size_cur / (entry_price * Decimal(lot_size)))
    return PositionSize(fraction=f, size_currency=size_cur, quantity_lots=qty) if qty >= 1 else None
