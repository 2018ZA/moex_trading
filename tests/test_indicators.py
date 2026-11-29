"""Формулы индикаторов и пивотов: эталоны, тождества и граничные случаи."""
import math
import random
from datetime import datetime, timedelta, timezone

import pytest

from trading_system.services.analysis import indicators as ind
from trading_system.services.analysis import pivots as pv

# Пример RSI(14) из учебника StockCharts (ChartSchool, «Relative Strength Index»).
WILDER_CLOSES = [44.3389, 44.0902, 44.1497, 43.6124, 44.2779, 44.8264, 45.0955, 45.4245, 45.8433,
                 46.0826, 45.8931, 46.0328, 45.6140, 46.2820, 46.2820, 46.0028, 46.0328, 46.4116,
                 46.2222, 45.6439, 46.2122, 46.2521, 45.7137, 46.4515, 45.7835, 45.3548, 44.0288,
                 44.1783, 44.2181, 44.5672, 43.4205, 42.6628, 43.1314]
WILDER_RSI = [70.53, 66.32, 66.55, 69.41, 66.36, 57.97, 62.93, 63.26, 56.06, 62.38, 54.71,
              50.42, 39.99, 41.46, 41.87, 45.46, 37.30, 33.08, 37.77]


def ohlc(n=300, seed=1, drift=0.0):
    rnd = random.Random(seed)
    p, h, lo, c, v = 100.0, [], [], [], []
    for _ in range(n):
        o = p
        p *= 1 + drift + rnd.gauss(0, 0.01)
        h.append(max(o, p) * (1 + abs(rnd.gauss(0, 0.003))))
        lo.append(min(o, p) * (1 - abs(rnd.gauss(0, 0.003))))
        c.append(p)
        v.append(float(rnd.randint(1, 1000)))
    return h, lo, c, v


def approx(a, b, tol=1e-9):
    return a is not None and abs(a - b) <= tol


# --- базовые серии ---

def test_ema_is_seeded_with_sma():
    assert ind.ema([1, 2, 3, 4, 5], 3) == [None, None, 2.0, 3.0, 4.0]
    assert ind.sma([1, 2, 3, 4], 2) == [None, 1.5, 2.5, 3.5]


def test_rma_is_wilder_smoothing():
    assert ind.rma([2, 4, 6, 8], 2) == [None, 3.0, 4.5, 6.25]


def test_series_with_leading_none():
    assert ind.sma([None, None, 1, 3, 5], 2) == [None, None, None, 2.0, 4.0]


# --- RSI ---

def test_rsi_matches_wilder_reference():
    values = ind.rsi(WILDER_CLOSES, 14)
    assert values[:14] == [None] * 14
    for got, want in zip(values[14:], WILDER_RSI):
        assert abs(got - want) < 0.01, (got, want)


def test_rsi_audit_example_uses_period_not_count():
    # 13 приростов по 0.1 и одна потеря 5: средние делятся на период, а не на число движений.
    closes = [100.0]
    for _ in range(13):
        closes.append(closes[-1] + 0.1)
    closes.append(closes[-1] - 5)
    assert abs(ind.rsi(closes, 14)[-1] - 100 * 1.3 / 6.3) < 1e-9  # 20.63


def test_rsi_flat_and_monotonic():
    assert ind.rsi([5.0] * 30)[-1] == 50.0
    assert ind.rsi([float(i) for i in range(30)])[-1] == 100.0
    assert ind.rsi([float(-i) for i in range(30)])[-1] == 0.0


# --- стохастик, %R, Stoch RSI ---

def test_stochastic_slow_k_and_d_use_full_windows():
    h, lo, c, _ = ohlc(60)
    fast = [None if i < 13 else 100 * (c[i] - min(lo[i - 13:i + 1]))
            / (max(h[i - 13:i + 1]) - min(lo[i - 13:i + 1])) for i in range(60)]
    k, d = ind.stochastic(h, lo, c, 14, 3, 3)
    slow = [sum(fast[i - 2:i + 1]) / 3 for i in range(57, 60)]
    assert approx(k[-1], slow[-1])
    assert approx(d[-1], sum(slow) / 3)  # %D — по трём значениям %K, а не по двум


