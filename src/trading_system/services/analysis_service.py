"""Комплексный анализ закрытого часового бара.

Модель сигнала:
1. Каждый индикатор даёт голос в диапазоне [-1; 1] (см. catalog.py: трактовка по семействам).
2. Балл семейства — взвешенное среднее голосов его индикаторов. Родственные индикаторы делят
   вес семейства, поэтому добавление похожего осциллятора не раздувает итог.
3. Композитный балл — взвешенное среднее баллов семейств (trend, momentum, oscillators,
   volume, pivots), диапазон [-1; 1]; скор (overall_score) = балл × 10, целое −10…+10.
4. Сигнал по порогам, фильтру тренда и min_families активного профиля стратегии
   (strategy.classify).

Расчёт использует только бары основной сессии; дневные бары — только дни до дня текущего
бара, поэтому расчёт по истории не заглядывает в будущее и совпадает с расчётом в реальном
времени.
"""
from __future__ import annotations

from bisect import bisect_left
from datetime import datetime, time, timedelta
from decimal import Decimal
from math import isfinite, sqrt
from types import SimpleNamespace
from typing import Callable, Optional

import structlog
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from ..config import AnalysisConfig, get_settings
from ..db.models import KlineData, OscillatorData
from ..db.session import session_scope
from ..market import MSK
from ..strategy import NoActiveProfile, StrategyProfile, classify, load_strategy, score10
from .analysis import indicators as ind
from .analysis import pivots as pv
from .analysis.catalog import FAMILIES, resolve

log = structlog.get_logger(__name__)


class Data:
    def __init__(self, hourly: list[pv.Bar], daily: list[pv.Bar]):
        self.h = [b.high for b in hourly]
        self.l = [b.low for b in hourly]
        self.c = [b.close for b in hourly]
        self.v = [b.volume for b in hourly]
        self.daily_c = [b.close for b in daily]
        self.price = self.c[-1]
        self.atr: Optional[float] = None


Result = Optional[dict]


def _ema_alignment(closes: list[float], price: float, periods: list[int]) -> Result:
    emas = [e for e in (ind.last(ind.ema(closes, p)) for p in periods) if e is not None]
    if len(emas) != len(periods):
        return None
    chain = [price, *emas]
    votes = [ind.sign(chain[i] - chain[i + 1]) for i in range(len(chain) - 1)]
    return {"value": {f"ema{p}": e for p, e in zip(periods, emas)}, "vote": sum(votes) / len(votes)}


def _macd(closes: list[float], p: dict) -> Result:
    line, sig, hist = ind.macd(closes, p["fast"], p["slow"], p["signal"])
    lv, sv, hv = ind.last(line), ind.last(sig), ind.last(hist)
    if lv is None or sv is None or hv is None:
        return None
    return {"value": lv, "signal_line": sv, "histogram": hv,
            "vote": (ind.sign(lv) + ind.sign(hv)) / 2}


def _level(series_value: Optional[float], p: dict, **extra) -> Result:
    if series_value is None:
        return None
    return {"value": series_value, **extra,
            "vote": ind.level_vote(series_value, p["oversold"], p["overbought"])}


def _band_vote(position: Optional[float]) -> Optional[float]:
    return None if position is None else ind.clamp(1 - 2 * position)


def _roc(d: Data, p: dict) -> Result:
    r = ind.last(ind.roc(d.c, p["period"]))
    if r is None or d.atr is None:
        return None
    # Нормировка на ожидаемый ход за период: ATR% × √n. Иначе 1% у ВТБ и у Норникеля — одно и то же.
    scale = d.atr / d.price * 100 * sqrt(p["period"])
    vote = ind.sign(r) if scale == 0 else ind.clamp(r / scale)
    return {"value": r, "vote": vote}


def _adx(d: Data, p: dict) -> Result:
    pdi, mdi, adx = ind.dmi(d.h, d.l, d.c, p["period"])
    a, pi, mi = ind.last(adx), ind.last(pdi), ind.last(mdi)
    if a is None or pi is None or mi is None:
        return None
    strength = ind.clamp((a - p["weak"]) / (p["strong"] - p["weak"]), 0.0, 1.0)
    return {"value": a, "plus_di": pi, "minus_di": mi, "vote": ind.sign(pi - mi) * strength}


