"""Модель балла, загрузка свечей, сохранение анализа и лимиты риска."""
import random
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace as NS

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select

from trading_system.config import (
    AnalysisConfig, CandleSeriesConfig, DataServiceConfig, RiskConfig, get_settings,
)
from trading_system.db.models import AccountEquityHistory, KlineData, OscillatorData, RiskHalt
from trading_system.db.session import session_scope
from trading_system.risk import limits
from trading_system.services import analysis_service, data_service
from trading_system.services.analysis.catalog import FAMILIES, INDICATORS, resolve
from trading_system.services.analysis.pivots import Bar

END = datetime(2026, 11, 27, 12, tzinfo=timezone.utc)


def synthetic(n, step, drift, seed, end=END):
    rnd = random.Random(seed)
    p, out = 100.0, []
    for i in range(n):
        o = p
        p *= 1 + drift + rnd.gauss(0, 0.006)
        t = end - (n - i) * step
        out.append(Bar(t, t + step, o, max(o, p) * 1.002, min(o, p) * 0.998, p,
                       float(rnd.randint(100, 1000))))
    return out


def cfg_with(**changes) -> AnalysisConfig:
    data = get_settings().app.analysis.model_dump()
    data.update(changes)
    return AnalysisConfig(**data)


def evaluate(drift, seed=1, cfg=None):
    hourly = synthetic(600, timedelta(hours=1), drift, seed)
    daily = synthetic(1900, timedelta(days=1), drift / 4, seed + 1, end=END.replace(hour=0))
    return analysis_service.evaluate(hourly, daily, cfg or get_settings().app.analysis)


# --- модель балла ---

def test_every_indicator_and_horizon_is_computed():
    r = evaluate(0.001)
    errors = {k: v["error"] for k, v in r["indicators"].items() if "error" in v}
    assert errors == {}
    assert set(r["indicators"]) == set(INDICATORS)
    assert r["pivots"]["valid_horizons"] == 14
    assert all(r["families"][f] is not None for f in FAMILIES)
    assert -1 <= r["composite"] <= 1


def test_flat_market_is_neutral():
    flat = [Bar(END - timedelta(hours=600 - i), END - timedelta(hours=599 - i),
                100, 100, 100, 100, 0) for i in range(600)]
    daily = [Bar(END - timedelta(days=1900 - i), END - timedelta(days=1899 - i),
                 100, 100, 100, 100, 0) for i in range(1900)]
    r = analysis_service.evaluate(flat, daily, get_settings().app.analysis)
    assert r["signal"] == "NEUTRAL" and r["composite"] == 0
    assert all(v.get("vote") in (0, None) for v in r["indicators"].values())


def test_trend_direction_is_reflected():
    assert evaluate(0.004)["families"]["trend"] > 0.5
    assert evaluate(-0.004)["families"]["trend"] < -0.5


def test_duplicate_williams_r_has_no_weight():
    base = evaluate(0.001)
    changed = cfg_with(indicators={"williams_r": {"weight": 0, "period": 5}})
    assert evaluate(0.001, cfg=changed)["composite"] == base["composite"]
    weighted = cfg_with(indicators={"williams_r": {"weight": 1}})
    assert evaluate(0.001, cfg=weighted)["families"]["oscillators"] != base["families"]["oscillators"]


def test_family_average_bounds_related_indicators():
    """Добавленный вес одному осциллятору не выводит балл семейства за [-1; 1]."""
    heavy = cfg_with(indicators={"rsi": {"weight": 50}})
    r = evaluate(0.002, cfg=heavy)
    assert -1 <= r["families"]["oscillators"] <= 1
    assert abs(r["families"]["oscillators"] - r["indicators"]["rsi"]["vote"]) < 0.1


