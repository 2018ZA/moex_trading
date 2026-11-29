#!/usr/bin/env python3
"""Счёт песочницы T-Invest: просмотр, открытие, пополнение виртуальными рублями.

    python scripts/sandbox_setup.py status
    python scripts/sandbox_setup.py open --amount 1000000 [--name moex-trading]
    python scripts/sandbox_setup.py payin --amount 500000

Работает только при environment.mode = "sandbox". Номер открытого счёта
записывается в .env (TINKOFF_SANDBOX_ACCOUNT_ID); токен берётся оттуда же.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
import warnings
from pathlib import Path

# SDK 1.51.0 помечает deprecated все методы сервисов (включая get_candles/post_order) — шум.
warnings.filterwarnings("ignore", message=r".* is deprecated as of 1\.0\.0")

ROOT = Path(__file__).resolve().parents[1]
os.chdir(ROOT)  # .env и config/base.yaml читаются относительно корня проекта
sys.path.insert(0, str(ROOT / "src"))

from t_tech.invest.exceptions import AioRequestError  # noqa: E402
from t_tech.invest.schemas import MoneyValue  # noqa: E402

from trading_system.config import get_settings  # noqa: E402
from trading_system.infrastructure.quotation import money_value_to_decimal  # noqa: E402
from trading_system.infrastructure.tinkoff_client import tinkoff_client  # noqa: E402

ENV_PATH = ROOT / ".env"
ENV_KEY = "TINKOFF_SANDBOX_ACCOUNT_ID"
MAX_PAYIN = 100_000_000  # защита от опечатки в количестве нулей


def write_env(path: Path, key: str, value: str) -> None:
    """Заменить KEY=... в .env (или дописать), сохранив права файла."""
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    line = f"{key}={value}"
    pattern = re.compile(rf"^{re.escape(key)}=.*$", re.MULTILINE)
    if pattern.search(text):
        text = pattern.sub(line, text, count=1)
    else:
        text = text + ("" if text.endswith("\n") or not text else "\n") + line + "\n"
    with open(path, "w", encoding="utf-8") as f:  # in-place: права и владелец не меняются
        f.write(text)


def fmt_money(mv) -> str:
    if mv is None:
        return "—"
    return f"{money_value_to_decimal(mv):,.2f} {getattr(mv, 'currency', '').upper()}".replace(",", " ")


async def list_accounts(client) -> list:
    return list((await client.sandbox.get_sandbox_accounts()).accounts)


async def cmd_status(client, configured: str) -> int:
    accounts = await list_accounts(client)
    if not accounts:
        print("Счетов в песочнице нет. Откройте: sandbox_setup.py open --amount 1000000")
    for a in accounts:
        mark = "  <- в .env" if a.id == configured else ""
        status = getattr(a.status, "name", a.status)
        print(f"{a.id}  {a.name or '-'}  {status}{mark}")
    if not configured:
        print(f"{ENV_KEY} в .env не задан.")
        return 0
    if configured not in {a.id for a in accounts}:
        print(f"ВНИМАНИЕ: счёт {configured} из .env в песочнице не найден "
              "(удалён или истёк срок хранения 3 месяца).")
        return 1
    p = await client.sandbox.get_sandbox_portfolio(account_id=configured)
    print(f"Портфель {configured}: всего {fmt_money(p.total_amount_portfolio)}, "
          f"деньги {fmt_money(p.total_amount_currencies)}, позиций {len(p.positions)}")
    return 0


async def cmd_payin(client, account: str, amount: int) -> int:
    resp = await client.sandbox.sandbox_pay_in(
        account_id=account, amount=MoneyValue(currency="rub", units=amount, nano=0)
    )
    print(f"Зачислено {amount:,} RUB (виртуальные). Баланс: {fmt_money(resp.balance)}"
          .replace(",", " "))
    return 0


async def cmd_open(client, configured: str, amount: int, name: str) -> int:
    if configured:
        if configured in {a.id for a in await list_accounts(client)}:
            print(f"Счёт {configured} уже указан в .env и существует. "
                  "Пополнение: sandbox_setup.py payin --amount N")
            return 1
        print(f"Счёт {configured} из .env не найден — открываю новый.")
    resp = await client.sandbox.open_sandbox_account(name=name)
    account = resp.account_id
    write_env(ENV_PATH, ENV_KEY, account)  # до пополнения: номер не потеряется при сбое
    print(f"Открыт счёт {account}, записан в {ENV_PATH} ({ENV_KEY}).")
    if amount:
        return await cmd_payin(client, account, amount)
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status", help="счета песочницы и портфель счёта из .env")
    p_open = sub.add_parser("open", help="открыть счёт, записать в .env и пополнить")
    p_open.add_argument("--amount", type=int, default=1_000_000)
    p_open.add_argument("--name", default="moex-trading")
    p_pay = sub.add_parser("payin", help="пополнить счёт из .env")
    p_pay.add_argument("--amount", type=int, required=True)
    args = parser.parse_args(argv)
    amount = getattr(args, "amount", 0)
    if args.cmd == "open" and not 0 <= amount <= MAX_PAYIN:
        parser.error(f"--amount: от 0 до {MAX_PAYIN:,}")
    if args.cmd == "payin" and not 0 < amount <= MAX_PAYIN:
        parser.error(f"--amount: от 1 до {MAX_PAYIN:,}")
    return args


async def run(args: argparse.Namespace) -> int:
    settings = get_settings()
    if settings.app.environment.mode != "sandbox":
        print("environment.mode не sandbox — скрипт работает только с песочницей.")
        return 2
    configured = settings.secrets.tinkoff_sandbox_account_id
    async with tinkoff_client() as client:
        if args.cmd == "status":
            return await cmd_status(client, configured)
        if args.cmd == "open":
            return await cmd_open(client, configured, args.amount, args.name)
        if not configured:
            print(f"{ENV_KEY} не задан: сначала sandbox_setup.py open")
            return 1
        return await cmd_payin(client, configured, args.amount)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        return asyncio.run(run(args))
    except AioRequestError as e:
        code = getattr(e, "code", None)
        print(f"Ошибка API: {getattr(code, 'name', code)} {getattr(e, 'details', e)}")
        if getattr(code, "name", "") == "UNAUTHENTICATED":
            print("Проверьте TINKOFF_SANDBOX_TOKEN: нужен токен именно для песочницы.")
        elif getattr(code, "name", "") == "UNAVAILABLE":
            print("Нет соединения с API песочницы: проверьте сеть, DNS и файрвол (deploy/README.md).")
        return 1
    except RuntimeError as e:  # не задан токен / нет bundle сертификатов
        print(f"Ошибка: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