def _aroon(d: Data, p: dict) -> Result:
    up, down = ind.aroon(d.h, d.l, p["period"])
    u, w = ind.last(up), ind.last(down)
    if u is None or w is None:
        return None
    return {"value": u - w, "up": u, "down": w, "vote": (u - w) / 100}


def _ichimoku(d: Data, p: dict) -> Result:
    t, k, a, b = (ind.last(s) for s in ind.ichimoku(d.h, d.l, p["tenkan"], p["kijun"], p["senkou"]))
    if t is None or k is None or a is None or b is None:
        return None
    top, bottom = max(a, b), min(a, b)
    cloud = 1.0 if d.price > top else (-1.0 if d.price < bottom else 0.0)
    return {"value": cloud, "tenkan": t, "kijun": k, "span_a": a, "span_b": b,
            "vote": (cloud + ind.sign(t - k)) / 2}


def _trend_flag(price: float, line, up) -> Result:
    """Стоп-линия тренда (SAR, Supertrend): голос — сторона цены относительно линии.
    На плоском рынке линия совпадает с ценой и голос равен 0."""
    if not line or line[-1] is None or up[-1] is None:
        return None
    return {"value": line[-1], "uptrend": bool(up[-1]), "vote": ind.sign(price - line[-1])}


def _two_line(value: Optional[float], signal: Optional[float]) -> Result:
    if value is None or signal is None:
        return None
    return {"value": value, "signal_line": signal,
            "vote": (ind.sign(value) + ind.sign(value - signal)) / 2}


def _tsi(d: Data, p: dict) -> Result:
    t, s = ind.tsi(d.c, p["long"], p["short"], p["signal"])
    tv, sv = ind.last(t), ind.last(s)
    if tv is None or sv is None:
        return None
    return {"value": tv, "signal_line": sv,
            "vote": (ind.sign(tv - sv) + ind.clamp(tv / 25)) / 2}


def _ao(d: Data, p: dict) -> Result:
    ao = ind.awesome_oscillator(d.h, d.l, p["fast"], p["slow"])
    cur, prev = (ao[-1], ao[-2]) if len(ao) >= 2 else (None, None)
    if cur is None or prev is None:
        return None
    return {"value": cur, "vote": (ind.sign(cur) + ind.sign(cur - prev)) / 2}


def _bollinger(d: Data, p: dict) -> Result:
    mid, up, lo, pct = (ind.last(s) for s in ind.bollinger(d.c, p["period"], p["std_multiplier"]))
    if mid is None or up is None or lo is None or pct is None:
        return None
    if up > lo and d.price >= up:
        position = "above_upper"
    elif up > lo and d.price <= lo:
        position = "below_lower"
    else:
        position = "between"
    return {"value": pct, "position": position, "upper": up, "lower": lo,
            "bandwidth": (up - lo) / mid if mid else None, "vote": _band_vote(pct)}


def _obv(d: Data, p: dict) -> Result:
    series = ind.obv(d.c, d.v)
    e = ind.last(ind.ema(series, p["ema_period"]))
    if e is None:
        return None
    return {"value": series[-1], "ema": e, "vote": ind.sign(series[-1] - e)}


def _vwap(d: Data, p: dict) -> Result:
    vw = ind.last(ind.rolling_vwap(d.h, d.l, d.c, d.v, p["period"]))
    if vw is None or d.atr is None:
        return None
    vote = ind.sign(d.price - vw) if d.atr == 0 else ind.clamp((d.price - vw) / d.atr)
    return {"value": vw, "vote": vote}


def _k_and_d(lines: tuple[ind.Series, ind.Series], p: dict) -> Result:
    k, d_line = lines
    return _level(ind.last(k), p, d_line=ind.last(d_line))


def _keltner(d: Data, p: dict) -> Result:
    pos = ind.last(ind.keltner_position(d.h, d.l, d.c, p["ema_period"], p["atr_period"],
                                        p["multiplier"]))
    return None if pos is None else {"value": pos, "vote": _band_vote(pos)}


