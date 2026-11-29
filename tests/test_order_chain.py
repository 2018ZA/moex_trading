"""Цепочка «сигнал → ордер → учёт → SL/TP» на настоящей БД и имитации брокера."""
import enum
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace as NS

import pytest
from sqlalchemy import func, select, update
from t_tech.invest.exceptions import AioRequestError
from t_tech.invest.schemas import (
    OrderDirection, OrderExecutionReportStatus as Report, OrderIdType, OrderType, TimeInForceType,
)

from trading_system.config import InstrumentConfig, get_settings
from trading_system.db.models import ProfileSymbolSetting, StrategyProfileRow, AccountEquityHistory, KlineData, OpenTrade, OscillatorData
from trading_system.db.session import session_scope
from trading_system.infrastructure.orders import average_fill_price, is_refusal, make_order_id
from trading_system.services import trade_initiation, trade_service

UID = "e6123145-9665-43e0-8413-cd61b8aa9b13"
SYMBOL = "SBER_TQBR"
LOT = 10
SCORES = {"STRONG BUY": 6, "BUY": 3, "NEUTRAL": 0, "SELL": -3, "STRONG SELL": -6}
COMMISSION = Decimal("0.0005")  # как в песочнице: 0,05 % от суммы


class Code(enum.Enum):
    NOT_FOUND = 5
    INVALID_ARGUMENT = 3
    UNAVAILABLE = 14


def api_error(code, details="error"):
    return AioRequestError(code, details, None)


def money(value):
    value = Decimal(str(value))
    return NS(units=int(value), nano=int((value - int(value)) * 10**9))


class Broker:
    """Имитирует контракт: идемпотентность, статусы, позицию в штуках."""

    def __init__(self):
        self.price = Decimal(300)
        self.units = 0
        self.orders = {}
        self.posted = []
        self.cancelled = []
        self.fill = Report.EXECUTION_REPORT_STATUS_FILL
        self.fill_lots = None
        self.post_error = None  # (исключение, дошёл ли ордер)
        self.loading = False
        self.cash = Decimal(1_000_000)
        self.equity = Decimal(1_000_000)
        self.instrument_type = "share"
        self.instruments = NS(get_instrument_by=self.get_instrument_by)
        self.market_data = NS(get_last_prices=self.get_last_prices)
        self.operations = NS(get_positions=self.get_positions, get_portfolio=self.get_portfolio)

    @property
    def orders_api(self):
        return NS(post_order=self.post_order, get_order_state=self.get_order_state,
                  cancel_order=self.cancel_order)

    async def get_instrument_by(self, *, id_type, class_code, id):
        assert (id, class_code) == ("SBER", "TQBR")
        return NS(instrument=NS(uid=UID, lot=LOT, instrument_type=self.instrument_type,
                                api_trade_available_flag=True))

    async def get_last_prices(self, *, instrument_id):
        assert instrument_id and all(i == UID for i in instrument_id)
        return NS(last_prices=[NS(instrument_uid=UID, price=money(self.price))])

    async def get_positions(self, *, account_id):
        held = [NS(instrument_uid=UID, balance=self.units, blocked=0)] if self.units else []
        cash = [NS(currency="rub", **vars(money(self.cash)))]
        return NS(securities=held, money=cash, blocked=[], limits_loading_in_progress=self.loading)

    async def get_portfolio(self, *, account_id):
        return NS(total_amount_portfolio=money(self.equity))

    async def post_order(self, *, account_id, instrument_id, quantity, direction, order_type,
                         order_id, time_in_force, confirm_margin_trade):
        assert instrument_id == UID
        assert isinstance(direction, OrderDirection)
        assert isinstance(order_type, OrderType)
        assert isinstance(time_in_force, TimeInForceType)
        assert len(order_id) == 36 and str(uuid.UUID(order_id)) == order_id
        if order_id in self.orders:
            raise api_error(Code.INVALID_ARGUMENT, "30057")
        error, delivered = self.post_error or (None, True)
        if delivered:
            lots = quantity if self.fill_lots is None else self.fill_lots
            sign = 1 if direction == OrderDirection.ORDER_DIRECTION_BUY else -1
            self.orders[order_id] = NS(sign=sign, requested=quantity, lots=0, price=self.price,
                                       status=self.fill)
            self.execute(order_id, lots)
            self.posted.append((order_id, direction, quantity))
        if error:
            raise error
        return NS()

    def execute(self, order_id, lots):
        order = self.orders[order_id]
        self.units += order.sign * (lots - order.lots) * LOT
        order.lots = lots

    async def get_order_state(self, *, account_id, order_id, order_id_type):
        assert order_id_type == OrderIdType.ORDER_ID_TYPE_REQUEST
        if order_id not in self.orders:
            raise api_error(Code.NOT_FOUND, "50005")
        order = self.orders[order_id]
        stages = [NS(price=money(order.price), quantity=order.lots)] if order.lots else []
        return NS(order_id="exchange-1", execution_report_status=order.status,
                  lots_executed=order.lots, stages=stages,
                  executed_order_price=money(order.price * order.lots * LOT),
                  executed_commission=money(order.price * order.lots * LOT * COMMISSION))

    async def cancel_order(self, *, account_id, order_id, order_id_type):
        self.cancelled.append(order_id)
        self.orders[order_id].status = Report.EXECUTION_REPORT_STATUS_CANCELLED