def test_williams_r_is_fast_k_minus_100():
    h, lo, c, _ = ohlc(50)
    wr = ind.williams_r(h, lo, c, 14)
    fk = ind.stochastic_fast_k(h, lo, c, 14)
    assert all(a is None or approx(a, b - 100) for a, b in zip(wr, fk))


def test_stoch_rsi_bounds():
    _, _, c, _ = ohlc(120)
    k, d = ind.stoch_rsi(c)
    assert all(0 <= x <= 100 for x in k if x is not None)
    assert k[-1] is not None and d[-1] is not None


# --- прочие осцилляторы ---

def test_cci_brute_force():
    h, lo, c, _ = ohlc(40)
    tp = [(a + b + x) / 3 for a, b, x in zip(h, lo, c)][-20:]
    mean = sum(tp) / 20
    md = sum(abs(x - mean) for x in tp) / 20
    assert approx(ind.cci(h, lo, c, 20)[-1], (tp[-1] - mean) / (0.015 * md))


def test_cmo_equals_scaled_cutler_rsi():
    _, _, c, _ = ohlc(40)
    d = [c[i] - c[i - 1] for i in range(len(c) - 14, len(c))]
    up, down = sum(x for x in d if x > 0), -sum(x for x in d if x < 0)
    cutler_rsi = 100 * up / (up + down)
    assert approx(ind.cmo(c, 14)[-1], 2 * cutler_rsi - 100)


def test_ultimate_oscillator_needs_29_bars_for_28_window():
    h, lo, c, _ = ohlc(29)
    assert ind.ultimate_oscillator(h[:28], lo[:28], c[:28])[-1] is None
    assert ind.ultimate_oscillator(h, lo, c)[-1] is not None


def test_mfi_brute_force_and_flat():
    h, lo, c, v = ohlc(30)
    tp = [(a + b + x) / 3 for a, b, x in zip(h, lo, c)]
    pos = sum(tp[i] * v[i] for i in range(16, 30) if tp[i] > tp[i - 1])
    neg = sum(tp[i] * v[i] for i in range(16, 30) if tp[i] < tp[i - 1])
    assert approx(ind.mfi(h, lo, c, v, 14)[-1], 100 - 100 / (1 + pos / neg))
    flat = [10.0] * 30
    assert ind.mfi(flat, flat, flat, [5.0] * 30)[-1] == 50.0


def test_bollinger_percent_b_and_flat():
    _, _, c, _ = ohlc(40)
    mid, up, lo, pct = (s[-1] for s in ind.bollinger(c, 20, 2.0))
    w = c[-20:]
    m = sum(w) / 20
    sd = math.sqrt(sum((x - m) ** 2 for x in w) / 20)  # стандартное отклонение генеральной совокупности
    assert approx(mid, m) and approx(up, m + 2 * sd) and approx(pct, (c[-1] - (m - 2 * sd)) / (4 * sd))
    assert ind.bollinger([7.0] * 25)[3][-1] == 0.5


def test_atr_wilder_by_hand():
    h, lo, c = [10, 12, 11, 13], [9, 10, 9, 11], [9.5, 11, 10, 12]
    # TR: -, max(2,2.5,0.5)=2.5, max(2,0,2)=2, max(2,3,1)=3
    assert ind.atr(h, lo, c, 2) == [None, None, 2.25, 2.625]


# --- тренд ---

def test_macd_zero_on_constant_and_positive_in_uptrend():
    line, sig, hist = ind.macd([50.0] * 60)
    assert line[-1] == 0 and hist[-1] == 0
    line, _, _ = ind.macd([float(i) for i in range(60)])
    assert line[-1] > 0


