"""Планировщик APScheduler: регистрирует задачи по cron из конфига."""
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from .config import get_settings
from .services import pipeline, trade_service


def build_scheduler() -> AsyncIOScheduler:
    cfg = get_settings()
    sch = AsyncIOScheduler(timezone="UTC")

    def add(func, cron: str, jid: str) -> None:
        sch.add_job(
            func,
            CronTrigger.from_crontab(cron),
            id=jid,
            max_instances=1,
            coalesce=True,
            # Конвейер может опоздать на загрузке истории; лучше поздно, чем пропустить час.
            misfire_grace_time=300,
        )

    add(pipeline.run_hourly, cfg.app.schedule["pipeline"], "pipeline")
    add(trade_service.run, cfg.app.schedule["trade_service"], "trade_service")
    return sch