@pytest.mark.parametrize("composite,trend,families,expected", [
    (0.6, 0.5, 5, ("STRONG BUY", None)),
    (0.3, 0.5, 5, ("BUY", None)),
    (0.3, 0.05, 5, ("NEUTRAL", "against_trend")),
    (0.3, None, 4, ("NEUTRAL", "against_trend")),
    (-0.3, 0.2, 5, ("NEUTRAL", "against_trend")),
    (-0.6, -0.5, 5, ("STRONG SELL", None)),
    (0.9, 0.9, 3, ("NEUTRAL", "insufficient_families")),
    (0.1, 0.9, 5, ("NEUTRAL", None)),
])
def test_classify(composite, trend, families, expected):
    assert analysis_service.classify(composite, trend, families,
                                     get_settings().app.analysis) == expected


def test_trend_filter_can_be_disabled():
    cfg = cfg_with(trend_filter={"enabled": False, "min_trend_score": 0.1})
    assert analysis_service.classify(0.3, -0.9, 5, cfg) == ("BUY", None)


# --- валидация конфига ---

def test_config_rejects_unknown_indicator_and_bad_params():
    with pytest.raises(ValidationError):
        cfg_with(indicators={"rsii": {}})
    with pytest.raises(ValidationError):
        cfg_with(indicators={"rsi": {"periodd": 3}})
    with pytest.raises(ValueError):
        resolve({"rsi": {"weight": -1}})


def test_config_rejects_unordered_thresholds_and_bad_horizon():
    with pytest.raises(ValidationError):
        cfg_with(score_thresholds={"strong_buy": 0.2, "buy": 0.3, "sell": -0.3, "strong_sell": -0.5})
    pivots = get_settings().app.analysis.pivots.model_dump()
    pivots["horizons"] = [{"name": "x", "bars": 1, "days": 1}]
    with pytest.raises(ValidationError):
        cfg_with(pivots=pivots)


def test_config_enforces_candle_api_limits():
    with pytest.raises(ValidationError):
        CandleSeriesConfig(candle_interval="CANDLE_INTERVAL_HOUR", history_days=90, chunk_days=91)
    with pytest.raises(ValidationError):
        CandleSeriesConfig(candle_interval="CANDLE_INTERVAL_HOUR", history_days=90, chunk_days=101)
    with pytest.raises(ValidationError):
        DataServiceConfig(series={"1h": {"candle_interval": "CANDLE_INTERVAL_DAY",
                                         "history_days": 1, "chunk_days": 1}})


def test_config_rejects_several_trades_per_symbol():
    data = get_settings().app.risk.model_dump()
    data["max_positions_per_symbol"] = 2
    with pytest.raises(ValidationError):
        RiskConfig(**data)


# --- загрузка свечей ---

class CandleApi:
    def __init__(self, step, start, count):
        self.requests = []
        self.candles = []
        for i in range(count):
            t = start + i * step
            q = NS(units=100 + i, nano=0)
            self.candles.append(NS(time=t, open=q, high=q, low=q, close=q, volume=10,
                                   is_complete=i < count - 1))
        self.market_data = NS(get_candles=self.get_candles)

    async def get_candles(self, *, instrument_id, from_, to, interval):
        self.requests.append((from_, to, interval))
        return NS(candles=[c for c in self.candles if from_ <= c.time < to])


async def stored(label):
    async with session_scope() as s:
        return (await s.execute(select(KlineData).where(KlineData.interval == label)
                                .order_by(KlineData.open_time))).scalars().all()


async def test_backfill_is_chunked_and_only_complete_candles(db, monkeypatch):
    monkeypatch.setattr(data_service, "_depth_checked", set())
    now = datetime(2026, 11, 27, tzinfo=timezone.utc)
    series = CandleSeriesConfig(candle_interval="CANDLE_INTERVAL_DAY", history_days=100,
                                chunk_days=30)
    api = CandleApi(timedelta(days=1), now - timedelta(days=100), 100)
    await data_service.sync_series(api, "SBER_TQBR", "1d", series, now=now)
    assert all(to - frm <= timedelta(days=30) for frm, to, _ in api.requests)
    assert len(api.requests) == 4
    rows = await stored("1d")
    assert len(rows) == 99  # последняя свеча незавершённая
    assert rows[0].close_time - rows[0].open_time == timedelta(days=1)


