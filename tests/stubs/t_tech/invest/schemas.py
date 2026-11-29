"""Имена и числа enum сверены с зеркалом Invest-SDK/invest-python (1.51.0)."""
from enum import IntEnum


class CandleSource(IntEnum):
    CANDLE_SOURCE_UNSPECIFIED = 0
    CANDLE_SOURCE_EXCHANGE = 1


class CandleInterval(IntEnum):
    CANDLE_INTERVAL_HOUR = 4
    CANDLE_INTERVAL_DAY = 5


class OrderDirection(IntEnum):
    ORDER_DIRECTION_BUY = 1
    ORDER_DIRECTION_SELL = 2


class OrderType(IntEnum):
    ORDER_TYPE_LIMIT = 1
    ORDER_TYPE_MARKET = 2


class TimeInForceType(IntEnum):
    TIME_IN_FORCE_DAY = 1


class OrderIdType(IntEnum):
    ORDER_ID_TYPE_EXCHANGE = 1
    ORDER_ID_TYPE_REQUEST = 2


class InstrumentIdType(IntEnum):
    INSTRUMENT_ID_TYPE_TICKER = 2


class OrderExecutionReportStatus(IntEnum):
    EXECUTION_REPORT_STATUS_UNSPECIFIED = 0
    EXECUTION_REPORT_STATUS_FILL = 1
    EXECUTION_REPORT_STATUS_REJECTED = 2
    EXECUTION_REPORT_STATUS_CANCELLED = 3
    EXECUTION_REPORT_STATUS_NEW = 4
    EXECUTION_REPORT_STATUS_PARTIALLYFILL = 5


Quotation = MoneyValue = object
