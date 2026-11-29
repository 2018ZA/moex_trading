"""Инициация сделок: сигнал → проверки риска → размер позиции → ордер → сохранение.

Торговые параметры берутся из активного профиля (strategy_profiles) при каждом запуске.

Порядок проверок (любая не пройдена — входа нет):
1. Счёт: капитал записан, нет запрета по просадке (risk/limits.py).
2. Биржа: сейчас окно основной сессии буднего дня, день торговый.
3. Сигнал: BUY/STRONG BUY по порогам профиля, не старше max_signal_age_minutes; покупки
   по инструменту не отключены.
4. Инструмент: не фьючерс, торгуется через API, нет незавершённой сделки и чужой позиции,
   открытых сделок меньше max_open_positions, входов сегодня меньше
   max_entries_per_symbol_per_day, этот бар ещё не торговался.
5. Стоп и тейк по профилю (проценты или ATR). Размер: риск на стопе, не больше
   max_position_pct капитала и свободных рублей с запасом cash_buffer_pct.
"""
from __future__ import annotations
from datetime import datetime, timedelta, timezone
from decimal import ROUND_FLOOR, Decimal

import structlog
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from ..config import get_settings
from ..db.models import FINAL_STATUSES, OpenTrade, OscillatorData, TradeStatus
from ..db.session import session_scope
from ..market import market_open
from ..infrastructure.instruments import resolve_instrument, split_symbol
from ..infrastructure.orders import fetch_order_state, is_refusal, make_order_id, post_market_order
from ..infrastructure.quotation import money_value_to_decimal, quotation_to_decimal
from ..infrastructure.tinkoff_client import account_id, tinkoff_client
from ..risk.limits import moscow_day_bounds, update_and_check
from ..risk.position_sizing import calculate_position_size
from ..strategy import (SIGNAL_BUY, ActiveStrategy, NoActiveProfile, StrategyProfile,
                        load_strategy, risk_params, score10, signal_of, stop_take)
from .order_settlement import reject_entry, settle_entry
from .positions import available_rub, securities_balances

log = structlog.get_logger(__name__)

# Цены фьючерсов котируются в пунктах: без стоимости шага цены размер позиции будет неверным.
FUTURES_CLASS_CODES = frozenset({"SPBFUT"})
BAR = timedelta(hours=1)


async def run() -> None:
    cfg = get_settings()
    if not cfg.app.features["enable_trading"]:
        log.debug("trade_initiation.disabled")
        return
    try:
        strategy = await load_strategy()
    except (NoActiveProfile, ValueError) as e:
        # капитал и просадка отслеживаются и без профиля, входы запрещены
        log.error("strategy.invalid", error=str(e))
        strategy = None
    base = strategy.base if strategy else StrategyProfile()
    account = account_id()
    async with tinkoff_client() as client:
        portfolio = await client.operations.get_portfolio(account_id=account)
        equity = money_value_to_decimal(portfolio.total_amount_portfolio)
        halt = await update_and_check(
            account, equity, risk_params(base, cfg.app.risk.min_position_fraction))
        if halt is not None:
            log.warning("trade_initiation.halted", reason=halt)
            return
        if strategy is None:
            return
        if not await market_open(client):
            log.info("trade_initiation.market_closed")
            return
        for inst in cfg.app.instruments:
            try:
                await _maybe_trade(client, inst.symbol, inst.lot_size, equity, account, strategy)
            except Exception as e:
                log.error("trade_initiation.error", symbol=inst.symbol, error=repr(e))


async def latest_signal(symbol: str) -> OscillatorData | None:
    async with session_scope() as s:
        res = await s.execute(
            select(OscillatorData)
            .where(OscillatorData.symbol == symbol)
            .order_by(OscillatorData.timestamp.desc(), OscillatorData.id.desc())
            .limit(1)
        )
        return res.scalar_one_or_none()


