#!/usr/bin/env bash
# Встановлення Радіоскладу всередині контейнера Debian 12/13.
# Зазвичай його запускає ct/radiosklad.sh, але можна і вручну в наявному контейнері:
#   bash -c "$(curl -fsSL https://raw.githubusercontent.com/rostyslav-p-lviv/home_box/main/install/radiosklad-install.sh)"
# Повторний запуск оновлює код і не чіпає дані.
#
# Source: https://github.com/rostyslav-p-lviv/home_box

set -Eeuo pipefail

REPO="${RADIOSKLAD_REPO:-rostyslav-p-lviv/home_box}"
BRANCH="${RADIOSKLAD_BRANCH:-main}"
PORT="${RADIOSKLAD_PORT:-8080}"
PASSWORDLESS="${PASSWORDLESS:-0}"
# Для встановлення без інтернету: шлях до tar.gz з репозиторієм
TARBALL="${RADIOSKLAD_TARBALL:-}"
APP_DIR=/opt/radiosklad
DATA_DIR=/var/lib/radiosklad
ENV_FILE=/etc/radiosklad.env

GN=$'\033[1;92m'; RD=$'\033[01;31m'; YW=$'\033[33m'; CL=$'\033[m'
CM="${GN}✔️ ${CL}"; CROSS="${RD}✖️ ${CL}"; TAB="  "
LOG="/root/radiosklad-install.log"
msg_info() { echo -ne "${TAB}${YW}⏳ $1…${CL}"; }
msg_ok() { echo -e "\r\033[K${TAB}${CM}${GN}$1${CL}"; }
msg_error() { echo -e "\r\033[K${TAB}${CROSS}${RD}$1${CL}"; }
STD() { "$@" >>"$LOG" 2>&1; }
trap 'msg_error "Помилка в рядку $LINENO. Деталі: $LOG"; exit 1' ERR

[[ "$(id -u)" -eq 0 ]] || { msg_error "Запустіть від root"; exit 1; }
export DEBIAN_FRONTEND=noninteractive

msg_info "Налаштовую контейнер"
if [[ ! -f /etc/localtime ]] || [[ "$(readlink -f /etc/localtime)" == */UTC ]]; then
  STD ln -sf /usr/share/zoneinfo/Europe/Kyiv /etc/localtime || true
fi
for _ in $(seq 1 10); do getent hosts deb.debian.org >/dev/null 2>&1 && break; sleep 3; done
getent hosts deb.debian.org >/dev/null 2>&1 || { msg_error "Немає мережі або DNS у контейнері"; exit 1; }
msg_ok "Мережа працює"

msg_info "Оновлюю систему"
STD apt-get update
STD apt-get -y -o Dpkg::Options::="--force-confold" dist-upgrade
msg_ok "Систему оновлено"

msg_info "Встановлюю залежності"
STD apt-get install -y \
  curl \
  ca-certificates \
  python3 \
  python3-flask \
  python3-waitress \
  python3-pil
msg_ok "Залежності встановлено"

msg_info "Завантажую Радіосклад з ${REPO}@${BRANCH}"
TMP="$(mktemp -d)"
if [[ -n "$TARBALL" ]]; then
  tar -xzf "$TARBALL" -C "$TMP" --strip-components=1
else
  curl -fsSL "https://codeload.github.com/${REPO}/tar.gz/refs/heads/${BRANCH}" | tar -xz -C "$TMP" --strip-components=1
fi
[[ -f "$TMP/radiosklad/app.py" ]] || { msg_error "У репозиторії немає radiosklad/app.py"; exit 1; }
id radiosklad >/dev/null 2>&1 || STD useradd --system --home "$DATA_DIR" --shell /usr/sbin/nologin radiosklad
install -d -o radiosklad -g radiosklad -m 750 "$DATA_DIR"
install -d -m 755 "$APP_DIR"
rm -rf "$APP_DIR/templates" "$APP_DIR/static"
cp -r "$TMP/radiosklad/." "$APP_DIR/"
chown -R root:root "$APP_DIR"
rm -rf "$TMP"
VERSION="$(sed -n 's/^APP_VERSION = "\(.*\)"/\1/p' "$APP_DIR/app.py")"
msg_ok "Радіосклад ${VERSION} у ${APP_DIR}"

