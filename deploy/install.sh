#!/usr/bin/env bash
# Установка / обновление торговой системы на Ubuntu 24.04+ / Debian 13+.
#
#   sudo bash deploy/install.sh            # из каталога с исходниками проекта
#
# Скрипт идемпотентен: повторный запуск обновляет код, зависимости и схему БД,
# не трогая .env, пароль БД и данные. Сервис включается в автозапуск, но НЕ
# стартует — сначала откройте счёт песочницы (см. deploy/README.md).
#
# Переменные (необязательно): APP_DIR=/opt/moex_trading APP_USER=moex
set -Eeuo pipefail

APP_DIR="${APP_DIR:-/opt/moex_trading}"
APP_USER="${APP_USER:-moex}"
DB_NAME="${DB_NAME:-trading_system_moex}"
DB_USER="${DB_USER:-trading_app}"
SERVICE=moex-trading
BACKUP_DIR="${BACKUP_DIR:-/var/backups/moex_trading}"
RESTART=0
SDK_SPEC="t-tech-investments==1.51.0"
SDK_INDEX="https://opensource.tbank.ru/api/v4/projects/238/packages/pypi/simple"
CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# Сертификаты Минцифры. Доверие строится так:
# 1. Корень (Russian Trusted Root CA) скачивается с Госуслуг (gosuslugi.ru/crt) и
#    принимается, только если SHA-256 совпал с отпечатком, снятым с цепочки
#    invest-public-api.tbank.ru и sandbox-invest-public-api.tbank.ru (29.11.2026):
#    два независимых источника подтверждают один и тот же корень.
# 2. Промежуточные Sub CA не пинуются: у Минцифры несколько выпусков с одинаковым
#    именем, и Госуслуги раздают не тот, что присылают серверы T-Bank. Кандидаты —
#    файл с Госуслуг и промежуточные из цепочек серверов T-Bank; ставится только
#    тот, что является CA и подписан проверенным корнем (openssl verify).
#    opensource.tbank.ru присылает лишь конечный сертификат, поэтому нужный ему
#    Sub CA должен быть в хранилище.
CA_ROOT_URL="https://gu-st.ru/content/lending/russian_trusted_root_ca_pem.crt"
CA_ROOT_SHA256="D2:6D:2D:02:31:B7:C3:9F:92:CC:73:85:12:BA:54:10:35:19:E4:40:5D:68:B5:BD:70:3E:97:88:CA:8E:CF:31"
CA_SUB_URL="https://gu-st.ru/content/lending/russian_trusted_sub_ca_pem.crt"
CA_CHAIN_HOSTS=(invest-public-api.tbank.ru sandbox-invest-public-api.tbank.ru)
CA_DIR=/usr/local/share/ca-certificates

step() { printf '\n\033[1;34m==> %s\033[0m\n' "$*"; }
die()  { printf '\033[1;31mОШИБКА: %s\033[0m\n' "$*" >&2; exit 1; }
trap 'die "строка $LINENO: команда завершилась с ошибкой"' ERR

as_app() { runuser -u "$APP_USER" -- "$@"; }
psql_pg() { runuser -u postgres -- psql -v ON_ERROR_STOP=1 -qtA "$@"; }
env_get() { grep -E "^$1=" "$APP_DIR/.env" 2>/dev/null | tail -1 | cut -d= -f2- || true; }
env_set() {  # env_set KEY VALUE — заменить или дописать строку в .env
    local key="$1" value="$2" file="$APP_DIR/.env"
    if grep -qE "^$key=" "$file"; then
        local tmp; tmp="$(mktemp)"
        awk -v k="$key" -v v="$value" 'index($0, k "=") == 1 {print k "=" v; next} {print}' \
            "$file" > "$tmp"
        cat "$tmp" > "$file"; rm -f "$tmp"
    else
        printf '%s=%s\n' "$key" "$value" >> "$file"
    fi
}

# ---------------------------------------------------------------- проверки
[[ $EUID -eq 0 ]] || die "запустите через sudo"
[[ -f /etc/debian_version ]] || die "скрипт рассчитан на Ubuntu/Debian"
[[ -f "$SRC_DIR/pyproject.toml" && -d "$SRC_DIR/src/trading_system" ]] \
    || die "не найден проект в $SRC_DIR"
# shellcheck disable=SC1091
. /etc/os-release

# ---------------------------------------------------------------- пакеты
step "Системные пакеты"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q ca-certificates curl openssl rsync postgresql
PYV=""
for v in 3.12 3.13; do  # 3.12 — версия, на которой прогнаны тесты
    if apt-cache show "python$v-venv" >/dev/null 2>&1; then PYV="$v"; break; fi