async def _maybe_trade(client, symbol: str, configured_lot: int, equity: Decimal,
                       account: str, strategy: ActiveStrategy) -> None:
    cfg = get_settings()
    profile = strategy.for_symbol(symbol)
    signal_row = await latest_signal(symbol)
    if signal_row is None:
        return
    signal = signal_of(signal_row, profile)
    if signal not in SIGNAL_BUY:
        # Короткие позиции не открываются; SELL закрывает длинную позицию в trade_service.
        return
    if not profile.buy_enabled or not strategy.entries_allowed(symbol):
        log.info("trade_initiation.skip_disabled", symbol=symbol, profile=profile.name)
        return
    age = datetime.now(timezone.utc) - (signal_row.timestamp + BAR)
    if age > timedelta(minutes=profile.max_signal_age_minutes):
        log.info("trade_initiation.skip_stale_signal", symbol=symbol, age_min=int(age.total_seconds() // 60))
        return
    atr_value = signal_row.atr
    if profile.stop_mode == "atr" and (atr_value is None or atr_value <= 0):
        log.warning("trade_initiation.no_atr", symbol=symbol)
        return
    if split_symbol(symbol)[1] in FUTURES_CLASS_CODES:
        log.info("trade_initiation.skip_futures", symbol=symbol)
        return
    if await _has_active_trade(symbol):
        log.debug("trade_initiation.skip_active_trade", symbol=symbol)
        return
    open_count = await _active_trades_count()
    if open_count >= profile.max_open_positions:
        log.info("trade_initiation.skip_max_positions", symbol=symbol, open=open_count)
        return

    order_id = make_order_id(
        cfg.app.trading.idempotency_key_prefix, account, symbol,
        signal_row.timestamp.isoformat(), "BUY",
    )
    if await _order_id_used(order_id):
        log.debug("trade_initiation.skip_signal_used", symbol=symbol)
        return

    entries_today = await _entries_since(symbol, moscow_day_bounds(datetime.now(timezone.utc))[0])
    if entries_today >= profile.max_entries_per_symbol_per_day:
        log.info("trade_initiation.skip_daily_entries", symbol=symbol, entries=entries_today)
        return

    instrument = await resolve_instrument(client, symbol)
    if instrument.instrument_type == "futures":
        log.info("trade_initiation.skip_futures", symbol=symbol)
        return
    if not instrument.api_trade_available:
        log.warning("trade_initiation.not_tradable", symbol=symbol)
        return
    if instrument.lot != configured_lot:
        log.warning("trade_initiation.lot_mismatch", symbol=symbol,
                    config=configured_lot, api=instrument.lot)

    positions = await client.operations.get_positions(account_id=account)
    if positions.limits_loading_in_progress:
        log.warning("trade_initiation.positions_loading", symbol=symbol)
        return
    if securities_balances(positions).get(instrument.uid, 0) != 0:
        # Чужая позиция смешалась бы с нашей и сломала сверку.
        log.warning("trade_initiation.skip_existing_position", symbol=symbol)
        return
    cash = available_rub(positions)

    prices_resp = await client.market_data.get_last_prices(instrument_id=[instrument.uid])
    prices = {lp.instrument_uid: quotation_to_decimal(lp.price)
              for lp in prices_resp.last_prices}
    last_price = prices.get(instrument.uid)
    if last_price is None or last_price <= 0:
        log.warning("trade_initiation.no_price", symbol=symbol)
        return

    levels = stop_take(profile, last_price, atr_value)
    if levels is None:
        log.warning("trade_initiation.stop_not_positive", symbol=symbol)
        return
    stop_price, take_price = levels
    risk = risk_params(profile, cfg.app.risk.min_position_fraction)
    sizing = calculate_position_size(
        equity=equity, entry_price=last_price, stop_price=stop_price,
        lot_size=instrument.lot, risk=risk,
    )
    if sizing is None:
        log.info("trade_initiation.skip_sizing", symbol=symbol, equity=str(equity))
        return
    lot_cost = last_price * instrument.lot * (1 + Decimal(str(cfg.app.risk.cash_buffer_pct)))
    affordable = int((cash / lot_cost).to_integral_value(rounding=ROUND_FLOOR)) if cash > 0 else 0
    lots = min(sizing.quantity_lots, affordable)
    if lots < 1:
        log.info("trade_initiation.skip_cash", symbol=symbol, cash=str(cash))
        return
    fraction = (lots * instrument.lot * last_price / equity).quantize(Decimal("0.000001"))
    risk_at_stop = lots * instrument.lot * (last_price - stop_price) / equity

    score = score10(None if signal_row.composite_score is None else float(signal_row.composite_score))
    details = dict(symbol=symbol, signal=signal, score=score, profile=profile.name, qty=lots,
                   price=str(last_price), stop=str(stop_price), take=str(take_price),
                   risk_pct=f"{risk_at_stop:.4%}")
    if cfg.app.features.get("dry_run", False):
        log.info("trade_initiation.dry_run", **details)
        return

    # Намерение фиксируется ДО отправки: при обрыве связи или падении ордер не потеряется.
    trade = OpenTrade(
        symbol=symbol,
        side="LONG",
        quantity_lots=lots,
        entry_price=last_price,
        stop_loss=stop_price,
        take_profit=take_price,
        status=TradeStatus.PENDING_OPEN,
        instrument_uid=instrument.uid,
        lot_size=instrument.lot,
        client_order_id=order_id,
        position_fraction_used=fraction,
        profile_id=profile.id,
        profile_snapshot=profile.model_dump(),
    )
    try:
        async with session_scope() as s:
            s.add(trade)
    except IntegrityError:
        log.warning("trade_initiation.duplicate_intent", symbol=symbol)
        return
    log.info("trade_initiation.submit", **details)
    await _submit_entry(client, trade, account)


async def _submit_entry(client, trade: OpenTrade, account: str) -> None:
    """Отправка ордера. Любая неясность оставляет PENDING_OPEN: её разрешит trade_service."""
    try:
        await post_market_order(
            client, account_id=account, instrument_uid=trade.instrument_uid,
            lots=trade.quantity_lots, is_buy=True, order_id=trade.client_order_id,
            trading=get_settings().app.trading,
        )
    except Exception as e:
        log.error("trade_initiation.post_failed", trade_id=trade.id, error=repr(e))
        if is_refusal(e):
            state = await fetch_order_state(client, account_id=account,
                                            order_id=trade.client_order_id)
            if state is None:
                await reject_entry(trade.id)
            else:
                await settle_entry(trade.id, state)
        return

    state = await fetch_order_state(client, account_id=account, order_id=trade.client_order_id)
    if state is not None:
        await settle_entry(trade.id, state)


async def _has_active_trade(symbol: str) -> bool:
    async with session_scope() as s:
        res = await s.execute(
            select(OpenTrade.id)
            .where(OpenTrade.symbol == symbol, OpenTrade.status.not_in(FINAL_STATUSES))
            .limit(1)
        )
        return res.first() is not None


async def _active_trades_count() -> int:
    async with session_scope() as s:
        return await s.scalar(
            select(func.count(OpenTrade.id)).where(OpenTrade.status.not_in(FINAL_STATUSES))
        ) or 0


async def _entries_since(symbol: str, since: datetime) -> int:
    async with session_scope() as s:
        return await s.scalar(
            select(func.count(OpenTrade.id)).where(
                OpenTrade.symbol == symbol, OpenTrade.created_at >= since,
                OpenTrade.status != TradeStatus.REJECTED)
        ) or 0


async def _order_id_used(order_id: str) -> bool:
    async with session_scope() as s:
        res = await s.execute(
            select(OpenTrade.id).where(OpenTrade.client_order_id == order_id).limit(1)
        )
        return res.first() is not None