@pytest.fixture
def features():
    values = get_settings().app.features
    saved = dict(values)
    values.update(enable_trading=True, dry_run=False)
    yield values
    values.clear()
    values.update(saved)


@pytest.fixture
def broker(monkeypatch, features):
    monkeypatch.setattr(get_settings().app, "instruments",
                        [InstrumentConfig(symbol=SYMBOL, lot_size=LOT)])
    fake = Broker()
    client = NS(instruments=fake.instruments, market_data=fake.market_data,
                operations=fake.operations, orders=fake.orders_api)

    @asynccontextmanager
    async def factory():
        yield client

    monkeypatch.setattr(trade_initiation, "tinkoff_client", factory)
    monkeypatch.setattr(trade_service, "tinkoff_client", factory)
    fake.market_is_open = True

    async def market_open(_client, now=None):
        return fake.market_is_open

    monkeypatch.setattr(trade_initiation, "market_open", market_open)
    monkeypatch.setattr(trade_service, "market_open", market_open)
    return fake


async def set_profile(**values):
    async with session_scope() as s:
        await s.execute(update(StrategyProfileRow).where(StrategyProfileRow.name == "default")
                        .values(**values))


@pytest.fixture
async def db(db):
    """Цепочка ордеров проверяется на стопе 1.5×ATR; процентный режим — отдельными тестами."""
    await set_profile(stop_mode="atr")


def bar_time(hour=7):
    """hour=7 — последний закрытый бар, 8 — следующий за ним."""
    current = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    return current - timedelta(hours=1) + timedelta(hours=hour - 7)


async def add_signal(signal="BUY", hour=7, atr=Decimal(3), moment=None, symbol=SYMBOL):
    moment = moment or bar_time(hour)
    async with session_scope() as s:
        bar = KlineData(symbol=symbol, open_time=moment, close_time=moment + timedelta(hours=1),
                        open_price=300, high_price=301, low_price=299, close_price=300, volume=1)
        s.add(bar)
        await s.flush()
        s.add(OscillatorData(
            kline_id=bar.id, symbol=symbol, timestamp=moment, atr=atr,
            rsi=50, rsi_signal="neutral", macd_line=0, macd_signal="neutral",
            stoch_k=50, stoch_signal="neutral", cci=0, cci_signal="neutral",
            williams_r=-50, wr_signal="neutral", mfi=50, mfi_signal="neutral",
            uo=50, uo_signal="neutral", bb_position="between", bb_signal="neutral",
            overall_score=SCORES[signal], overall_signal=signal,
            composite_score=Decimal(SCORES[signal]) / 10,
            trend_score=Decimal("0.5") if SCORES[signal] > 0 else Decimal("-0.5"),
            details={"family_count": 5}))


async def enter(broker):
    await trade_initiation.run()


async def all_trades():
    async with session_scope() as s:
        return (await s.execute(select(OpenTrade).order_by(OpenTrade.id))).scalars().all()


async def the_trade():
    rows = await all_trades()
    assert len(rows) == 1
    return rows[0]


async def make_old(delta=timedelta(minutes=5)):
    past = datetime.now(timezone.utc) - delta
    async with session_scope() as s:
        await s.execute(update(OpenTrade).values(created_at=past, close_requested_at=past))


def sells(broker):
    return [o for o in broker.posted if o[1] == OrderDirection.ORDER_DIRECTION_SELL]


