# Развёртывание на сервере (песочница T-Invest)

Инструкция для Ubuntu 24.04+ или Debian 13+, PostgreSQL на том же сервере.
Ubuntu 22.04 тоже подходит: Python 3.12 ставится из PPA deadsnakes.

Что делает [`install.sh`](install.sh):

| Шаг | Результат |
|---|---|
| Пакеты | Python 3.12 (или 3.13), PostgreSQL, curl, rsync |
| Сертификаты | Russian Trusted Root/Sub CA (Минцифры) в системном хранилище |
| Код | `/opt/moex_trading`, системный пользователь `moex` без shell |
| Python | `.venv`, SDK `t-tech-investments==1.51.0` из реестра T-Bank, проект |
| БД | роль `trading_app` со случайным паролем, база `trading_system_moex` в UTF8, `alembic upgrade head` |
| `.env` | права `600`, пароль БД, sandbox-токен (спросит) |
| systemd | сервис `moex-trading` включён в автозапуск, но **не запущен** |

Повторный запуск безопасен: он обновляет код, зависимости и схему БД, а `.env`, пароль и данные не трогает.

## Почему нужны сертификаты Минцифры

Серверы T-Bank (`invest-public-api.tbank.ru`, `sandbox-invest-public-api.tbank.ru`, реестр
`opensource.tbank.ru`) используют сертификаты, выданные **Russian Trusted Root CA**. Стандартные
хранилища Ubuntu/Debian этому центру не доверяют, поэтому без него не работает `pip install` SDK.

Как скрипт решает, каким сертификатам доверять:

- **Корень (Root CA)** скачивается с Госуслуг (`gu-st.ru`). Он принимается, только если его SHA-256
  совпал с отпечатком из цепочки серверов T-Bank. Если не совпал, установка прерывается.
- **Промежуточные (Sub CA)** к отпечатку не привязаны. У Минцифры несколько выпусков Sub CA с
  одинаковым именем, и на Госуслугах лежит не тот, которым подписаны серверы T-Bank. Кандидатов два:
  файл с Госуслуг и промежуточные сертификаты из цепочек `invest-public-api` и
  `sandbox-invest-public-api`. Устанавливается только кандидат, который является CA, действует и
  подписан уже проверенным корнем (`openssl verify`). Подделать такую подпись без ключа Минцифры нельзя.
- Затем скрипт проверяет TLS до `opensource.tbank.ru` и обоих API.

Проверку TLS скрипт не отключает.

Системное хранилище сертификатов нужно `pip` и `curl`. Для gRPC-подключения к API SDK 1.51.0 сам
передаёт корень Минцифры из своего пакета (`t_tech/invest/certs/RussianTrustedRootCA.pem`).
Переменную `SSL_TBANK_VERIFY=false`, которая эту проверку отключает, не задавайте: с ней система
откажется запускаться.

## 1. Получить код на сервере

```bash
git clone https://github.com/2018ZA/moex_trading.git ~/moex_trading
```

Пока изменения не влиты в `main`, нужна их ветка:

```bash
git -C ~/moex_trading checkout <ветка>
```

## 2. Установить

```bash
sudo bash ~/moex_trading/deploy/install.sh
```

В конце скрипт попросит sandbox-токен (ввод скрыт). Токен выпускается в настройках
Т-Инвестиций отдельно от боевого. Если пропустить этот шаг, впишите токен в
`/opt/moex_trading/.env` (`TINKOFF_SANDBOX_TOKEN=`).

## 3. Открыть и пополнить счёт песочницы

```bash
sudo -u moex /opt/moex_trading/.venv/bin/python /opt/moex_trading/scripts/sandbox_setup.py status
```

```bash
sudo -u moex /opt/moex_trading/.venv/bin/python /opt/moex_trading/scripts/sandbox_setup.py open --amount 1000000
```

