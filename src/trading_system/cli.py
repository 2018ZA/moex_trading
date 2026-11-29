"""moexctl — статистика по БД, проверки состояния и просмотр логов торговой системы.

    moexctl                      сводка (= status)
    moexctl check [--broker]     проверки PASS/WARN/FAIL; код выхода 0/1/2
    moexctl candles [SYMBOL]     загруженные свечи по инструментам (или бары одного)
    moexctl signals [--hours N]  последний анализ по каждому инструменту и статистика скора
    moexctl indicators SYMBOL    индикаторы, семейства и пивоты последнего анализа
    moexctl trades [--days N]    активные сделки и статистика закрытых
    moexctl risk [--days N]      капитал, просадка по дням, блокировки
    moexctl logs [...]           логи сервиса (journalctl) в читаемом виде

Время выводится по Москве (МСК). Только чтение: команда ничего не меняет в БД.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional
from zoneinfo import ZoneInfo

from sqlalchemy import text

ROOT = Path(__file__).resolve().parents[2]
MSK = ZoneInfo("Europe/Moscow")
SERVICE = "moex-trading"
ACTIVE_STATUSES = ("PENDING_OPEN", "OPEN", "PENDING_CLOSE", "RECONCILIATION_NEEDED")
BUY_SIGNALS = ("BUY", "STRONG BUY")
SELL_SIGNALS = ("SELL", "STRONG SELL")


# ============================================================== вывод

class Style:
    enabled = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None

    @classmethod
    def wrap(cls, code: str, s: str) -> str:
        return f"\033[{code}m{s}\033[0m" if cls.enabled else s


def red(s: str) -> str: return Style.wrap("31", s)
def green(s: str) -> str: return Style.wrap("32", s)
def yellow(s: str) -> str: return Style.wrap("33", s)
def bold(s: str) -> str: return Style.wrap("1", s)
def dim(s: str) -> str: return Style.wrap("2", s)


def _visible_len(s: str) -> int:
    import re
    return len(re.sub(r"\033\[[0-9;]*m", "", s))


def table(headers: list[str], rows: list[list[Any]], right: Iterable[int] = ()) -> str:
    """Простая текстовая таблица; right — индексы колонок с выравниванием вправо."""
    right = set(right)
    cells = [[("" if v is None else str(v)) for v in row] for row in rows]
    widths = [_visible_len(h) for h in headers]
    for row in cells:
        for i, v in enumerate(row):
            widths[i] = max(widths[i], _visible_len(v))

    def fmt(row: list[str]) -> str:
        out = []
        for i, v in enumerate(row):
            pad = " " * (widths[i] - _visible_len(v))
            out.append(pad + v if i in right else v + pad)
        return "  ".join(out).rstrip()

    lines = [bold(fmt(headers)), dim("  ".join("─" * w for w in widths))]
    lines += [fmt(r) for r in cells]
    return "\n".join(lines)


def section(title: str) -> None:
    print(f"\n{bold('■ ' + title)}")


def ts(dt: Optional[datetime], with_date: bool = True) -> str:
    if dt is None:
        return "—"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(MSK).strftime("%d.%m.%y %H:%M" if with_date else "%H:%M")


def ago(dt: Optional[datetime], now: Optional[datetime] = None) -> str:
    """Длительность от dt до now: «3ч 05м», «2д 4ч»."""
    if dt is None:
        return "—"
    return duration((now or datetime.now(timezone.utc)) - dt)


def duration(td: timedelta) -> str:
    sec = int(td.total_seconds())
    sign = "−" if sec < 0 else ""
    sec = abs(sec)
    d, rem = divmod(sec, 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    if d:
        return f"{sign}{d}д {h}ч"
    if h:
        return f"{sign}{h}ч {m:02d}м"
    return f"{sign}{m}м"


def num(x: Any, digits: int = 2) -> str:
    if x is None:
        return "—"
    return f"{float(x):,.{digits}f}".replace(",", " ")


def signed(x: Any, digits: int = 2, colored: bool = True) -> str:
    if x is None:
        return "—"
    v = float(x)
    s = f"{v:+,.{digits}f}".replace(",", " ")
    if not colored or v == 0:
        return s
    return green(s) if v > 0 else red(s)


def pct(x: Any, digits: int = 2) -> str:
    return "—" if x is None else f"{float(x) * 100:.{digits}f}%"


def color_signal(sig: Optional[str]) -> str:
    if sig in BUY_SIGNALS:
        return green(sig)
    if sig in SELL_SIGNALS:
        return red(sig)
    return sig or "—"


def score_bar(x: Optional[float], width: int = 10) -> str:
    """[-1..1] → ▁▁▁▁▁|█████ для быстрого визуального сравнения."""
    if x is None:
        return " " * (2 * width + 1)
    n = min(width, round(abs(x) * width))
    left = " " * width if x >= 0 else " " * (width - n) + red("█" * n)
    right_ = (green("█" * n) + " " * (width - n)) if x > 0 else " " * width
    return left + "│" + right_


# ============================================================== БД

async def fetch(sql: str, **params) -> list[dict]:
    from .db import session

    async with session.get_engine().connect() as conn:
        result = await conn.execute(text(sql), params)
        return [dict(r) for r in result.mappings().all()]


def settings():
    from .config import get_settings
    return get_settings()


def configured_symbols() -> list[str]:
    return [i.symbol for i in settings().app.instruments]


# ============================================================== systemd / journal

def service_state() -> dict[str, str]:
    if shutil.which("systemctl") is None:
        return {}
    props = "ActiveState,SubState,ActiveEnterTimestamp,NRestarts,MainPID"
    try:
        out = subprocess.run(["systemctl", "show", SERVICE, "-p", props],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)


@dataclass
class LogEntry:
    time: datetime
    level: str            # debug/info/warning/error/critical или "text" для не-JSON строк
    event: str
    fields: dict
    raw: str

    @property
    def is_problem(self) -> bool:
        if self.level in ("warning", "error", "critical", "exception"):
            return True
        if self.level == "text":
            low = self.raw.lower()
            return any(w in low for w in ("traceback", "error", "exception", "failed"))
        return False


def parse_journal_line(line: str) -> Optional[LogEntry]:
    """Строка `journalctl -o json` → LogEntry. Сообщение приложения — JSON structlog."""
    try:
        entry = json.loads(line)
    except json.JSONDecodeError:
        return None
    message = entry.get("MESSAGE", "")
    if isinstance(message, list):  # journald отдаёт байты массивом, если не UTF-8
        message = bytes(message).decode("utf-8", "replace")
    usec = int(entry.get("__REALTIME_TIMESTAMP", "0") or 0)
    when = datetime.fromtimestamp(usec / 1e6, tz=timezone.utc)
    return parse_message(str(message), when)


def parse_message(message: str, when: datetime) -> LogEntry:
    try:
        data = json.loads(message)
    except json.JSONDecodeError:
        data = None
    if not isinstance(data, dict) or "event" not in data:
        return LogEntry(when, "text", "", {}, message)
    data = dict(data)
    event = str(data.pop("event"))
    level = str(data.pop("level", "info")).lower()
    stamp = data.pop("timestamp", None)
    if stamp:
        try:
            when = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        except ValueError:
            pass
    return LogEntry(when, level, event, data, message)


def journal_lines(since: Optional[str], lines: Optional[int], follow: bool) -> Iterator[str]:
    if shutil.which("journalctl") is None:
        raise SystemExit("journalctl не найден: команда logs работает на сервере с systemd")
    cmd = ["journalctl", "-u", SERVICE, "-o", "json", "--no-pager"]
    if since:
        cmd += ["--since", since]
    if lines:
        cmd += ["-n", str(lines)]
    if follow:
        cmd += ["-f"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    assert proc.stdout is not None
    try:
        yield from proc.stdout
    finally:
        proc.terminate()
    if proc.wait() not in (0, -15) and not follow:
        err = proc.stderr.read() if proc.stderr else ""
        raise SystemExit(f"journalctl: {err.strip() or 'ошибка'} (нужны права root или группа systemd-journal)")


def read_logs(since: Optional[str], lines: Optional[int] = None,
              follow: bool = False) -> Iterator[LogEntry]:
    for line in journal_lines(since, lines, follow):
        entry = parse_journal_line(line)
        if entry is not None:
            yield entry


LEVEL_STYLE = {"error": red, "critical": red, "exception": red, "warning": yellow,
               "debug": dim, "text": dim}


def format_entry(e: LogEntry) -> str:
    t = e.time.astimezone(MSK).strftime("%d.%m %H:%M:%S")
    if e.level == "text":
        return f"{dim(t)} {red(e.raw) if e.is_problem else dim(e.raw)}"
    style = LEVEL_STYLE.get(e.level, lambda s: s)
    fields = " ".join(f"{k}={_short(v)}" for k, v in e.fields.items())
    return f"{dim(t)} {style(e.level.upper()[:5]):5} {bold(e.event)} {fields}".rstrip()


def _short(v: Any, limit: int = 120) -> str:
    s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, default=str)
    return s if len(s) <= limit else s[: limit - 1] + "…"


# ============================================================== status

async def cmd_status(args) -> int:
    cfg = settings().app
    now = datetime.now(timezone.utc)
    print(bold("MOEX trading — сводка") + dim(f"   {ts(now)} МСК"))

    section("Сервис и режим")
    st = service_state()
    if st:
        state = f"{st.get('ActiveState')}/{st.get('SubState')}"
        state = green(state) if st.get("ActiveState") == "active" else red(state)
        print(f"  {SERVICE}: {state}, с {st.get('ActiveEnterTimestamp') or '—'}, "
              f"перезапусков: {st.get('NRestarts', '—')}")
    else:
        print("  systemd недоступен (запуск не на сервере)")
    dry = cfg.features.get("dry_run", False)
    print(f"  режим: {bold(cfg.environment.mode)}, торговля: "
          f"{'вкл' if cfg.features.get('enable_trading') else 'выкл'}, dry_run: "
          f"{yellow('да — ордера не отправляются') if dry else red('нет — ордера отправляются')}")
    r = cfg.risk
    print(f"  риск: {pct(r.risk_per_trade)} на сделку, позиция ≤ {pct(r.max_position_fraction, 0)}, "
          f"стоп {r.atr_multiplier_stop}×ATR, R:R {r.risk_reward_ratio}, позиций ≤ {r.max_open_positions}, "
          f"просадка: день {pct(r.max_daily_drawdown_pct, 0)} / всего {pct(r.max_equity_drawdown_pct, 0)}")

    section("Счёт")
    eq = await fetch("SELECT recorded_at, equity, peak_equity FROM account_equity_history "
                     "ORDER BY recorded_at DESC LIMIT 1")
    if eq:
        e = eq[0]
        dd = (e["peak_equity"] - e["equity"]) / e["peak_equity"] if e["peak_equity"] else 0
        print(f"  капитал {num(e['equity'])} ₽, пик {num(e['peak_equity'])} ₽, просадка от пика "
              f"{pct(dd)}  {dim('(' + ts(e['recorded_at']) + ', ' + ago(e['recorded_at']) + ' назад)')}")
    else:
        print(dim("  записей капитала ещё нет (пишутся при каждом запуске конвейера)"))
    halts = await active_halts()
    for h in halts:
        print(red(f"  БЛОКИРОВКА {h['kind']}: {h['reason']} (с {ts(h['created_at'])}, "
                  f"до {ts(h['expires_at']) if h['expires_at'] else 'снятия вручную'})"))

    section("Данные")
    rows = await fetch("SELECT interval, count(DISTINCT symbol) AS symbols, count(*) AS bars, "
                       "min(open_time) AS first, max(open_time) AS last FROM kline_data "
                       "GROUP BY interval ORDER BY interval DESC")
    if rows:
        print(table(["серия", "инстр.", "баров", "с", "последний бар", "давность"],
                    [[r["interval"], f"{r['symbols']}/{len(cfg.instruments)}", num(r["bars"], 0),
                      ts(r["first"]), ts(r["last"]), ago(r["last"])] for r in rows], right=[1, 2]))
    else:
        print(dim("  свечей нет: конвейер ещё не запускался (каждый час в ЧЧ:01)"))

    section("Сигналы (последний анализ по каждому инструменту)")
    rows = await fetch("""
        WITH last AS (SELECT DISTINCT ON (symbol) symbol, timestamp, overall_signal, overall_score
                      FROM oscillator_data ORDER BY symbol, timestamp DESC)
        SELECT overall_signal AS signal, count(*) AS n, round(avg(overall_score), 1) AS avg_score,
               max(timestamp) AS last FROM last GROUP BY 1 ORDER BY avg(overall_score) DESC""")
    if rows:
        print("  " + "   ".join(f"{color_signal(r['signal'])}: {r['n']}" for r in rows)
              + dim(f"   (последний бар {ts(max(r['last'] for r in rows))})"))
    else:
        print(dim("  анализа ещё нет"))

    section("Сделки")
    rows = await fetch("SELECT status, count(*) AS n FROM open_trades GROUP BY status ORDER BY 1")
    if rows:
        print("  " + "   ".join(
            f"{red(r['status']) if r['status'] == 'RECONCILIATION_NEEDED' else r['status']}: {r['n']}"
            for r in rows))
    else:
        print(dim("  сделок не было"))

    if st and shutil.which("journalctl"):
        section("Логи за последний час")
        counts = Counter(e.level for e in read_logs("1 hour ago"))
        problems = counts["error"] + counts["critical"] + counts["exception"]
        print(f"  событий: {sum(counts.values())}, предупреждений: "
              f"{yellow(str(counts['warning'])) if counts['warning'] else 0}, ошибок: "
              f"{red(str(problems)) if problems else 0}, не-JSON строк: {counts['text']}"
              + dim("   → moexctl logs --errors"))
    print(dim("\nПодробнее: moexctl check | candles | signals | indicators SYMBOL | trades | risk | logs"))
    return 0


async def active_halts() -> list[dict]:
    return await fetch("SELECT kind, reason, created_at, expires_at FROM risk_halts "
                       "WHERE cleared_at IS NULL AND (expires_at IS NULL OR expires_at > now()) "
                       "ORDER BY created_at")


# ============================================================== check

@dataclass
class Check:
    level: str   # PASS / WARN / FAIL / INFO
    name: str
    message: str


async def run_checks(broker: bool = False, now: Optional[datetime] = None) -> list[Check]:
    cfg = settings().app
    now = now or datetime.now(timezone.utc)
    out: list[Check] = []
    add = lambda level, name, msg: out.append(Check(level, name, msg))  # noqa: E731

    # --- сервис
    st = service_state()
    if not st:
        add("INFO", "сервис", "systemd недоступен — проверка пропущена")
    elif st.get("ActiveState") == "active":
        add("PASS", "сервис", f"{SERVICE} работает с {st.get('ActiveEnterTimestamp')}, "
                              f"перезапусков {st.get('NRestarts', '0')}")
    else:
        add("FAIL", "сервис", f"{SERVICE}: {st.get('ActiveState')}/{st.get('SubState')}")

    # --- БД и миграции
    try:
        await fetch("SELECT 1")
    except Exception as e:  # noqa: BLE001
        add("FAIL", "БД", f"нет подключения: {e.__class__.__name__}: {e}")
        return out
    exists = await fetch("SELECT to_regclass('alembic_version') IS NOT NULL AS ok")
    version = await fetch("SELECT version_num FROM alembic_version") if exists[0]["ok"] else []
    head = alembic_head()
    current = version[0]["version_num"] if version else None
    if current is None:
        add("FAIL", "миграции", "схема не создана миграциями: alembic upgrade head")
    elif head is None:
        add("INFO", "миграции", f"текущая ревизия {current}")
    elif current == head:
        add("PASS", "миграции", f"схема актуальна ({current})")
    else:
        add("FAIL", "миграции", f"ревизия {current}, нужна {head}: alembic upgrade head")

    # --- конфигурация
    secrets = settings().secrets
    account = (secrets.tinkoff_sandbox_account_id if cfg.environment.mode == "sandbox"
               else secrets.tinkoff_prod_account_id)
    add("PASS" if account else "FAIL", "счёт",
        f"режим {cfg.environment.mode}, счёт {account or 'НЕ ЗАДАН'}")
    add("INFO", "dry_run", "включён: ордера не отправляются" if cfg.features.get("dry_run")
        else "выключен: ордера отправляются")

    # --- свечи 1h: свежесть и отставание инструментов
    symbols = configured_symbols()
    last = {r["symbol"]: r for r in await fetch(
        "SELECT symbol, max(open_time) AS last, count(*) AS n FROM kline_data "
        "WHERE interval = '1h' GROUP BY symbol")}
    missing = [s for s in symbols if s not in last]
    if len(missing) == len(symbols):
        add("FAIL", "свечи 1h", "нет ни одной часовой свечи — конвейер не загружал данные")
    else:
        if missing:
            add("FAIL", "свечи 1h", f"нет данных: {', '.join(missing)}")
        leader = max(r["last"] for r in last.values())
        lagging = [f"{s} ({ago(r['last'], leader)})" for s, r in last.items()
                   if s in symbols and leader - r["last"] > timedelta(hours=3)]
        if lagging:
            add("WARN", "свечи 1h", f"отстают от остальных более чем на 3 бара: {', '.join(lagging)}")
        age = now - (leader + timedelta(hours=1))
        level = "WARN" if age > timedelta(hours=72) else "PASS"
        add(level, "свечи 1h", f"последний закрытый бар {ts(leader)} ({ago(leader + timedelta(hours=1), now)} "
                               f"назад); вне торговых часов и в праздники это нормально")
        short = [f"{s} ({r['n']})" for s, r in last.items() if r["n"] < cfg.analysis.bars_minimum]
        if short:
            add("WARN", "свечи 1h", f"меньше {cfg.analysis.bars_minimum} баров для анализа: {', '.join(short)}")

    # --- свечи 1d: глубина для самого длинного горизонта пивотов
    longest = max((h.days or 0) for h in cfg.analysis.pivots.horizons)
    daily = {r["symbol"]: r for r in await fetch(
        "SELECT symbol, min(open_time) AS first, count(*) AS n FROM kline_data "
        "WHERE interval = '1d' GROUP BY symbol")}
    if not daily:
        add("WARN" if last else "FAIL", "свечи 1d", "дневных свечей нет: пивоты 1д…5л не считаются")
    else:
        need = now - timedelta(days=longest)
        shallow = [f"{s} (с {ts(r['first'])[:8]})" for s, r in daily.items()
                   if r["first"] > need + timedelta(days=10)]
        if shallow:
            add("WARN", "свечи 1d", f"история короче {longest} дн. (бумага моложе или не догружена): "
                                    f"{', '.join(shallow)}")
        else:
            add("PASS", "свечи 1d", f"история ≥ {longest} дн. у всех {len(daily)} инструментов")

    # --- анализ: покрытие последнего бара и качество
    analysis = {r["symbol"]: r for r in await fetch("""
        SELECT DISTINCT ON (o.symbol) o.symbol, o.timestamp, o.overall_signal,
               (o.details->>'family_count')::int AS families, o.details->>'suppressed' AS suppressed
        FROM oscillator_data o ORDER BY o.symbol, o.timestamp DESC""")}
    if last and not analysis:
        add("FAIL", "анализ", "свечи есть, анализа нет — смотрите moexctl logs --event analysis")
    elif analysis:
        complete = {r["symbol"]: r["last"] for r in await fetch(
            "SELECT symbol, max(open_time) AS last FROM kline_data "
            "WHERE interval = '1h' AND is_complete GROUP BY symbol")}
        behind = [s for s, t in complete.items() if s in symbols
                  and (s not in analysis or analysis[s]["timestamp"] < t)]
        if behind:
            add("WARN", "анализ", f"последний закрытый бар не проанализирован: {', '.join(behind)}")
        else:
            add("PASS", "анализ", f"последний бар проанализирован у {len(analysis)} инструментов")
        thin = [s for s, r in analysis.items() if (r["families"] or 0) < cfg.analysis.min_families]
        if thin:
            add("WARN", "анализ", f"семейств меньше {cfg.analysis.min_families} (сигнал NEUTRAL): "
                                  f"{', '.join(thin)}")
        errors = await fetch("""
            WITH last AS (SELECT DISTINCT ON (symbol) symbol, details FROM oscillator_data
                          ORDER BY symbol, timestamp DESC)
            SELECT key AS indicator, count(*) AS n, min(value->>'error') AS error
            FROM last, jsonb_each(last.details->'indicators') WHERE value ? 'error'
            GROUP BY key ORDER BY n DESC""")
        if errors:
            add("WARN", "индикаторы", "не посчитаны: " + ", ".join(
                f"{e['indicator']}×{e['n']} ({e['error']})" for e in errors))

    # --- сделки
    trades = await fetch("SELECT id, symbol, status, updated_at FROM open_trades "
                         "WHERE status NOT IN ('CLOSED', 'REJECTED')")
    recon = [f"#{t['id']} {t['symbol']}" for t in trades if t["status"] == "RECONCILIATION_NEEDED"]
    if recon:
        add("FAIL", "сделки", f"требуют ручной сверки с брокером: {', '.join(recon)}")
    stuck = [f"#{t['id']} {t['symbol']} {t['status']} ({ago(t['updated_at'], now)})" for t in trades
             if t["status"].startswith("PENDING") and now - t["updated_at"] > timedelta(minutes=10)]
    if stuck:
        add("WARN", "сделки", f"ордер без финального статуса > 10 мин: {', '.join(stuck)}")
    opened = sum(1 for t in trades if t["status"] != "RECONCILIATION_NEEDED")
    if not recon and not stuck:
        add("PASS", "сделки", f"активных {opened} из {cfg.risk.max_open_positions}")

    # --- риск
    halts = await active_halts()
    if halts:
        add("WARN", "риск", "; ".join(f"блокировка {h['kind']}: {h['reason']}" for h in halts))
    else:
        add("PASS", "риск", "блокировок входа нет")
    eq = await fetch("SELECT max(recorded_at) AS last FROM account_equity_history")
    if eq and eq[0]["last"]:
        late = now - eq[0]["last"] > timedelta(hours=2)
        add("WARN" if late else "PASS", "капитал", f"последняя запись {ago(eq[0]['last'], now)} назад")
    elif last:
        add("WARN", "капитал", "записей капитала нет — trade_initiation не получил портфель")

    # --- логи
    if st and shutil.which("journalctl"):
        entries = [e for e in read_logs("1 hour ago") if e.is_problem]
        errors_ = Counter(e.event or "текст/traceback" for e in entries
                          if e.level in ("error", "critical", "exception", "text"))
        warns = Counter(e.event for e in entries if e.level == "warning")
        if errors_:
            add("WARN", "логи", "ошибки за час: " + ", ".join(f"{k}×{v}" for k, v in errors_.most_common(5)))
        if warns:
            add("INFO", "логи", "предупреждения за час: " + ", ".join(
                f"{k}×{v}" for k, v in warns.most_common(5)))
        if not errors_ and not warns:
            add("PASS", "логи", "за час нет ошибок и предупреждений")

    # --- брокер
    if broker:
        out.extend(await broker_checks(account))
    return out


def alembic_head() -> Optional[str]:
    try:
        from alembic.config import Config
        from alembic.script import ScriptDirectory
    except ImportError:
        return None
    ini = ROOT / "alembic.ini"
    if not ini.exists():
        return None
    config = Config(str(ini))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    return ScriptDirectory.from_config(config).get_current_head()


async def broker_checks(account: str) -> list[Check]:
    from .infrastructure.quotation import money_value_to_decimal
    from .infrastructure.tinkoff_client import tinkoff_client

    try:
        async with tinkoff_client() as client:
            p = await client.operations.get_portfolio(account_id=account)
            positions = await client.operations.get_positions(account_id=account)
    except Exception as e:  # noqa: BLE001
        return [Check("FAIL", "брокер", f"API недоступен: {e.__class__.__name__}: {e}")]
    result = [Check("PASS", "брокер", f"портфель {num(money_value_to_decimal(p.total_amount_portfolio))} ₽, "
                                      f"позиций {len(p.positions)}")]
    held = {s.instrument_uid: s.balance for s in positions.securities}
    trades = await fetch("SELECT id, symbol, instrument_uid, quantity_lots, closed_lots, lot_size "
                         "FROM open_trades WHERE status IN ('OPEN', 'PENDING_CLOSE')")
    for t in trades:
        expected = (t["quantity_lots"] - t["closed_lots"]) * (t["lot_size"] or 1)
        actual = held.get(t["instrument_uid"], 0)
        if actual < expected:
            result.append(Check("FAIL", "брокер", f"#{t['id']} {t['symbol']}: у брокера {actual} шт., "
                                                  f"по сделке {expected}"))
    if trades and len(result) == 1:
        result.append(Check("PASS", "брокер", f"позиции совпадают со сделками ({len(trades)})"))
    return result


async def cmd_check(args) -> int:
    checks = await run_checks(broker=args.broker)
    marks = {"PASS": green("PASS"), "WARN": yellow("WARN"), "FAIL": red("FAIL"), "INFO": dim("INFO")}
    width = max(len(c.name) for c in checks)
    for c in checks:
        print(f"{marks[c.level]}  {c.name:<{width}}  {c.message}")
    worst = 2 if any(c.level == "FAIL" for c in checks) else 1 if any(
        c.level == "WARN" for c in checks) else 0
    print(dim(f"\nитог: {['всё в порядке', 'есть предупреждения', 'есть ошибки'][worst]} (код {worst})"))
    return worst


# ============================================================== candles

async def cmd_candles(args) -> int:
    if args.symbol:
        return await candles_of(args.symbol.upper(), args.interval, args.limit)
    rows = await fetch("""
        SELECT symbol, interval, count(*) AS n, min(open_time) AS first, max(open_time) AS last,
               sum((NOT is_complete)::int) AS incomplete, max(gap) AS max_gap
        FROM (SELECT symbol, interval, open_time, is_complete,
                     open_time - lag(open_time) OVER (PARTITION BY symbol, interval
                                                      ORDER BY open_time) AS gap
              FROM kline_data) t
        GROUP BY symbol, interval""")
    last_close = {r["symbol"]: r for r in await fetch("""
        SELECT DISTINCT ON (symbol) symbol, close_price, open_time FROM kline_data
        WHERE interval = '1h' ORDER BY symbol, open_time DESC""")}
    by = defaultdict(dict)
    for r in rows:
        by[r["symbol"]][r["interval"]] = r
    out = []
    for s in sorted(set(configured_symbols()) | set(by)):
        h, d = by[s].get("1h"), by[s].get("1d")
        mark = "" if s in configured_symbols() else dim(" (не в конфиге)")
        out.append([
            s + mark,
            num(h["n"], 0) if h else red("0"), ts(h["first"]) if h else "—",
            ts(h["last"]) if h else "—", _gap(h, 3600) if h else "—",
            h["incomplete"] if h else "—",
            num(d["n"], 0) if d else red("0"), ts(d["first"])[:8] if d else "—",
            ts(d["last"])[:8] if d else "—", _gap(d, 86400) if d else "—",
            num(last_close[s]["close_price"], 2) if s in last_close else "—",
        ])
    print(table(["инструмент", "1h баров", "с", "последний", "макс. разрыв", "незакр.",
                 "1d баров", "с", "последний", "макс. разрыв", "цена"],
                out, right=[1, 4, 5, 6, 9, 10]))
    print(dim("\nРазрыв 1h больше ~65ч — выходные/праздники; 1d больше 4д — праздники или пропуск."
              " Незакр. — текущий бар, ещё не закрытый."))
    return 0


def _gap(r: dict, unit: int) -> str:
    g = r.get("max_gap")
    if g is None:
        return "—"
    value = g.total_seconds() / unit
    return f"{value:.0f}{'ч' if unit == 3600 else 'д'}"


async def candles_of(symbol: str, interval: str, limit: int) -> int:
    rows = await fetch("SELECT open_time, open_price, high_price, low_price, close_price, volume, "
                       "is_complete FROM kline_data WHERE symbol = :s AND interval = :i "
                       "ORDER BY open_time DESC LIMIT :n", s=symbol, i=interval, n=limit)
    if not rows:
        print(f"Нет свечей {interval} для {symbol}")
        return 1
    rows.reverse()
    out = []
    prev = None
    for r in rows:
        change = None if prev is None else (r["close_price"] - prev) / prev * 100
        out.append([ts(r["open_time"]), num(r["open_price"]), num(r["high_price"]),
                    num(r["low_price"]), num(r["close_price"]), signed(change),
                    num(r["volume"], 0), "" if r["is_complete"] else yellow("идёт")])
        prev = r["close_price"]
    print(bold(f"{symbol} {interval}, последние {len(rows)} баров (МСК)"))
    print(table(["открытие", "open", "high", "low", "close", "изм.%", "объём, лот", ""],
                out, right=[1, 2, 3, 4, 5, 6]))
    return 0


# ============================================================== signals

FAMILY_SHORT = [("trend", "тренд"), ("momentum", "момент"), ("oscillators", "осцил"),
                ("volume", "объём"), ("pivots", "пивоты")]


async def cmd_signals(args) -> int:
    where = "WHERE symbol = :s" if args.symbol else ""
    latest = await fetch(f"""
        SELECT DISTINCT ON (symbol) symbol, timestamp, close_price, overall_score, overall_signal,
               composite_score, trend_score, details->'families' AS families,
               (details->>'family_count')::int AS family_count, details->>'suppressed' AS suppressed,
               pivots->'nearest_support' AS support, pivots->'nearest_resistance' AS resistance
        FROM oscillator_data {where} ORDER BY symbol, timestamp DESC""",
        **({"s": args.symbol.upper()} if args.symbol else {}))
    if not latest:
        print("Анализа ещё нет: конвейер запускается каждый час в ЧЧ:01")
        return 1
    latest.sort(key=lambda r: r["overall_score"], reverse=True)
    out = []
    for r in latest:
        fam = r["families"] or {}
        out.append([r["symbol"], ts(r["timestamp"]), num(r["close_price"]),
                    f"{r['overall_score']:+d}", score_bar(_f(r["composite_score"]), 6),
                    *[_fam(fam.get(k)) for k, _ in FAMILY_SHORT],
                    color_signal(r["overall_signal"]),
                    dim(r["suppressed"] or ""),
                    _level(r["support"]), _level(r["resistance"])])
    print(bold("Последний анализ по инструментам") + dim("  (скор = итог × 100, диапазон −100…+100)"))
    print(table(["инструмент", "бар", "цена", "скор", "−1 … +1",
                 *[n for _, n in FAMILY_SHORT], "сигнал", "подавлен", "поддержка", "сопротивл."],
                out, right=[2, 3, 5, 6, 7, 8, 9]))
    a = settings().app.analysis
    th = a.score_thresholds
    print(dim(f"Пороги скора: STRONG BUY ≥ {th.strong_buy * 100:+.0f}, BUY ≥ {th.buy * 100:+.0f}, "
              f"SELL ≤ {th.sell * 100:+.0f}, STRONG SELL ≤ {th.strong_sell * 100:+.0f}; "
              f"BUY требует тренд ≥ {a.trend_filter.min_trend_score:+.2f}, "
              f"семейств ≥ {a.min_families}."))

    hours = args.hours
    stats = (await fetch(f"""
        SELECT count(*) AS n, count(DISTINCT symbol) AS symbols, count(DISTINCT timestamp) AS bars,
               min(overall_score) AS min, round(avg(overall_score), 1) AS avg,
               max(overall_score) AS max, round(stddev_pop(overall_score), 1) AS std,
               round(avg(abs(overall_score)), 1) AS avg_abs
        FROM oscillator_data WHERE timestamp >= now() - make_interval(hours => :h)
        {'AND symbol = :s' if args.symbol else ''}""",
        h=hours, **({"s": args.symbol.upper()} if args.symbol else {})))[0]
    section(f"Статистика скора за {hours} ч")
    if not stats["n"]:
        print(dim("  нет строк анализа за период"))
        return 0
    print(f"  строк {stats['n']}, инструментов {stats['symbols']}, баров {stats['bars']}; "
          f"скор min {stats['min']}, среднее {stats['avg']}, max {stats['max']}, σ {stats['std']}, "
          f"средний |скор| {stats['avg_abs']}")
    dist = await fetch(f"""
        SELECT overall_signal AS signal, count(*) AS n FROM oscillator_data
        WHERE timestamp >= now() - make_interval(hours => :h) {'AND symbol = :s' if args.symbol else ''}
        GROUP BY 1 ORDER BY 2 DESC""", h=hours, **({"s": args.symbol.upper()} if args.symbol else {}))
    total = sum(d["n"] for d in dist)
    print("  " + "   ".join(f"{color_signal(d['signal'])}: {d['n']} ({d['n'] / total:.0%})" for d in dist))
    supp = await fetch(f"""
        SELECT details->>'suppressed' AS reason, count(*) AS n FROM oscillator_data
        WHERE timestamp >= now() - make_interval(hours => :h) AND details->>'suppressed' IS NOT NULL
        {'AND symbol = :s' if args.symbol else ''} GROUP BY 1""",
        h=hours, **({"s": args.symbol.upper()} if args.symbol else {}))
    if supp:
        print("  подавлено: " + ", ".join(f"{s['reason']} ×{s['n']}" for s in supp))
    per = await fetch(f"""
        SELECT symbol, count(*) FILTER (WHERE overall_signal IN ('BUY', 'STRONG BUY')) AS buys,
               count(*) FILTER (WHERE overall_signal IN ('SELL', 'STRONG SELL')) AS sells,
               round(avg(overall_score), 1) AS avg, min(overall_score) AS min, max(overall_score) AS max
        FROM oscillator_data WHERE timestamp >= now() - make_interval(hours => :h)
        {'AND symbol = :s' if args.symbol else ''}
        GROUP BY symbol ORDER BY avg(overall_score) DESC""",
        h=hours, **({"s": args.symbol.upper()} if args.symbol else {}))
    print(table(["инструмент", "BUY", "SELL", "ср. скор", "min", "max"],
                [[p["symbol"], p["buys"] or "", p["sells"] or "", p["avg"], p["min"], p["max"]]
                 for p in per], right=[1, 2, 3, 4, 5]))
    return 0


def _f(x) -> Optional[float]:
    return None if x is None else float(x)


def _fam(v) -> str:
    if v is None:
        return dim("—")
    return signed(v, 2)


def _level(x) -> str:
    if not x:
        return "—"
    return f"{num(x.get('value'))} {dim(x.get('level', ''))}"


# ============================================================== indicators

async def cmd_indicators(args) -> int:
    symbol = args.symbol.upper()
    rows = await fetch("SELECT timestamp, close_price, atr, overall_score, overall_signal, "
                       "composite_score, trend_score, details, pivots FROM oscillator_data "
                       "WHERE symbol = :s ORDER BY timestamp DESC LIMIT 1", s=symbol)
    if not rows:
        print(f"Нет анализа для {symbol}")
        return 1
    r = rows[0]
    details, pivots = r["details"] or {}, r["pivots"] or {}
    print(bold(f"{symbol}: бар {ts(r['timestamp'])} МСК, цена {num(r['close_price'])}, "
               f"ATR {num(r['atr'])} ({pct(float(r['atr']) / float(r['close_price']) if r['atr'] and r['close_price'] else None)})"))
    print(f"скор {r['overall_score']:+d}  {score_bar(_f(r['composite_score']))}  "
          f"{color_signal(r['overall_signal'])}"
          + (dim(f"  подавлен: {details.get('suppressed')}") if details.get("suppressed") else ""))

    weights = settings().app.analysis.family_weights
    section("Семейства")
    fam = details.get("families", {})
    print(table(["семейство", "вес", "балл", ""],
                [[k, weights.get(k, 0), _fam(fam.get(k)), score_bar(fam.get(k))] for k, _ in FAMILY_SHORT],
                right=[1, 2]))

    section("Индикаторы")
    inds = details.get("indicators", {})
    out = []
    order = {k: i for i, (k, _) in enumerate(FAMILY_SHORT)}
    for name, x in sorted(inds.items(), key=lambda kv: (order.get(kv[1].get("family") or "", 99), kv[0])):
        flat: list[tuple[str, Any]] = []
        for k, v in x.items():
            if k in ("vote", "family", "weight", "error"):
                continue
            if isinstance(v, dict):  # напр. ema_alignment: {"ema20": …, "ema50": …}
                flat += [(sub, sv) for sub, sv in v.items()]
            else:
                flat.append((k, v))
        values = ", ".join(f"{k}={_val(v)}" for k, v in flat)
        out.append([x.get("family") or dim("риск"), name, x.get("weight", ""), _fam(x.get("vote")),
                    red(x["error"]) if "error" in x else values])
    print(table(["семейство", "индикатор", "вес", "голос", "значения"], out, right=[2, 3]))

    section(f"Пивоты (голос по методу {pivots.get('vote_method', '?')}, балл {_fam(pivots.get('score'))}, "
            f"горизонтов {pivots.get('valid_horizons', 0)})")
    method = pivots.get("vote_method", "classic")
    out = []
    # JSONB не хранит порядок ключей — выводим в порядке горизонтов из конфига (1h → 5y)
    horizons = pivots.get("horizons") or {}
    order = [h.name for h in settings().app.analysis.pivots.horizons]
    names = [n for n in order if n in horizons] + [n for n in horizons if n not in order]
    for name, hz in ((n, horizons[n]) for n in names):
        if "error" in hz:
            out.append([name, hz.get("source", ""), "", "", "", "", "", dim(hz["error"])])
            continue
        lv = hz.get("levels", {}).get(method, {})
        out.append([name, hz.get("source", ""), hz.get("bars", ""), num(lv.get("s1")), num(lv.get("pp")),
                    num(lv.get("r1")), _fam(hz.get("vote")), hz.get("weight", "")])
    print(table(["горизонт", "серия", "баров", "S1", "PP", "R1", "голос", "вес"], out,
                right=[2, 3, 4, 5, 6, 7]))
    print(f"ближайшая поддержка {_level(pivots.get('nearest_support'))}, "
          f"сопротивление {_level(pivots.get('nearest_resistance'))}")
    return 0


def _val(v) -> str:
    if isinstance(v, float):
        return f"{v:.4g}"
    return _short(v, 40)


# ============================================================== trades

@dataclass
class ClosedStats:
    n: int = 0
    wins: int = 0
    gross: Decimal = Decimal(0)
    commission: Decimal = Decimal(0)
    win_sum: Decimal = Decimal(0)
    loss_sum: Decimal = Decimal(0)
    r_sum: float = 0.0
    r_n: int = 0
    hold: timedelta = timedelta(0)
    hold_n: int = 0
    max_losing_streak: int = 0
    no_exit_price: int = 0


def trade_pnl(t: dict) -> Optional[Decimal]:
    """Валовая прибыль закрытой длинной сделки в рублях (без комиссии)."""
    if t["exit_price"] is None or t["entry_price"] is None:
        return None
    shares = (t["closed_lots"] or t["quantity_lots"]) * (t["lot_size"] or 1)
    return (Decimal(t["exit_price"]) - Decimal(t["entry_price"])) * shares


def trade_r(t: dict) -> Optional[float]:
    """Результат в R: (выход − вход) / (вход − стоп)."""
    if t["exit_price"] is None or not t["stop_loss"] or t["stop_loss"] >= t["entry_price"]:
        return None
    return float((t["exit_price"] - t["entry_price"]) / (t["entry_price"] - t["stop_loss"]))


def closed_stats(trades: list[dict]) -> ClosedStats:
    st = ClosedStats()
    streak = 0
    for t in sorted(trades, key=lambda x: x["closed_at"] or x["updated_at"]):
        pnl = trade_pnl(t)
        if pnl is None:
            st.no_exit_price += 1
            continue
        st.n += 1
        net = pnl - Decimal(t["commission"] or 0)
        st.gross += pnl
        st.commission += Decimal(t["commission"] or 0)
        if net > 0:
            st.wins += 1
            st.win_sum += net
            streak = 0
        else:
            st.loss_sum += net
            streak += 1
            st.max_losing_streak = max(st.max_losing_streak, streak)
        r = trade_r(t)
        if r is not None:
            st.r_sum += r
            st.r_n += 1
        start, end = t["opened_at"] or t["created_at"], t["closed_at"]
        if start and end:
            st.hold += end - start
            st.hold_n += 1
    return st


async def cmd_trades(args) -> int:
    prices = {r["symbol"]: r for r in await fetch("""
        SELECT DISTINCT ON (symbol) symbol, close_price, open_time FROM kline_data
        WHERE interval = '1h' ORDER BY symbol, open_time DESC""")}
    active = await fetch("SELECT * FROM open_trades WHERE status NOT IN ('CLOSED', 'REJECTED') "
                         "ORDER BY created_at")
    section(f"Активные сделки ({len(active)})")
    if active:
        out = []
        for t in active:
            p = prices.get(t["symbol"])
            price = p["close_price"] if p else None
            shares = (t["quantity_lots"] - t["closed_lots"]) * (t["lot_size"] or 1)
            pnl = None if price is None else (price - t["entry_price"]) * shares
            risk = (t["entry_price"] - t["stop_loss"]) if t["stop_loss"] else None
            r_now = None if pnl is None or not risk else float((price - t["entry_price"]) / risk)
            status = red(t["status"]) if t["status"] == "RECONCILIATION_NEEDED" else t["status"]
            out.append([f"#{t['id']}", t["symbol"], status, ts(t["opened_at"] or t["created_at"]),
                        t["quantity_lots"] - t["closed_lots"], num(t["entry_price"]), num(t["stop_loss"]),
                        num(t["take_profit"]), num(price), signed(pnl), signed(r_now, 2),
                        pct(t["position_fraction_used"], 1)])
        print(table(["id", "инструмент", "статус", "вход", "лотов", "цена входа", "SL", "TP",
                     "цена*", "P&L ₽", "R", "доля"], out, right=[4, 5, 6, 7, 8, 9, 10, 11]))
        print(dim("* цена — close последней часовой свечи, не котировка в реальном времени"))
    else:
        print(dim("  нет"))

    since = datetime.now(timezone.utc) - timedelta(days=args.days)
    closed = await fetch("SELECT * FROM open_trades WHERE status = 'CLOSED' "
                         "AND coalesce(closed_at, updated_at) >= :since ORDER BY coalesce(closed_at, updated_at)",
                         since=since)
    rejected = await fetch("SELECT count(*) AS n FROM open_trades WHERE status = 'REJECTED' "
                           "AND created_at >= :since", since=since)
    section(f"Закрытые за {args.days} дн. ({len(closed)}), отклонённых входов: {rejected[0]['n']}")
    if not closed:
        print(dim("  нет"))
        return 0
    out = []
    for t in closed[-args.limit:]:
        pnl = trade_pnl(t)
        net = None if pnl is None else pnl - Decimal(t["commission"] or 0)
        start, end = t["opened_at"] or t["created_at"], t["closed_at"]
        out.append([f"#{t['id']}", t["symbol"], ts(start), ts(end), t["closed_lots"],
                    num(t["entry_price"]), num(t["exit_price"]), t["exit_reason"] or "—",
                    signed(net), signed(trade_r(t), 2), ago(start, end) if start and end else "—"])
    print(table(["id", "инструмент", "вход", "выход", "лотов", "цена входа", "цена выхода",
                 "причина", "P&L нетто ₽", "R", "удержание"], out, right=[4, 5, 6, 8, 9, 10]))

    st = closed_stats(closed)
    section("Итоги")
    if st.n:
        pf = (st.win_sum / -st.loss_sum) if st.loss_sum < 0 else None
        net = st.gross - st.commission
        print(f"  сделок {st.n}, прибыльных {st.wins} ({st.wins / st.n:.0%}), "
              f"P&L валовый {signed(st.gross)} ₽, комиссия {num(st.commission)} ₽, "
              f"нетто {signed(net)} ₽")
        print(f"  средняя прибыльная {signed(st.win_sum / st.wins) if st.wins else '—'} ₽, "
              f"средняя убыточная {signed(st.loss_sum / (st.n - st.wins)) if st.n > st.wins else '—'} ₽, "
              f"profit factor {num(pf) if pf is not None else '∞' if st.wins else '—'}, "
              f"матожидание {signed(net / st.n)} ₽/сделку")
        print(f"  средний R {signed(st.r_sum / st.r_n, 2) if st.r_n else '—'}, "
              f"серия убытков до {st.max_losing_streak}, "
              f"среднее удержание {duration(st.hold / st.hold_n) if st.hold_n else '—'}")
        by_reason = Counter(t["exit_reason"] or "—" for t in closed)
        print("  по причине выхода: " + ", ".join(f"{k} ×{v}" for k, v in by_reason.most_common()))
        by_symbol = defaultdict(list)
        for t in closed:
            by_symbol[t["symbol"]].append(t)
        rows = []
        for s, ts_ in by_symbol.items():
            x = closed_stats(ts_)
            rows.append([s, x.n, f"{x.wins / x.n:.0%}" if x.n else "—", signed(x.gross - x.commission),
                         signed(x.r_sum / x.r_n, 2) if x.r_n else "—"])
        rows.sort(key=lambda r: r[1], reverse=True)
        print(table(["инструмент", "сделок", "прибыльных", "нетто ₽", "ср. R"], rows, right=[1, 2, 3, 4]))
    if st.no_exit_price:
        print(yellow(f"  без цены выхода: {st.no_exit_price} (закрыты до версии с учётом итогов сделки)"))
    return 0


# ============================================================== risk

async def cmd_risk(args) -> int:
    cfg = settings().app.risk
    rows = await fetch("""
        SELECT (recorded_at AT TIME ZONE 'Europe/Moscow')::date AS day,
               (array_agg(equity ORDER BY recorded_at))[1] AS open,
               (array_agg(equity ORDER BY recorded_at DESC))[1] AS close,
               min(equity) AS low, max(equity) AS high, max(peak_equity) AS peak, count(*) AS n
        FROM account_equity_history WHERE recorded_at >= now() - make_interval(days => :d)
        GROUP BY 1 ORDER BY 1""", d=args.days)
    section(f"Капитал по дням (МСК), {args.days} дн.")
    if not rows:
        print(dim("  записей нет"))
    else:
        out = []
        for r in rows:
            change = (r["close"] - r["open"]) / r["open"] if r["open"] else None
            day_dd = (r["open"] - r["low"]) / r["open"] if r["open"] else None
            from_peak = (r["peak"] - r["close"]) / r["peak"] if r["peak"] else None
            out.append([r["day"].strftime("%d.%m.%y"), num(r["open"]), num(r["close"]), num(r["low"]),
                        signed(float(change) * 100 if change is not None else None),
                        _limit(day_dd, cfg.max_daily_drawdown_pct), _limit(from_peak, cfg.max_equity_drawdown_pct),
                        r["n"]])
        print(table(["день", "начало", "конец", "минимум", "изм.%", "просадка дня", "от пика", "записей"],
                    out, right=[1, 2, 3, 4, 5, 6, 7]))
        print(dim(f"Лимиты: день {pct(cfg.max_daily_drawdown_pct, 0)} (до полуночи МСК), "
                  f"всего {pct(cfg.max_equity_drawdown_pct, 0)} от пика (снимается вручную)."))
    halts = await fetch("SELECT id, kind, reason, created_at, expires_at, cleared_at FROM risk_halts "
                        "ORDER BY created_at DESC LIMIT 20")
    section("Блокировки входа")
    if not halts:
        print(dim("  не было"))
        return 0
    now = datetime.now(timezone.utc)
    out = []
    for h in halts:
        active = h["cleared_at"] is None and (h["expires_at"] is None or h["expires_at"] > now)
        out.append([h["id"], h["kind"], red("активна") if active else dim("снята"), ts(h["created_at"]),
                    ts(h["expires_at"]) if h["expires_at"] else "вручную", h["reason"]])
    print(table(["id", "тип", "статус", "с", "до", "причина"], out))
    if any(h["kind"] == "TOTAL" and h["cleared_at"] is None for h in halts):
        print(yellow("Снять TOTAL: sudo -u postgres psql trading_system_moex -c "
                     "\"UPDATE risk_halts SET cleared_at = now() WHERE id = <id>\""))
    return 0


def _limit(x, limit: float) -> str:
    if x is None:
        return "—"
    s = pct(x)
    v = float(x)
    return red(s) if v >= limit else yellow(s) if v >= limit * 0.6 else s


# ============================================================== logs

def cmd_logs(args) -> int:
    since = None if args.lines and not args.since else (args.since or "1 hour ago")
    entries = read_logs(since, args.lines, args.follow)
    if args.summary:
        return logs_summary(list(entries), since)
    shown = 0
    for e in entries:
        if args.errors and not e.is_problem:
            continue
        if args.level and e.level != args.level and not (args.level == "text" and e.level == "text"):
            continue
        if args.event and args.event not in e.event:
            continue
        print(e.raw if args.raw else format_entry(e), flush=True)
        shown += 1
    if not args.follow and shown == 0:
        print(dim(f"нет записей по фильтру (период: {since or 'последние ' + str(args.lines)})"))
    return 0


def logs_summary(entries: list[LogEntry], since: Optional[str]) -> int:
    print(bold(f"Логи {SERVICE} — сводка") + dim(f"  ({since or 'выборка'}, записей {len(entries)})"))
    levels = Counter(e.level for e in entries)
    print("  " + "   ".join(f"{LEVEL_STYLE.get(k, lambda s: s)(k)}: {v}" for k, v in levels.most_common()))

    section("Запуски конвейера (по часам, МСК)")
    runs: dict[str, Counter] = defaultdict(Counter)
    for e in entries:
        hour = e.time.astimezone(MSK).strftime("%d.%m %H:00")
        if e.event == "data.synced":
            runs[hour]["свечи"] += 1
            runs[hour]["новых баров"] += int(e.fields.get("saved") or 0)
        elif e.event == "analysis.done":
            runs[hour]["анализ"] += 1
            sig = e.fields.get("signal")
            if sig in BUY_SIGNALS:
                runs[hour]["BUY"] += 1
            elif sig in SELL_SIGNALS:
                runs[hour]["SELL"] += 1
        elif e.event.startswith("trade_initiation.") and e.event in (
                "trade_initiation.submit", "trade_initiation.dry_run"):
            runs[hour]["входы"] += 1
        if e.level in ("error", "critical", "exception") or (e.level == "text" and e.is_problem):
            runs[hour]["ошибки"] += 1
    cols = ["свечи", "новых баров", "анализ", "BUY", "SELL", "входы", "ошибки"]
    rows = [[h] + [(red(str(c[k])) if k == "ошибки" and c[k] else c[k] or "") for k in cols]
            for h, c in sorted(runs.items())]
    print(table(["час"] + cols, rows, right=range(1, len(cols) + 1)) if rows else dim("  нет"))

    section("События")
    events = Counter((e.level, e.event or "(текст)") for e in entries)
    print(table(["уровень", "событие", "раз"],
                [[LEVEL_STYLE.get(lv, lambda s: s)(lv), ev, n] for (lv, ev), n in events.most_common(40)],
                right=[2]))
    last_errors = [e for e in entries if e.level in ("error", "critical", "exception")
                   or (e.level == "text" and e.is_problem)][-10:]
    if last_errors:
        section("Последние ошибки")
        for e in last_errors:
            print(format_entry(e))
    return 0


# ============================================================== main

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="moexctl", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--no-color", action="store_true", help="без цвета")
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("status", help="сводка")
    c = sub.add_parser("check", help="проверки состояния (код выхода 0/1/2)")
    c.add_argument("--broker", action="store_true", help="также запросить портфель у брокера")
    c = sub.add_parser("candles", help="загруженные свечи")
    c.add_argument("symbol", nargs="?", help="инструмент, напр. SBER_TQBR — показать бары")
    c.add_argument("-i", "--interval", default="1h", choices=["1h", "1d"])
    c.add_argument("-n", "--limit", type=int, default=24)
    c = sub.add_parser("signals", help="скор и сигналы")
    c.add_argument("symbol", nargs="?")
    c.add_argument("--hours", type=int, default=24, help="окно статистики, ч (по умолчанию 24)")
    c = sub.add_parser("indicators", help="индикаторы и пивоты последнего анализа")
    c.add_argument("symbol")
    c = sub.add_parser("trades", help="сделки и статистика")
    c.add_argument("--days", type=int, default=30)
    c.add_argument("-n", "--limit", type=int, default=20, help="сколько закрытых сделок показать")
    c = sub.add_parser("risk", help="капитал, просадки, блокировки")
    c.add_argument("--days", type=int, default=14)
    c = sub.add_parser("logs", help="логи сервиса")
    c.add_argument("--since", help='период journalctl, напр. "2 hours ago", "today", "08:00"')
    c.add_argument("-n", "--lines", type=int, help="последние N записей")
    c.add_argument("-f", "--follow", action="store_true", help="следить в реальном времени")
    c.add_argument("-e", "--errors", action="store_true", help="только предупреждения и ошибки")
    c.add_argument("--level", choices=["debug", "info", "warning", "error", "text"])
    c.add_argument("--event", help="подстрока события: pipeline, data, analysis, trade, risk …")
    c.add_argument("-s", "--summary", action="store_true", help="сводка: запуски по часам, события")
    c.add_argument("--raw", action="store_true", help="исходный JSON")
    return p


ASYNC = {"status": cmd_status, "check": cmd_check, "candles": cmd_candles, "signals": cmd_signals,
         "indicators": cmd_indicators, "trades": cmd_trades, "risk": cmd_risk}


def main(argv: Optional[list[str]] = None) -> int:
    os.chdir(ROOT)  # .env и config/base.yaml — относительно корня проекта
    args = build_parser().parse_args(argv)
    if args.no_color:
        Style.enabled = False
    cmd = args.cmd or "status"
    try:
        if cmd == "logs":
            return cmd_logs(args)
        return asyncio.run(_run(ASYNC[cmd], args))
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:  # moexctl ... | head
        return 0


async def _run(fn, args) -> int:
    from .db import session

    try:
        return await fn(args)
    finally:
        if session._engine is not None:
            await session._engine.dispose()


if __name__ == "__main__":
    sys.exit(main())