def test_dmi_trend_direction():
    up = [float(i) for i in range(80)]
    pdi, mdi, adx = ind.dmi([x + 1 for x in up], [x - 1 for x in up], up)
    assert pdi[-1] > mdi[-1] and adx[-1] > 50
    down = up[::-1]
    pdi, mdi, adx = ind.dmi([x + 1 for x in down], [x - 1 for x in down], down)
    assert mdi[-1] > pdi[-1] and adx[-1] > 50


def test_aroon_new_high_and_low():
    h = [1.0] * 30 + [5.0]
    lo = [0.5] * 31
    up, down = ind.aroon(h, lo, 25)
    assert up[-1] == 100.0 and down[-1] == 100.0  # равные минимумы: самый поздний — текущий бар


def test_ichimoku_cloud_shift():
    up = [float(i) for i in range(100)]
    t, k, a, b = ind.ichimoku(up, up)
    # облако текущего бара построено 26 баров назад
    assert approx(a[-1], ((up[-27] + up[-35]) / 2 + (up[-27] + up[-52]) / 2) / 2)
    assert up[-1] > max(a[-1], b[-1])


def test_parabolic_sar_follows_and_reverses():
    rising = [float(i) for i in range(40)]
    sar, is_up = ind.parabolic_sar([x + 0.5 for x in rising], [x - 0.5 for x in rising])
    assert is_up[-1] and sar[-1] < rising[-1] - 0.5
    falling = rising + [rising[-1] - 3 * i for i in range(1, 10)]
    sar, is_up = ind.parabolic_sar([x + 0.5 for x in falling], [x - 0.5 for x in falling])
    assert is_up[-1] is False and sar[-1] > falling[-1]


def test_supertrend_direction():
    rising = [float(i) for i in range(60)]
    _, up = ind.supertrend([x + 0.5 for x in rising], [x - 0.5 for x in rising], rising)
    assert up[-1] is True
    falling = rising[::-1]
    _, up = ind.supertrend([x + 0.5 for x in falling], [x - 0.5 for x in falling], falling)
    assert up[-1] is False


# --- импульс и объём ---

def test_roc_trix_tsi_ao_signs():
    rising = [100 * 1.01 ** i for i in range(120)]
    assert approx(ind.roc(rising, 12)[-1], 100 * (1.01 ** 12 - 1))
    assert ind.trix(rising)[0][-1] > 0
    assert ind.tsi(rising)[0][-1] > 99  # монотонный рост: TSI → 100
    assert ind.awesome_oscillator([x * 1.01 for x in rising], [x * 0.99 for x in rising])[-1] > 0


def test_volume_indicators():
    h, lo, c, v = ohlc(60)
    mfv = [0 if a == b else ((x - b) - (a - x)) / (a - b) * vol
           for a, b, x, vol in zip(h, lo, c, v)]
    assert approx(ind.cmf(h, lo, c, v, 20)[-1], sum(mfv[-20:]) / sum(v[-20:]))
    o = ind.obv(c, v)
    assert o[1] == (v[1] if c[1] > c[0] else -v[1] if c[1] < c[0] else 0)
    tp = [(a + b + x) / 3 for a, b, x in zip(h, lo, c)]
    assert approx(ind.rolling_vwap(h, lo, c, v, 20)[-1],
                  sum(t * x for t, x in zip(tp[-20:], v[-20:])) / sum(v[-20:]))
    assert ind.cmf([1.0] * 25, [1.0] * 25, [1.0] * 25, [0.0] * 25)[-1] == 0.0


# --- голоса ---

@pytest.mark.parametrize("value,vote", [(30, 1), (10, 1), (50, 0), (70, -1), (90, -1), (40, 0.5)])
def test_level_vote(value, vote):
    assert ind.level_vote(value, 30, 70) == vote


