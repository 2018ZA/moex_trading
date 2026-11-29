"""Каталог индикаторов: семейство, источник баров и параметры по умолчанию.

Семейства голосуют по-разному, и это учтено при сборке балла:
- trend, momentum, volume — по направлению: + означает восходящее движение;
- oscillators — против крайностей: + означает перепроданность (ожидание отскока);
- pivots — положение цены относительно равновесия предыдущих периодов.

Внутри семейства голоса усредняются с весами. Поэтому родственные индикаторы делят вес
семейства, а не умножают его. Точный дубль (Williams %R = быстрый %K − 100) по умолчанию
считается и сохраняется, но имеет вес 0.
"""
from __future__ import annotations

FAMILIES = ("trend", "momentum", "oscillators", "volume", "pivots")

INDICATORS: dict[str, dict] = {
    # --- тренд (часовые бары, кроме *_1d) ---
    "ema_alignment": {"family": "trend", "source": "1h", "params": {"periods": [20, 50, 200]}},
    "macd": {"family": "trend", "source": "1h", "params": {"fast": 12, "slow": 26, "signal": 9}},
    "adx": {"family": "trend", "source": "1h", "params": {"period": 14, "weak": 20, "strong": 30}},
    "aroon": {"family": "trend", "source": "1h", "params": {"period": 25}},
    "ichimoku": {"family": "trend", "source": "1h",
                 "params": {"tenkan": 9, "kijun": 26, "senkou": 52}},
    "parabolic_sar": {"family": "trend", "source": "1h", "params": {"step": 0.02, "max_step": 0.2}},
    "supertrend": {"family": "trend", "source": "1h", "params": {"period": 10, "multiplier": 3.0}},
    "ema_alignment_1d": {"family": "trend", "source": "1d", "params": {"periods": [50, 200]}},
    "macd_1d": {"family": "trend", "source": "1d", "params": {"fast": 12, "slow": 26, "signal": 9}},
    # --- импульс ---
    "roc": {"family": "momentum", "source": "1h", "params": {"period": 12}},
    "trix": {"family": "momentum", "source": "1h", "params": {"period": 15, "signal": 9}},
    "tsi": {"family": "momentum", "source": "1h", "params": {"long": 25, "short": 13, "signal": 7}},
    "awesome_oscillator": {"family": "momentum", "source": "1h", "params": {"fast": 5, "slow": 34}},
    # --- осцилляторы перекупленности/перепроданности ---
    "rsi": {"family": "oscillators", "source": "1h",
            "params": {"period": 14, "oversold": 30, "overbought": 70}},
    "stochastic": {"family": "oscillators", "source": "1h",
                   "params": {"k_period": 14, "k_smooth": 3, "d_period": 3,
                              "oversold": 20, "overbought": 80}},
    "stoch_rsi": {"family": "oscillators", "source": "1h",
                  "params": {"rsi_period": 14, "stoch_period": 14, "k_smooth": 3, "d_period": 3,
                             "oversold": 20, "overbought": 80}},
    "williams_r": {"family": "oscillators", "source": "1h", "weight": 0.0,
                   "params": {"period": 14, "oversold": -80, "overbought": -20}},
    "cci": {"family": "oscillators", "source": "1h",
            "params": {"period": 20, "oversold": -100, "overbought": 100}},
    "cmo": {"family": "oscillators", "source": "1h",
            "params": {"period": 14, "oversold": -50, "overbought": 50}},
    "ultimate_oscillator": {"family": "oscillators", "source": "1h",
                            "params": {"periods": [7, 14, 28], "oversold": 30, "overbought": 70}},
    "mfi": {"family": "oscillators", "source": "1h",
            "params": {"period": 14, "oversold": 20, "overbought": 80}},
    "bollinger": {"family": "oscillators", "source": "1h",
                  "params": {"period": 20, "std_multiplier": 2.0}},
    "keltner": {"family": "oscillators", "source": "1h",
                "params": {"ema_period": 20, "atr_period": 10, "multiplier": 2.0}},
    # --- объём (в лотах, как отдаёт API) ---
    "cmf": {"family": "volume", "source": "1h", "params": {"period": 20, "scale": 0.25}},
    "chaikin_oscillator": {"family": "volume", "source": "1h", "params": {"fast": 3, "slow": 10}},
    "obv": {"family": "volume", "source": "1h", "params": {"ema_period": 20}},
    "force_index": {"family": "volume", "source": "1h", "params": {"period": 13}},
    "vwap": {"family": "volume", "source": "1h", "params": {"period": 20}},
    # --- волатильность: не голосует, нужна для риска и нормировки ---
    "atr": {"family": None, "source": "1h", "params": {"period": 14}},
}


def resolve(overrides: dict[str, dict]) -> dict[str, dict]:
    """Параметры по умолчанию с переопределениями из YAML. Неизвестные имена — ошибка."""
    unknown = set(overrides) - set(INDICATORS)
    if unknown:
        raise ValueError(f"Неизвестные индикаторы в конфиге: {sorted(unknown)}")
    result = {}
    for name, spec in INDICATORS.items():
        user = dict(overrides.get(name) or {})
        weight = float(user.pop("weight", spec.get("weight", 1.0)))
        if weight < 0:
            raise ValueError(f"{name}: вес не может быть отрицательным")
        bad = set(user) - set(spec["params"])
        if bad:
            raise ValueError(f"{name}: неизвестные параметры {sorted(bad)}")
        result[name] = {"family": spec["family"], "source": spec["source"], "weight": weight,
                        "params": {**spec["params"], **user}}
    return result