# --- чистые функции ---

def test_order_id_is_deterministic_uuid():
    first = make_order_id("tsys", "acc", SYMBOL, "bar", "BUY")
    assert first == make_order_id("tsys", "acc", SYMBOL, "bar", "BUY")
    assert first != make_order_id("tsys", "acc", SYMBOL, "bar2", "BUY")
    assert len(first) == 36


def test_average_price_is_per_unit_not_order_total():
    staged = NS(stages=[NS(price=money(300), quantity=1), NS(price=money(303), quantity=2)],
                lots_executed=3, executed_order_price=money(9060))
    assert average_fill_price(staged, LOT) == Decimal(302)
    # без stages: средняя цена позиции важнее неоднозначной суммы ордера
    avg_only = NS(stages=[], lots_executed=3, average_position_price=money(301),
                  executed_order_price=money(9060))
    assert average_fill_price(avg_only, LOT) == Decimal(301)
    total_only = NS(stages=[], lots_executed=3, average_position_price=money(0),
                    executed_order_price=money(9060))
    assert average_fill_price(total_only, LOT) == Decimal(302)
    nothing = NS(stages=[], lots_executed=0, average_position_price=money(301),
                 executed_order_price=money(0))
    assert average_fill_price(nothing, LOT) is None


def test_duplicate_is_not_a_refusal():
    assert is_refusal(api_error(Code.INVALID_ARGUMENT, "30079"))
    assert not is_refusal(api_error(Code.INVALID_ARGUMENT, "30057"))
    assert not is_refusal(api_error(Code.UNAVAILABLE))
    assert not is_refusal(TimeoutError())


# --- вход ---

async def test_filled_entry_is_saved_with_fill_price(db, broker):
    await add_signal()
    await enter(broker)
    trade = await the_trade()
    assert (trade.status, trade.quantity_lots, trade.instrument_uid) == ("OPEN", 33, UID)
    assert trade.entry_price == 300
    assert (trade.stop_loss, trade.take_profit) == (Decimal("295.5"), Decimal(309))
    assert trade.exchange_order_id == "exchange-1"
    assert trade.client_order_id == broker.posted[0][0]


async def test_stops_shift_to_actual_fill_price(db, broker):
    await add_signal()
    async with trade_initiation.tinkoff_client() as client:
        original = client.orders.post_order

        async def slipped(**kw):
            broker.price = Decimal(301)  # цена ушла между расчётом и исполнением
            return await original(**kw)

        client.orders.post_order = slipped
    await enter(broker)
    trade = await the_trade()
    assert (trade.entry_price, trade.stop_loss, trade.take_profit) == (
        301, Decimal("296.5"), Decimal(310))


async def test_no_second_order_for_active_trade_or_new_bar(db, broker):
    await add_signal()
    await enter(broker)
    await enter(broker)
    await add_signal(hour=8)
    await enter(broker)
    assert len(broker.posted) == 1


async def test_same_bar_is_not_traded_again_after_close(db, broker):
    await add_signal()
    await enter(broker)
    broker.price = Decimal(250)
    await trade_service.run()
    broker.price = Decimal(300)
    await enter(broker)
    assert len(broker.posted) == 2  # вход и выход, без повторного входа


async def test_rejected_entry(db, broker):
    broker.fill, broker.fill_lots = Report.EXECUTION_REPORT_STATUS_REJECTED, 0
    await add_signal()
    await enter(broker)
    assert (await the_trade()).status == "REJECTED"


async def test_refused_post_marks_rejected(db, broker):
    broker.post_error = (api_error(Code.INVALID_ARGUMENT, "30042"), False)
    await add_signal()
    await enter(broker)
    assert (await the_trade()).status == "REJECTED"


async def test_lost_response_is_recovered_without_resending(db, broker):
    broker.post_error = (api_error(Code.UNAVAILABLE), True)
    await add_signal()
    await enter(broker)
    assert (await the_trade()).status == "PENDING_OPEN"
    await enter(broker)
    await trade_service.run()
    assert (await the_trade()).status == "OPEN"
    assert len(broker.posted) == 1


