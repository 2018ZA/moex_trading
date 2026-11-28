"""Планировщик APScheduler: регистрирует задачи по cron из конфига."""
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from .config import get_settings
from .services import analysis_service, data_service, trade_initiation, trade_service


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
            misfire_grace_time=30,
        )

    add(data_service.ensure_integrity, cfg.app.schedule["data_service"], "data_service")
    add(trade_service.run, cfg.app.schedule["trade_service"], "trade_service")
    add(analysis_service.run_analysis, cfg.app.schedule["analysis_service"], "analysis_service")
    add(trade_initiation.run, cfg.app.schedule["trade_initiation"], "trade_initiation")
    return sch
