"""Тонкий слой над OrdersService: ключи идемпотентности, enum-типы, состояние ордера."""
import uuid
from decimal import Decimal

from t_tech.invest.exceptions import AioRequestError
from t_tech.invest.schemas import (
    OrderDirection, OrderExecutionReportStatus, OrderIdType, OrderType, TimeInForceType,
)

from ..config import TradingConfig
from .quotation import money_value_to_decimal

FINAL_ORDER_STATUSES = frozenset({
    OrderExecutionReportStatus.EXECUTION_REPORT_STATUS_FILL,
    OrderExecutionReportStatus.EXECUTION_REPORT_STATUS_REJECTED,
    OrderExecutionReportStatus.EXECUTION_REPORT_STATUS_CANCELLED,
})
# Коды, при которых брокер отверг запрос. Перед выводом «ордера нет» это всё равно перепроверяется.
_REFUSAL_CODES = frozenset({
    "INVALID_ARGUMENT", "FAILED_PRECONDITION", "PERMISSION_DENIED", "UNAUTHENTICATED",
})


def make_order_id(*parts: object) -> str:
    """Детерминированный UUID (36 символов): одно намерение — один ключ идемпотентности."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "|".join(str(p) for p in parts)))


def is_refusal(error: Exception) -> bool:
    """True — брокер отказал и этим запросом ордер не создан.

    Дубликат (30057) тоже приходит как INVALID_ARGUMENT, но означает, что ордер с таким ключом
    уже есть, даже если его отчёт пока не находится. Отказом он не считается.
    """
    if not isinstance(error, AioRequestError):
        return False
    text = f"{error.details} {getattr(error.metadata, 'message', '')}".lower()
    if "30057" in text or "duplicate" in text:
        return False
    return getattr(error.code, "name", "") in _REFUSAL_CODES


async def post_market_order(client, *, account_id: str, instrument_uid: str, lots: int,
                            is_buy: bool, order_id: str, trading: TradingConfig):
    return await client.orders.post_order(
        account_id=account_id,
        instrument_id=instrument_uid,
        quantity=lots,
        direction=(OrderDirection.ORDER_DIRECTION_BUY if is_buy
                   else OrderDirection.ORDER_DIRECTION_SELL),
        order_type=OrderType[trading.order_type],
        order_id=order_id,
        time_in_force=TimeInForceType[trading.time_in_force],
        confirm_margin_trade=trading.confirm_margin_trade,
    )


async def fetch_order_state(client, *, account_id: str, order_id: str):
    """Состояние по нашему ключу идемпотентности. None — брокер такого ордера не нашёл."""
    try:
        return await client.orders.get_order_state(
            account_id=account_id,
            order_id=order_id,
            order_id_type=OrderIdType.ORDER_ID_TYPE_REQUEST,
        )
    except AioRequestError as error:
        if getattr(error.code, "name", "") == "NOT_FOUND":
            return None
        raise


async def cancel_order(client, *, account_id: str, order_id: str) -> None:
    await client.orders.cancel_order(
        account_id=account_id,
        order_id=order_id,
        order_id_type=OrderIdType.ORDER_ID_TYPE_REQUEST,
    )


def average_fill_price(state, lot_size: int) -> Decimal | None:
    """Средняя цена за 1 инструмент.

    Порядок источников (описания полей — из orders.proto SDK 1.51.0):
    1. stages: quantity — «количество лотов», price — «цена за 1 инструмент»;
       средняя = Σ(price × quantity) / Σ quantity.
    2. average_position_price — «средняя цена позиции по сделке», за 1 инструмент.
    3. executed_order_price / (лоты × лотность): в OrderState поле описано как
       «произведение средней цены покупки на количество лотов», единицы неоднозначны,
       поэтому это последний вариант.
    """
    stages = [s for s in (state.stages or []) if s.quantity > 0]
    avg_position = money_value_to_decimal(getattr(state, "average_position_price", None))
    if stages:
        lots = sum(s.quantity for s in stages)
        value = sum((money_value_to_decimal(s.price) * s.quantity for s in stages), Decimal(0))
        price = value / lots
    elif state.lots_executed > 0 and avg_position > 0:
        price = avg_position
    elif state.lots_executed > 0:
        total = money_value_to_decimal(state.executed_order_price)
        price = total / (state.lots_executed * lot_size)
    else:
        return None
    return price.quantize(Decimal("0.000000001")) if price > 0 else None