async def test_unknown_entry_needs_reconciliation_and_blocks_symbol(db, broker):
    broker.post_error = (api_error(Code.UNAVAILABLE), False)
    await add_signal()
    await enter(broker)
    await trade_service.run()
    assert (await the_trade()).status == "PENDING_OPEN"
    await make_old()
    await trade_service.run()
    assert (await the_trade()).status == "RECONCILIATION_NEEDED"
    await trade_service.run()
    broker.post_error = None
    await add_signal(hour=8)
    await enter(broker)
    assert broker.posted == []


async def test_partial_entry_is_cancelled_then_protected(db, broker):
    broker.fill, broker.fill_lots = Report.EXECUTION_REPORT_STATUS_PARTIALLYFILL, 10
    await add_signal()
    await enter(broker)
    assert (await the_trade()).status == "PENDING_OPEN"
    await trade_service.run()
    assert len(broker.cancelled) == 1
    await trade_service.run()
    trade = await the_trade()
    assert (trade.status, trade.quantity_lots) == ("OPEN", 10)


@pytest.mark.parametrize("setup", ["short", "foreign_position", "futures", "loading"])
async def test_entry_guards(db, broker, setup):
    await add_signal("SELL" if setup == "short" else "BUY")
    if setup == "foreign_position":
        broker.units = 100
    if setup == "futures":
        broker.instrument_type = "futures"
    if setup == "loading":
        broker.loading = True
    await enter(broker)
    assert broker.posted == [] and await all_trades() == []


async def test_dry_run_writes_nothing(db, broker, features):
    features["dry_run"] = True
    await add_signal()
    await enter(broker)
    assert broker.posted == [] and await all_trades() == []


# --- сопровождение ---

async def opened(broker):
    await add_signal()
    await enter(broker)


@pytest.mark.parametrize("price", ["295.5", "250", "309", "320"])
async def test_stop_loss_and_take_profit_close_position(db, broker, price):
    await opened(broker)
    broker.price = Decimal(price)
    await trade_service.run()
    trade = await the_trade()
    assert (trade.status, trade.closed_lots) == ("CLOSED", 33)
    assert broker.units == 0 and len(sells(broker)) == 1
    # итог сделки для статистики
    assert trade.exit_reason == ("SL" if Decimal(price) <= trade.stop_loss else "TP")
    assert trade.exit_price == Decimal(price)
    assert trade.opened_at is not None and trade.closed_at >= trade.opened_at
    entry_fee = Decimal(300) * 33 * LOT * COMMISSION
    assert trade.commission == entry_fee + Decimal(price) * 33 * LOT * COMMISSION


async def test_price_inside_bounds_keeps_position(db, broker):
    await opened(broker)
    await trade_service.run()
    assert (await the_trade()).status == "OPEN" and sells(broker) == []


async def test_rejected_close_stays_open_and_retries_with_new_id(db, broker):
    await opened(broker)
    broker.price = Decimal(250)
    broker.fill, broker.fill_lots = Report.EXECUTION_REPORT_STATUS_REJECTED, 0
    await trade_service.run()
    assert (await the_trade()).status == "OPEN"
    broker.fill, broker.fill_lots = Report.EXECUTION_REPORT_STATUS_FILL, None
    await trade_service.run()
    assert (await the_trade()).status == "CLOSED"
    assert len({o[0] for o in sells(broker)}) == 2


async def test_partial_close_sells_only_remainder_next_time(db, broker):
    await opened(broker)
    broker.price = Decimal(250)
    broker.fill, broker.fill_lots = Report.EXECUTION_REPORT_STATUS_CANCELLED, 13
    await trade_service.run()
    trade = await the_trade()
    assert (trade.status, trade.closed_lots) == ("OPEN", 13)
    assert trade.exit_price == Decimal(250)
    broker.price = Decimal(240)
    broker.fill, broker.fill_lots = Report.EXECUTION_REPORT_STATUS_FILL, None
    await trade_service.run()
    assert [o[2] for o in sells(broker)] == [33, 20]
    trade = await the_trade()
    assert trade.status == "CLOSED" and broker.units == 0
    # средняя цена выхода взвешена по лотам обоих закрывающих ордеров
    assert trade.exit_price == ((Decimal(250) * 13 + Decimal(240) * 20) / 33).quantize(Decimal("1e-9"))
    assert trade.exit_reason == "SL"


