"""Часовой конвейер: свечи → анализ → вход.

Шаги идут последовательно, поэтому анализ видит только что загруженный бар, а вход — только
что рассчитанный сигнал. Сбой шага не отменяет следующие: вход сам отсеивает устаревшие
сигналы по max_signal_age_minutes.
"""
import structlog

from . import analysis_service, data_service, trade_initiation

log = structlog.get_logger(__name__)

STEPS = (
    ("data", data_service.ensure_integrity),
    ("analysis", analysis_service.run_analysis),
    ("trade_initiation", trade_initiation.run),
)


async def run_hourly() -> None:
    for name, step in STEPS:
        try:
            await step()
        except Exception as e:
            log.error("pipeline.step_failed", step=name, error=repr(e))
