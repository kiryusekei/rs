#!/usr/bin/env bash
# Installer otomatis Bot Telegram SMSCode (Ubuntu/Debian)
# Pakai:  bash install.sh
# Aman dijalankan ulang: .env lama dipertahankan, bot.py diperbarui.
# Runner : systemd (otomatis). Jika systemd tidak ada -> pm2.
#          Paksa pilihan:  RUN_MODE=pm2 bash install.sh

set -euo pipefail

BOT_URL="${BOT_URL:-bsi.web.id/rs/bot.py}"
APP_DIR="/opt/smscode-bot"
SERVICE="smscode-bot"
LOG_FILE="$(mktemp /tmp/smscode-install.XXXXXX.log)"
TOTAL_STEPS=6
STEP=0

# ---------- Tampilan ----------
if [ -t 1 ]; then
  R=$'\033[0m'; B=$'\033[1m'; D=$'\033[2m'
  RED=$'\033[1;31m'; GRN=$'\033[1;32m'; YEL=$'\033[1;33m'
  BLU=$'\033[1;34m'; MAG=$'\033[1;35m'; CYN=$'\033[1;36m'; WHT=$'\033[1;37m'
else
  R=""; B=""; D=""; RED=""; GRN=""; YEL=""; BLU=""; MAG=""; CYN=""; WHT=""
fi

banner() {
  clear 2>/dev/null || true
  echo
  echo -e "${CYN}   ____  __  __ ____   ____          _      ${R}"
  echo -e "${CYN}  / ___||  \/  / ___| / ___|___   __| | ___ ${R}"
  echo -e "${BLU}  \___ \| |\/| \___ \| |   / _ \ / _\` |/ _ \\${R}"
  echo -e "${MAG}   ___) | |  | |___) | |__| (_) | (_| |  __/${R}"
  echo -e "${MAG}  |____/|_|  |_|____/ \____\___/ \__,_|\___|${R}"
  echo
  echo -e "  ${WHT}Telegram Bot Installer${R} ${D}•  Ubuntu / Debian${R}"
  echo -e "  ${D}─────────────────────────────────────────────${R}"
  echo
}

ok()   { echo -e "  ${GRN}✔${R} $*"; }
warn() { echo -e "  ${YEL}⚠${R} $*"; }
info() { echo -e "  ${CYN}➜${R} $*"; }
die()  { echo -e "\n  ${RED}✘ $*${R}" >&2; echo -e "  ${D}Log lengkap: $LOG_FILE${R}" >&2; exit 1; }

step() {
  STEP=$((STEP + 1))
  echo
  echo -e "${BLU}┌─[${WHT}${STEP}/${TOTAL_STEPS}${BLU}]${R} ${B}$*${R}"
}

# Jalankan perintah di belakang layar dengan spinner
run() {
  local msg="$1"; shift
  local frames=('⠋' '⠙' '⠹' '⠸' '⠼' '⠴' '⠦' '⠧' '⠇' '⠏')
  local i=0 pid rc=0
  "$@" >>"$LOG_FILE" 2>&1 &
  pid=$!
  tput civis 2>/dev/null || true
  while kill -0 "$pid" 2>/dev/null; do
    printf "\r${BLU}│${R} ${CYN}%s${R} %s" "${frames[i]}" "$msg"
    i=$(( (i + 1) % ${#frames[@]} ))
    sleep 0.1
  done
  wait "$pid" || rc=$?
  tput cnorm 2>/dev/null || true
  printf "\r\033[K"
  if [ "$rc" -eq 0 ]; then
    echo -e "${BLU}│${R} ${GRN}✔${R} $msg"
  else
    echo -e "${BLU}│${R} ${RED}✘${R} $msg"
    echo
    tail -n 15 "$LOG_FILE" | sed 's/^/    /' >&2
    die "Langkah gagal: $msg"
  fi
}

trap 'tput cnorm 2>/dev/null || true' EXIT

banner

[ "$(id -u)" -eq 0 ] || die "Jalankan sebagai root (sudo bash install.sh)"
command -v apt-get >/dev/null || die "Script ini untuk Ubuntu/Debian (apt)"

# ---------- Deteksi runner ----------
has_systemd() { command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; }

case "${RUN_MODE:-auto}" in
  systemd) has_systemd || die "RUN_MODE=systemd, tapi systemd tidak tersedia"; MODE="systemd" ;;
  pm2)     MODE="pm2" ;;
  *)       if has_systemd; then MODE="systemd"; else MODE="pm2"; fi ;;
esac

if [ "$MODE" = "systemd" ]; then
  info "Runner terdeteksi: ${GRN}systemd${R}"