async def test_working_close_is_not_duplicated_and_settles_once(db, broker):
    await opened(broker)
    broker.price = Decimal(250)
    broker.fill, broker.fill_lots = Report.EXECUTION_REPORT_STATUS_NEW, 0
    for _ in range(3):
        await trade_service.run()
    assert len(sells(broker)) == 1
    order_id = sells(broker)[0][0]
    broker.execute(order_id, 33)
    broker.orders[order_id].status = Report.EXECUTION_REPORT_STATUS_FILL
    await trade_service.run()
    await trade_service.run()
    trade = await the_trade()
    assert (trade.status, trade.closed_lots) == ("CLOSED", 33)


async def test_undelivered_close_is_resent_with_same_id(db, broker):
    await opened(broker)
    broker.price = Decimal(250)
    broker.post_error = (api_error(Code.UNAVAILABLE), False)
    await trade_service.run()
    saved = (await the_trade()).close_client_order_id
    broker.post_error = None
    await make_old()
    await trade_service.run()
    assert sells(broker)[0][0] == saved
    assert (await the_trade()).status == "CLOSED"


async def test_duplicate_without_report_never_creates_second_sell(db, broker):
    await opened(broker)
    broker.price = Decimal(250)
    broker.post_error = (api_error(Code.INVALID_ARGUMENT, "30057"), False)
    await trade_service.run()
    await make_old()
    await trade_service.run()
    trade = await the_trade()
    assert trade.status == "PENDING_CLOSE" and trade.close_attempt == 1


async def test_reconciliation_recovers_and_uses_fresh_close_id(db, broker):
    await opened(broker)
    broker.price = Decimal(250)
    broker.post_error = (api_error(Code.UNAVAILABLE), False)
    await trade_service.run()
    first = (await the_trade()).close_client_order_id
    await make_old(timedelta(days=2))
    broker.post_error = None
    await trade_service.run()  # старше окна истории: на ручную/повторную сверку
    await trade_service.run()  # позиция совпала: восстановление и новое закрытие
    assert sells(broker)[0][0] != first
    assert (await the_trade()).status == "CLOSED"


@pytest.mark.parametrize("units", [0, 33, 320, 340])
async def test_mismatch_blocks_orders_then_recovers(db, broker, units):
    await opened(broker)
    broker.units, broker.price = units, Decimal(250)
    await trade_service.run()
    assert (await the_trade()).status == "RECONCILIATION_NEEDED" and sells(broker) == []
    broker.units = 330
    await trade_service.run()
    assert (await the_trade()).status == "CLOSED"


async def test_error_on_one_trade_does_not_block_others(db, broker, monkeypatch):
    await opened(broker)
    async with session_scope() as s:
        s.add(OpenTrade(symbol="BAD_TQBR", side="LONG", quantity_lots=1, entry_price=1,
                        stop_loss=1, take_profit=2, status="PENDING_OPEN",
                        client_order_id=str(uuid.uuid4()), position_fraction_used=Decimal("0.1")))
    original = trade_service.fetch_order_state

    async def failing(client, *, account_id, order_id):
        if order_id != broker.posted[0][0] and order_id not in broker.orders:
            raise RuntimeError("boom")
        return await original(client, account_id=account_id, order_id=order_id)

    monkeypatch.setattr(trade_service, "fetch_order_state", failing)
    broker.price = Decimal(250)
    await trade_service.run()
    assert sells(broker), "стоп по исправной сделке должен отправиться"


async def test_dry_run_does_not_close_real_records(db, broker, features):
    await opened(broker)
    features["dry_run"] = True
    broker.price = Decimal(250)
    await trade_service.run()
    assert (await the_trade()).status == "OPEN" and sells(broker) == []


# --- риск при входе ---

async def test_stale_signal_is_not_traded(db, broker):
    await add_signal(moment=bar_time() - timedelta(hours=2))
    await enter(broker)
    assert broker.posted == [] and await all_trades() == []


async def test_signal_without_atr_is_not_traded(db, broker):
    await add_signal(atr=None)
    await enter(broker)
    assert broker.posted == []


async def test_stop_uses_signal_atr(db, broker):
    await add_signal(atr=Decimal(10))
    await enter(broker)
    trade = await the_trade()
    assert (trade.stop_loss, trade.take_profit) == (Decimal(285), Decimal(330))
    # риск 1 % / стоп 5 % = 20 % капитала, ограничено 10 %: 100 000 / 3000 = 33 лота
    assert trade.quantity_lots == 33


