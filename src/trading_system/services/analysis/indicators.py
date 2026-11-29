"""Индикаторы технического анализа: чистые функции без БД и API.

Соглашения:
- Вход — списки float в хронологическом порядке; последний элемент — последний закрытый бар.
- Серии возвращаются той же длины, что вход. None — период разгона: значения ещё нет.
- EMA и сглаживание Уайлдера (RMA) инициализируются SMA первых n значений, как в TA-Lib.
- Деление на ноль (плоский рынок, нулевой объём) даёт нейтральное значение, а не крайнее.
"""
from __future__ import annotations

from math import fsum, isfinite, sqrt
from typing import Optional, Sequence

Series = list[Optional[float]]


# --- базовые серии ---

def pstdev(values: list[float]) -> float:
    """Стандартное отклонение генеральной совокупности. fsum даёт точность, а вместо
    statistics.pstdev (точные дроби) — в десятки раз быстрее на расчёте истории."""
    n = len(values)
    mean = fsum(values) / n
    return sqrt(fsum((v - mean) * (v - mean) for v in values) / n)


def _lead(series: Sequence[Optional[float]]) -> int:
    k = 0
    while k < len(series) and series[k] is None:
        k += 1
    return k


def _require_contiguous(values: Sequence[Optional[float]]) -> list[float]:
    if any(v is None for v in values):
        raise ValueError("Пропуск внутри серии")
    return list(values)  # type: ignore[arg-type]


def sma(series: Sequence[Optional[float]], n: int) -> Series:
    k = _lead(series)
    v = _require_contiguous(series[k:])
    out: Series = [None] * len(series)
    for i in range(n - 1, len(v)):
        out[k + i] = sum(v[i - n + 1:i + 1]) / n
    return out


def _smoothed(series: Sequence[Optional[float]], n: int, alpha: float) -> Series:
    k = _lead(series)
    v = _require_contiguous(series[k:])
    out: Series = [None] * len(series)
    if len(v) < n:
        return out
    prev = sum(v[:n]) / n
    out[k + n - 1] = prev
    for i in range(n, len(v)):
        prev = alpha * v[i] + (1 - alpha) * prev
        out[k + i] = prev
    return out


def ema(series: Sequence[Optional[float]], n: int) -> Series:
    return _smoothed(series, n, 2.0 / (n + 1))


def rma(series: Sequence[Optional[float]], n: int) -> Series:
    """Сглаживание Уайлдера: alpha = 1/n."""
    return _smoothed(series, n, 1.0 / n)


def rolling_max(values: Sequence[float], n: int) -> Series:
    return [None if i < n - 1 else max(values[i - n + 1:i + 1]) for i in range(len(values))]


def rolling_min(values: Sequence[float], n: int) -> Series:
    return [None if i < n - 1 else min(values[i - n + 1:i + 1]) for i in range(len(values))]


def true_range(highs, lows, closes) -> Series:
    out: Series = [None]
    for i in range(1, len(closes)):
        pc = closes[i - 1]
        out.append(max(highs[i] - lows[i], abs(highs[i] - pc), abs(lows[i] - pc)))
    return out


def atr(highs, lows, closes, n: int = 14) -> Series:
    """ATR Уайлдера."""
    return rma(true_range(highs, lows, closes), n)


def last(series: Sequence[Optional[float]]) -> Optional[float]:
    return series[-1] if series else None


# --- осцилляторы перекупленности/перепроданности ---

def rsi(closes, n: int = 14) -> Series:
    """RSI Уайлдера. Без движения цены — 50."""
    gains: Series = [None] + [max(closes[i] - closes[i - 1], 0.0) for i in range(1, len(closes))]
    losses: Series = [None] + [max(closes[i - 1] - closes[i], 0.0) for i in range(1, len(closes))]
    ag, al = rma(gains, n), rma(losses, n)
    out: Series = []
    for g, lo in zip(ag, al):
        if g is None or lo is None:
            out.append(None)
        elif lo == 0:
            out.append(50.0 if g == 0 else 100.0)
        else:
            out.append(100.0 - 100.0 / (1.0 + g / lo))
    return out


