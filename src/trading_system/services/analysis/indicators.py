"""Чистые функции индикаторов — без зависимостей от БД/API."""
from __future__ import annotations
from statistics import mean, pstdev
from typing import Sequence


def rsi(closes: Sequence[float], period: int = 14) -> float:
    deltas = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    recent = deltas[-period:]
    gains = [d for d in recent if d > 0]
    losses = [abs(d) for d in recent if d < 0]
    avg_gain = mean(gains) if gains else 0.0
    avg_loss = mean(losses) if losses else 0.0
    if avg_loss == 0:
        return 100.0
    return 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)


def ema(values: Sequence[float], period: int) -> list[float]:
    if not values:
        return []
    alpha = 2.0 / (period + 1)
    out = [values[0]]
    for v in values[1:]:
        out.append(alpha * v + (1 - alpha) * out[-1])
    return out


def macd(closes, fast=12, slow=26, signal=9):
    ef, es = ema(closes, fast), ema(closes, slow)
    line = [f - s for f, s in zip(ef, es)]
    sig = ema(line, signal)
    return line[-1], sig[-1]


def stochastic(highs, lows, closes, k_period=14, d_period=3):
    ks = []
    for i in range(len(closes) - d_period + 1, len(closes)):
        wh = max(highs[i - k_period + 1:i + 1])
        wl = min(lows[i - k_period + 1:i + 1])
        ks.append(50.0 if wh == wl else 100.0 * (closes[i] - wl) / (wh - wl))
    return ks[-1], mean(ks)


def cci(highs, lows, closes, period=20):
    tp = [(h + l + c) / 3 for h, l, c in zip(highs[-period:], lows[-period:], closes[-period:])]
    sma = mean(tp)
    dev = mean(abs(x - sma) for x in tp)
    return 0.0 if dev == 0 else (tp[-1] - sma) / (0.015 * dev)


def williams_r(highs, lows, closes, period=14):
    wh = max(highs[-period:])
    wl = min(lows[-period:])
    return -50.0 if wh == wl else -100.0 * (wh - closes[-1]) / (wh - wl)


def mfi(highs, lows, closes, volumes, period=14):
    tp = [(h + l + c) / 3 for h, l, c in zip(highs, lows, closes)]
    raw = [t * v for t, v in zip(tp, volumes)]
    pos = neg = 0.0
    for i in range(len(tp) - period, len(tp)):
        d = tp[i] - tp[i - 1]
        if d > 0:
            pos += raw[i]
        elif d < 0:
            neg += raw[i]
    if neg == 0:
        return 100.0
    return 100.0 - 100.0 / (1.0 + pos / neg)


def ultimate_oscillator(highs, lows, closes, periods=(7, 14, 28)):
    bp, tr = [], []
    for i in range(1, len(closes)):
        tl = min(lows[i], closes[i - 1])
        bp.append(closes[i] - tl)
        tr.append(max(highs[i], closes[i - 1]) - tl)
    ratios = [sum(bp[-p:]) / sum(tr[-p:]) if sum(tr[-p:]) else 0.0 for p in periods]
    return 100.0 * (4 * ratios[0] + 2 * ratios[1] + ratios[2]) / 7.0


def bollinger_position(closes, period=20, mult=2.0):
    w = closes[-period:]
    mid = mean(w)
    sd = pstdev(w)
    up, lo = mid + mult * sd, mid - mult * sd
    return "above_upper" if closes[-1] >= up else ("below_lower" if closes[-1] <= lo else "between")


def atr(highs, lows, closes, period=14):
    trs = [max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))
           for i in range(1, len(closes))]
    return mean(trs[-period:])