done
if [[ -z "$PYV" && "${ID:-}" == "ubuntu" ]]; then  # Ubuntu 22.04 и старше
    apt-get install -y -q software-properties-common
    add-apt-repository -y ppa:deadsnakes/ppa
    apt-get update -q
    PYV=3.12
fi
[[ -n "$PYV" ]] || die "нужен Python 3.12+: используйте Ubuntu 24.04 или Debian 13"
apt-get install -y -q "python$PYV" "python$PYV-venv"
PYTHON="$(command -v "python$PYV")"
echo "  Python: $("$PYTHON" -V)"

# ---------------------------------------------------------------- сертификаты
step "Сертификаты Минцифры (Russian Trusted Root/Sub CA)"
CA_TMP="$(mktemp -d)"
fingerprint() { openssl x509 -in "$1" -noout -fingerprint -sha256 | cut -d= -f2; }

# 1. Корень: Госуслуги + совпадение с отпечатком из цепочки T-Bank.
curl -fsS --proto '=https' --tlsv1.2 -m 30 -o "$CA_TMP/root.pem" "$CA_ROOT_URL"
fp="$(fingerprint "$CA_TMP/root.pem")"
[[ "$fp" == "$CA_ROOT_SHA256" ]] \
    || die "корень Минцифры: отпечаток $fp не совпал с ожидаемым $CA_ROOT_SHA256 — установка прервана"
openssl x509 -in "$CA_TMP/root.pem" -noout -checkend 0 >/dev/null \
    || die "корень Минцифры: срок действия истёк"
echo "  Root CA: отпечаток совпал"

# 2. Кандидаты в Sub CA: файл с Госуслуг и промежуточные из цепочек серверов T-Bank.
#    Канал s_client не проверяется, но это не важно: ниже каждый кандидат проверяется
#    подписью корня, подделать которую без ключа Минцифры нельзя.
curl -fsS --proto '=https' --tlsv1.2 -m 30 -o "$CA_TMP/cand_gosuslugi.pem" "$CA_SUB_URL" \
    || echo "  Sub CA с Госуслуг не скачан — используются только цепочки T-Bank"
for host in "${CA_CHAIN_HOSTS[@]}"; do
    openssl s_client -connect "$host:443" -servername "$host" -showcerts </dev/null 2>/dev/null \
        | awk -v p="$CA_TMP/cand_${host}_" '/BEGIN CERT/{n++; f=1} f{print > (p n ".pem")} /END CERT/{f=0}' \
        || true
done

rm -f "$CA_DIR"/russian_trusted_*.crt
install -m 0644 "$CA_TMP/root.pem" "$CA_DIR/russian_trusted_root_ca.crt"
seen=" $CA_ROOT_SHA256 "
subs=0
for cand in "$CA_TMP"/cand_*.pem; do
    [[ -s "$cand" ]] || continue
    fp="$(fingerprint "$cand" 2>/dev/null)" || continue
    [[ -n "$fp" && "$seen" != *" $fp "* ]] || continue
    seen+="$fp "
    # только CA-сертификаты (конечные сертификаты серверов отсеиваются) ...
    openssl x509 -in "$cand" -noout -ext basicConstraints 2>/dev/null | grep -q 'CA:TRUE' || continue
    # ... подписанные проверенным корнем и действующие; системное хранилище не используется
    if openssl verify -no-CApath -no-CAstore -CAfile "$CA_TMP/root.pem" "$cand" >/dev/null 2>&1; then
        short="$(tr -d : <<<"$fp" | cut -c1-12)"
        install -m 0644 "$cand" "$CA_DIR/russian_trusted_sub_ca_$short.crt"
        echo "  Sub CA $short…: подписан корнем, до $(openssl x509 -in "$cand" -noout -enddate | cut -d= -f2)"
        subs=$((subs + 1))
    else
        echo "  пропущен кандидат $(basename "$cand"): не подписан проверенным корнем или истёк"
    fi
done
rm -rf "$CA_TMP"
((subs > 0)) || die "не найдено ни одного Sub CA, подписанного корнем Минцифры"
update-ca-certificates >/dev/null
for host in opensource.tbank.ru sandbox-invest-public-api.tbank.ru invest-public-api.tbank.ru; do
    # Без -f: важен только успешный TLS-handshake, HTTP-код (404 и т.п.) не важен.
    curl -sS -o /dev/null -m 20 --cacert "$CA_BUNDLE" "https://$host/" \
        || die "TLS до $host не проверяется даже с сертификатами Минцифры"
    echo "  TLS $host: OK"