- `status` проверяет токен и соединение и показывает счета песочницы.
- `open` открывает счёт, записывает его номер в `.env` (`TINKOFF_SANDBOX_ACCOUNT_ID`) и зачисляет виртуальные рубли.
- `payin --amount N` пополняет уже настроенный счёт.

Счёт песочницы хранится 3 месяца с последнего использования.

## 4. Запустить в режиме `dry_run`

`config/base.yaml` по умолчанию: `environment.mode: sandbox`, `features.dry_run: true`. В этом
режиме система загружает свечи, считает сигналы и пишет капитал, но ордера не отправляет.

```bash
sudo systemctl start moex-trading
```

```bash
sudo journalctl -u moex-trading -f
```

Первый запуск конвейера (минута 1 каждого часа) загружает историю: около 180 запросов свечей по 20
инструментам. Лимит песочницы — 200 запросов в минуту, это близко к пределу. При ошибках
`RESOURCE_EXHAUSTED` в логе дождитесь следующего часа: загрузка продолжится с места остановки.

Проверить, что сигналы появились:

```bash
sudo -u postgres psql trading_system_moex -c "SELECT symbol, timestamp, overall_score, signal FROM oscillator_data ORDER BY timestamp DESC LIMIT 20"
```

## 5. Включить отправку ордеров

Перед этим пройдите список «Проверка в песочнице перед `dry_run: false`» из
[README](../README.md#проверка-в-песочнице-перед-dry_run-false). Затем:

```bash
sudo -u moex sed -i 's/dry_run: true/dry_run: false/' /opt/moex_trading/config/base.yaml
```

```bash
sudo systemctl restart moex-trading
```

Повторный `install.sh` перезапишет `config/base.yaml` версией из git. Меняйте параметры в
репозитории, а не на сервере.

Особенности песочницы:

- рыночная заявка исполняется сразу по последней цене, без стакана, поэтому проскальзывание здесь не проверить;
- комиссия всегда 0,05 %;
- стоп-заявок нет (система всё равно использует программный стоп);
- неисполненные заявки снимаются в конце сессии;
- дивиденды не начисляются.

## Обновление

```bash
git -C ~/moex_trading pull
```

```bash
sudo bash ~/moex_trading/deploy/install.sh
```

Если сервис был запущен, скрипт сам его перезапустит.

## Диагностика

| Симптом | Причина и что делать |
|---|---|
| `pip`: `certificate verify failed` | Сертификаты Минцифры не установлены: перезапустите `install.sh`, проверьте `ls /usr/local/share/ca-certificates/` |
| `sandbox_setup.py`: `UNAVAILABLE` | Нет связи с API: `curl -sS -o /dev/null https://sandbox-invest-public-api.tbank.ru/`, проверьте файрвол и DNS |
| `DeprecatedWarning: … is deprecated as of 1.0.0` | Шум SDK: в 1.51.0 так помечены все методы, включая `get_candles` и `post_order`. На работу не влияет |
| `UNAUTHENTICATED` | Неверный токен или боевой токен вместо sandbox |
| `TINKOFF_SANDBOX_ACCOUNT_ID не задан` | Выполните `sandbox_setup.py open` |
| Сервис перезапускается в цикле | `journalctl -u moex-trading -n 100`; после 5 падений за 10 минут systemd прекращает попытки |
| `корень Минцифры: отпечаток … не совпал` | Корень на Госуслугах обновился или трафик подменён. Не продолжайте, пока не сверите новый отпечаток с цепочкой серверов T-Bank (`openssl s_client -showcerts`) |
| `не найдено ни одного Sub CA` | Серверы T-Bank недоступны с этого сервера или сменили цепочку: проверьте `openssl s_client -connect invest-public-api.tbank.ru:443 -showcerts` |

Корень в `install.sh` закреплён отпечатком до 27.02.2032. Промежуточный, которым сейчас подписаны
серверы T-Bank, действует до 19.07.2029; при его замене скрипт сам подхватит новый.