def _cmf(d: Data, p: dict) -> Result:
    x = ind.last(ind.cmf(d.h, d.l, d.c, d.v, p["period"]))
    return None if x is None else {"value": x, "vote": ind.clamp(x / p["scale"])}


def _sign_of(value: Optional[float]) -> Result:
    return None if value is None else {"value": value, "vote": ind.sign(value)}


COMPUTE: dict[str, Callable[[Data, dict], Result]] = {
    "ema_alignment": lambda d, p: _ema_alignment(d.c, d.price, p["periods"]),
    "macd": lambda d, p: _macd(d.c, p),
    "adx": _adx,
    "aroon": _aroon,
    "ichimoku": _ichimoku,
    "parabolic_sar": lambda d, p: _trend_flag(
        d.price, *ind.parabolic_sar(d.h, d.l, p["step"], p["max_step"])),
    "supertrend": lambda d, p: _trend_flag(
        d.price, *ind.supertrend(d.h, d.l, d.c, p["period"], p["multiplier"])),
    "ema_alignment_1d": lambda d, p: _ema_alignment(d.daily_c, d.price, p["periods"]),
    "macd_1d": lambda d, p: _macd(d.daily_c, p),
    "roc": _roc,
    "trix": lambda d, p: _two_line(*(ind.last(s) for s in ind.trix(d.c, p["period"], p["signal"]))),
    "tsi": _tsi,
    "awesome_oscillator": _ao,
    "rsi": lambda d, p: _level(ind.last(ind.rsi(d.c, p["period"])), p),
    "stochastic": lambda d, p: _k_and_d(
        ind.stochastic(d.h, d.l, d.c, p["k_period"], p["k_smooth"], p["d_period"]), p),
    "stoch_rsi": lambda d, p: _k_and_d(
        ind.stoch_rsi(d.c, p["rsi_period"], p["stoch_period"], p["k_smooth"], p["d_period"]), p),
    "williams_r": lambda d, p: _level(ind.last(ind.williams_r(d.h, d.l, d.c, p["period"])), p),
    "cci": lambda d, p: _level(ind.last(ind.cci(d.h, d.l, d.c, p["period"])), p),
    "cmo": lambda d, p: _level(ind.last(ind.cmo(d.c, p["period"])), p),
    "ultimate_oscillator": lambda d, p: _level(
        ind.last(ind.ultimate_oscillator(d.h, d.l, d.c, tuple(p["periods"]))), p),
    "mfi": lambda d, p: _level(ind.last(ind.mfi(d.h, d.l, d.c, d.v, p["period"])), p),
    "bollinger": _bollinger,
    "keltner": _keltner,
    "cmf": _cmf,
    "chaikin_oscillator": lambda d, p: _sign_of(
        ind.last(ind.chaikin_oscillator(d.h, d.l, d.c, d.v, p["fast"], p["slow"]))),
    "obv": _obv,
    "force_index": lambda d, p: _sign_of(ind.last(ind.force_index(d.c, d.v, p["period"]))),
    "vwap": _vwap,
}


