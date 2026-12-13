#!/usr/bin/env bash
# Радіосклад: облік радіодеталей, плат Arduino і модулів.
# Скрипт у стилі Proxmox VE Helper-Scripts (community-scripts.org), але самодостатній.
#
# На хості Proxmox VE (створює LXC і встановлює програму):
#   bash -c "$(curl -fsSL https://raw.githubusercontent.com/rostyslav-p-lviv/home_box/main/ct/radiosklad.sh)"
# Усередині вже створеного контейнера (оновлення програми):
#   update
#
# Source: https://github.com/rostyslav-p-lviv/home_box

APP="Radiosklad"
NSAPP="radiosklad"
REPO="${RADIOSKLAD_REPO:-rostyslav-p-lviv/home_box}"
BRANCH="${RADIOSKLAD_BRANCH:-main}"
RAW_URL="https://raw.githubusercontent.com/${REPO}/${BRANCH}"

var_tags="${var_tags:-inventory;electronics}"
var_cpu="${var_cpu:-1}"
var_ram="${var_ram:-512}"
var_disk="${var_disk:-8}"
var_os="${var_os:-debian}"
var_version="${var_version:-13}"
var_unprivileged="${var_unprivileged:-1}"
var_port="${var_port:-8080}"

set -Eeuo pipefail

# ------------------------------------------------------------------ вигляд
YW=$'\033[33m'; GN=$'\033[1;92m'; RD=$'\033[01;31m'; BL=$'\033[36m'; BGN=$'\033[4;92m'
DGN=$'\033[32m'; CL=$'\033[m'; BOLD=$'\033[1m'
CM="${GN}✔️ ${CL}"; CROSS="${RD}✖️ ${CL}"; INFO="💡"; GATEWAY="🌐"
TAB="  "
SPINNER_PID=""

header_info() {
  clear 2>/dev/null || true
  cat <<'EOF'
    ____            ___            __   __          __
   / __ \____ _____/ (_)___  _____/ /__/ /___ _____/ /
  / /_/ / __ `/ __  / / __ \/ ___/ //_/ / __ `/ __  /
 / _, _/ /_/ / /_/ / / /_/ (__  ) ,< / / /_/ / /_/ /
/_/ |_|\__,_/\__,_/_/\____/____/_/|_/_/\__,_/\__,_/

         облік радіодеталей · Proxmox VE LXC
EOF
  echo
}

spinner() {
  local frames='⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏' i=0
  while true; do
    printf "\r${TAB}${YW}%s${CL} %s" "${frames:i++%${#frames}:1}" "$1"
    sleep 0.1
  done
}
stop_spinner() {
  if [[ -n "$SPINNER_PID" ]]; then kill "$SPINNER_PID" 2>/dev/null || true; wait "$SPINNER_PID" 2>/dev/null || true; fi
  SPINNER_PID=""
  printf "\r\033[K"
}
msg_info() { stop_spinner; if [[ -t 1 ]]; then spinner "$1" & SPINNER_PID=$!; else echo "${TAB}… $1"; fi; }
msg_ok() { stop_spinner; echo -e "${TAB}${CM}${GN}$1${CL}"; }
msg_error() { stop_spinner; echo -e "${TAB}${CROSS}${RD}$1${CL}" >&2; }
cancel() { stop_spinner; echo -e "\n${TAB}${YW}Скасовано користувачем${CL}"; exit 0; }

LOG="/tmp/${NSAPP}-$(date +%Y%m%d-%H%M%S).log"
STD() { "$@" >>"$LOG" 2>&1; }

SERVICE_STOPPED=0
on_error() {
  local code=$? line=$1
  stop_spinner
  msg_error "Помилка (код $code) у рядку $line. Деталі в $LOG"
  if [[ "$SERVICE_STOPPED" == "1" ]]; then
    systemctl start radiosklad >/dev/null 2>&1 && msg_ok "Службу знову запущено (стара версія)"
  fi
  exit "$code"
}
trap 'on_error $LINENO' ERR
trap 'stop_spinner' EXIT
trap 'stop_spinner; echo; msg_error "Перервано"; exit 130' INT

