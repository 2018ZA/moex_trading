"""Точка входа: инициализация конфига, логирования, планировщика."""
import asyncio
import logging

import structlog

from .config import get_settings
from .scheduler import build_scheduler


async def main() -> None:
    settings = get_settings()
    level = logging.getLevelName(str(settings.app.logging.get("level", "INFO")).upper())
    structlog.configure(
        # JSON-строка на событие: {"event", "level", "timestamp" (UTC ISO), ...}.
        # moexctl logs разбирает именно этот формат.
        processors=[
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(ensure_ascii=False),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(
            level if isinstance(level, int) else logging.INFO),
    )
    log = structlog.get_logger()

    log.info(
        "system.start",
        mode=settings.app.environment.mode,
        instruments=len(settings.app.instruments),
        trading_enabled=settings.app.features["enable_trading"],
        dry_run=settings.app.features.get("dry_run", False),
    )

    sch = build_scheduler()
    sch.start()
    log.info("scheduler.started", jobs=[j.id for j in sch.get_jobs()])

    try:
        while True:
            await asyncio.sleep(3600)
    except (KeyboardInterrupt, asyncio.CancelledError):
        log.info("system.stop")
        sch.shutdown(wait=False)


if __name__ == "__main__":
    asyncio.run(main())
