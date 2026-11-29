"""Расчёт сигналов по прошлым барам (без сделок).

Для каждого часового бара используется ровно то, что было бы доступно в реальном времени:
bars_required часовых баров, заканчивающихся этим баром, и дневные бары дней до дня бара.
Строки пишутся в oscillator_data. Сделки они не открывают: вход использует только самый
последний бар не старше max_signal_age_minutes, выход по сигналу — только бары после входа.
"""
from __future__ import annotations

import asyncio
import logging
import multiprocessing
import os
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime
from typing import Callable, Optional

import structlog
from sqlalchemy import select

from ..config import get_settings
from ..db.models import KlineData, OscillatorData
from ..db.session import session_scope
from ..strategy import ActiveStrategy
from . import analysis_service

_BATCH = 100


async def compute_signals(symbol: str, since: datetime, strategy: Optional[ActiveStrategy] = None,
                          force: bool = False,
                          progress: Optional[Callable[[int, int], None]] = None) -> int:
    """Считает недостающие (или все при force) сигналы баров с open_time >= since."""
    cfg = get_settings().app.analysis
    async with session_scope() as s:
        hourly_rows = (await s.execute(
            select(KlineData).where(KlineData.symbol == symbol, KlineData.interval == "1h",
                                    KlineData.is_complete.is_(True))
            .order_by(KlineData.open_time))).scalars().all()
        daily_rows = (await s.execute(
            select(KlineData).where(KlineData.symbol == symbol, KlineData.interval == "1d")
            .order_by(KlineData.open_time))).scalars().all()
        existing = set()
        if not force:
            existing = set((await s.execute(
                select(OscillatorData.timestamp).where(OscillatorData.symbol == symbol,
                                                       OscillatorData.timestamp >= since)
            )).scalars().all())

    hourly = [analysis_service.bar_of(r) for r in hourly_rows]
    daily = [analysis_service.bar_of(r) for r in daily_rows]
    daily_times = [b.open_time for b in daily]
    todo = [i for i, r in enumerate(hourly_rows)
            if i + 1 >= cfg.bars_minimum and r.open_time >= since and r.open_time not in existing]
    profile = strategy.for_symbol(symbol) if strategy else None

    pending: list[dict] = []

    async def flush() -> None:
        if pending:
            async with session_scope() as s:
                await s.execute(analysis_service.upsert_statement(pending))
            pending.clear()

    for n, i in enumerate(todo, start=1):
        window = hourly[max(0, i + 1 - cfg.bars_required):i + 1]
        days = analysis_service.daily_before(daily, daily_times, window[-1].open_time, cfg)
        result = analysis_service.evaluate(window, days, cfg, profile)
        pending.append(analysis_service.row_for(
            symbol, hourly_rows[i].id, hourly_rows[i].open_time, result))
        if len(pending) >= _BATCH:
            await flush()
            if progress:
                progress(n, len(todo))
    await flush()
    return len(todo)


def default_jobs() -> int:
    # одно ядро остаётся торговому сервису и БД
    return max(1, min((os.cpu_count() or 2) - 1, 8))


def _worker(symbol: str, since: datetime, force: bool) -> int:
    """Расчёт одного инструмента в отдельном процессе со своим подключением к БД."""
    try:
        os.nice(5)  # приоритет у торгового сервиса
    except (AttributeError, OSError):
        pass
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.WARNING))

    async def run() -> int:
        from ..db import session
        from ..strategy import NoActiveProfile, load_strategy
        try:
            try:
                strategy = await load_strategy()
            except NoActiveProfile:
                strategy = None
            return await compute_signals(symbol, since, strategy, force)
        finally:
            await session.get_engine().dispose()

    return asyncio.run(run())


def compute_many(symbols: list[str], since: datetime, force: bool = False, jobs: int = 1,
                 progress: Optional[Callable[[str, int, int], None]] = None) -> dict[str, int]:
    """Сигналы нескольких инструментов параллельно. Вызывать вне цикла asyncio."""
    done: dict[str, int] = {}
    context = multiprocessing.get_context("spawn")
    with ProcessPoolExecutor(max_workers=max(1, jobs), mp_context=context) as pool:
        futures = {pool.submit(_worker, s, since, force): s for s in symbols}
        for future in as_completed(futures):
            symbol = futures[future]
            done[symbol] = future.result()
            if progress:
                progress(symbol, done[symbol], len(done))
    return done