async def test_cash_limits_position_size(db, broker):
    broker.cash = Decimal(31_000)  # 31 000 / (3000 × 1.005) = 10 лотов
    await add_signal()
    await enter(broker)
    trade = await the_trade()
    assert trade.quantity_lots == 10
    assert trade.position_fraction_used == Decimal("0.030000")


async def test_no_cash_no_entry(db, broker):
    broker.cash = Decimal(2_000)
    await add_signal()
    await enter(broker)
    assert broker.posted == []


async def test_max_open_positions(db, broker):
    await set_profile(max_open_positions=1)
    async with session_scope() as s:
        s.add(OpenTrade(symbol="GAZP_TQBR", side="LONG", quantity_lots=1, entry_price=1,
                        stop_loss=1, take_profit=2, status="OPEN",
                        client_order_id=str(uuid.uuid4()), position_fraction_used=Decimal("0.1")))
    await add_signal()
    await enter(broker)
    assert broker.posted == []


async def test_drawdown_halt_blocks_entries(db, broker):
    await enter(broker)  # сигнала нет: только запись капитала 1 000 000
    broker.equity = Decimal(900_000)  # −10 % за день
    await add_signal()
    await enter(broker)
    assert broker.posted == [] and await all_trades() == []
    broker.equity = Decimal(1_000_000)
    await enter(broker)
    assert broker.posted == [], "дневной запрет не снимается восстановлением в тот же день"


async def test_drawdown_halt_keeps_stop_loss(db, broker):
    await opened(broker)
    broker.equity = Decimal(900_000)
    await enter(broker)
    broker.price = Decimal(250)
    await trade_service.run()
    assert len(sells(broker)) == 1 and (await the_trade()).status == "CLOSED"


# --- профиль стратегии и часы биржи ---

async def test_percent_stop_and_take_from_profile(db, broker):
    await set_profile(stop_mode="percent", stop_loss_pct=2, take_profit_pct=5)
    await add_signal(atr=None)  # процентному режиму ATR не нужен
    await enter(broker)
    trade = await the_trade()
    assert (trade.stop_loss, trade.take_profit) == (Decimal(294), Decimal(315))
    assert trade.profile_snapshot["name"] == "default" and trade.profile_id is not None
    assert trade.profile_snapshot["take_profit_pct"] == 5


async def test_profile_threshold_applies_to_stored_signal(db, broker):
    """Сигнал пересчитывается по действующему профилю: повышенный порог отменяет вход."""
    await set_profile(buy_min_score=4, strong_buy_score=5)
    await add_signal("BUY")  # скор +3
    await enter(broker)
    assert broker.posted == []
    await set_profile(buy_min_score=3)
    await enter(broker)
    assert len(broker.posted) == 1


async def test_symbol_override_disables_and_changes_stop(db, broker):
    async with session_scope() as s:
        profile = (await s.execute(select(StrategyProfileRow))).scalar_one()
        s.add(ProfileSymbolSetting(profile_id=profile.id, symbol=SYMBOL, enabled=False))
    await add_signal()
    await enter(broker)
    assert broker.posted == []
    async with session_scope() as s:
        await s.execute(update(ProfileSymbolSetting).values(enabled=True, stop_loss_pct=1))
    await set_profile(stop_mode="percent", take_profit_pct=4)
    await enter(broker)
    assert (await the_trade()).stop_loss == Decimal(297)


async def test_buy_disabled_and_no_active_profile(db, broker):
    await set_profile(buy_enabled=False)
    await add_signal()
    await enter(broker)
    await set_profile(buy_enabled=True, is_active=False)
    await enter(broker)
    assert broker.posted == []
    async with session_scope() as s:  # капитал всё равно записан
        assert await s.scalar(select(func.count()).select_from(AccountEquityHistory)) == 2


async def test_no_entry_when_market_closed(db, broker):
    broker.market_is_open = False
    await add_signal()
    await enter(broker)
    assert broker.posted == [] and await all_trades() == []


async def test_stop_waits_for_open_market(db, broker):
    await opened(broker)
    broker.price = Decimal(250)
    broker.market_is_open = False
    await trade_service.run()
    assert sells(broker) == [] and (await the_trade()).status == "OPEN"
    broker.market_is_open = True
    await trade_service.run()
    assert (await the_trade()).status == "CLOSED"


