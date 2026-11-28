"""Управление открытыми сделками: сверка с биржей, SL/TP, закрытие.

Известные ограничения:
- Обрабатываются только positions.securities (акции/ETF).
  Фьючерсы (positions.futures) и опционы — НЕ обрабатываются.
- dry_run: ордера не выставляются, статус меняется на CLOSED после лога.
"""
import structlog
from decimal import Decimal
from sqlalchemy import select

from ..config import get_settings
from ..db.models import OpenTrade
from ..db.session import session_scope
from ..infrastructure.quotation import quotation_to_decimal
from ..infrastructure.tinkoff_client import account_id, tinkoff_client

log = structlog.get_logger(__name__)


async def run() -> None:
    cfg = get_settings()
    if not cfg.app.features["enable_trading"]:
        log.debug("trade_service.disabled")
        return

    async with session_scope() as s:
        res = await s.execute(
            select(OpenTrade).where(OpenTrade.status.in_(["OPEN", "PARTIALLY_FILLED"]))
        )
        trades = res.scalars().all()

    if not trades:
        return

    symbols = [t.symbol for t in trades]
    async with tinkoff_client() as client:
        positions = await client.operations.get_positions(account_id=account_id())
        prices_resp = await client.market_data.get_last_prices(instrument_id=symbols)

    price_map = {
        lp.instrument_uid: quotation_to_decimal(lp.price)
        for lp in prices_resp.last_prices
    }
    position_map = _build_position_map(positions)

    for trade in trades:
        await _process_trade(trade, position_map, price_map)


def _build_position_map(positions) -> dict[str, int]:
    result: dict[str, int] = {}
    for p in positions.securities:
        uid = getattr(p, "instrument_uid", None)
        if uid:
            result[uid] = int(p.balance)
    return result


async def _process_trade(trade: OpenTrade, position_map: dict[str, int],
                         price_map: dict[str, Decimal]) -> None:
    exchange_qty = position_map.get(trade.symbol, 0)

    if exchange_qty == 0:
        log.error("trade.reconciliation.missing", trade_id=trade.id, symbol=trade.symbol)
        await _update_status(trade.id, "RECONCILIATION_NEEDED")
        return

    if exchange_qty < trade.quantity_lots:
        log.warning("trade.reconciliation.partial",
                    trade_id=trade.id, db=trade.quantity_lots, exchange=exchange_qty)
        await _update_status(trade.id, "PARTIALLY_FILLED")
        return

    if exchange_qty > trade.quantity_lots:
        log.error("trade.reconciliation.mismatch",
                  trade_id=trade.id, db=trade.quantity_lots, exchange=exchange_qty)
        await _update_status(trade.id, "RECONCILIATION_NEEDED")
        return

    price = price_map.get(trade.symbol)
    if price is None:
        log.warning("trade.no_price", trade_id=trade.id, symbol=trade.symbol)
        return

    if trade.side == "LONG":
        triggered = ((trade.stop_loss and price <= trade.stop_loss)
                     or (trade.take_profit and price >= trade.take_profit))
    else:
        triggered = ((trade.stop_loss and price >= trade.stop_loss)
                     or (trade.take_profit and price <= trade.take_profit))

    if triggered:
        log.info("trade.close.triggered", trade_id=trade.id, price=str(price))
        await _close_trade(trade)
    else:
        log.debug("trade.in_bounds", trade_id=trade.id, price=str(price))


async def _close_trade(trade: OpenTrade) -> None:
    cfg = get_settings()
    if cfg.app.features.get("dry_run", False):
        log.info("trade.close.dry_run", trade_id=trade.id)
        await _update_status(trade.id, "CLOSED")
        return

    direction = "ORDER_DIRECTION_SELL" if trade.side == "LONG" else "ORDER_DIRECTION_BUY"
    async with tinkoff_client() as client:
        await client.orders.post_order(
            account_id=account_id(),
            instrument_id=trade.symbol,
            quantity=trade.quantity_lots,
            direction=direction,
            order_type=cfg.app.trading.order_type,
            order_id=f"{cfg.app.trading.idempotency_key_prefix}-close-{trade.id}",
            time_in_force=cfg.app.trading.time_in_force,
        )
    await _update_status(trade.id, "CLOSED")


async def _update_status(trade_id: int, status: str) -> None:
    async with session_scope() as s:
        trade = await s.get(OpenTrade, trade_id)
        if trade:
            trade.status = status