done

# ---------------------------------------------------------------- пользователь и код
step "Пользователь $APP_USER и код в $APP_DIR"
id -u "$APP_USER" >/dev/null 2>&1 \
    || useradd --system --home-dir "$APP_DIR" --shell /usr/sbin/nologin "$APP_USER"
install -d -o "$APP_USER" -g "$APP_USER" -m 0750 "$APP_DIR"
if [[ "$SRC_DIR" != "$APP_DIR" ]]; then
    # .env с машины разработчика не копируется: секреты задаются на сервере.
    rsync -a --delete \
        --exclude '.env' --exclude '.env.*' --exclude '.venv/' --exclude '__pycache__/' \
        --exclude '.pytest_cache/' --exclude '.mypy_cache/' --exclude '.ruff_cache/' \
        "$SRC_DIR/" "$APP_DIR/"
fi
chown -R "$APP_USER:$APP_USER" "$APP_DIR"
cd "$APP_DIR"  # дальше команды идут от $APP_USER: каталог запуска должен быть ему доступен

# ---------------------------------------------------------------- Python-окружение
step "Python-окружение и SDK T-Invest"
[[ -x "$APP_DIR/.venv/bin/python" ]] || as_app "$PYTHON" -m venv "$APP_DIR/.venv"
PIP=(env PIP_CERT="$CA_BUNDLE" PIP_DISABLE_PIP_VERSION_CHECK=1 "$APP_DIR/.venv/bin/pip" -q)
as_app "${PIP[@]}" install --upgrade pip
# SDK — только из реестра T-Bank: одноимённый пакет на PyPI в карантине.
as_app "${PIP[@]}" install "$SDK_SPEC" --index-url "$SDK_INDEX"
# Остальное — с PyPI; SDK уже установлен и повторно не скачивается.
as_app "${PIP[@]}" install -e "$APP_DIR" alembic
as_app "$APP_DIR/.venv/bin/python" -c "import t_tech.invest, trading_system" \
    || die "SDK или пакет trading_system не импортируются"

# ---------------------------------------------------------------- PostgreSQL
step "PostgreSQL: роль $DB_USER, база $DB_NAME (UTF8)"
systemctl enable --now postgresql >/dev/null
if [[ ! -f "$APP_DIR/.env" ]]; then
    install -o "$APP_USER" -g "$APP_USER" -m 0600 /dev/null "$APP_DIR/.env"
fi
DB_PASSWORD="$(env_get DB_PASSWORD)"
if [[ "$(psql_pg -c "SELECT 1 FROM pg_roles WHERE rolname='$DB_USER'")" != "1" ]]; then
    DB_PASSWORD="$(openssl rand -hex 24)"
    psql_pg -c "CREATE ROLE $DB_USER LOGIN PASSWORD '$DB_PASSWORD'"
elif [[ -z "$DB_PASSWORD" || "$DB_PASSWORD" == "change_me" ]]; then
    DB_PASSWORD="$(openssl rand -hex 24)"
    psql_pg -c "ALTER ROLE $DB_USER PASSWORD '$DB_PASSWORD'"
fi
if [[ "$(psql_pg -c "SELECT 1 FROM pg_database WHERE datname='$DB_NAME'")" != "1" ]]; then
    psql_pg -c "CREATE DATABASE $DB_NAME OWNER $DB_USER ENCODING 'UTF8'
                LC_COLLATE 'C.UTF-8' LC_CTYPE 'C.UTF-8' TEMPLATE template0"
fi
ENCODING="$(psql_pg -c "SELECT pg_encoding_to_char(encoding) FROM pg_database WHERE datname='$DB_NAME'")"
[[ "$ENCODING" == "UTF8" ]] || die "база $DB_NAME в кодировке $ENCODING, нужна UTF8"

# ---------------------------------------------------------------- .env
step "Файл $APP_DIR/.env"
for key in TINKOFF_SANDBOX_TOKEN TINKOFF_SANDBOX_ACCOUNT_ID TINKOFF_PROD_TOKEN \
           TINKOFF_PROD_ACCOUNT_ID; do
    grep -qE "^$key=" "$APP_DIR/.env" || printf '%s=\n' "$key" >> "$APP_DIR/.env"