async def test_rerun_refetches_lookback_without_duplicates(db, monkeypatch):
    monkeypatch.setattr(data_service, "_depth_checked", set())
    now = datetime(2026, 11, 27, tzinfo=timezone.utc)
    series = CandleSeriesConfig(candle_interval="CANDLE_INTERVAL_HOUR", history_days=10,
                                chunk_days=5)
    api = CandleApi(timedelta(hours=1), now - timedelta(days=10), 240)
    await data_service.sync_series(api, "SBER_TQBR", "1h", series, now=now)
    first = len(api.requests)
    await data_service.sync_series(api, "SBER_TQBR", "1h", series, now=now)
    assert len(await stored("1h")) == 239
    assert len(api.requests) - first == 2  # только окно пересверки (7 дней кусками по 5)


async def test_depth_backfill_when_history_shorter(db, monkeypatch):
    monkeypatch.setattr(data_service, "_depth_checked", set())
    now = datetime(2026, 11, 27, tzinfo=timezone.utc)
    series = CandleSeriesConfig(candle_interval="CANDLE_INTERVAL_DAY", history_days=60,
                                chunk_days=60)
    api = CandleApi(timedelta(days=1), now - timedelta(days=60), 61)
    short = CandleSeriesConfig(candle_interval="CANDLE_INTERVAL_DAY", history_days=10,
                               chunk_days=60)
    await data_service.sync_series(api, "SBER_TQBR", "1d", short, now=now)
    data_service._depth_checked.clear()  # как после перезапуска процесса с новым history_days
    await data_service.sync_series(api, "SBER_TQBR", "1d", series, now=now)
    assert len(await stored("1d")) == 60
    calls = len(api.requests)
    await data_service.sync_series(api, "SBER_TQBR", "1d", series, now=now)
    assert len(api.requests) == calls + 1  # глубина больше не запрашивается


# --- сохранение анализа ---

async def insert_bars(bars, label, symbol="SBER_TQBR"):
    async with session_scope() as s:
        for b in bars:
            s.add(KlineData(symbol=symbol, interval=label, open_time=b.open_time,
                            close_time=b.close_time, open_price=Decimal(str(b.open)),
                            high_price=Decimal(str(b.high)), low_price=Decimal(str(b.low)),
                            close_price=Decimal(str(b.close)), volume=int(b.volume)))


async def test_analysis_is_upserted_with_details(db):
    await insert_bars(synthetic(600, timedelta(hours=1), 0.002, 3), "1h")
    await insert_bars(synthetic(1900, timedelta(days=1), 0.0005, 4, end=END.replace(hour=0)), "1d")
    first = await analysis_service.analyze_symbol("SBER_TQBR")
    await analysis_service.analyze_symbol("SBER_TQBR")
    async with session_scope() as s:
        rows = (await s.execute(select(OscillatorData))).scalars().all()
    assert len(rows) == 1
    row = rows[0]
    assert row.timestamp == END - timedelta(hours=1)
    assert row.overall_signal == first["signal"]
    assert float(row.composite_score) == pytest.approx(first["composite"], abs=1e-4)
    assert row.atr is not None and row.atr > 0
    assert len(row.pivots["horizons"]) == 14 and row.pivots["valid_horizons"] == 14
    assert set(row.details["indicators"]) == set(INDICATORS)
    assert abs(float(row.rsi) - first["indicators"]["rsi"]["value"]) < 1e-3


async def test_analysis_skips_short_history_and_ignores_daily_for_hourly(db):
    await insert_bars(synthetic(100, timedelta(hours=1), 0.0, 5), "1h")
    assert await analysis_service.analyze_symbol("SBER_TQBR") is None


