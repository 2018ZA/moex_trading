"""Расчёт композитного скора по 8 индикаторам и запись в oscillator_data."""
from decimal import Decimal
import structlog
from sqlalchemy import select
from ..config import get_settings
from ..db.models import KlineData, OscillatorData
from ..db.session import session_scope
from .analysis.indicators import (
    rsi, macd, stochastic, cci, williams_r, mfi,
    ultimate_oscillator, bollinger_position, atr,
)

log = structlog.get_logger(__name__)


async def run_analysis() -> None:
    for inst in get_settings().app.instruments:
        await _analyze(inst.symbol)


async def _analyze(symbol: str) -> None:
    cfg = get_settings()
    async with session_scope() as s:
        res = await s.execute(
            select(KlineData)
            .where(KlineData.symbol == symbol, KlineData.is_complete.is_(True))
            .order_by(KlineData.open_time.desc())
            .limit(cfg.app.analysis["bars_required"])
        )
        bars = list(reversed(res.scalars().all()))

    if len(bars) < cfg.app.analysis["bars_minimum"]:
        log.warning("analysis.skip", symbol=symbol, bars=len(bars))
        return

    highs = [float(b.high_price) for b in bars]
    lows = [float(b.low_price) for b in bars]
    closes = [float(b.close_price) for b in bars]
    vols = [float(b.volume) for b in bars]
    ind = cfg.app.analysis["indicators"]

    rsi_v = rsi(closes, ind["rsi"]["period"])
    rsi_s = "overbought" if rsi_v >= ind["rsi"]["overbought"] else ("oversold" if rsi_v <= ind["rsi"]["oversold"] else "neutral")

    macd_v, sig_v = macd(closes, ind["macd"]["fast"], ind["macd"]["slow"], ind["macd"]["signal"])
    macd_s = "bullish" if macd_v > sig_v else ("bearish" if macd_v < sig_v else "neutral")

    k_v, _ = stochastic(highs, lows, closes, ind["stochastic"]["k_period"], ind["stochastic"]["d_period"])
    stoch_s = "overbought" if k_v >= ind["stochastic"]["overbought"] else ("oversold" if k_v <= ind["stochastic"]["oversold"] else "neutral")

    cci_v = cci(highs, lows, closes, ind["cci"]["period"])
    cci_s = "overbought" if cci_v >= ind["cci"]["overbought"] else ("oversold" if cci_v <= ind["cci"]["oversold"] else "neutral")

    wr_v = williams_r(highs, lows, closes, ind["williams_r"]["period"])
    wr_s = "overbought" if wr_v >= ind["williams_r"]["overbought"] else ("oversold" if wr_v <= ind["williams_r"]["oversold"] else "neutral")

    mfi_v = mfi(highs, lows, closes, vols, ind["mfi"]["period"])
    mfi_s = "overbought" if mfi_v >= ind["mfi"]["overbought"] else ("oversold" if mfi_v <= ind["mfi"]["oversold"] else "neutral")

    uo_v = ultimate_oscillator(highs, lows, closes, tuple(ind["ultimate_oscillator"]["periods"]))
    uo_s = "overbought" if uo_v >= ind["ultimate_oscillator"]["overbought"] else ("oversold" if uo_v <= ind["ultimate_oscillator"]["oversold"] else "neutral")

    bb_p = bollinger_position(closes, ind["bollinger_bands"]["period"], ind["bollinger_bands"]["std_multiplier"])
    bb_s = "overbought" if bb_p == "above_upper" else ("oversold" if bb_p == "below_lower" else "neutral")

    _ = atr(highs, lows, closes, ind["atr"]["period"])

    score = 0
    score += ind["rsi"]["weight_overbought"] if rsi_s == "overbought" else (ind["rsi"]["weight_oversold"] if rsi_s == "oversold" else 0)
    score += ind["macd"]["weight_bullish"] if macd_s == "bullish" else (ind["macd"]["weight_bearish"] if macd_s == "bearish" else 0)
    score += ind["stochastic"]["weight_overbought"] if stoch_s == "overbought" else (ind["stochastic"]["weight_oversold"] if stoch_s == "oversold" else 0)
    score += ind["cci"]["weight_overbought"] if cci_s == "overbought" else (ind["cci"]["weight_oversold"] if cci_s == "oversold" else 0)
    score += ind["williams_r"]["weight_overbought"] if wr_s == "overbought" else (ind["williams_r"]["weight_oversold"] if wr_s == "oversold" else 0)
    score += ind["mfi"]["weight_overbought"] if mfi_s == "overbought" else (ind["mfi"]["weight_oversold"] if mfi_s == "oversold" else 0)
    score += ind["ultimate_oscillator"]["weight_overbought"] if uo_s == "overbought" else (ind["ultimate_oscillator"]["weight_oversold"] if uo_s == "oversold" else 0)
    score += ind["bollinger_bands"]["weight_above_upper"] if bb_p == "above_upper" else (ind["bollinger_bands"]["weight_below_lower"] if bb_p == "below_lower" else 0)

    thr = cfg.app.analysis["score_thresholds"]
    if score >= thr["strong_buy"]:
        overall = "STRONG BUY"
    elif score >= thr["buy"]:
        overall = "BUY"
    elif score <= thr["strong_sell"]:
        overall = "STRONG SELL"
    elif score <= thr["sell"]:
        overall = "SELL"
    else:
        overall = "NEUTRAL"

    async with session_scope() as s:
        s.add(OscillatorData(
            kline_id=bars[-1].id, symbol=symbol, timestamp=bars[-1].open_time,
            rsi=Decimal(str(rsi_v)), rsi_signal=rsi_s,
            macd_line=Decimal(str(macd_v)), macd_signal=macd_s,
            stoch_k=Decimal(str(k_v)), stoch_signal=stoch_s,
            cci=Decimal(str(cci_v)), cci_signal=cci_s,
            williams_r=Decimal(str(wr_v)), wr_signal=wr_s,
            mfi=Decimal(str(mfi_v)), mfi_signal=mfi_s,
            uo=Decimal(str(uo_v)), uo_signal=uo_s,
            bb_position=bb_p, bb_signal=bb_s,
            overall_score=score, overall_signal=overall,
        ))
    log.info("analysis.done", symbol=symbol, score=score, signal=overall)
