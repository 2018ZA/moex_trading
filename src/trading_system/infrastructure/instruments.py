"""Сопоставление символа из конфигурации (TICKER_CLASSCODE) с инструментом T-Invest.

Ордера, позиции и цены сопоставляются по instrument_uid, а не по символу.
Лотность берётся из API: она меняется при сплитах и решениях биржи.
"""
from dataclasses import dataclass

from t_tech.invest.schemas import InstrumentIdType


@dataclass(frozen=True)
class InstrumentInfo:
    uid: str
    lot: int
    instrument_type: str
    api_trade_available: bool


def split_symbol(symbol: str) -> tuple[str, str]:
    ticker, sep, class_code = symbol.rpartition("_")
    if not sep or not ticker or not class_code:
        raise ValueError(f"Символ должен иметь вид TICKER_CLASSCODE: {symbol!r}")
    return ticker, class_code


async def resolve_instrument(client, symbol: str) -> InstrumentInfo:
    ticker, class_code = split_symbol(symbol)
    response = await client.instruments.get_instrument_by(
        id_type=InstrumentIdType.INSTRUMENT_ID_TYPE_TICKER,
        class_code=class_code,
        id=ticker,
    )
    item = response.instrument
    return InstrumentInfo(
        uid=item.uid,
        lot=item.lot,
        instrument_type=item.instrument_type,
        api_trade_available=item.api_trade_available_flag,
    )