def stochastic_fast_k(highs, lows, closes, n: int = 14) -> Series:
    hh, ll = rolling_max(highs, n), rolling_min(lows, n)
    out: Series = []
    for c, h, lo in zip(closes, hh, ll):
        if h is None or lo is None:
            out.append(None)
        else:
            out.append(50.0 if h == lo else 100.0 * (c - lo) / (h - lo))
    return out


def stochastic(highs, lows, closes, k_period: int = 14, k_smooth: int = 3,
               d_period: int = 3) -> tuple[Series, Series]:
    """Медленный стохастик: %K = SMA(быстрый %K), %D = SMA(%K)."""
    slow_k = sma(stochastic_fast_k(highs, lows, closes, k_period), k_smooth)
    return slow_k, sma(slow_k, d_period)


def williams_r(highs, lows, closes, n: int = 14) -> Series:
    """%R = быстрый %K − 100: тот же фактор, что и стохастик."""
    return [None if k is None else k - 100.0 for k in stochastic_fast_k(highs, lows, closes, n)]


def stoch_rsi(closes, rsi_period: int = 14, stoch_period: int = 14, k_smooth: int = 3,
              d_period: int = 3) -> tuple[Series, Series]:
    r = rsi(closes, rsi_period)
    k0 = _lead(r)
    vals = r[k0:]
    raw: Series = [None] * len(r)
    for i in range(stoch_period - 1, len(vals)):
        window = vals[i - stoch_period + 1:i + 1]
        hi, lo = max(window), min(window)  # type: ignore[type-var]
        raw[k0 + i] = 50.0 if hi == lo else 100.0 * (vals[i] - lo) / (hi - lo)  # type: ignore[operator]
    k = sma(raw, k_smooth)
    return k, sma(k, d_period)


def cci(highs, lows, closes, n: int = 20) -> Series:
    tp = [(h + lo + c) / 3 for h, lo, c in zip(highs, lows, closes)]
    out: Series = [None] * len(tp)
    for i in range(n - 1, len(tp)):
        w = tp[i - n + 1:i + 1]
        mean = sum(w) / n
        dev = sum(abs(x - mean) for x in w) / n
        out[i] = 0.0 if dev == 0 else (tp[i] - mean) / (0.015 * dev)
    return out


def cmo(closes, n: int = 14) -> Series:
    """Chande Momentum Oscillator по простым суммам (оригинальное определение Шанде)."""
    out: Series = [None] * len(closes)
    for i in range(n, len(closes)):
        d = [closes[j] - closes[j - 1] for j in range(i - n + 1, i + 1)]
        up = sum(x for x in d if x > 0)
        down = -sum(x for x in d if x < 0)
        out[i] = 0.0 if up + down == 0 else 100.0 * (up - down) / (up + down)
    return out


def ultimate_oscillator(highs, lows, closes, periods=(7, 14, 28)) -> Series:
    """Для окна 28 нужно 29 баров: покупательное давление считается от предыдущего закрытия."""
    bp: list[float] = []
    tr: list[float] = []
    for i in range(1, len(closes)):
        low = min(lows[i], closes[i - 1])
        bp.append(closes[i] - low)
        tr.append(max(highs[i], closes[i - 1]) - low)
    p1, p2, p3 = periods
    out: Series = [None] * len(closes)
    for i in range(max(periods) - 1, len(bp)):
        ratios = []
        for p in (p1, p2, p3):
            t = sum(tr[i - p + 1:i + 1])
            ratios.append(0.5 if t == 0 else sum(bp[i - p + 1:i + 1]) / t)
        out[i + 1] = 100.0 * (4 * ratios[0] + 2 * ratios[1] + ratios[2]) / 7.0
    return out


