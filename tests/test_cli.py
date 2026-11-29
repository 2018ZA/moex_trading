"""moexctl: статистика по реальной схеме БД, проверки и разбор логов."""
import json
from argparse import Namespace
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import text

from trading_system import cli
from trading_system.config import InstrumentConfig, get_settings
from trading_system.db.models import AccountEquityHistory, KlineData, OpenTrade, RiskHalt
from trading_system.db.session import session_scope
from trading_system.market import is_session_bar
from trading_system.services import analysis_service, history
from trading_system.strategy import load_strategy

from .test_analysis_pipeline import insert_bars, synthetic

NOW = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
SYMBOLS = ["SBER_TQBR", "GAZP_TQBR"]


@pytest.fixture
async def env(db, monkeypatch):
    monkeypatch.setattr(get_settings().app, "instruments",
                        [InstrumentConfig(symbol=s, lot_size=10) for s in SYMBOLS])
    monkeypatch.setattr(cli, "service_state", lambda: {})  # без systemd и journalctl
    cli.Style.enabled = False
    # тестовая схема создаётся metadata.create_all — отметим её как актуальную ревизию
    async with session_scope() as s:
        await s.execute(text("CREATE TABLE IF NOT EXISTS alembic_version (version_num varchar(32))"))
        await s.execute(text("DELETE FROM alembic_version"))
        await s.execute(text("INSERT INTO alembic_version VALUES (:v)"), {"v": cli.alembic_head()})
    yield
    async with session_scope() as s:
        await s.execute(text("DROP TABLE alembic_version"))


def session_bars(n, drift, end=NOW):
    """Последние n часовых баров основной сессии будних дней."""
    series = synthetic(n * 5, timedelta(hours=1), drift / 3, 3, end=end)
    return [b for b in series if is_session_bar(b.open_time)][-n:]


async def seed(drifts=(0.002, -0.002)):
    for symbol, drift in zip(SYMBOLS, drifts):
        await insert_bars(session_bars(600, drift), "1h", symbol)
        await insert_bars(synthetic(1900, timedelta(days=1), drift / 4, 4,
                                    end=NOW.replace(hour=0)), "1d", symbol)
        await analysis_service.analyze_symbol(symbol)
    async with session_scope() as s:
        s.add(AccountEquityHistory(account_id="acc", recorded_at=NOW - timedelta(minutes=30),
                                   equity=Decimal(1_000_000), peak_equity=Decimal(1_020_000),
                                   source="portfolio"))


def trade(**kw) -> OpenTrade:
    base = dict(symbol="SBER_TQBR", side="BUY", quantity_lots=10, closed_lots=0, lot_size=10,
                entry_price=Decimal(100), stop_loss=Decimal(95), take_profit=Decimal(110),
                status="OPEN", position_fraction_used=Decimal("0.01"), commission=Decimal(0),
                instrument_uid="uid", client_order_id=None)
    base.update(kw)
    return OpenTrade(**base)


async def add(*rows):
    async with session_scope() as s:
        for r in rows:
            s.add(r)


def args(**kw) -> Namespace:
    defaults = dict(symbol=None, hours=200, days=30, limit=20, interval="1h", broker=False)
    defaults.update(kw)
    return Namespace(**defaults)


# --- проверки

async def test_check_passes_on_fresh_complete_data(env):
    await seed()
    checks = await cli.run_checks()
    by = {(c.name, c.level) for c in checks}
    assert not [c for c in checks if c.level == "FAIL"], checks
    assert ("анализ", "PASS") in by and ("свечи 1d", "PASS") in by and ("сделки", "PASS") in by
    assert ("миграции", "PASS") in by and ("капитал", "PASS") in by
    assert ("профиль", "PASS") in by and ("сессия", "PASS") in by


async def test_check_flags_outdated_schema(env):
    async with session_scope() as s:
        await s.execute(text("UPDATE alembic_version SET version_num = 'b3f6a1d9e2c4'"))
    checks = await cli.run_checks()
    assert any(c.level == "FAIL" and c.name == "миграции" and "upgrade head" in c.message
               for c in checks)