# ------------------------------------------------------------------ оновлення в контейнері
update_script() {
  header_info
  if [[ ! -d /opt/radiosklad ]]; then
    msg_error "Радіосклад не встановлено в цьому контейнері"
    exit 1
  fi
  local current latest
  current="$(sed -n 's/^APP_VERSION = "\(.*\)"/\1/p' /opt/radiosklad/app.py)"
  latest="$(curl -fsSL "${RAW_URL}/radiosklad/app.py" 2>/dev/null | sed -n 's/^APP_VERSION = "\(.*\)"/\1/p')" || true
  if [[ -z "$latest" ]]; then
    msg_error "Не вдалося дізнатися останню версію з ${REPO}"
    exit 1
  fi
  if [[ "$current" == "$latest" && "${FORCE:-0}" != "1" ]]; then
    msg_ok "Уже встановлено останню версію ${current} (примусово: FORCE=1 update)"
    exit 0
  fi

  # Шлях до даних і решта налаштувань служби
  set -a
  # shellcheck disable=SC1091
  . /etc/radiosklad.env
  set +a

  msg_info "Зупиняю службу"
  systemctl stop radiosklad
  SERVICE_STOPPED=1
  msg_ok "Службу зупинено"

  msg_info "Роблю бекап даних"
  STD runuser -u radiosklad -- /usr/bin/python3 /opt/radiosklad/app.py backup "${RADIOSKLAD_DATA:-/var/lib/radiosklad}/backups" 14
  msg_ok "Бекап у /var/lib/radiosklad/backups"

  msg_info "Оновлюю ${current:-?} → ${latest}"
  local tmp
  tmp="$(mktemp -d)"
  curl -fsSL "https://codeload.github.com/${REPO}/tar.gz/refs/heads/${BRANCH}" | tar -xz -C "$tmp" --strip-components=1
  rm -rf /opt/radiosklad/templates /opt/radiosklad/static
  cp -r "$tmp/radiosklad/." /opt/radiosklad/
  rm -rf "$tmp"
cat >/usr/local/bin/radiosklad <<'WRAP'
#!/bin/sh
# Команди Радіоскладу від імені служби: radiosklad set-password | backup DIR [N] | restore ZIP
set -a; . /etc/radiosklad.env; set +a
exec runuser -u radiosklad -- /usr/bin/python3 /opt/radiosklad/app.py "$@"
WRAP
chmod +x /usr/local/bin/radiosklad
  STD apt-get install -y python3 python3-flask python3-waitress python3-pil
  msg_ok "Оновлено до ${latest}"

  msg_info "Запускаю службу"
  systemctl start radiosklad
  msg_ok "Службу запущено"
  msg_ok "Готово!"
  exit 0
}

# ------------------------------------------------------------------ створення на хості
check_host() {
  if [[ "$(id -u)" -ne 0 ]]; then msg_error "Запустіть від root"; exit 1; fi
  if ! command -v pveversion >/dev/null; then msg_error "Це не хост Proxmox VE"; exit 1; fi
  local ver
  ver="$(pveversion | grep -oP 'pve-manager/\K[0-9]+' || echo 0)"
  if (( ver < 8 )); then msg_error "Потрібен Proxmox VE 8 або новіший"; exit 1; fi
  command -v whiptail >/dev/null || { msg_error "Не знайдено whiptail"; exit 1; }
}