def mfi(highs, lows, closes, volumes, n: int = 14) -> Series:
    """Money Flow Index. Без движения типичной цены или без объёма — 50."""
    tp = [(h + lo + c) / 3 for h, lo, c in zip(highs, lows, closes)]
    out: Series = [None] * len(tp)
    for i in range(n, len(tp)):
        pos = neg = 0.0
        for j in range(i - n + 1, i + 1):
            flow = tp[j] * volumes[j]
            if tp[j] > tp[j - 1]:
                pos += flow
            elif tp[j] < tp[j - 1]:
                neg += flow
        if pos + neg == 0:
            out[i] = 50.0
        elif neg == 0:
            out[i] = 100.0
        else:
            out[i] = 100.0 - 100.0 / (1.0 + pos / neg)
    return out


def bollinger(closes, n: int = 20, mult: float = 2.0) -> tuple[Series, Series, Series, Series]:
    """(середина, верх, низ, %B). При нулевой волатильности %B = 0.5."""
    mid: Series = []
    up: Series = []
    lo: Series = []
    pct: Series = []
    for i in range(len(closes)):
        if i < n - 1:
            for series in (mid, up, lo, pct):
                series.append(None)
            continue
        w = closes[i - n + 1:i + 1]
        m = sum(w) / n
        sd = pstdev(w)
        mid.append(m)
        up.append(m + mult * sd)
        lo.append(m - mult * sd)
        pct.append(0.5 if sd == 0 else (closes[i] - (m - mult * sd)) / (2 * mult * sd))
    return mid, up, lo, pct


def keltner_position(highs, lows, closes, ema_period: int = 20, atr_period: int = 10,
                     mult: float = 2.0) -> Series:
    """Положение цены в канале Кельтнера: 0 — нижняя граница, 1 — верхняя."""
    mid, a = ema(closes, ema_period), atr(highs, lows, closes, atr_period)
    out: Series = []
    for c, m, w in zip(closes, mid, a):
        if m is None or w is None:
            out.append(None)
        else:
            out.append(0.5 if w == 0 else (c - (m - mult * w)) / (2 * mult * w))
    return out


# --- тренд ---

def macd(closes, fast: int = 12, slow: int = 26, signal: int = 9) -> tuple[Series, Series, Series]:
    ef, es = ema(closes, fast), ema(closes, slow)
    line: Series = [None if f is None or s is None else f - s for f, s in zip(ef, es)]
    sig = ema(line, signal)
    hist: Series = [None if a is None or b is None else a - b for a, b in zip(line, sig)]
    return line, sig, hist


def dmi(highs, lows, closes, n: int = 14) -> tuple[Series, Series, Series]:
    """(+DI, −DI, ADX) по Уайлдеру."""
    plus_dm: Series = [None]
    minus_dm: Series = [None]
    for i in range(1, len(closes)):
        up, down = highs[i] - highs[i - 1], lows[i - 1] - lows[i]
        plus_dm.append(up if up > down and up > 0 else 0.0)
        minus_dm.append(down if down > up and down > 0 else 0.0)
    tr = rma(true_range(highs, lows, closes), n)
    sp, sm = rma(plus_dm, n), rma(minus_dm, n)
    pdi: Series = []
    mdi: Series = []
    dx: Series = []
    for t, p, m in zip(tr, sp, sm):
        if t is None or p is None or m is None:
            for series in (pdi, mdi, dx):
                series.append(None)
            continue
        pi = 0.0 if t == 0 else 100.0 * p / t
        mi = 0.0 if t == 0 else 100.0 * m / t
        pdi.append(pi)
        mdi.append(mi)
        dx.append(0.0 if pi + mi == 0 else 100.0 * abs(pi - mi) / (pi + mi))
    return pdi, mdi, rma(dx, n)


def aroon(highs, lows, n: int = 25) -> tuple[Series, Series]:
    """Окно n+1 баров, как в TA-Lib. При равных экстремумах берётся самый поздний."""
    up: Series = [None] * len(highs)
    down: Series = [None] * len(lows)
    for i in range(n, len(highs)):
        wh, wl = highs[i - n:i + 1], lows[i - n:i + 1]
        since_high = n - max(j for j, v in enumerate(wh) if v == max(wh))
        since_low = n - max(j for j, v in enumerate(wl) if v == min(wl))
        up[i] = 100.0 * (n - since_high) / n
        down[i] = 100.0 * (n - since_low) / n
    return up, down