else
  info "Runner terdeteksi: ${YEL}pm2${R} ${D}(systemd tidak tersedia)${R}"
fi

# ---------- 1. Paket sistem ----------
step "Paket sistem"
export DEBIAN_FRONTEND=noninteractive

# apt tahan banting: ulangi update+install, lalu pindah ke mirror archive jika security 404
install_base_pkgs() {
  local attempt
  for attempt in 1 2 3; do
    apt-get update -y || true
    if apt-get install -y --fix-missing python3 python3-venv python3-pip curl ca-certificates; then
      return 0
    fi
    echo "Percobaan $attempt gagal, mencoba mirror cadangan..."
    # Ubuntu 24.04 (deb822) dan format lama
    for f in /etc/apt/sources.list /etc/apt/sources.list.d/*.sources /etc/apt/sources.list.d/*.list; do
      [ -f "$f" ] && sed -i 's#http://security.ubuntu.com/ubuntu#http://archive.ubuntu.com/ubuntu#g' "$f"
    done
    rm -rf /var/lib/apt/lists/*
    sleep 3
  done
  return 1
}
run "Memasang Python & curl (update + install)" install_base_pkgs

# ---------- 2. Unduh bot.py ----------
step "Mengunduh bot"
mkdir -p "$APP_DIR"

fetch() {
  local url="$1" tmp
  tmp="$(mktemp)"
  if curl -fsSL --retry 3 --connect-timeout 15 "$url" -o "$tmp" 2>/dev/null; then
    if [ -s "$tmp" ] && grep -q "telegram" "$tmp"; then
      mv "$tmp" "$APP_DIR/bot.py"; return 0
    fi
  fi
  rm -f "$tmp"; return 1
}

download_bot() {
  case "$BOT_URL" in
    http://*|https://*) fetch "$BOT_URL" ;;
    *) fetch "https://$BOT_URL" || fetch "http://$BOT_URL" ;;
  esac
}
run "Mengunduh bot.py dari $BOT_URL" download_bot
ok "bot.py terunduh ${D}($(wc -l < "$APP_DIR/bot.py") baris)${R}"

# ---------- 3. Virtualenv + dependensi ----------
step "Dependensi Python"
cat > "$APP_DIR/requirements.txt" <<'EOF'
python-telegram-bot[job-queue]>=21.0
httpx>=0.27
python-dotenv>=1.0
EOF
[ -d "$APP_DIR/venv" ] || run "Membuat virtualenv" python3 -m venv "$APP_DIR/venv"
run "Memperbarui pip"          "$APP_DIR/venv/bin/pip" install -q --upgrade pip
run "Memasang library bot"     "$APP_DIR/venv/bin/pip" install -q -r "$APP_DIR/requirements.txt"

# ---------- 4. Konfigurasi .env ----------
step "Konfigurasi"
ENV_FILE="$APP_DIR/.env"

ask() {  # ask "Pertanyaan" VAR [default]
  local q="$1" var="$2" def="${3:-}" val
  while true; do
    if [ -n "$def" ]; then
      read -r -p "$(echo -e "${BLU}│${R} ${MAG}?${R} $q ${D}[$def]${R}: ")" val </dev/tty
      val="${val:-$def}"
    else
      read -r -p "$(echo -e "${BLU}│${R} ${MAG}?${R} $q: ")" val </dev/tty
    fi
    [ -n "$val" ] && break
    echo -e "${BLU}│${R}   ${RED}Tidak boleh kosong.${R}"
  done
  printf -v "$var" '%s' "$val"
}

write_env=1
if [ -f "$ENV_FILE" ]; then
  read -r -p "$(echo -e "${BLU}│${R} ${YEL}!${R} File .env sudah ada. Timpa dengan konfigurasi baru? ${D}[y/N]${R}: ")" yn </dev/tty
  case "$yn" in y|Y) ;; *) write_env=0; ok ".env lama dipertahankan" ;; esac
fi

if [ "$write_env" -eq 1 ]; then
  ask "Token bot Telegram (dari @BotFather)" BOT_TOKEN
  ask "Token API SMSCode (Account Settings)" SMSCODE_TOKEN
  ask "ID Telegram admin (pisah koma, cek @userinfobot)" ADMIN_IDS
  ask "Harga minimum (IDR)" MIN_PRICE 20000
  ask "Harga maksimum (IDR)" MAX_PRICE 23000
  ask "Interval cek (detik)" POLL_INTERVAL 20
  cat > "$ENV_FILE" <<EOF
BOT_TOKEN=$BOT_TOKEN
SMSCODE_TOKEN=$SMSCODE_TOKEN
ADMIN_IDS=$ADMIN_IDS
MIN_PRICE=$MIN_PRICE
MAX_PRICE=$MAX_PRICE
POLL_INTERVAL=$POLL_INTERVAL
COUNTRY_NAME=singapore
SERVICE_NAME=any other
EOF
  chmod 600 "$ENV_FILE"
  ok ".env disimpan"
fi

# ---------- 5. Jalankan bot ----------
step "Menjalankan bot (${MODE})"

setup_systemd() {
  cat > "/etc/systemd/system/$SERVICE.service" <<EOF
[Unit]
Description=SMSCode Telegram Bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=$APP_DIR
ExecStart=$APP_DIR/venv/bin/python $APP_DIR/bot.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
  systemctl enable "$SERVICE"
  systemctl restart "$SERVICE"
}

install_pm2() {
  if ! command -v npm >/dev/null 2>&1; then
    apt-get install -y nodejs npm
  fi
  command -v pm2 >/dev/null 2>&1 || npm install -g pm2
}

setup_pm2() {
  pm2 delete "$SERVICE" >/dev/null 2>&1 || true
  pm2 start "$APP_DIR/bot.py" \
    --name "$SERVICE" \
    --interpreter "$APP_DIR/venv/bin/python" \
    --cwd "$APP_DIR" \
    --restart-delay 5000
  pm2 save
}

PM2_BOOT=0
if [ "$MODE" = "systemd" ]; then
  run "Membuat & menjalankan service systemd" setup_systemd
else
  run "Memasang Node.js & pm2"  install_pm2
  run "Menjalankan bot via pm2" setup_pm2
  # Autostart saat reboot (best effort, tidak fatal jika init system tidak didukung)
  if pm2 startup >>"$LOG_FILE" 2>&1 && pm2 save >>"$LOG_FILE" 2>&1; then
    PM2_BOOT=1; ok "pm2 autostart saat reboot aktif"
  else
    warn "pm2 autostart tidak bisa diaktifkan di sistem ini ${D}(bot tetap jalan, tapi tidak otomatis setelah reboot)${R}"
  fi
fi

# ---------- 6. Verifikasi ----------
step "Verifikasi"
sleep 3

is_running() {
  if [ "$MODE" = "systemd" ]; then
    systemctl is-active --quiet "$SERVICE"
  else
    pm2 jlist 2>/dev/null | grep -q '"status":"online"'
  fi
}

if is_running; then
  ok "Bot berjalan ${GRN}●${R} online"
else
  echo
  if [ "$MODE" = "systemd" ]; then
    journalctl -u "$SERVICE" -n 20 --no-pager || true
  else
    pm2 logs "$SERVICE" --lines 20 --nostream || true
  fi
  die "Bot gagal start, lihat log di atas"
fi

# ---------- Selesai ----------
if [ "$MODE" = "systemd" ]; then
  CMD_LOG="journalctl -u $SERVICE -f"
  CMD_RESTART="systemctl restart $SERVICE"
  CMD_STOP="systemctl stop $SERVICE"
  CMD_STATUS="systemctl status $SERVICE"
else
  CMD_LOG="pm2 logs $SERVICE"
  CMD_RESTART="pm2 restart $SERVICE"
  CMD_STOP="pm2 stop $SERVICE"
  CMD_STATUS="pm2 status"
fi

echo
echo -e "${GRN}╔═══════════════════════════════════════════════════╗${R}"
echo -e "${GRN}║${R}  ${GRN}✔ INSTALASI SELESAI${R}                               ${GRN}║${R}"
echo -e "${GRN}╚═══════════════════════════════════════════════════╝${R}"
echo
echo -e "  ${WHT}Buka bot di Telegram lalu kirim${R} ${CYN}/start${R}"
echo
printf "  ${D}%-12s${R} ${WHT}%s${R}\n" "Runner"  "$MODE"
printf "  ${D}%-12s${R} ${WHT}%s${R}\n" "Folder"  "$APP_DIR"
printf "  ${D}%-12s${R} ${CYN}%s${R}\n" "Lihat log" "$CMD_LOG"
printf "  ${D}%-12s${R} ${CYN}%s${R}\n" "Status"  "$CMD_STATUS"
printf "  ${D}%-12s${R} ${CYN}%s${R}\n" "Restart" "$CMD_RESTART"
printf "  ${D}%-12s${R} ${CYN}%s${R}\n" "Stop"    "$CMD_STOP"
printf "  ${D}%-12s${R} %s\n"            "Update"  "jalankan ulang script ini (.env tetap aman)"
echo