pick_storage() {  # $1 = content type (rootdir | vztmpl), $2 = заголовок
  local content=$1 title=$2 menu=() name type free
  while read -r name type _ _ _ free _; do
    menu+=("$name" "${type}, вільно $((free / 1024 / 1024)) ГБ")
  done < <(pvesm status -content "$content" | awk 'NR>1 && $3=="active"')
  if (( ${#menu[@]} == 0 )); then msg_error "Немає сховища для '$content'"; exit 1; fi
  if (( ${#menu[@]} == 2 )); then echo "${menu[0]}"; return; fi
  whiptail --backtitle "$APP" --title "$title" --menu "Оберіть сховище:" 16 60 6 "${menu[@]}" 3>&1 1>&2 2>&3
}

default_settings() {
  CT_ID="$(pvesh get /cluster/nextid)"
  CT_HOSTNAME="$NSAPP"
  DISK_SIZE="$var_disk"; CORE_COUNT="$var_cpu"; RAM_SIZE="$var_ram"
  BRIDGE="vmbr0"; NET="dhcp"; GATE=""; PW=""; OS_VERSION="$var_version"
}

advanced_settings() {
  local bt="Radiosklad: розширені налаштування"
  ask() { whiptail --backtitle "$bt" --title "$1" --inputbox "$2" 9 60 "$3" 3>&1 1>&2 2>&3; }
  CT_ID="$(ask "ID контейнера" "Числовий ID:" "$(pvesh get /cluster/nextid)")" || cancel
  CT_HOSTNAME="$(ask "Ім'я хоста" "Hostname:" "$NSAPP")" || cancel
  OS_VERSION="$(whiptail --backtitle "$bt" --title "Debian" --radiolist "Версія Debian:" 10 50 2 \
    13 "Trixie" "$([[ $var_version == 13 ]] && echo ON || echo OFF)" \
    12 "Bookworm" "$([[ $var_version == 12 ]] && echo ON || echo OFF)" 3>&1 1>&2 2>&3)" || cancel
  DISK_SIZE="$(ask "Диск" "Розмір диска, ГБ (фото й даташити лежать тут):" "$var_disk")" || cancel
  CORE_COUNT="$(ask "CPU" "Кількість ядер:" "$var_cpu")" || cancel
  RAM_SIZE="$(ask "RAM" "Пам'ять, МБ:" "$var_ram")" || cancel
  BRIDGE="$(ask "Мережа" "Мережевий міст:" "vmbr0")" || cancel
  NET="$(ask "IP-адреса" "dhcp або статична адреса з маскою, напр. 192.168.1.50/24:" "dhcp")" || cancel
  GATE=""
  if [[ "$NET" != "dhcp" ]]; then GATE="$(ask "Шлюз" "IP шлюзу:" "")" || cancel; fi
  PW="$(whiptail --backtitle "$bt" --title "Пароль root" --passwordbox \
    "Пароль root для контейнера (порожньо = вхід з консолі Proxmox без пароля):" 9 60 3>&1 1>&2 2>&3)" || cancel
  [[ "$CT_ID" =~ ^[0-9]+$ && "$DISK_SIZE" =~ ^[0-9]+$ && "$CORE_COUNT" =~ ^[0-9]+$ && "$RAM_SIZE" =~ ^[0-9]+$ ]] \
    || { msg_error "ID, диск, CPU і RAM мають бути числами"; exit 1; }
  if pct status "$CT_ID" >/dev/null 2>&1 || qm status "$CT_ID" >/dev/null 2>&1; then
    msg_error "ID $CT_ID уже зайнятий"; exit 1
  fi
}

show_settings() {
  echo -e "${TAB}🆔 ID контейнера:   ${BGN}${CT_ID}${CL}"
  echo -e "${TAB}🏠 Hostname:        ${BGN}${CT_HOSTNAME}${CL}"
  echo -e "${TAB}🖥️  ОС:              ${BGN}Debian ${OS_VERSION}${CL}"
  echo -e "${TAB}💾 Диск:            ${BGN}${DISK_SIZE} ГБ${CL}"
  echo -e "${TAB}🧠 CPU / RAM:       ${BGN}${CORE_COUNT} ядро / ${RAM_SIZE} МБ${CL}"
  echo -e "${TAB}🌉 Мережа:          ${BGN}${BRIDGE}, ${NET}${GATE:+, шлюз $GATE}${CL}"
  echo
}

build_container() {
  local template_storage container_storage template
  container_storage="$(pick_storage rootdir "Сховище для контейнера")" || cancel
  template_storage="$(pick_storage vztmpl "Сховище для шаблонів")" || cancel
  msg_ok "Сховище: ${BL}${container_storage}${CL}${GN}, шаблони: ${BL}${template_storage}"

  msg_info "Оновлюю список шаблонів"
  STD pveam update || true
  # Шаблони є для amd64 і arm64 з однаковою назвою: беремо лише архітектуру цього хоста.
  local arch
  arch="$(dpkg --print-architecture)"
  template="$(pveam available --section system | awk '{print $2}' \
    | grep -E "^debian-${OS_VERSION}-standard_.*_${arch}\.tar\." | sort -V | tail -1)" || true
  if [[ -z "$template" ]]; then
    msg_error "Шаблон Debian ${OS_VERSION} для ${arch} не знайдено"; exit 1
  fi
  msg_ok "Шаблон ${BL}${template}"
  if ! pveam list "$template_storage" | grep -q "$template"; then
    msg_info "Завантажую шаблон"
    STD pveam download "$template_storage" "$template"
    msg_ok "Шаблон завантажено"
  fi

  local net="name=eth0,bridge=${BRIDGE},ip=${NET}"
  [[ -n "$GATE" ]] && net+=",gw=${GATE}"
  local args=(
    --hostname "$CT_HOSTNAME" --tags "${var_tags}" --ostype debian
    --cores "$CORE_COUNT" --memory "$RAM_SIZE" --swap 512
    --rootfs "${container_storage}:${DISK_SIZE}" --net0 "$net" --arch "$arch"
    --unprivileged "$var_unprivileged" --features nesting=1 --onboot 1
  )
  [[ -n "$PW" ]] && args+=(--password "$PW")

  msg_info "Створюю LXC-контейнер"
  STD pct create "$CT_ID" "${template_storage}:vztmpl/${template}" "${args[@]}"
  msg_ok "Контейнер ${BL}${CT_ID}${CL}${GN} створено"

  msg_info "Запускаю контейнер"
  if ! STD pct start "$CT_ID"; then
    msg_error "Контейнер ${CT_ID} не запустився. Причина: pct start ${CT_ID} --debug"
    msg_error "Видалити невдалий контейнер: pct destroy ${CT_ID}"
    exit 1
  fi
  local i
  for i in $(seq 1 30); do
    IP="$(pct exec "$CT_ID" -- hostname -I 2>/dev/null | grep -oE '([0-9]{1,3}\.){3}[0-9]{1,3}' | head -1)" || true
    [[ -n "$IP" ]] && break
    sleep 2
  done
  [[ -n "${IP:-}" ]] || { msg_error "Контейнер не отримав IP-адресу"; exit 1; }
  msg_ok "Контейнер запущено, IP ${BL}${IP}"

  msg_info "Завантажую скрипт встановлення"
  local inst
  inst="$(mktemp)"
  curl -fsSL "${RAW_URL}/install/${NSAPP}-install.sh" -o "$inst"
  pct push "$CT_ID" "$inst" /root/${NSAPP}-install.sh --perms 755
  rm -f "$inst"
  msg_ok "Скрипт передано в контейнер"
  stop_spinner

  # Скрипт встановлення сам показує прогрес.
  pct exec "$CT_ID" -- env RADIOSKLAD_REPO="$REPO" RADIOSKLAD_BRANCH="$BRANCH" \
    RADIOSKLAD_PORT="$var_port" PASSWORDLESS="$([[ -z "$PW" ]] && echo 1 || echo 0)" \
    bash /root/${NSAPP}-install.sh
}

description() {
  pct set "$CT_ID" --description "<div align='center'>
<h2>📦 Радіосклад</h2>
<p>Облік радіодеталей, плат Arduino і модулів</p>
<p><a href='http://${IP}:${var_port}'>http://${IP}:${var_port}</a></p>
<p><a href='https://github.com/${REPO}'>GitHub</a> · оновлення: команда <code>update</code> у консолі</p>
</div>" >/dev/null
}

start() {
  if command -v pveversion >/dev/null 2>&1; then
    header_info
    check_host
    if ! whiptail --backtitle "$APP" --title "Radiosklad LXC" --yesno \
      "Створити новий LXC-контейнер з Радіоскладом?" 9 58; then
      cancel
    fi
    if whiptail --backtitle "$APP" --title "Налаштування" --yes-button "Типові" --no-button "Розширені" \
      --yesno "Типові: Debian ${var_version}, ${var_cpu} CPU, ${var_ram} МБ RAM, ${var_disk} ГБ диск, DHCP на vmbr0.\n\nВикористати типові налаштування?" 11 64; then
      default_settings
    else
      advanced_settings
    fi
    header_info
    show_settings
    build_container
    description
    msg_ok "Встановлення завершено!\n"
    echo -e "${TAB}${INFO}${YW} Радіосклад доступний за адресою:${CL}"
    echo -e "${TAB}${GATEWAY}${BGN}http://${IP}:${var_port}${CL}"
    echo -e "${TAB}${DGN}Оновлення: у консолі контейнера виконайте ${BOLD}update${CL}"
    echo
  elif [[ -d /opt/radiosklad ]]; then
    update_script
  else
    msg_error "Запустіть цей скрипт на хості Proxmox VE (або в контейнері Радіоскладу для оновлення)"
    exit 1
  fi
}

start