async def test_check_flags_reconciliation_stale_analysis_and_halt(env):
    await seed()
    # новый закрытый бар после анализа, сделка на ручной сверке, активная блокировка;
    # бар вне основной сессии (воскресенье) и дневной гэп, похожий на сплит
    async with session_scope() as s:
        s.add(KlineData(symbol="SBER_TQBR", interval="1h", open_time=NOW, close_time=NOW + timedelta(hours=1),
                        open_price=1, high_price=1, low_price=1, close_price=1, volume=1))
    sunday = datetime(2026, 11, 29, 9, tzinfo=timezone.utc)
    await add(KlineData(symbol="GAZP_TQBR", interval="1h", open_time=sunday,
                        close_time=sunday + timedelta(hours=1), open_price=1, high_price=1,
                        low_price=1, close_price=1, volume=1),
              KlineData(symbol="GAZP_TQBR", interval="1d", open_time=NOW + timedelta(days=1),
                        close_time=NOW + timedelta(days=2), open_price=10_000, high_price=10_000,
                        low_price=10_000, close_price=10_000, volume=1),
              trade(status="RECONCILIATION_NEEDED"),
              trade(symbol="GAZP_TQBR", status="PENDING_OPEN",
                    updated_at=NOW - timedelta(hours=1), client_order_id="x" * 36),
              RiskHalt(account_id="acc", kind="TOTAL", reason="drawdown", equity=1,
                       reference_equity=2))
    checks = await cli.run_checks(now=NOW + timedelta(minutes=5))
    text = {c.level: [] for c in checks}
    for c in checks:
        text[c.level].append(f"{c.name}: {c.message}")
    joined = "\n".join(f"{k} {v}" for k, vs in text.items() for v in vs)
    assert "FAIL сделки: требуют ручной сверки" in joined
    assert "FAIL сессия: " in joined and "вне основной сессии" in joined
    assert "WARN сплиты" in joined and "GAZP_TQBR" in joined
    assert "WARN сделки: ордер без финального статуса" in joined
    behind = next(line for line in joined.splitlines() if "бар не проанализирован" in line)
    assert behind.startswith("WARN анализ:") and "SBER_TQBR" in behind
    assert "WARN риск: блокировка TOTAL" in joined


async def test_check_fails_without_candles(env):
    checks = await cli.run_checks()
    assert any(c.level == "FAIL" and c.name == "свечи 1h" for c in checks)


async def test_check_exit_code(env, capsys):
    assert await cli.cmd_check(args()) == 2  # пустая БД: нет свечей
    assert "итог: есть ошибки (код 2)" in capsys.readouterr().out


def test_alembic_head_is_latest_revision():
    assert cli.alembic_head() == "c4e8b2a7f915"


# --- отчёты

async def test_reports_render_on_real_analysis(env, capsys):
    await seed()
    await add(trade(status="CLOSED", closed_lots=10, exit_price=Decimal(110), exit_reason="TP",
                    commission=Decimal(10), opened_at=NOW - timedelta(days=2),
                    closed_at=NOW - timedelta(days=1)),
              trade(symbol="GAZP_TQBR", status="OPEN", entry_price=Decimal(90), stop_loss=Decimal(85),
                    client_order_id="y" * 36))
    for fn, a in [(cli.cmd_status, args()), (cli.cmd_candles, args()), (cli.cmd_signals, args()),
                  (cli.cmd_indicators, args(symbol="sber_tqbr")), (cli.cmd_trades, args()),
                  (cli.cmd_risk, args(days=7)), (cli.cmd_candles, args(symbol="SBER_TQBR"))]:
        assert await fn(a) == 0, fn.__name__
    out = capsys.readouterr().out
    for expected in ("Профиль default: STRONG BUY ≥ +5, BUY ≥ +3", "профиль default: покупка",
                     "Последний анализ по инструментам", "SBER_TQBR", "GAZP_TQBR", "Семейства",
                     "Пивоты", "5y", "Активные сделки (1)", "Закрытые за 30 дн. (1)",
                     "прибыльных 1 (100%)", "+990.00", "Капитал по дням", "по причине выхода: TP ×1"):
        assert expected in out, expected


