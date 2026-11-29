"""scripts/sandbox_setup.py на фейковом клиенте песочницы (без сети)."""
import importlib.util
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("sandbox_setup", ROOT / "scripts/sandbox_setup.py")
ss = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ss)


def money(units, currency="rub"):
    return NS(units=units, nano=0, currency=currency)


class FakeSandbox:
    def __init__(self, accounts=()):
        self.accounts = [NS(id=a, name="x", status=NS(name="ACCOUNT_STATUS_OPEN")) for a in accounts]
        self.balance = {a: 0 for a in accounts}
        self.calls = []

    async def get_sandbox_accounts(self):
        return NS(accounts=self.accounts)

    async def open_sandbox_account(self, name):
        self.calls.append(("open", name))
        acc = f"sb-{len(self.accounts) + 1}"
        self.accounts.append(NS(id=acc, name=name, status=NS(name="ACCOUNT_STATUS_OPEN")))
        self.balance[acc] = 0
        return NS(account_id=acc)

    async def sandbox_pay_in(self, account_id, amount):
        self.calls.append(("payin", account_id, amount.units, amount.currency))
        self.balance[account_id] += amount.units
        return NS(balance=money(self.balance[account_id]))

    async def get_sandbox_portfolio(self, account_id):
        return NS(total_amount_portfolio=money(self.balance[account_id]),
                  total_amount_currencies=money(self.balance[account_id]), positions=[])


@pytest.fixture(autouse=True)
def _money_value(monkeypatch):
    # В заглушке SDK MoneyValue = object; с настоящим SDK подмена безвредна.
    monkeypatch.setattr(ss, "MoneyValue", NS)


@pytest.fixture
def env_file(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    path.write_text("TINKOFF_SANDBOX_TOKEN=t.x\nTINKOFF_SANDBOX_ACCOUNT_ID=\nDB_PORT=5432\n")
    path.chmod(0o600)
    monkeypatch.setattr(ss, "ENV_PATH", path)
    return path


def test_write_env_replaces_in_place_and_keeps_mode(env_file):
    ss.write_env(env_file, "TINKOFF_SANDBOX_ACCOUNT_ID", "abc")
    ss.write_env(env_file, "NEW_KEY", "1")
    text = env_file.read_text()
    assert "TINKOFF_SANDBOX_ACCOUNT_ID=abc\n" in text
    assert text.count("TINKOFF_SANDBOX_ACCOUNT_ID=") == 1
    assert text.endswith("NEW_KEY=1\n") and "DB_PORT=5432" in text
    assert env_file.stat().st_mode & 0o777 == 0o600


async def test_open_writes_account_then_pays_in_rub(env_file):
    client = NS(sandbox=FakeSandbox())
    assert await ss.cmd_open(client, "", 1_000_000, "moex") == 0
    assert client.sandbox.calls == [("open", "moex"), ("payin", "sb-1", 1_000_000, "rub")]
    assert "TINKOFF_SANDBOX_ACCOUNT_ID=sb-1\n" in env_file.read_text()


async def test_open_refuses_when_configured_account_exists(env_file):
    client = NS(sandbox=FakeSandbox(["sb-1"]))
    assert await ss.cmd_open(client, "sb-1", 1_000_000, "moex") == 1
    assert client.sandbox.calls == []


async def test_open_replaces_stale_account(env_file):
    client = NS(sandbox=FakeSandbox())
    assert await ss.cmd_open(client, "gone", 0, "moex") == 0
    assert client.sandbox.calls == [("open", "moex")]  # amount=0 → без пополнения
    assert "TINKOFF_SANDBOX_ACCOUNT_ID=sb-1\n" in env_file.read_text()


async def test_status_flags_missing_configured_account(capsys):
    client = NS(sandbox=FakeSandbox(["sb-1"]))
    assert await ss.cmd_status(client, "sb-9") == 1
    assert "не найден" in capsys.readouterr().out
    assert await ss.cmd_status(client, "sb-1") == 0


async def test_client_refuses_disabled_tls_verification(monkeypatch):
    from trading_system.infrastructure.tinkoff_client import tinkoff_client
    monkeypatch.setenv("SSL_TBANK_VERIFY", "false")
    with pytest.raises(RuntimeError, match="SSL_TBANK_VERIFY"):
        async with tinkoff_client():
            pass


@pytest.mark.parametrize("argv", [["payin", "--amount", "0"], ["open", "--amount", "-1"],
                                  ["payin", "--amount", str(ss.MAX_PAYIN + 1)]])
def test_amount_validation(argv):
    with pytest.raises(SystemExit):
        ss.parse_args(argv)
