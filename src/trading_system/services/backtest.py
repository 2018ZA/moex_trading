"""Бэктест профиля стратегии по сохранённым сигналам. Реальных ордеров и сделок нет.

Правила повторяют работу в реальном времени:
- сигнал бара известен после его закрытия; вход — по цене открытия следующего бара, и только
  если с закрытия сигнального бара прошло не больше max_signal_age_minutes (поэтому сигнал
  последнего бара дня на следующий день не торгуется);
- стоп и тейк считаются от цены открытия (проценты или ATR сигнального бара) и сдвигаются на
  проскальзывание, как после исполнения реального ордера;
- на каждом баре сначала выходы: гэп через стоп/тейк — по открытию; сигнал SELL предыдущего
  бара (exit_on_sell_signal, не старше 4 дней) — по открытию; затем внутри бара: если задеты
  и стоп, и тейк, считается стоп (худший случай);
- размер, лимит позиций, входы в день, дневная и общая просадка — как в trade_initiation.
  Общий запрет, как в жизни, действует до ручного снятия, то есть до конца прогона.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Optional, Sequence

from sqlalchemy import select

from ..config import BacktestConfig, get_settings
from ..db.models import BacktestRun, BacktestTrade, KlineData, OscillatorData
from ..db.session import session_scope
from ..market import MSK
from ..risk.position_sizing import calculate_position_size
from ..strategy import (SIGNAL_BUY, SIGNAL_SELL, ActiveStrategy, classify, risk_params, score10,
                        stop_take)

HOUR = timedelta(hours=1)
SIGNAL_EXIT_MAX_AGE = timedelta(days=4)
FORWARD_BARS = 9  # один торговый день основной сессии


@dataclass(frozen=True)
class Candle:
    time: datetime
    open: float
    high: float
    low: float
    close: float


@dataclass(frozen=True)
class Signal:
    composite: Optional[float]
    trend: Optional[float]
    families: int
    atr: Optional[float]


@dataclass
class Position:
    symbol: str
    signal_time: datetime
    score: int
    entry_time: datetime
    entry: float
    stop: float
    take: float
    lots: int
    lot_size: int
    commission: float

    @property
    def shares(self) -> int:
        return self.lots * self.lot_size


@dataclass
class Trade:
    position: Position
    exit_time: datetime
    exit: float
    reason: str
    commission: float  # вход + выход

    @property
    def pnl(self) -> float:
        p = self.position
        return (self.exit - p.entry) * p.shares - self.commission

    @property
    def r(self) -> Optional[float]:
        p = self.position
        return (self.exit - p.entry) / (p.entry - p.stop) if p.entry > p.stop else None


@dataclass
class Result:
    trades: list[Trade]
    equity: list[tuple[datetime, float]]
    halts: list[tuple[datetime, str]] = field(default_factory=list)
    metrics: dict = field(default_factory=dict)


def simulate(candles: dict[str, Sequence[Candle]], signals: dict[str, dict[datetime, Signal]],
             strategy: ActiveStrategy, lot_sizes: dict[str, int], cfg: BacktestConfig,
             cash_buffer_pct: float = 0.005, min_position_fraction: float = 0.001) -> Result:
    commission_rate = cfg.commission_pct / 100
    slip = cfg.slippage_pct / 100
    symbols = [s for s in lot_sizes if candles.get(s)]  # порядок — как в конфиге
    by_time: dict[datetime, dict[str, Candle]] = defaultdict(dict)
    for s in symbols:
        for c in candles[s]:
            by_time[c.time][s] = c

    cash = cfg.initial_capital
    positions: dict[str, Position] = {}
    previous: dict[str, tuple[datetime, Signal]] = {}  # сигнал последнего закрытого бара
    marks: dict[str, float] = {}
    entries_today: Counter = Counter()
    trades: list[Trade] = []
    equity_curve: list[tuple[datetime, float]] = []
    halts: list[tuple[datetime, str]] = []
    peak = cfg.initial_capital
    last_equity = cfg.initial_capital
    day = None
    day_open = cfg.initial_capital
    halted_day = False
    halted_total = False

    def close(symbol: str, when: datetime, price: float, reason: str) -> None:
        nonlocal cash
        p = positions.pop(symbol)
        fill = price * (1 - slip)
        fee = fill * p.shares * commission_rate
        cash += fill * p.shares - fee
        trades.append(Trade(p, when, fill, reason, p.commission + fee))

    def value() -> float:
        return cash + sum(p.shares * marks[s] for s, p in positions.items())

    for t in sorted(by_time):
        bars = by_time[t]
        local_day = t.astimezone(MSK).date()
        if local_day != day:
            day, day_open, halted_day = local_day, last_equity, False
            entries_today.clear()
        for s, c in bars.items():
            marks[s] = c.open

        # 1. выходы по цене открытия: гэп через стоп/тейк, затем сигнал SELL
        for s in list(positions):
            if s not in bars:
                continue
            p, o = positions[s], bars[s].open
            if o <= p.stop:
                close(s, t, o, "SL")
            elif o >= p.take:
                close(s, t, o, "TP")
            elif s in previous:
                closed_at, sig = previous[s]
                profile = strategy.for_symbol(s)
                if (profile.exit_on_sell_signal and closed_at > p.entry_time
                        and t - closed_at <= SIGNAL_EXIT_MAX_AGE
                        and classify(sig.composite, sig.trend, sig.families, profile)[0]
                        in SIGNAL_SELL):
                    close(s, t, o, "SIGNAL")

        # 2. просадка, затем входы в порядке конфига
        equity = value()
        peak = max(peak, equity)
        base = strategy.base
        if not halted_total and (peak - equity) / peak >= base.max_total_drawdown_pct / 100:
            halted_total = True
            halts.append((t, "TOTAL"))
        if not halted_day and (day_open - equity) / day_open >= base.max_daily_drawdown_pct / 100:
            halted_day = True
            halts.append((t, "DAILY"))
        if not (halted_total or halted_day):
            for s in symbols:
                if s not in bars or s not in previous or s in positions:
                    continue
                profile = strategy.for_symbol(s)
                closed_at, sig = previous[s]
                if t - closed_at > timedelta(minutes=profile.max_signal_age_minutes):
                    continue
                if classify(sig.composite, sig.trend, sig.families, profile)[0] not in SIGNAL_BUY:
                    continue
                if (not profile.buy_enabled or not strategy.entries_allowed(s)
                        or len(positions) >= profile.max_open_positions
                        or entries_today[s] >= profile.max_entries_per_symbol_per_day):
                    continue
                ref = bars[s].open
                atr = None if sig.atr is None else Decimal(str(sig.atr))
                levels = stop_take(profile, Decimal(str(ref)), atr)
                if levels is None:
                    continue
                stop, take = (float(x) for x in levels)
                sizing = calculate_position_size(
                    equity=Decimal(str(round(equity, 2))), entry_price=Decimal(str(ref)),
                    stop_price=Decimal(str(stop)), lot_size=lot_sizes[s],
                    risk=risk_params(profile, min_position_fraction))
                if sizing is None:
                    continue
                affordable = int(cash / (ref * lot_sizes[s] * (1 + cash_buffer_pct))) if cash > 0 else 0
                lots = min(sizing.quantity_lots, affordable)
                if lots < 1:
                    continue
                fill = ref * (1 + slip)
                fee = fill * lots * lot_sizes[s] * commission_rate
                cash -= fill * lots * lot_sizes[s] + fee
                shift = fill - ref
                positions[s] = Position(s, closed_at - HOUR, score10(sig.composite), t, fill,
                                        stop + shift, take + shift, lots, lot_sizes[s], fee)
                entries_today[s] += 1

        # 3. стоп и тейк внутри бара (в т. ч. бара входа); при обоих — стоп
        for s in list(positions):
            if s not in bars:
                continue
            p, c = positions[s], bars[s]
            if c.low <= p.stop:
                close(s, t, p.stop, "SL")
            elif c.high >= p.take:
                close(s, t, p.take, "TP")

        # 4. закрытие бара: оценка капитала и сигнал для следующего бара
        for s, c in bars.items():
            marks[s] = c.close
            sig = signals.get(s, {}).get(t)
            if sig is None:
                previous.pop(s, None)
            else:
                previous[s] = (t + HOUR, sig)
        last_equity = value()
        equity_curve.append((t, last_equity))

    if by_time:
        end = max(by_time)
        for s in list(positions):
            close(s, end, marks[s], "END")
        equity_curve.append((end + HOUR, cash))
    result = Result(trades, equity_curve, halts)
    result.metrics = metrics(result, candles, cfg)
    return result


def metrics(result: Result, candles: dict[str, Sequence[Candle]], cfg: BacktestConfig) -> dict:
    trades, curve = result.trades, result.equity
    final = curve[-1][1] if curve else cfg.initial_capital
    peak, max_dd = cfg.initial_capital, 0.0
    for _, v in curve:
        peak = max(peak, v)
        max_dd = max(max_dd, (peak - v) / peak)
    wins = [t.pnl for t in trades if t.pnl > 0]
    losses = [t.pnl for t in trades if t.pnl <= 0]
    rs = [t.r for t in trades if t.r is not None]
    holds = [(t.exit_time - t.position.entry_time).total_seconds() / 3600 for t in trades]
    by_symbol: dict[str, dict] = {}
    for t in trades:
        item = by_symbol.setdefault(t.position.symbol, {"trades": 0, "wins": 0, "pnl": 0.0})
        item["trades"] += 1
        item["wins"] += t.pnl > 0
        item["pnl"] = round(item["pnl"] + t.pnl, 2)
    hold = [c[-1].close / c[0].open - 1 for c in candles.values() if c]
    return {
        "initial_capital": cfg.initial_capital,
        "final_capital": round(final, 2),
        "return_pct": round((final / cfg.initial_capital - 1) * 100, 3),
        "max_drawdown_pct": round(max_dd * 100, 3),
        # равные доли во все бумаги: купить в начале периода и держать
        "buy_and_hold_pct": round(sum(hold) / len(hold) * 100, 3) if hold else None,
        "trades": len(trades),
        "win_rate_pct": round(len(wins) / len(trades) * 100, 1) if trades else None,
        "profit_factor": round(sum(wins) / -sum(losses), 3) if sum(losses) < 0 else None,
        "expectancy_rub": round(sum(t.pnl for t in trades) / len(trades), 2) if trades else None,
        "avg_win_rub": round(sum(wins) / len(wins), 2) if wins else None,
        "avg_loss_rub": round(sum(losses) / len(losses), 2) if losses else None,
        "avg_r": round(sum(rs) / len(rs), 3) if rs else None,
        "avg_hold_hours": round(sum(holds) / len(holds), 1) if holds else None,
        "commission_rub": round(sum(t.commission for t in trades), 2),
        "by_reason": dict(Counter(t.reason for t in trades)),
        "by_symbol": by_symbol,
        "halts": dict(Counter(kind for _, kind in result.halts)),
    }


def score_table(candles: dict[str, Sequence[Candle]], signals: dict[str, dict[datetime, Signal]],
                horizon: int = FORWARD_BARS) -> list[dict]:
    """Что происходило с ценой после каждого значения скора: средняя доходность через horizon
    баров и доля роста. Не зависит от профиля — показывает, несёт ли скор информацию."""
    buckets: dict[int, list[float]] = defaultdict(list)
    for symbol, series in candles.items():
        sig = signals.get(symbol, {})
        for i, c in enumerate(series[:-horizon] if horizon < len(series) else []):
            s = sig.get(c.time)
            if s is None or s.composite is None:
                continue
            buckets[score10(s.composite)].append(series[i + horizon].close / c.close - 1)
    return [{"score": k, "bars": len(v), "avg_return_pct": round(sum(v) / len(v) * 100, 3),
             "up_share_pct": round(sum(x > 0 for x in v) / len(v) * 100, 1)}
            for k, v in sorted(buckets.items())]


# --- БД ---

async def load_data(symbols: Sequence[str], since: datetime, until: datetime):
    candles: dict[str, list[Candle]] = {}
    signals: dict[str, dict[datetime, Signal]] = {}
    async with session_scope() as s:
        for symbol in symbols:
            rows = (await s.execute(
                select(KlineData.open_time, KlineData.open_price, KlineData.high_price,
                       KlineData.low_price, KlineData.close_price)
                .where(KlineData.symbol == symbol, KlineData.interval == "1h",
                       KlineData.open_time >= since, KlineData.open_time < until)
                .order_by(KlineData.open_time))).all()
            candles[symbol] = [Candle(r[0], float(r[1]), float(r[2]), float(r[3]), float(r[4]))
                               for r in rows]
            found = (await s.execute(
                select(OscillatorData.timestamp, OscillatorData.composite_score,
                       OscillatorData.trend_score, OscillatorData.details["family_count"],
                       OscillatorData.atr)
                .where(OscillatorData.symbol == symbol, OscillatorData.timestamp >= since,
                       OscillatorData.timestamp < until))).all()
            signals[symbol] = {
                r[0]: Signal(None if r[1] is None else float(r[1]),
                             None if r[2] is None else float(r[2]),
                             int(r[3] or 0), None if r[4] is None else float(r[4]))
                for r in found}
    return candles, signals


async def run_backtest(strategy: ActiveStrategy, since: datetime, until: datetime,
                       symbols: Optional[Sequence[str]] = None, data=None) -> Result:
    cfg = get_settings().app
    lots = {i.symbol: i.lot_size for i in cfg.instruments
            if not symbols or i.symbol in symbols}
    candles, signals = data or await load_data(list(lots), since, until)
    return simulate(candles, signals, strategy, lots, cfg.backtest,
                    cash_buffer_pct=cfg.risk.cash_buffer_pct,
                    min_position_fraction=cfg.risk.min_position_fraction)


async def save_run(result: Result, strategy: ActiveStrategy, since: datetime, until: datetime,
                   scores: list[dict]) -> int:
    params = {"profile": strategy.base.model_dump(), "overrides": strategy.overrides,
              "disabled": sorted(strategy.disabled),
              "backtest": get_settings().app.backtest.model_dump()}
    async with session_scope() as s:
        run = BacktestRun(profile_name=strategy.base.name, date_from=since, date_to=until,
                          params=params, metrics={**result.metrics, "score_table": scores})
        s.add(run)
        await s.flush()
        for t in result.trades:
            p = t.position
            s.add(BacktestTrade(
                run_id=run.id, symbol=p.symbol, signal_time=p.signal_time, score=p.score,
                entry_time=p.entry_time, entry_price=_money(p.entry, 9),
                stop_loss=_money(p.stop, 9), take_profit=_money(p.take, 9),
                exit_time=t.exit_time, exit_price=_money(t.exit, 9), exit_reason=t.reason,
                lots=p.lots, lot_size=p.lot_size, pnl=_money(t.pnl, 2),
                commission=_money(t.commission, 2),
                r_multiple=None if t.r is None else _money(t.r, 3)))
        return run.id


def _money(value: float, digits: int) -> Decimal:
    return Decimal(str(round(value, digits)))
