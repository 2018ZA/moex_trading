"""Перевод сделки между статусами по фактическому состоянию ордера у брокера.

Единственное место, где итог ордера меняет сделку. trade_initiation и trade_service могут
обрабатывать одну сделку одновременно, поэтому строка блокируется и статус перепроверяется:
повторный расчёт того же ордера ничего не меняет.
"""
from datetime import datetime, timezone
from decimal import Decimal

import structlog
from sqlalchemy import select
from t_tech.invest.schemas import OrderExecutionReportStatus

from ..config import get_settings
from ..db.models import OpenTrade, TradeStatus
from ..db.session import session_scope
from ..infrastructure.orders import FINAL_ORDER_STATUSES, average_fill_price
from ..infrastructure.quotation import money_value_to_decimal

log = structlog.get_logger(__name__)


def _commission(state) -> Decimal:
    """Фактическая комиссия ордера (executed_commission), RUB; нет данных — 0."""
    return money_value_to_decimal(getattr(state, "executed_commission", None))


def _execution_time(state) -> datetime:
    """Время последней сделки ордера (stages[].execution_time), иначе — текущее."""
    # пустой protobuf Timestamp SDK отдаёт как 1970-01-01 — такие значения пропускаются
    times = [s.execution_time for s in (getattr(state, "stages", None) or [])
             if getattr(s, "execution_time", None) and s.execution_time.year > 2000]
    return max(times) if times else datetime.now(timezone.utc)


async def _locked(session, trade_id: int) -> OpenTrade | None:
    result = await session.execute(
        select(OpenTrade).where(OpenTrade.id == trade_id).with_for_update()
    )
    return result.scalar_one_or_none()


async def settle_entry(trade_id: int, state) -> None:
    async with session_scope() as s:
        trade = await _locked(s, trade_id)
        if trade is None or trade.status != TradeStatus.PENDING_OPEN:
            return
        trade.exchange_order_id = state.order_id or trade.exchange_order_id
        if state.execution_report_status not in FINAL_ORDER_STATUSES:
            return

        filled = state.lots_executed
        if filled <= 0:
            if state.execution_report_status == OrderExecutionReportStatus.EXECUTION_REPORT_STATUS_FILL:
                log.error("trade.entry.fill_without_lots", trade_id=trade.id)
                trade.status = TradeStatus.RECONCILIATION_NEEDED
                return
            log.warning("trade.entry.rejected", trade_id=trade.id,
                        order_status=int(state.execution_report_status))
            trade.status = TradeStatus.REJECTED
            return

        price = average_fill_price(state, trade.lot_size)
        if price is None:
            log.warning("trade.entry.no_fill_price", trade_id=trade.id)
        else:
            # Расстояния до SL/TP сохраняются, но отсчитываются от фактической цены входа.
            shift = price - trade.entry_price
            threshold = Decimal(str(get_settings().app.trading.slippage_threshold_pct))
            if trade.entry_price > 0 and abs(shift) / trade.entry_price > threshold:
                log.warning("trade.entry.slippage", trade_id=trade.id,
                            expected=str(trade.entry_price), actual=str(price))
            trade.entry_price = price
            trade.stop_loss = trade.stop_loss + shift
            trade.take_profit = trade.take_profit + shift
        trade.quantity_lots = filled
        trade.commission = (trade.commission or Decimal(0)) + _commission(state)
        trade.opened_at = _execution_time(state)
        trade.status = TradeStatus.OPEN
        log.info("trade.entry.filled", trade_id=trade.id, lots=filled, price=str(trade.entry_price))


async def settle_close(trade_id: int, close_order_id: str, state) -> None:
    async with session_scope() as s:
        trade = await _locked(s, trade_id)
        if (trade is None or trade.status != TradeStatus.PENDING_CLOSE
                or trade.close_client_order_id != close_order_id):
            return
        trade.close_exchange_order_id = state.order_id or trade.close_exchange_order_id
        if state.execution_report_status not in FINAL_ORDER_STATUSES:
            return

        remaining = trade.quantity_lots - trade.closed_lots
        executed = state.lots_executed
        if executed > remaining or (
            executed < remaining
            and state.execution_report_status
            == OrderExecutionReportStatus.EXECUTION_REPORT_STATUS_FILL
        ):
            log.error("trade.close.inconsistent", trade_id=trade.id,
                      remaining=remaining, executed=executed)
            trade.status = TradeStatus.RECONCILIATION_NEEDED
            return

        if executed > 0:
            price = average_fill_price(state, trade.lot_size)
            if price is None:
                log.warning("trade.close.no_fill_price", trade_id=trade.id)
            else:
                # средняя цена выхода по всем закрывающим ордерам, взвешенная по лотам
                done = trade.closed_lots
                previous = trade.exit_price if trade.exit_price is not None else price
                trade.exit_price = ((previous * done + price * executed) / (done + executed)
                                    ).quantize(Decimal("0.000000001"))
            trade.commission = (trade.commission or Decimal(0)) + _commission(state)
        trade.closed_lots += executed
        if executed == remaining:
            trade.status = TradeStatus.CLOSED
            trade.closed_at = _execution_time(state)
            log.info("trade.close.filled", trade_id=trade.id, lots=executed,
                     price=None if trade.exit_price is None else str(trade.exit_price),
                     reason=trade.exit_reason)
        else:
            # Остаток снова под контролем SL/TP; следующая попытка получит новый order_id.
            trade.status = TradeStatus.OPEN
            log.warning("trade.close.not_filled", trade_id=trade.id,
                        executed=executed, remaining=remaining - executed)


async def release_close(trade_id: int, close_order_id: str) -> None:
    """Брокер отверг закрывающий ордер и не знает о нём: позиция остаётся открытой."""
    async with session_scope() as s:
        trade = await _locked(s, trade_id)
        if (trade is not None and trade.status == TradeStatus.PENDING_CLOSE
                and trade.close_client_order_id == close_order_id):
            trade.status = TradeStatus.OPEN


async def reject_entry(trade_id: int) -> None:
    async with session_scope() as s:
        trade = await _locked(s, trade_id)
        if trade is not None and trade.status == TradeStatus.PENDING_OPEN:
            trade.status = TradeStatus.REJECTED


async def set_status_if(trade_id: int, expected: str, new: str) -> bool:
    async with session_scope() as s:
        trade = await _locked(s, trade_id)
        if trade is None or trade.status != expected:
            return False
        trade.status = new
        return True