def ichimoku(highs, lows, tenkan: int = 9, kijun: int = 26, senkou: int = 52
             ) -> tuple[Series, Series, Series, Series]:
    """(тенкан, киджун, span A, span B) для текущего бара; облако сдвинуто на kijun баров."""
    def mid(n):
        hh, ll = rolling_max(highs, n), rolling_min(lows, n)
        return [None if h is None or lo is None else (h + lo) / 2 for h, lo in zip(hh, ll)]

    t, k, b = mid(tenkan), mid(kijun), mid(senkou)
    a_raw: Series = [None if x is None or y is None else (x + y) / 2 for x, y in zip(t, k)]
    shift = kijun
    pad: Series = [None] * shift
    span_a: Series = pad + a_raw[:-shift] if len(a_raw) > shift else [None] * len(a_raw)
    span_b: Series = pad + b[:-shift] if len(b) > shift else [None] * len(b)
    return t, k, span_a, span_b


def parabolic_sar(highs, lows, step: float = 0.02, max_step: float = 0.2
                  ) -> tuple[Series, list[Optional[bool]]]:
    """(SAR, восходящий ли тренд). Классический алгоритм Уайлдера."""
    n = len(highs)
    sar_out: Series = [None] * n
    up_out: list[Optional[bool]] = [None] * n
    if n < 2:
        return sar_out, up_out
    up = highs[1] + lows[1] >= highs[0] + lows[0]
    sar = lows[0] if up else highs[0]
    ep = highs[0] if up else lows[0]
    af = step
    for i in range(1, n):
        sar = sar + af * (ep - sar)
        if up:
            sar = min(sar, lows[i - 1], lows[i - 2] if i >= 2 else lows[i - 1])
            if lows[i] < sar:
                up, sar, ep, af = False, ep, lows[i], step
            elif highs[i] > ep:
                ep, af = highs[i], min(af + step, max_step)
        else:
            sar = max(sar, highs[i - 1], highs[i - 2] if i >= 2 else highs[i - 1])
            if highs[i] > sar:
                up, sar, ep, af = True, ep, highs[i], step
            elif lows[i] < ep:
                ep, af = lows[i], min(af + step, max_step)
        sar_out[i], up_out[i] = sar, up
    return sar_out, up_out


def supertrend(highs, lows, closes, n: int = 10, mult: float = 3.0
               ) -> tuple[Series, list[Optional[bool]]]:
    """(линия, восходящий ли тренд)."""
    a = atr(highs, lows, closes, n)
    line: Series = [None] * len(closes)
    up_out: list[Optional[bool]] = [None] * len(closes)
    fub = flb = None
    up = True
    for i, w in enumerate(a):
        if w is None:
            continue
        hl2 = (highs[i] + lows[i]) / 2
        ub, lb = hl2 + mult * w, hl2 - mult * w
        if fub is None or flb is None:
            fub, flb = ub, lb
            up = closes[i] >= hl2
        else:
            pc = closes[i - 1]
            fub = ub if ub < fub or pc > fub else fub
            flb = lb if lb > flb or pc < flb else flb
            if up and closes[i] < flb:
                up = False
            elif not up and closes[i] > fub:
                up = True
        line[i], up_out[i] = (flb if up else fub), up
    return line, up_out


# --- импульс (пересечение нуля) ---

def roc(closes, n: int = 12) -> Series:
    out: Series = [None] * len(closes)
    for i in range(n, len(closes)):
        if closes[i - n] != 0:
            out[i] = 100.0 * (closes[i] / closes[i - n] - 1)
    return out


def trix(closes, n: int = 15, signal: int = 9) -> tuple[Series, Series]:
    e3 = ema(ema(ema(closes, n), n), n)
    out: Series = [None] * len(closes)
    for i in range(1, len(e3)):
        a, b = e3[i], e3[i - 1]
        if a is not None and b is not None and b != 0:
            out[i] = 100.0 * (a / b - 1)
    return out, ema(out, signal)