def test_sign_ignores_float_noise():
    assert ind.sign(1e-12) == 0 and ind.sign(1e-6) == 1


# --- пивоты ---

def test_pivot_levels_by_hand():
    cl = pv.levels("classic", 100, 110, 90, 105)
    assert approx(cl["pp"], 305 / 3) and approx(cl["r1"], 2 * 305 / 3 - 90)
    assert approx(cl["s1"], 2 * 305 / 3 - 110) and approx(cl["r2"], 305 / 3 + 20)
    assert approx(cl["r3"], 110 + 2 * (305 / 3 - 90)) and approx(cl["s3"], 90 - 2 * (110 - 305 / 3))
    assert approx(pv.levels("fibonacci", 100, 110, 90, 105)["r1"], 305 / 3 + 0.382 * 20)
    assert approx(pv.levels("camarilla", 100, 110, 90, 105)["r1"], 105 + 22 / 12)
    assert approx(pv.levels("woodie", 100, 110, 90, 105)["pp"], 102.5)
    dm = pv.levels("demark", 100, 110, 90, 105)  # закрытие выше открытия
    assert (dm["pp"], dm["r1"], dm["s1"]) == (103.75, 117.5, 97.5)


def test_pivot_vote():
    lv = {"pp": 100.0, "r1": 110.0, "s1": 80.0}
    assert pv.pivot_vote(110, lv) == 1 and pv.pivot_vote(130, lv) == 1
    assert pv.pivot_vote(100, lv) == 0 and pv.pivot_vote(105, lv) == 0.5
    assert pv.pivot_vote(80, lv) == -1 and pv.pivot_vote(90, lv) == -0.5
    assert pv.pivot_vote(100, {"pp": 100.0, "r1": 100.0, "s1": 100.0}) == 0


def bars(n, step, end, start_price=100.0):
    out = []
    for i in range(n):
        t = end - (n - i) * step
        p = start_price + i
        out.append(pv.Bar(t, t + step, p, p + 1, p - 1, p + 0.5))
    return out


def test_pivot_windows_exclude_current_bar_and_check_history():
    end = datetime(2026, 11, 27, 12, tzinfo=timezone.utc)
    hourly = bars(30, timedelta(hours=1), end)
    daily = bars(400, timedelta(days=1), end.replace(hour=0))
    res = pv.analyze(
        price=hourly[-1].close, hourly=hourly, daily=daily,
        horizons=[pv.Horizon("1h", bars=1), pv.Horizon("4h", bars=4), pv.Horizon("1d", days=1),
                  pv.Horizon("12m", days=365), pv.Horizon("2y", days=730),
                  pv.Horizon("48h", bars=48)],
        vote_method="classic", now=end, daily_max_staleness=timedelta(days=5))
    hz = res["horizons"]
    assert hz["1h"]["close"] == hourly[-2].close and hz["1h"]["bars"] == 1
    assert hz["4h"]["high"] == max(b.high for b in hourly[-5:-1])
    assert hz["1d"]["bars"] == 1 and hz["1d"]["close"] == daily[-1].close
    assert hz["12m"]["bars"] == 365
    assert hz["2y"]["error"] == "history_shorter_than_horizon"
    assert hz["48h"]["error"] == "insufficient_hourly_bars"
    assert res["valid_horizons"] == 4
    assert res["nearest_support"]["value"] < hourly[-1].close < res["nearest_resistance"]["value"]


def test_stale_daily_bars_do_not_vote():
    end = datetime(2026, 11, 27, 12, tzinfo=timezone.utc)
    daily = bars(30, timedelta(days=1), end - timedelta(days=10))
    res = pv.analyze(price=100, hourly=[], daily=daily, horizons=[pv.Horizon("1d", days=1)],
                     vote_method="classic", now=end, daily_max_staleness=timedelta(days=5))
    assert res["horizons"]["1d"]["error"] == "daily_bars_stale" and res["score"] is None