done
# Убрать устаревшую настройку прошлых версий скрипта: SDK передаёт gRPC корень Минцифры сам.
sed -i '/^GRPC_DEFAULT_SSL_ROOTS_FILE_PATH=/d' "$APP_DIR/.env"
env_set DB_HOST 127.0.0.1
env_set DB_PORT 5432
env_set DB_NAME "$DB_NAME"
env_set DB_USER "$DB_USER"
env_set DB_PASSWORD "$DB_PASSWORD"
if [[ -z "$(env_get TINKOFF_SANDBOX_TOKEN)" && -t 0 ]]; then
    read -r -s -p "Вставьте sandbox-токен T-Invest (ввод скрыт, Enter — пропустить): " TOKEN
    echo
    [[ -z "$TOKEN" ]] || env_set TINKOFF_SANDBOX_TOKEN "$TOKEN"
    unset TOKEN
fi
chown "$APP_USER:$APP_USER" "$APP_DIR/.env"
chmod 0600 "$APP_DIR/.env"

# ---------------------------------------------------------------- резервная копия
# Перед миграциями существующая база сохраняется: некоторые миграции удаляют производные данные.
if [[ "$(psql_pg -d "$DB_NAME" -c "SELECT to_regclass('public.alembic_version') IS NOT NULL")" == "t" ]]; then
    HEAD="$(cd "$APP_DIR" && as_app "$APP_DIR/.venv/bin/alembic" heads | awk 'NR==1{print $1}')"
    CURRENT="$(psql_pg -d "$DB_NAME" -c 'SELECT version_num FROM alembic_version')"
    if [[ -n "$CURRENT" && "$CURRENT" != "$HEAD" ]]; then
        step "Резервная копия БД перед миграцией $CURRENT -> $HEAD"
        # на время смены схемы сервис не должен писать в БД
        if systemctl is-active --quiet "$SERVICE"; then
            systemctl stop "$SERVICE"
            RESTART=1
        fi
        install -d -m 0700 "$BACKUP_DIR"
        BACKUP="$BACKUP_DIR/${DB_NAME}_$(date +%Y%m%d_%H%M%S)_$CURRENT.dump"
        (umask 077; runuser -u postgres -- pg_dump -Fc "$DB_NAME" > "$BACKUP")
        [[ -s "$BACKUP" ]] || die "резервная копия пуста: $BACKUP"
        echo "  $BACKUP ($(du -h "$BACKUP" | cut -f1)); восстановление: pg_restore -d <новая_база> <файл>"
    fi
fi

# ---------------------------------------------------------------- миграции
step "Миграции БД (alembic upgrade head)"
(cd "$APP_DIR" && as_app "$APP_DIR/.venv/bin/alembic" upgrade head)

# ---------------------------------------------------------------- systemd
step "systemd-сервис $SERVICE"
sed -e "s|@APP_DIR@|$APP_DIR|g" -e "s|@APP_USER@|$APP_USER|g" \
    "$APP_DIR/deploy/$SERVICE.service" > "/etc/systemd/system/$SERVICE.service"
systemctl daemon-reload
systemctl enable "$SERVICE" >/dev/null
chmod 0755 "$APP_DIR/moexctl"
ln -sfn "$APP_DIR/moexctl" /usr/local/bin/moexctl  # статистика и логи: moexctl --help
if ((RESTART)) || systemctl is-active --quiet "$SERVICE"; then
    systemctl restart "$SERVICE"
    echo "  сервис перезапущен с новым кодом"
fi

# ---------------------------------------------------------------- итог
step "Готово"
missing=()
[[ -n "$(env_get TINKOFF_SANDBOX_TOKEN)" ]] || missing+=("TINKOFF_SANDBOX_TOKEN")
[[ -n "$(env_get TINKOFF_SANDBOX_ACCOUNT_ID)" ]] || missing+=("TINKOFF_SANDBOX_ACCOUNT_ID")
if ((${#missing[@]})); then
    echo "Не заполнено в $APP_DIR/.env: ${missing[*]}"
fi
cat <<EOF
Дальше:
  moexctl check --broker          # проверки, в т. ч. лотность
  moexctl history load            # свечи основной сессии (около 10 минут; это делает и конвейер)
  moexctl backtest --profile default --profile atr --profile conservative
  moexctl profile                 # стоп/тейк, пороги сигналов, риск
  moexctl logs -f                 # логи; все команды: moexctl --help
EOF
if [[ -z "$(env_get TINKOFF_SANDBOX_ACCOUNT_ID)" ]]; then
    echo "Счёт песочницы: sudo -u $APP_USER $APP_DIR/.venv/bin/python $APP_DIR/scripts/sandbox_setup.py open --amount 1000000"
    echo "Затем: sudo systemctl start $SERVICE"
fi
