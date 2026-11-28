"""Точка входа: инициализация конфига, логирования, планировщика."""
import asyncio

import structlog

from .config import get_settings
from .scheduler import build_scheduler


async def main() -> None:
    settings = get_settings()
    structlog.configure(processors=[structlog.processors.JSONRenderer()])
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