async def test_signals_and_indicators_report_missing_data(env, capsys):
    assert await cli.cmd_signals(args()) == 1
    assert await cli.cmd_indicators(args(symbol="SBER_TQBR")) == 1
    assert await cli.cmd_candles(args(symbol="SBER_TQBR")) == 1


# --- статистика сделок

def closed(entry, exit_, stop=95, lots=1, lot=10, fee=0, days=1):
    t0 = NOW - timedelta(days=10)
    return dict(entry_price=Decimal(entry), exit_price=Decimal(exit_), stop_loss=Decimal(stop),
                quantity_lots=lots, closed_lots=lots, lot_size=lot, commission=Decimal(fee),
                opened_at=t0, created_at=t0, closed_at=t0 + timedelta(days=days), updated_at=t0)


def test_closed_stats_math():
    trades = [closed(100, 110, fee=2), closed(100, 95), closed(100, 97), closed(100, 120, days=3)]
    st = cli.closed_stats(trades)
    assert st.n == 4 and st.wins == 2
    assert st.gross == Decimal(100 - 50 - 30 + 200)          # ×10 бумаг
    assert st.commission == 2
    assert st.win_sum == Decimal(98 + 200) and st.loss_sum == Decimal(-80)
    assert st.max_losing_streak == 2
    assert st.r_sum == pytest.approx(2 - 1 - 0.6 + 4)        # R = (выход − вход) / (вход − стоп)
    assert st.hold / st.hold_n == timedelta(days=1.5)


def test_trade_without_exit_price_is_counted_separately():
    t = closed(100, 110)
    t["exit_price"] = None
    st = cli.closed_stats([t])
    assert (st.n, st.no_exit_price) == (0, 1)
    assert cli.trade_r(closed(100, 110, stop=100)) is None   # стоп не ниже входа — R не определён


# --- логи

def journal(message, usec=1_764_400_000_000_000):
    return json.dumps({"MESSAGE": message, "__REALTIME_TIMESTAMP": str(usec)})


def test_parse_structlog_json_and_plain_text():
    e = cli.parse_journal_line(journal(json.dumps(
        {"event": "data.synced", "level": "info", "timestamp": "2026-11-29T05:01:03Z",
         "symbol": "SBER_TQBR", "interval": "1h", "saved": 3})))
    assert (e.event, e.level, e.fields["saved"]) == ("data.synced", "info", 3)
    assert e.time == datetime(2026, 11, 29, 5, 1, 3, tzinfo=timezone.utc) and not e.is_problem

    tb = cli.parse_journal_line(journal(list("Traceback (most recent call last):".encode())))
    assert tb.level == "text" and tb.is_problem
    old = cli.parse_journal_line(journal(json.dumps({"event": "system.start"})))  # без level
    assert old.level == "info"
    assert cli.parse_journal_line("not json") is None
    assert cli.parse_journal_line(journal(json.dumps({"event": "risk.halt", "level": "error"}))).is_problem


