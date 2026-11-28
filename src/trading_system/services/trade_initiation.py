"""Инициация сделок: сигнал → баланс → размер позиции → ордер → сохранение."""
from __future__ import annotations
from decimal import Decimal

import structlog
from sqlalchemy import select

from ..config import get_settings
from ..db.models import OpenTrade, OscillatorData
from ..db.session import session_scope
from ..infrastructure.quotation import money_value_to_decimal, quotation_to_decimal
from ..infrastructure.tinkoff_client import account_id, tinkoff_client
from ..risk.position_sizing import calculate_position_size

log = structlog.get_logger(__name__)

STATUS_FILL = "EXECUTION_REPORT_STATUS_FILL"
STATUS_PARTIAL = "EXECUTION_REPORT_STATUS_PARTIALLYFILL"
STATUS_REJECTED = "EXECUTION_REPORT_STATUS_REJECTED"


async def run() -> None:
    cfg = get_settings()
    if not cfg.app.features["enable_trading"]:
        log.debug("trade_initiation.disabled")
        return
    for inst in cfg.app.instruments:
        try:
            await _maybe_trade(inst.symbol, inst.lot_size)
        except Exception as e:
            log.error("trade_initiation.error", symbol=inst.symbol, error=str(e))


async def _maybe_trade(symbol: str, lot_size: int) -> None:
    cfg = get_settings()

    async with session_scope() as s:
        res = await s.execute(
            select(OscillatorData)
            .where(OscillatorData.symbol == symbol)
            .order_by(OscillatorData.timestamp.desc())
            .limit(1)
        )
        signal_row = res.scalar_one_or_none()

    if signal_row is None or signal_row.overall_signal == "NEUTRAL":
        return

    is_long = "BUY" in signal_row.overall_signal

    async with tinkoff_client() as client:
        portfolio = await client.operations.get_portfolio(account_id=account_id())
        equity = money_value_to_decimal(portfolio.total_amount_portfolio)

        prices_resp = await client.market_data.get_last_prices(instrument_id=[symbol])
        if not prices_resp.last_prices:
            log.warning("trade_initiation.no_price", symbol=symbol)
            return
        last_price = quotation_to_decimal(prices_resp.last_prices[0].price)

        atr_value = last_price * Decimal("0.01")
        multiplier = Decimal(str(cfg.app.risk.atr_multiplier_stop))
        stop_price = last_price - multiplier * atr_value if is_long else last_price + multiplier * atr_value

        sizing = calculate_position_size(
            equity=equity, entry_price=last_price, stop_price=stop_price,
            lot_size=lot_size, risk=cfg.app.risk,
        )
        if sizing is None:
            log.info("trade_initiation.skip_sizing", symbol=symbol, equity=str(equity))
            return

        direction = "ORDER_DIRECTION_BUY" if is_long else "ORDER_DIRECTION_SELL"
        order_id = f"{cfg.app.trading.idempotency_key_prefix}-{symbol}-{signal_row.timestamp.isoformat()}"

        if cfg.app.features.get("dry_run", False):
            log.info("trade_initiation.dry_run", symbol=symbol,
                     qty=sizing.quantity_lots, price=str(last_price))
            return

        response = await client.orders.post_order(
            account_id=account_id(),
            instrument_id=symbol,
            quantity=sizing.quantity_lots,
            direction=direction,
            order_type=cfg.app.trading.order_type,
            order_id=order_id,
            time_in_force=cfg.app.trading.time_in_force,
            confirm_margin_trade=cfg.app.trading.confirm_margin_trade,
        )

    status = response.execution_report_status
    if status == STATUS_FILL:
        await _save_trade(symbol, is_long, sizing, last_price, stop_price, order_id, cfg)
        log.info("trade_initiation.filled", symbol=symbol, qty=sizing.quantity_lots)
    elif status == STATUS_PARTIAL:
        await _save_trade(symbol, is_long, sizing, last_price, stop_price, order_id, cfg, "PARTIALLY_FILLED")
        log.warning("trade_initiation.partial", symbol=symbol)
    elif status == STATUS_REJECTED:
        log.error("trade_initiation.rejected", symbol=symbol, order_id=order_id)
    else:
        log.info("trade_initiation.pending", symbol=symbol, status=status)


async def _save_trade(symbol, is_long, sizing, entry_price, stop_price, order_id, cfg, status="OPEN") -> None:
    side = "LONG" if is_long else "SHORT"
    rr = Decimal(str(cfg.app.risk.risk_reward_ratio))
    if is_long:
        take_profit = entry_price + (entry_price - stop_price) * rr
    else:
        take_profit = entry_price - (stop_price - entry_price) * rr

    async with session_scope() as s:
        s.add(OpenTrade(
            symbol=symbol,
            side=side,
            quantity_lots=sizing.quantity_lots,
            entry_price=entry_price,
            stop_loss=stop_price,
            take_profit=take_profit,
            status=status,
            exchange_order_id=order_id,
            position_fraction_used=sizing.fraction,
        ))
