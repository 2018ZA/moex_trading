"""Шкала скора −10…+10, профили (БД), расчёт истории без заглядывания в будущее, бэктест."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from trading_system.config import BacktestConfig, get_settings
from trading_system.db.models import (BacktestRun, BacktestTrade, OpenTrade, OscillatorData,
                                      ProfileSymbolSetting, StrategyProfileRow)
from trading_system.db.session import session_scope
from trading_system.market import MSK
from trading_system.services import analysis_service, backtest, history
from trading_system.services.backtest import Candle, Signal, simulate
from trading_system.strategy import (ActiveStrategy, NoActiveProfile, StrategyProfile, classify,
                                     load_strategy, score10, stop_take)

from .test_analysis_pipeline import insert_bars, synthetic

# --- шкала скора ---

@pytest.mark.parametrize("composite,score", [
    (0.25, 3), (-0.25, -3), (0.2499, 2), (-0.2499, -2), (0.0, 0), (0.049, 0), (0.05, 1),
    (-0.05, -1), (1.0, 10), (-1.0, -10), (1.7, 10), (None, 0),
])
def test_score_is_integer_from_minus_10_to_10(composite, score):
    assert score10(composite) == score


@pytest.mark.parametrize("level", range(1, 11))
def test_every_score_level_can_be_a_threshold(level):
    p = StrategyProfile(buy_min_score=level, strong_buy_score=10, sell_max_score=-level,
                        strong_sell_score=-10)
    assert classify(level / 10, 0.5, 5, p)[0].endswith("BUY")
    assert classify(-level / 10, -0.5, 5, p)[0].endswith("SELL")
    if level > 1:
        assert classify((level - 1) / 10, 0.5, 5, p)[0] == "NEUTRAL"


def test_stop_take_modes():
    percent = StrategyProfile(stop_loss_pct=2, take_profit_pct=5)
    assert stop_take(percent, Decimal(200), None) == (Decimal(196), Decimal(210))
    atr = StrategyProfile(stop_mode="atr", atr_multiplier=1.5, risk_reward_ratio=2)
    assert stop_take(atr, Decimal(300), Decimal(10)) == (Decimal(285), Decimal(330))
    assert stop_take(atr, Decimal(300), None) is None
    assert stop_take(atr, Decimal(10), Decimal(10)) is None  # стоп ниже нуля


@pytest.mark.parametrize("bad", [
    {"stop_loss_pct": 0}, {"risk_per_trade_pct": 3}, {"max_position_pct": 30},
    {"buy_min_score": 11}, {"sell_max_score": 1}, {"strong_buy_score": 2},
    {"strong_sell_score": -2}, {"stop_mode": "trailing"},
])
def test_profile_validation(bad):
    with pytest.raises(ValidationError):
        StrategyProfile(**bad)


@pytest.mark.parametrize("values", [
    {"stop_loss_pct": 0}, {"risk_per_trade_pct": 2.5}, {"buy_min_score": 0},
    {"sell_max_score": 0}, {"stop_mode": "x"}, {"strong_buy_score": 1},
])
async def test_database_rejects_invalid_manual_edits(db, values):
    """Правка в DBeaver с недопустимым значением не сохраняется."""
    with pytest.raises(IntegrityError):
        async with session_scope() as s:
            await s.execute(update(StrategyProfileRow).values(**values))


async def test_only_one_active_profile(db):
    with pytest.raises(IntegrityError):
        async with session_scope() as s:
            s.add(StrategyProfileRow(name="second", is_active=True))


async def test_load_active_profile_with_overrides(db):
    async with session_scope() as s:
        profile = (await s.execute(select(StrategyProfileRow))).scalar_one()
        s.add(ProfileSymbolSetting(profile_id=profile.id, symbol="VTBR_TQBR", stop_loss_pct=3,
                                   buy_min_score=7))
        s.add(ProfileSymbolSetting(profile_id=profile.id, symbol="SBER_TQBR", enabled=False))
    strategy = await load_strategy()
    vtb = strategy.for_symbol("VTBR_TQBR")
    assert (vtb.stop_loss_pct, vtb.buy_min_score, vtb.strong_buy_score) == (3.0, 7, 7)
    assert strategy.for_symbol("GAZP_TQBR").stop_loss_pct == 2.0
    assert not strategy.entries_allowed("SBER_TQBR") and strategy.entries_allowed("GAZP_TQBR")
    with pytest.raises(NoActiveProfile):
        await load_strategy("нет такого")


# --- история без заглядывания в будущее ---

END = datetime(2026, 11, 27, 16, tzinfo=timezone.utc)


async def test_historical_signal_equals_live_signal(db):
    """Расчёт по истории (в БД есть более поздние бары) совпадает с расчётом «в тот момент»."""
    hourly = synthetic(700, timedelta(hours=1), 0.0008, 5, end=END)
    cut = 650
    moment = hourly[cut - 1].open_time
    day_start = datetime.combine(moment.astimezone(MSK).date(), datetime.min.time(), MSK)
    daily = synthetic(1900, timedelta(days=1), 0.0004, 6,
                      end=day_start.astimezone(timezone.utc) + timedelta(days=3))
    await insert_bars(hourly[:cut], "1h")
    await insert_bars([b for b in daily if b.open_time < day_start], "1d")
    live = await analysis_service.analyze_symbol("SBER_TQBR")

    # «будущее»: дневной бар того же дня и следующих, и следующие часовые бары
    await insert_bars(hourly[cut:], "1h")
    await insert_bars([b for b in daily if b.open_time >= day_start], "1d")
    await history.compute_signals("SBER_TQBR", moment, force=True)
    async with session_scope() as s:
        row = (await s.execute(select(OscillatorData).where(
            OscillatorData.timestamp == moment))).scalar_one()
        total = await s.scalar(select(func.count()).select_from(OscillatorData))
    assert float(row.composite_score) == pytest.approx(live["composite"], abs=1e-4)
    assert row.details["families"] == pytest.approx(live["families"])
    assert row.overall_score == score10(live["composite"])
    assert total == 700 - cut + 1


async def test_history_computes_only_missing_and_creates_no_trades(db):
    await insert_bars(synthetic(300, timedelta(hours=1), 0.001, 1, end=END), "1h")
    since = END - timedelta(days=30)
    assert await history.compute_signals("SBER_TQBR", since) == 300 - 260 + 1
    assert await history.compute_signals("SBER_TQBR", since) == 0
    assert await history.compute_signals("SBER_TQBR", since, force=True) == 41
    async with session_scope() as s:
        assert await s.scalar(select(func.count()).select_from(OpenTrade)) == 0


# --- бэктест ---

DAY = datetime(2026, 11, 26, 9, tzinfo=MSK)
BUY = Signal(composite=0.4, trend=0.5, families=5, atr=2.0)
SELL = Signal(composite=-0.4, trend=-0.5, families=5, atr=2.0)
NOFEE = BacktestConfig(initial_capital=1_000_000, commission_pct=0, slippage_pct=0)


def bars(*ohlc, start=DAY):
    return [Candle(start + timedelta(hours=i), *map(float, x)) for i, x in enumerate(ohlc)]


def run(series, sigs, cfg=NOFEE, symbols=("X",), **profile):
    strategy = ActiveStrategy(StrategyProfile(**profile), {})
    candles = {s: series for s in symbols}
    signals = {s: {series[i].time: sig for i, sig in sigs.items()} for s in symbols}
    return simulate(candles, signals, strategy, {s: 10 for s in symbols}, cfg)


FLAT = (100, 100.5, 99.5, 100)


def test_entry_at_next_open_and_take_profit():
    series = bars(FLAT, (100, 101, 99, 100), (101, 104.5, 100.5, 104))
    r = run(series, {0: BUY})
    (t,) = r.trades
    assert t.position.entry_time == series[1].time and t.position.entry == 100
    assert (t.position.stop, t.position.take) == (98.0, 104.0)
    assert (t.reason, t.exit) == ("TP", 104.0)
    # позиция ограничена 10 % капитала: 100 000 / (100 × 10) = 100 лотов
    assert t.position.lots == 100 and t.pnl == pytest.approx(4000) and t.r == pytest.approx(2)


def test_both_levels_in_one_bar_count_as_stop():
    r = run(bars(FLAT, (100, 106, 97, 100)), {0: BUY})
    assert (r.trades[0].reason, r.trades[0].exit) == ("SL", 98.0)


def test_gap_through_stop_fills_at_open():
    r = run(bars(FLAT, FLAT, (90, 91, 89, 90)), {0: BUY})
    assert (r.trades[0].reason, r.trades[0].exit) == ("SL", 90.0)
    assert r.trades[0].r == pytest.approx(-5)


def test_sell_signal_exits_at_next_open():
    series = bars(FLAT, FLAT, FLAT, (101, 101.5, 100.5, 101))
    r = run(series, {0: BUY, 2: SELL})
    (t,) = r.trades
    assert (t.reason, t.exit, t.exit_time) == ("SIGNAL", 101.0, series[3].time)
    held = run(series, {0: BUY, 2: SELL}, exit_on_sell_signal=False)
    assert held.trades[0].reason == "END"


def test_last_bar_of_day_signal_is_not_traded_next_morning():
    evening = datetime(2026, 11, 26, 18, tzinfo=MSK)
    series = [Candle(evening, *map(float, FLAT)),
              Candle(datetime(2026, 11, 27, 9, tzinfo=MSK), *map(float, FLAT))]
    assert run(series, {0: BUY}).trades == []
    # с большим допустимым возрастом сигнал торгуется — окно задаётся профилем
    assert len(run(series, {0: BUY}, max_signal_age_minutes=1000).trades) == 1


def test_sell_signal_and_neutral_do_not_open_positions():
    r = run(bars(FLAT, FLAT, FLAT), {0: SELL, 1: Signal(0.1, 0.5, 5, 2.0)})
    assert r.trades == [] and r.metrics["final_capital"] == 1_000_000


def test_commission_and_slippage_are_charged_both_sides():
    cfg = BacktestConfig(initial_capital=1_000_000, commission_pct=0.1, slippage_pct=0.5)
    r = run(bars(FLAT, FLAT, FLAT), {0: BUY}, cfg=cfg, stop_loss_pct=10, take_profit_pct=20)
    (t,) = r.trades
    assert t.position.entry == pytest.approx(100.5) and t.exit == pytest.approx(99.5)
    fees = (100.5 + 99.5) * t.position.shares * 0.001
    assert t.commission == pytest.approx(fees)
    assert r.metrics["final_capital"] == pytest.approx(1_000_000 - 1.0 * t.position.shares - fees)
    assert r.metrics["commission_rub"] == pytest.approx(fees, abs=0.01)


def test_max_positions_and_daily_entry_limit():
    series = bars(FLAT, FLAT, FLAT)
    r = run(series, {0: BUY}, symbols=("A", "B", "C"), max_open_positions=2)
    assert sorted(t.position.symbol for t in r.trades) == ["A", "B"]
    # стоп на первом баре входа, новый сигнал в тот же день — второй вход только при лимите 2
    series = bars(FLAT, (100, 100, 97, 100), FLAT, FLAT)
    sigs = {0: BUY, 1: BUY, 2: BUY}
    assert len(run(series, sigs).trades) == 1
    assert len(run(series, sigs, max_entries_per_symbol_per_day=2).trades) == 2


def test_daily_drawdown_blocks_new_entries():
    series = bars(FLAT, FLAT, (60, 61, 59, 60), FLAT, FLAT)
    r = run(series, {0: BUY, 2: BUY, 3: BUY}, max_daily_drawdown_pct=2,
            max_entries_per_symbol_per_day=5)
    assert r.metrics["halts"] == {"DAILY": 1} and len(r.trades) == 1


async def test_run_is_saved_separately_from_real_trades(db):
    r = run(bars(FLAT, FLAT, (101, 104.5, 100.5, 104)), {0: BUY})
    strategy = ActiveStrategy(StrategyProfile(), {})
    table = backtest.score_table({"X": bars(*[FLAT] * 12)},
                                 {"X": {bars(FLAT)[0].time: BUY}})
    assert table == [{"score": 4, "bars": 1, "avg_return_pct": 0.0, "up_share_pct": 0.0}]
    run_id = await backtest.save_run(r, strategy, DAY, DAY + timedelta(days=1), table)
    async with session_scope() as s:
        saved = (await s.execute(select(BacktestRun))).scalar_one()
        trade = (await s.execute(select(BacktestTrade))).scalar_one()
        assert await s.scalar(select(func.count()).select_from(OpenTrade)) == 0
    assert saved.id == run_id and saved.metrics["trades"] == 1
    assert saved.params["backtest"] == get_settings().app.backtest.model_dump()
    assert (trade.exit_reason, trade.score, trade.pnl) == ("TP", 4, Decimal("4000.00"))


async def test_load_data_reads_signals_for_backtest(db):
    await insert_bars(synthetic(280, timedelta(hours=1), 0.001, 2, end=END), "1h")
    await history.compute_signals("SBER_TQBR", END - timedelta(days=30))
    candles, signals = await backtest.load_data(["SBER_TQBR"], END - timedelta(days=30), END)
    assert len(candles["SBER_TQBR"]) == 280 and len(signals["SBER_TQBR"]) == 21
    sample = next(iter(signals["SBER_TQBR"].values()))
    assert sample.families >= 4 and sample.composite is not None and sample.atr > 0