# --- лимиты риска ---

async def halts():
    async with session_scope() as s:
        return (await s.execute(select(RiskHalt))).scalars().all()


async def test_daily_drawdown_halts_until_next_moscow_day(db):
    risk = get_settings().app.risk
    day = datetime(2026, 11, 27, 7, tzinfo=timezone.utc)  # 10:00 МСК
    assert await limits.update_and_check("acc", Decimal(1000), risk, now=day) is None
    assert await limits.update_and_check("acc", Decimal(960), risk, now=day + timedelta(hours=1)) is None
    reason = await limits.update_and_check("acc", Decimal(949), risk, now=day + timedelta(hours=2))
    assert reason and "дневная" in reason
    # восстановление в тот же день запрет не снимает
    assert await limits.update_and_check("acc", Decimal(1000), risk, now=day + timedelta(hours=3))
    (halt,) = await halts()
    assert halt.kind == "DAILY" and halt.expires_at == datetime(2026, 11, 27, 21, tzinfo=timezone.utc)
    assert await limits.update_and_check("acc", Decimal(1000), risk,
                                         now=datetime(2026, 11, 27, 21, 30, tzinfo=timezone.utc)) is None


async def test_total_drawdown_needs_manual_clear(db):
    risk = get_settings().app.risk
    t = datetime(2026, 11, 1, 7, tzinfo=timezone.utc)
    for i, equity in enumerate([1000, 1100, 1050, 1000, 950, 900]):
        assert await limits.update_and_check("acc", Decimal(equity), risk,
                                             now=t + timedelta(days=i)) is None
    reason = await limits.update_and_check("acc", Decimal(870), risk, now=t + timedelta(days=6))
    assert reason and "максимума" in reason  # 1100 → 870: −20.9 %
    assert await limits.update_and_check("acc", Decimal(1200), risk, now=t + timedelta(days=30))
    async with session_scope() as s:
        (await s.execute(select(RiskHalt))).scalar_one().cleared_at = t + timedelta(days=30)
    assert await limits.update_and_check("acc", Decimal(1200), risk, now=t + timedelta(days=31)) is None
    async with session_scope() as s:
        peak = await s.scalar(select(func.max(AccountEquityHistory.peak_equity)))
    assert peak == 1200


async def test_accounts_are_independent(db):
    risk = get_settings().app.risk
    now = datetime(2026, 11, 27, 7, tzinfo=timezone.utc)
    await limits.update_and_check("a", Decimal(1000), risk, now=now)
    await limits.update_and_check("a", Decimal(900), risk, now=now + timedelta(minutes=1))
    assert await limits.update_and_check("b", Decimal(500), risk, now=now) is None


@pytest.mark.parametrize("drift,direction", [(0.004, 1), (-0.004, -1)])
def test_trend_and_momentum_indicators_vote_with_trend(drift, direction):
    r = evaluate(drift, seed=7)
    votes = {name: x["vote"] for name, x in r["indicators"].items()
             if x["family"] in ("trend", "momentum")}
    # MACD может дать 0 при замедлении импульса, но ни один голос не идёт против тренда.
    assert all(v * direction >= 0 for v in votes.values()), votes
    assert sum(v * direction > 0 for v in votes.values()) > len(votes) // 2, votes
    assert votes["adx"] * direction > 0 and votes["roc"] * direction > 0


def test_roc_vote_is_normalized_by_volatility():
    closes = [100.0] * 12 + [102.0]  # ROC(12) = 2 %
    d = analysis_service.Data([Bar(END, END, c, c, c, c) for c in closes], [])
    d.atr = 1.02  # ATR = 1 % цены
    vote = analysis_service._roc(d, {"period": 12})["vote"]
    assert vote == pytest.approx(2 / (1 * 12 ** 0.5))
    d.atr = 0.102  # волатильность в 10 раз ниже: тот же ход значим
    assert analysis_service._roc(d, {"period": 12})["vote"] == 1