async def test_daily_entry_limit(db, broker):
    await opened(broker)
    broker.price = Decimal(250)
    await trade_service.run()
    assert (await the_trade()).status == "CLOSED"
    broker.price = Decimal(300)
    await add_signal(hour=8, moment=bar_time() + timedelta(minutes=1))
    await enter(broker)
    assert len(await all_trades()) == 1
    await set_profile(max_entries_per_symbol_per_day=2)
    await enter(broker)
    assert len(await all_trades()) == 2


async def _backdate_entry(hours=3):
    async with session_scope() as s:
        past = datetime.now(timezone.utc) - timedelta(hours=hours)
        await s.execute(update(OpenTrade).values(opened_at=past, created_at=past))


@pytest.mark.parametrize("exit_enabled", [True, False])
async def test_sell_signal_closes_long(db, broker, exit_enabled):
    await opened(broker)
    await _backdate_entry()
    await set_profile(exit_on_sell_signal=exit_enabled)
    await add_signal("SELL", moment=bar_time() + timedelta(minutes=1))
    await trade_service.run()
    trade = await the_trade()
    if exit_enabled:
        assert (trade.status, trade.exit_reason) == ("CLOSED", "SIGNAL") and broker.units == 0
    else:
        assert trade.status == "OPEN" and sells(broker) == []


async def test_sell_signal_from_before_entry_is_ignored(db, broker):
    await opened(broker)
    # самый свежий сигнал — SELL, но его бар закрылся раньше входа
    await add_signal("SELL", moment=bar_time() + timedelta(minutes=1))
    closed = bar_time() + timedelta(hours=1, minutes=1)
    async with session_scope() as s:
        await s.execute(update(OpenTrade).values(opened_at=closed + timedelta(minutes=1)))
    await trade_service.run()
    assert sells(broker) == [] and (await the_trade()).status == "OPEN"


# --- сквозной конвейер ---

@pytest.mark.parametrize("drift", [0.003, -0.003])
async def test_pipeline_end_to_end(db, broker, monkeypatch, drift):
    """Свечи → анализ → вход за один запуск; вход согласован с сигналом."""
    import math

    from t_tech.invest import CandleInterval

    from trading_system.services import data_service, pipeline

    monkeypatch.setattr(data_service, "tinkoff_client", trade_initiation.tinkoff_client)
    monkeypatch.setattr(data_service, "_depth_checked", set())
    monkeypatch.setattr(get_settings().app.data_service, "request_pause_seconds", 0)
    # прогон идёт по реальному времени: фильтр сессии проверяется в test_market/test_data
    monkeypatch.setattr(data_service, "is_session_bar", lambda t: True)
    now = datetime.now(timezone.utc)

    def price_at(t):
        # Тренд только за последние 1000 часов: иначе за 5 лет цена уйдёт за пределы Numeric(20, 9).
        hours = max((t - now).total_seconds() / 3600, -1000)
        return 300 * math.exp(drift * hours) * (1 + 0.004 * math.sin(hours / 3))

    async def get_candles(*, instrument_id, from_, to, interval, candle_source_type):
        assert instrument_id == SYMBOL and interval == CandleInterval.CANDLE_INTERVAL_HOUR
        step = timedelta(hours=1)
        t = from_.replace(minute=0, second=0, microsecond=0)
        candles = []
        while t < to:
            o, c = price_at(t), price_at(t + step)
            q = lambda x: money(round(x, 4))  # noqa: E731
            candles.append(NS(time=t, open=q(o), close=q(c), high=q(max(o, c) * 1.001),
                              low=q(min(o, c) * 0.999), volume=100, is_complete=t + step <= now))
            t += step
        return NS(candles=candles)

    broker.market_data.get_candles = get_candles
    broker.price = Decimal(str(round(price_at(now), 4)))
    await pipeline.run_hourly()

    async with session_scope() as s:
        counts = dict((await s.execute(
            select(KlineData.interval, func.count()).group_by(KlineData.interval))).all())
        row = (await s.execute(select(OscillatorData))).scalar_one()
    assert counts["1h"] >= 1890 * 24 - 48 and counts["1d"] >= 1880
    assert now - row.timestamp < timedelta(hours=2)
    assert row.details["family_count"] == 5 and row.pivots["valid_horizons"] == 14
    trades = await all_trades()
    if "BUY" in row.overall_signal:
        assert len(trades) == 1 and trades[0].status == "OPEN"
    else:
        assert trades == [] and broker.posted == []
    assert ("BUY" in row.overall_signal) == (drift > 0)