def test_logs_filters_and_summary(monkeypatch, capsys):
    t = datetime(2026, 11, 29, 5, 1, tzinfo=timezone.utc)
    msgs = [{"event": "data.synced", "level": "info", "saved": 5},
            {"event": "analysis.done", "level": "info", "signal": "BUY", "score": 30},
            {"event": "analysis.done", "level": "info", "signal": "NEUTRAL", "score": 3},
            {"event": "data.request.retry", "level": "warning", "attempt": 1},
            {"event": "pipeline.step_failed", "level": "error", "step": "analysis"}]
    entries = [cli.parse_message(json.dumps(m), t) for m in msgs]
    entries.append(cli.parse_message("Traceback (most recent call last):", t))
    monkeypatch.setattr(cli, "read_logs", lambda *a, **k: iter(entries))
    cli.Style.enabled = False

    base = dict(since=None, lines=None, follow=False, errors=False, level=None, event=None,
                summary=False, raw=False)
    cli.cmd_logs(Namespace(**{**base, "errors": True}))
    out = capsys.readouterr().out
    assert "data.request.retry" in out and "pipeline.step_failed" in out and "Traceback" in out
    assert "data.synced" not in out

    cli.cmd_logs(Namespace(**{**base, "event": "analysis"}))
    assert capsys.readouterr().out.count("analysis.done") == 2

    cli.cmd_logs(Namespace(**{**base, "summary": True}))
    out = capsys.readouterr().out
    assert "29.11 08:00" in out  # час в МСК
    row = next(line for line in out.splitlines() if line.startswith("29.11 08:00"))
    assert row.split() == ["29.11", "08:00", "1", "5", "2", "1", "2"]  # свечи, баров, анализ, BUY, ошибки
    assert "Последние ошибки" in out


# --- профили из консоли ---

def profile_args(action, name="default", **kw):
    return Namespace(action=action, name=name, **{"values": [], "delete": False, **kw})


async def test_profile_set_validates_and_persists(env, capsys):
    await cli.cmd_profile(profile_args("set", values=["stop_loss_pct=1,5", "buy_min_score=4",
                                                      "exit_on_sell_signal=false"]))
    strategy = await load_strategy()
    base = strategy.base
    assert (base.stop_loss_pct, base.buy_min_score, base.exit_on_sell_signal) == (1.5, 4, False)
    for bad in (["stop_loss_pct=99"], ["unknown=1"], ["buy_enabled=maybe"], ["name=x"]):
        with pytest.raises(ValueError):
            await cli.cmd_profile(profile_args("set", values=bad))
    assert (await load_strategy()).base == base  # ошибочные значения не записаны


async def test_profile_clone_use_and_symbol_overrides(env, capsys):
    assert await cli.cmd_profile(profile_args("clone", new_name="mine")) == 0
    assert (await load_strategy()).base.name == "default"
    assert await cli.cmd_profile(profile_args("use", "mine")) == 0
    await cli.cmd_profile(profile_args("symbol", "mine", symbol_name="sber_tqbr",
                                       values=["enabled=false", "take_profit_pct=6"]))
    strategy = await load_strategy()
    assert strategy.base.name == "mine" and not strategy.entries_allowed("SBER_TQBR")
    assert strategy.for_symbol("SBER_TQBR").take_profit_pct == 6
    await cli.cmd_profile(profile_args("symbol", "mine", symbol_name="SBER_TQBR", delete=True))
    assert (await load_strategy()).overrides == {}
    assert await cli.cmd_profile(profile_args("show", "mine")) == 0
    assert await cli.cmd_profile(profile_args("list", None)) == 0
    assert await cli.cmd_profile(profile_args("use", "nope")) == 1


async def test_backtest_commands_on_stored_data(env, capsys):
    await seed()
    run_args = Namespace(days=60, symbols=None, profile=None, no_save=False)
    for symbol in SYMBOLS:
        await history.compute_signals(symbol, NOW - timedelta(days=3))
    assert await cli.cmd_backtest_run(run_args) == 0
    assert await cli.cmd_backtest_list(Namespace(limit=5)) == 0
    run_id = (await cli.fetch("SELECT max(id) AS i FROM backtest_runs"))[0]["i"]
    assert await cli.cmd_backtest_show(Namespace(run_id=run_id, limit=5)) == 0
    out = capsys.readouterr().out
    assert "Реальные сделки не создаются" in out and "Что было с ценой" in out
    assert (await cli.fetch("SELECT count(*) AS n FROM open_trades"))[0]["n"] == 0
