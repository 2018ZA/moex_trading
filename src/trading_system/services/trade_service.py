"""Сопровождение сделок: расчёт ордеров, сверка с биржей, SL/TP, закрытие.

Известные ограничения:
- Сопровождаются только длинные позиции по ценным бумагам (positions.securities).
  Фьючерсы, опционы и шорты не открываются и не сопровождаются.
- SL/TP программные: проверяются при запуске задачи, биржевых стоп-заявок нет.
- Выход по SL/TP и по сигналу SELL выполняется только в окно основной сессии будних дней:
  вне него рыночные заявки не отправляются. Гэп через стоп исполняется по цене открытия.
- Выход по сигналу (профиль: exit_on_sell_signal) — по SELL бара, закрывшегося после входа,
  не старше SIGNAL_EXIT_MAX_AGE (сигнал последнего бара дня исполняется на следующий день).
- RECONCILIATION_NEEDED перепроверяется каждый запуск и возвращается в OPEN, когда позиция
  совпала. Пока не совпала, ордера по сделке не отправляются и новый вход по символу закрыт.
- dry_run: ордера не отправляются и не отменяются, срабатывание SL/TP только логируется.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import structlog
from sqlalchemy import select

from ..config import get_settings
from ..db.models import FINAL_STATUSES, OpenTrade, TradeStatus
from ..db.session import session_scope
from ..infrastructure.orders import (
    cancel_order, fetch_order_state, is_refusal, make_order_id, post_market_order,
    FINAL_ORDER_STATUSES,
)
from ..infrastructure.quotation import quotation_to_decimal
from ..infrastructure.tinkoff_client import account_id, tinkoff_client
from ..market import market_open
from ..strategy import SIGNAL_SELL, ActiveStrategy, NoActiveProfile, load_strategy, signal_of
from .order_settlement import release_close, set_status_if, settle_close, settle_entry
from .positions import securities_balances
from .trade_initiation import latest_signal

log = structlog.get_logger(__name__)

# get_order_state может не возвращать ордера старше суток.
ORDER_HISTORY_WINDOW = timedelta(days=1)
# Покрывает выходные и короткие праздники; более старый сигнал не исполняется.
SIGNAL_EXIT_MAX_AGE = timedelta(days=4)
BAR = timedelta(hours=1)


async def run() -> None:
    cfg = get_settings()
    if not cfg.app.features["enable_trading"]:
        log.debug("trade_service.disabled")
        return

    async with session_scope() as s:
        res = await s.execute(
            select(OpenTrade)
            .where(OpenTrade.status.not_in(FINAL_STATUSES))
            .order_by(OpenTrade.id)
        )
        trades = res.scalars().all()

    if not trades:
        return

    account = account_id()
    async with tinkoff_client() as client:
        pending = [t for t in trades
                   if t.status in (TradeStatus.PENDING_OPEN, TradeStatus.PENDING_CLOSE)]
        for trade in pending:
            await _isolated(trade, _process_pending(client, trade, account))

        held = [t for t in trades
                if t.status in (TradeStatus.OPEN, TradeStatus.RECONCILIATION_NEEDED)]
        if not held:
            return
        positions = await client.operations.get_positions(account_id=account)
        if positions.limits_loading_in_progress:
            log.warning("trade_service.positions_loading")
            return
        balances = securities_balances(positions)

        reconciled = []
        for trade in held:
            try:
                if await _reconcile(trade, balances):
                    reconciled.append(trade)
            except Exception as e:
                log.error("trade_service.error", trade_id=trade.id, error=repr(e))
        if not reconciled or not await market_open(client):
            return
        try:
            strategy = await load_strategy()
        except (NoActiveProfile, ValueError) as e:
            log.error("strategy.invalid", error=str(e))  # стоп-лоссы работают и без профиля
            strategy = None

        response = await client.market_data.get_last_prices(
            instrument_id=[t.instrument_uid for t in reconciled]
        )
        prices = {lp.instrument_uid: quotation_to_decimal(lp.price) for lp in response.last_prices}
        for trade in reconciled:
            await _isolated(trade, _check_exit(client, trade, prices, account, strategy))


async def _isolated(trade: OpenTrade, step) -> None:
    """Ошибка по одной сделке не должна оставлять остальные без стоп-лосса."""
    try:
        await step
    except Exception as e:
        log.error("trade_service.error", trade_id=trade.id, symbol=trade.symbol, error=repr(e))


def _age(moment: datetime) -> timedelta:
    return datetime.now(timezone.utc) - moment


async def _process_pending(client, trade: OpenTrade, account: str) -> None:
    cfg = get_settings()
    dry_run = cfg.app.features.get("dry_run", False)
    timeout = timedelta(seconds=cfg.app.trading.order_state_timeout_sec)
    is_entry = trade.status == TradeStatus.PENDING_OPEN
    order_id = trade.client_order_id if is_entry else trade.close_client_order_id
    age = _age(trade.created_at if is_entry else trade.close_requested_at)

    state = await fetch_order_state(client, account_id=account, order_id=order_id)

    if state is None:
        if age < timeout:
            return
        if is_entry or age >= ORDER_HISTORY_WINDOW:
            # Вход повторно не отправляется: сигнал устарел, а судьба ордера неизвестна.
            log.error("trade.order.unknown", trade_id=trade.id, entry=is_entry)
            await set_status_if(trade.id, trade.status, TradeStatus.RECONCILIATION_NEEDED)
        elif not dry_run and await market_open(client):
            # Тот же order_id: брокер не выставит второй ордер, даже если первый дошёл.
            await _submit_close(client, trade, order_id, account)
        return

    if is_entry:
        await settle_entry(trade.id, state)
    else:
        await settle_close(trade.id, order_id, state)

    # Частично исполненный или зависший вход: снимаем остаток, чтобы исполненное получило стоп.
    # Финальный статус и число лотов будут учтены на следующем запуске.
    if is_entry and not dry_run and state.execution_report_status not in FINAL_ORDER_STATUSES:
        if state.lots_executed > 0 or age >= timeout:
            await cancel_order(client, account_id=account, order_id=order_id)


async def _reconcile(trade: OpenTrade, balances: dict[str, int]) -> bool:
    """True — позиция на бирже совпадает со сделкой и можно проверять SL/TP."""
    if trade.side != "LONG" or not trade.instrument_uid or not trade.lot_size:
        matched, expected, actual = False, None, None
    else:
        expected = (trade.quantity_lots - trade.closed_lots) * trade.lot_size
        actual = balances.get(trade.instrument_uid, 0)
        matched = expected > 0 and actual == expected

    if matched:
        if trade.status == TradeStatus.RECONCILIATION_NEEDED:
            if not await set_status_if(trade.id, trade.status, TradeStatus.OPEN):
                return False
            log.info("trade.reconciliation.restored", trade_id=trade.id)
            trade.status = TradeStatus.OPEN
        return True

    log.error("trade.reconciliation.mismatch", trade_id=trade.id, symbol=trade.symbol,
              expected_units=expected, exchange_units=actual)
    if trade.status == TradeStatus.OPEN:
        await set_status_if(trade.id, TradeStatus.OPEN, TradeStatus.RECONCILIATION_NEEDED)
    return False


async def _sell_signal(trade: OpenTrade, strategy: ActiveStrategy | None) -> bool:
    if strategy is None:
        return False
    profile = strategy.for_symbol(trade.symbol)
    if not profile.exit_on_sell_signal:
        return False
    row = await latest_signal(trade.symbol)
    if row is None:
        return False
    closed = row.timestamp + BAR
    opened = trade.opened_at or trade.created_at
    if closed <= opened or _age(closed) > SIGNAL_EXIT_MAX_AGE:
        return False
    return signal_of(row, profile) in SIGNAL_SELL


async def _check_exit(client, trade: OpenTrade, prices: dict[str, Decimal], account: str,
                      strategy: ActiveStrategy | None) -> None:
    price = prices.get(trade.instrument_uid)
    if price is None or price <= 0:
        log.warning("trade.no_price", trade_id=trade.id, symbol=trade.symbol)
        return

    if trade.stop_loss is not None and price <= trade.stop_loss:
        reason = "SL"
    elif trade.take_profit is not None and price >= trade.take_profit:
        reason = "TP"
    elif await _sell_signal(trade, strategy):
        reason = "SIGNAL"
    else:
        log.debug("trade.in_bounds", trade_id=trade.id, price=str(price))
        return

    log.info("trade.close.triggered", trade_id=trade.id, price=str(price), reason=reason)
    if get_settings().app.features.get("dry_run", False):
        log.info("trade.close.dry_run", trade_id=trade.id, reason=reason)
        return

    order_id = await _mark_pending_close(trade.id, reason)
    if order_id is not None:
        await _submit_close(client, trade, order_id, account)


async def _mark_pending_close(trade_id: int, reason: str) -> str | None:
    """Намерение закрыть фиксируется ДО отправки ордера. Возвращает новый ключ ордера."""
    async with session_scope() as s:
        trade = await s.get(OpenTrade, trade_id, with_for_update=True)
        if trade is None or trade.status != TradeStatus.OPEN:
            return None
        trade.exit_reason = reason
        trade.close_attempt += 1
        order_id = make_order_id(trade.client_order_id, "close", trade.close_attempt)
        trade.status = TradeStatus.PENDING_CLOSE
        trade.close_client_order_id = order_id
        trade.close_exchange_order_id = None
        trade.close_requested_at = datetime.now(timezone.utc)
        return order_id


async def _submit_close(client, trade: OpenTrade, order_id: str, account: str) -> None:
    try:
        await post_market_order(
            client, account_id=account, instrument_uid=trade.instrument_uid,
            lots=trade.quantity_lots - trade.closed_lots, is_buy=False,
            order_id=order_id, trading=get_settings().app.trading,
        )
    except Exception as e:
        log.error("trade.close.post_failed", trade_id=trade.id, error=repr(e))
        if is_refusal(e):
            state = await fetch_order_state(client, account_id=account, order_id=order_id)
            if state is None:
                await release_close(trade.id, order_id)
            else:
                await settle_close(trade.id, order_id, state)
        return

    state = await fetch_order_state(client, account_id=account, order_id=order_id)
    if state is not None:
        await settle_close(trade.id, order_id, state)
