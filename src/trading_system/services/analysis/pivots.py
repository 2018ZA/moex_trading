"""Пивот-уровни по нескольким горизонтам. Чистые функции без БД и API.

Уровни горизонта считаются по High/Low/Close (и Open для DeMark) окна, которое ЗАКАНЧИВАЕТСЯ
ДО бара с текущей ценой: так строятся классические пивоты «предыдущего периода».

Горизонты:
- в часах (1h, 4h, 12h) — последние N закрытых часовых баров (торговые часы: ночные
  перерывы и выходные без торгов не создают пустых окон);
- в днях (1d … 5y) — дневные бары за N календарных дней до начала текущего дня.

Горизонт без данных за всё окно не голосует: пятилетний пивот по году истории был бы фикцией.
Причина записывается машиночитаемым кодом (error): insufficient_hourly_bars, no_daily_bars,
daily_bars_stale, history_shorter_than_horizon, no_bars_in_window.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional, Sequence

from .indicators import clamp

METHODS = ("classic", "fibonacci", "camarilla", "woodie", "demark")


@dataclass(frozen=True)
class Bar:
    open_time: datetime
    close_time: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0


@dataclass(frozen=True)
class Horizon:
    name: str
    bars: Optional[int] = None  # часовые бары
    days: Optional[int] = None  # календарные дни по дневным барам
    weight: float = 1.0


def levels(method: str, o: float, h: float, lo: float, c: float) -> dict[str, float]:
    r = h - lo
    if method == "classic":
        p = (h + lo + c) / 3
        return {"pp": p, "r1": 2 * p - lo, "s1": 2 * p - h, "r2": p + r, "s2": p - r,
                "r3": h + 2 * (p - lo), "s3": lo - 2 * (h - p)}
    if method == "fibonacci":
        p = (h + lo + c) / 3
        return {"pp": p, "r1": p + 0.382 * r, "s1": p - 0.382 * r, "r2": p + 0.618 * r,
                "s2": p - 0.618 * r, "r3": p + r, "s3": p - r}
    if method == "camarilla":
        p = (h + lo + c) / 3
        out = {"pp": p}
        for i, k in enumerate((12, 6, 4, 2), start=1):
            out[f"r{i}"] = c + r * 1.1 / k
            out[f"s{i}"] = c - r * 1.1 / k
        return out
    if method == "woodie":
        p = (h + lo + 2 * c) / 4
        return {"pp": p, "r1": 2 * p - lo, "s1": 2 * p - h, "r2": p + r, "s2": p - r,
                "r3": h + 2 * (p - lo), "s3": lo - 2 * (h - p)}
    if method == "demark":
        if c < o:
            x = h + 2 * lo + c
        elif c > o:
            x = 2 * h + lo + c
        else:
            x = h + lo + 2 * c
        return {"pp": x / 4, "r1": x / 2 - lo, "s1": x / 2 - h}
    raise ValueError(f"Неизвестный метод пивотов: {method}")


def pivot_vote(price: float, lv: dict[str, float]) -> float:
    """+1 на R1 и выше, −1 на S1 и ниже, 0 на PP: положение цены относительно равновесия
    предыдущего периода (структура рынка, трендовая трактовка)."""
    p, r1, s1 = lv["pp"], lv["r1"], lv["s1"]
    if price >= p:
        return clamp((price - p) / (r1 - p)) if r1 > p else 0.0
    return -clamp((p - price) / (p - s1)) if p > s1 else 0.0


def _window_hourly(hourly: Sequence[Bar], n: int):
    if len(hourly) < n + 1:
        return None, "insufficient_hourly_bars"
    return list(hourly[-1 - n:-1]), None


def _window_daily(daily: Sequence[Bar], days: int, now: datetime, max_staleness: timedelta):
    if not daily:
        return None, "no_daily_bars"
    ref = daily[-1].close_time
    if now - ref > max_staleness:
        return None, "daily_bars_stale"
    start = ref - timedelta(days=days)
    if daily[0].open_time > start:
        return None, "history_shorter_than_horizon"
    window = [b for b in daily if b.open_time >= start]
    if not window:
        return None, "no_bars_in_window"
    return window, None


def analyze(*, price: float, hourly: Sequence[Bar], daily: Sequence[Bar],
            horizons: Sequence[Horizon], vote_method: str, now: datetime,
            daily_max_staleness: timedelta) -> dict:
    """Уровни всех методов по всем горизонтам, голоса и ближайшие поддержка/сопротивление."""
    result: dict = {"price": price, "vote_method": vote_method, "horizons": {}}
    total = weight_sum = 0.0
    supports: list[tuple[float, str]] = []
    resistances: list[tuple[float, str]] = []
    for hz in horizons:
        if hz.bars is not None:
            window, error = _window_hourly(hourly, hz.bars)
            source = "1h"
        else:
            window, error = _window_daily(daily, hz.days or 0, now, daily_max_staleness)
            source = "1d"
        if window is None:
            result["horizons"][hz.name] = {"source": source, "error": error}
            continue
        o, c = window[0].open, window[-1].close
        h, lo = max(b.high for b in window), min(b.low for b in window)
        all_levels = {m: levels(m, o, h, lo, c) for m in METHODS}
        vote = pivot_vote(price, all_levels[vote_method])
        result["horizons"][hz.name] = {
            "source": source, "bars": len(window),
            "window_start": window[0].open_time.isoformat(),
            "window_end": window[-1].close_time.isoformat(),
            "open": o, "high": h, "low": lo, "close": c,
            "levels": all_levels, "vote": vote, "weight": hz.weight,
        }
        total += hz.weight * vote
        weight_sum += hz.weight
        for name, value in all_levels[vote_method].items():
            label = f"{hz.name}:{name}"
            if value < price:
                supports.append((value, label))
            elif value > price:
                resistances.append((value, label))

    result["score"] = total / weight_sum if weight_sum else None
    result["valid_horizons"] = sum(1 for v in result["horizons"].values() if "vote" in v)
    if supports:
        value, label = max(supports)
        result["nearest_support"] = {"level": label, "value": value}
    if resistances:
        value, label = min(resistances)
        result["nearest_resistance"] = {"level": label, "value": value}
    return result
