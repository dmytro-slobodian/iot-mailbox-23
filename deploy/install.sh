#!/usr/bin/env bash
# Виконується на віртуальній машині (Ubuntu): sudo bash deploy/install.sh <dns-ім'я> <файл .env>
# Повторний запуск оновлює код і не чіпає базу даних.
set -euo pipefail

DOMAIN="${1:?вкажіть DNS-адресу машини}"
ENV_SRC="${2:?вкажіть шлях до файлу .env}"
SRC="$(cd "$(dirname "$0")/.." && pwd)"

apt-get update -q
apt-get install -y -q python3-venv caddy

id mailbox >/dev/null 2>&1 || useradd --system --home /var/lib/mailbox --shell /usr/sbin/nologin mailbox
install -d -o mailbox -g mailbox -m 750 /var/lib/mailbox
install -d /opt/mailbox
install -d -m 700 /etc/mailbox

rm -rf /opt/mailbox/server
cp -r "$SRC/server" /opt/mailbox/server
grep -E '^(paho-mqtt|fastapi|uvicorn|pydantic)==' "$SRC/requirements.txt" > /opt/mailbox/requirements.txt
[ -d /opt/mailbox/venv ] || python3 -m venv /opt/mailbox/venv
/opt/mailbox/venv/bin/pip install -q -r /opt/mailbox/requirements.txt

# .env із Windows: прибрати BOM і CR; шлях до бази на сервері свій
( umask 077
  sed -e '1s/^\xEF\xBB\xBF//' -e 's/\r$//' -e '/^DB_PATH=/d' "$ENV_SRC" > /etc/mailbox/mailbox.env
  echo 'DB_PATH=/var/lib/mailbox/mailbox.db' >> /etc/mailbox/mailbox.env )
rm -f "$ENV_SRC"

cp "$SRC"/deploy/mailbox-processor.service "$SRC"/deploy/mailbox-api.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable -q mailbox-processor mailbox-api
systemctl restart mailbox-processor mailbox-api

# Панель і API назовні лише через HTTPS із паролем (сертифікат Caddy отримує сам)
if ! grep -qs "^$DOMAIN " /etc/caddy/Caddyfile; then
  # пароль читаємо самі: підказки caddy потрапили б у HASH, а пароль не має бути в аргументах процесу
  while :; do
    read -rsp "Придумайте пароль панелі (логін student, від 8 символів): " PASS; echo
    read -rsp "Повторіть пароль: " PASS2; echo
    [ "$PASS" = "$PASS2" ] && [ "${#PASS}" -ge 8 ] && break
    echo "Паролі не збігаються або закороткі, спробуйте ще раз."
  done
  HASH="$(printf '%s\n' "$PASS" | caddy hash-password)"
  unset PASS PASS2
  printf '%s {\n\tbasicauth {\n\t\tstudent %s\n\t}\n\treverse_proxy 127.0.0.1:8000\n}\n' "$DOMAIN" "$HASH" > /etc/caddy/Caddyfile
fi
systemctl reload-or-restart caddy

sleep 3
systemctl --no-pager --lines=0 status mailbox-processor mailbox-api caddy | grep -E '●|Active:' || true
journalctl -u mailbox-processor -n 5 --no-pager
curl -fsS --retry 10 --retry-delay 2 --retry-connrefused http://127.0.0.1:8000/api/health && echo
echo "Панель: https://$DOMAIN/"