def _sanitize(x):
    """JSONB не принимает NaN и бесконечности."""
    if isinstance(x, float):
        return x if isfinite(x) else None
    if isinstance(x, dict):
        return {k: _sanitize(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_sanitize(v) for v in x]
    return x


def _weighted(items: list[tuple[float, float]]) -> Optional[float]:
    total = sum(w for w, _ in items)
    return sum(w * v for w, v in items) / total if total > 0 else None


def evaluate(hourly: list[pv.Bar], daily: list[pv.Bar], cfg: AnalysisConfig,
             profile: Optional[StrategyProfile] = None) -> dict:
    profile = profile or StrategyProfile()
    spec = resolve(cfg.indicators)
    d = Data(hourly, daily)
    d.atr = ind.finite(ind.last(ind.atr(d.h, d.l, d.c, spec["atr"]["params"]["period"])))
    indicators: dict[str, dict] = {
        "atr": {"value": d.atr, "pct": d.atr / d.price * 100 if d.atr and d.price else None,
                "family": None, "weight": 0.0},
    }
    for name, fn in COMPUTE.items():
        s = spec[name]
        try:
            out = fn(d, s["params"])
            out = out if out is not None else {"error": "insufficient_data"}
        except Exception as e:  # noqa: BLE001 — сбой одного индикатора не роняет анализ
            log.error("analysis.indicator_error", indicator=name, error=repr(e))
            out = {"error": repr(e)}
        out = _sanitize(out)
        if out.get("vote") is None and "error" not in out:
            out["error"] = "invalid_value"
        indicators[name] = {**out, "family": s["family"], "weight": s["weight"]}

    reference_time = hourly[-1].close_time
    pivots = _sanitize(pv.analyze(
        price=d.price, hourly=hourly, daily=daily,
        horizons=[pv.Horizon(h.name, h.bars, h.days, h.weight) for h in cfg.pivots.horizons],
        vote_method=cfg.pivots.vote_method, now=reference_time,
        daily_max_staleness=timedelta(days=cfg.pivots.daily_max_staleness_days),
    ))

    families: dict[str, Optional[float]] = {}
    for family in FAMILIES:
        if family == "pivots":
            families[family] = pivots["score"]
            continue
        votes = [(x["weight"], x["vote"]) for x in indicators.values()
                 if x["family"] == family and x.get("vote") is not None]
        families[family] = _weighted(votes)

    weights: dict[str, float] = {str(k): v for k, v in cfg.family_weights.items()}
    available = [(weights.get(f, 0.0), s) for f, s in families.items()
                 if s is not None and weights.get(f, 0.0) > 0]
    composite = _weighted(available)
    signal, suppressed = classify(composite, families["trend"], len(available), profile)
    return {
        "price": d.price, "atr": d.atr, "composite": composite, "trend": families["trend"],
        "families": families, "family_count": len(available), "signal": signal,
        "suppressed": suppressed, "indicators": indicators, "pivots": pivots,
    }


# --- БД ---

async def run_analysis() -> None:
    try:
        strategy = await load_strategy()
    except NoActiveProfile as e:
        # анализ нужен и без профиля: сигнал считается по значениям по умолчанию
        log.error("strategy.no_profile", error=str(e))
        strategy = None
    for inst in get_settings().app.instruments:
        try:
            profile = strategy.for_symbol(inst.symbol) if strategy else None
            await analyze_symbol(inst.symbol, profile)
        except Exception as e:
            log.error("analysis.error", symbol=inst.symbol, error=repr(e))


def bar_of(row: KlineData) -> pv.Bar:
    return pv.Bar(open_time=row.open_time, close_time=row.close_time,
                  open=float(row.open_price), high=float(row.high_price),
                  low=float(row.low_price), close=float(row.close_price),
                  volume=float(row.volume))


def daily_window_days(cfg: AnalysisConfig) -> int:
    return max([h.days or 0 for h in cfg.pivots.horizons] + [cfg.daily_bars_required * 2]) + 30


def daily_before(daily: list[pv.Bar], open_times: list, moment: datetime,
                 cfg: AnalysisConfig) -> list[pv.Bar]:
    """Дневные бары дней строго до дня бара moment (МСК) в пределах нужной глубины.

    open_times — отсортированные open_time из daily (для бинарного поиска).
    """
    day_start = datetime.combine(moment.astimezone(MSK).date(), time(0), MSK)
    hi = bisect_left(open_times, day_start)
    lo = bisect_left(open_times, moment - timedelta(days=daily_window_days(cfg)))
    return daily[lo:hi]


async def _load(symbol: str, cfg: AnalysisConfig):
    async with session_scope() as s:
        res = await s.execute(
            select(KlineData)
            .where(KlineData.symbol == symbol, KlineData.interval == "1h",
                   KlineData.is_complete.is_(True))
            .order_by(KlineData.open_time.desc())
            .limit(cfg.bars_required)
        )
        hourly_rows = list(reversed(res.scalars().all()))
        if not hourly_rows:
            return [], [], None
        last = hourly_rows[-1].open_time
        res = await s.execute(
            select(KlineData)
            .where(KlineData.symbol == symbol, KlineData.interval == "1d",
                   KlineData.is_complete.is_(True),
                   KlineData.open_time >= last - timedelta(days=daily_window_days(cfg)))
            .order_by(KlineData.open_time)
        )
        daily = [bar_of(r) for r in res.scalars().all()]
    daily = daily_before(daily, [b.open_time for b in daily], last, cfg)
    return [bar_of(r) for r in hourly_rows], daily, hourly_rows[-1]


def _zone(x: dict, oversold_label="oversold", overbought_label="overbought") -> str:
    vote = x.get("vote")
    if vote is None:
        return "n/a"
    return oversold_label if vote >= 1 else (overbought_label if vote <= -1 else "neutral")


def _num(x: dict, key: str = "value") -> Decimal:
    value = x.get(key)
    return Decimal(str(round(value, 9))) if isinstance(value, (int, float)) else Decimal(0)


def _row(symbol: str, last_bar: KlineData, result: dict) -> dict:
    i = result["indicators"]
    bb = i["bollinger"]
    macd_x = i["macd"]
    hist = macd_x.get("histogram")
    composite = result["composite"]
    return {
        "kline_id": last_bar.id, "symbol": symbol, "timestamp": last_bar.open_time,
        "rsi": _num(i["rsi"]), "rsi_signal": _zone(i["rsi"]),
        "macd_line": _num(macd_x),
        "macd_signal": "n/a" if hist is None else
        ("bullish" if hist > 0 else ("bearish" if hist < 0 else "neutral")),
        "stoch_k": _num(i["stochastic"]), "stoch_signal": _zone(i["stochastic"]),
        "cci": _num(i["cci"]), "cci_signal": _zone(i["cci"]),
        "williams_r": _num(i["williams_r"]), "wr_signal": _zone(i["williams_r"]),
        "mfi": _num(i["mfi"]), "mfi_signal": _zone(i["mfi"]),
        "uo": _num(i["ultimate_oscillator"]), "uo_signal": _zone(i["ultimate_oscillator"]),
        "bb_position": bb.get("position", "n/a"),
        "bb_signal": {"above_upper": "overbought", "below_lower": "oversold"}.get(
            bb.get("position", ""), "neutral"),
        "overall_score": score10(composite),
        "overall_signal": result["signal"],
        "close_price": Decimal(str(result["price"])),
        "atr": None if result["atr"] is None else Decimal(str(round(result["atr"], 9))),
        "composite_score": None if composite is None else Decimal(str(round(composite, 4))),
        "trend_score": None if result["trend"] is None else Decimal(str(round(result["trend"], 4))),
        "details": {"indicators": result["indicators"], "families": result["families"],
                    "family_count": result["family_count"], "suppressed": result["suppressed"]},
        "pivots": result["pivots"],
    }


def upsert_statement(rows: list[dict]):
    stmt = pg_insert(OscillatorData).values(rows)
    return stmt.on_conflict_do_update(
        constraint="uq_oscillator_symbol_time",
        set_={k: stmt.excluded[k] for k in rows[0] if k not in ("symbol", "timestamp")},
    )


def row_for(symbol: str, kline_id: int, open_time: datetime, result: dict) -> dict:
    return _row(symbol, SimpleNamespace(id=kline_id, open_time=open_time), result)


async def analyze_symbol(symbol: str, profile: Optional[StrategyProfile] = None) -> Optional[dict]:
    cfg = get_settings().app.analysis
    hourly, daily, last_bar = await _load(symbol, cfg)
    if len(hourly) < cfg.bars_minimum or last_bar is None:
        log.warning("analysis.skip", symbol=symbol, bars=len(hourly))
        return None
    result = evaluate(hourly, daily, cfg, profile)
    row = _row(symbol, last_bar, result)
    async with session_scope() as s:
        await s.execute(upsert_statement([row]))
    log.info("analysis.done", symbol=symbol, score=row["overall_score"],
             signal=result["signal"], suppressed=result["suppressed"],
             families={k: None if v is None else round(v, 3) for k, v in result["families"].items()})
    return result