def tsi(closes, long: int = 25, short: int = 13, signal: int = 7) -> tuple[Series, Series]:
    moves = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    m: Series = [None, *moves]
    am: Series = [None, *(abs(x) for x in moves)]
    num, den = ema(ema(m, long), short), ema(ema(am, long), short)
    out: Series = [None if a is None or b is None else (0.0 if b == 0 else 100.0 * a / b)
                   for a, b in zip(num, den)]
    return out, ema(out, signal)


def awesome_oscillator(highs, lows, fast: int = 5, slow: int = 34) -> Series:
    median = [(h + lo) / 2 for h, lo in zip(highs, lows)]
    f, s = sma(median, fast), sma(median, slow)
    return [None if a is None or b is None else a - b for a, b in zip(f, s)]


# --- объём ---

def money_flow_volume(highs, lows, closes, volumes) -> list[float]:
    out = []
    for h, lo, c, v in zip(highs, lows, closes, volumes):
        out.append(0.0 if h == lo else ((c - lo) - (h - c)) / (h - lo) * v)
    return out


def accumulation_distribution(highs, lows, closes, volumes) -> list[float]:
    total, out = 0.0, []
    for x in money_flow_volume(highs, lows, closes, volumes):
        total += x
        out.append(total)
    return out


def cmf(highs, lows, closes, volumes, n: int = 20) -> Series:
    mfv = money_flow_volume(highs, lows, closes, volumes)
    out: Series = [None] * len(closes)
    for i in range(n - 1, len(closes)):
        vol = sum(volumes[i - n + 1:i + 1])
        out[i] = 0.0 if vol == 0 else sum(mfv[i - n + 1:i + 1]) / vol
    return out


def chaikin_oscillator(highs, lows, closes, volumes, fast: int = 3, slow: int = 10) -> Series:
    adl = accumulation_distribution(highs, lows, closes, volumes)
    f, s = ema(adl, fast), ema(adl, slow)
    return [None if a is None or b is None else a - b for a, b in zip(f, s)]


def obv(closes, volumes) -> list[float]:
    total, out = 0.0, [0.0]
    for i in range(1, len(closes)):
        if closes[i] > closes[i - 1]:
            total += volumes[i]
        elif closes[i] < closes[i - 1]:
            total -= volumes[i]
        out.append(total)
    return out


def force_index(closes, volumes, n: int = 13) -> Series:
    raw: Series = [None] + [(closes[i] - closes[i - 1]) * volumes[i] for i in range(1, len(closes))]
    return ema(raw, n)


def rolling_vwap(highs, lows, closes, volumes, n: int = 20) -> Series:
    tp = [(h + lo + c) / 3 for h, lo, c in zip(highs, lows, closes)]
    out: Series = [None] * len(closes)
    for i in range(n - 1, len(closes)):
        vol = sum(volumes[i - n + 1:i + 1])
        if vol > 0:
            out[i] = sum(t * v for t, v in zip(tp[i - n + 1:i + 1], volumes[i - n + 1:i + 1])) / vol
    return out


# --- преобразование значений в голоса [-1; 1] ---

def clamp(x: float, lo: float = -1.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


# Разница меньше этой считается нулём: иначе погрешность float на плоском рынке даёт голос.
EPSILON = 1e-9


def sign(x: float, eps: float = EPSILON) -> float:
    return 1.0 if x > eps else (-1.0 if x < -eps else 0.0)


def level_vote(value: float, oversold: float, overbought: float) -> float:
    """Осциллятор перекупленности: +1 на уровне перепроданности и ниже, −1 на уровне
    перекупленности и выше, 0 в середине диапазона, линейно между ними."""
    mid = (oversold + overbought) / 2
    if value <= mid:
        return clamp((mid - value) / (mid - oversold))
    return -clamp((value - mid) / (overbought - mid))


def finite(x: Optional[float]) -> Optional[float]:
    return x if x is not None and isfinite(x) else None