msg_info "Налаштовую службу"
if [[ ! -f "$ENV_FILE" ]]; then
  cat >"$ENV_FILE" <<EOF
# Налаштування Радіоскладу. Після змін: systemctl restart radiosklad
RADIOSKLAD_DATA=${DATA_DIR}
RADIOSKLAD_HOST=0.0.0.0
RADIOSKLAD_PORT=${PORT}
# Максимальний розмір одного завантаження (МБ): великі даташити або бекап
RADIOSKLAD_MAX_UPLOAD_MB=500
# Початковий пароль входу; діє, лише поки пароль не створено у вебінтерфейсі
RADIOSKLAD_PASSWORD=
EOF
  chmod 640 "$ENV_FILE"
  chgrp radiosklad "$ENV_FILE"
fi

cat >/etc/systemd/system/radiosklad.service <<EOF
[Unit]
Description=Radiosklad - облік радіодеталей
After=network.target

[Service]
User=radiosklad
Group=radiosklad
EnvironmentFile=${ENV_FILE}
WorkingDirectory=${APP_DIR}
ExecStart=/usr/bin/python3 ${APP_DIR}/app.py serve
Restart=on-failure
NoNewPrivileges=true

[Install]
WantedBy=multi-user.target
EOF

cat >/etc/systemd/system/radiosklad-backup.service <<EOF
[Unit]
Description=Radiosklad daily backup

[Service]
Type=oneshot
User=radiosklad
EnvironmentFile=${ENV_FILE}
ExecStart=/usr/bin/python3 ${APP_DIR}/app.py backup ${DATA_DIR}/backups 14
EOF

cat >/etc/systemd/system/radiosklad-backup.timer <<'EOF'
[Unit]
Description=Radiosklad daily backup

[Timer]
OnCalendar=*-*-* 03:30
Persistent=true

[Install]
WantedBy=timers.target
EOF

cat >/usr/local/bin/radiosklad <<'WRAP'
#!/bin/sh
# Команди Радіоскладу від імені служби: radiosklad set-password | backup DIR [N] | restore ZIP
set -a; . /etc/radiosklad.env; set +a
exec runuser -u radiosklad -- /usr/bin/python3 /opt/radiosklad/app.py "$@"
WRAP
chmod +x /usr/local/bin/radiosklad

# Команда "update" в консолі контейнера, як у Proxmox VE Helper-Scripts
cat >/usr/bin/update <<EOF
#!/usr/bin/env bash
bash -c "\$(curl -fsSL https://raw.githubusercontent.com/${REPO}/${BRANCH}/ct/radiosklad.sh)"
EOF
chmod +x /usr/bin/update

STD systemctl daemon-reload
STD systemctl enable --now radiosklad-backup.timer
STD systemctl enable radiosklad
STD systemctl restart radiosklad
msg_ok "Служба radiosklad запущена, щоденний бекап о 03:30"

msg_info "Завершую налаштування"
IP="$(hostname -I | grep -oE '([0-9]{1,3}\.){3}[0-9]{1,3}' | head -1)" || true
cat >/etc/motd <<EOF

  📦 Радіосклад ${VERSION}
  🌐 http://${IP}:${PORT}
  ⚙️  Налаштування: ${ENV_FILE}   Дані: ${DATA_DIR}
  🔄 Оновлення: update

EOF
if [[ "$PASSWORDLESS" == "1" ]]; then
  # Як у Helper-Scripts: без пароля root консоль Proxmox входить автоматично
  mkdir -p /etc/systemd/system/container-getty@1.service.d
  cat >/etc/systemd/system/container-getty@1.service.d/override.conf <<'EOF'
[Service]
ExecStart=
ExecStart=-/sbin/agetty --autologin root --noclear --keep-baud tty%I 115200,38400,9600 $TERM
EOF
  STD systemctl daemon-reload
  STD systemctl restart container-getty@1.service || true
fi
STD apt-get -y autoremove
STD apt-get -y autoclean
msg_ok "Готово"

sleep 2
if systemctl is-active --quiet radiosklad; then
  msg_ok "Радіосклад працює: http://${IP}:${PORT}"
else
  msg_error "Служба не запустилась: journalctl -u radiosklad -n 50"
  exit 1
fi
