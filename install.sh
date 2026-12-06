#!/usr/bin/env bash
set -euo pipefail
umask 077

readonly CODEX_RELEASE=0.174.0
readonly XUI_VERSION=v3.12.0
readonly XUI_COMMIT=0ed4e0355cf1fe94a396d60cb637745a2ded28ec
readonly XUI_INSTALL_SHA=74e7a67841e0390ca98bbcb91c1a931c2824eea0c8c4314214cdf8fafb787ec1
readonly program=/opt/codex-to-max
readonly config=/etc/codex-to-max
readonly state=/var/lib/codex-to-max
readonly unit=codex-to-max.service
readonly source_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

die() { printf '%s\n' "$*" >&2; exit 1; }
usage() {
  printf '%s\n' 'sudo ./install.sh [--token-file PATH] [--subscription-file PATH] [--webhook-url HTTPS_URL]'
}

token_file=''
subscription_file=''
webhook_url=''
while (( $# )); do
  case "$1" in
    --help|-h) usage; exit 0 ;;
    --token-file|--subscription-file|--webhook-url)
      (( $# >= 2 )) || die "Нет значения для $1."
      case "$1" in
        --token-file) token_file=$2 ;;
        --subscription-file) subscription_file=$2 ;;
        --webhook-url) webhook_url=$2 ;;
      esac
      shift 2 ;;
    *) usage; die "Неизвестный параметр $1." ;;
  esac
done

(( EUID == 0 )) || die 'Запусти установщик через sudo.'
[[ -d /run/systemd/system ]] || die 'Нужен обычный Linux VPS с запущенным systemd.'
source /etc/os-release
case "${ID:-}" in ubuntu|debian) ;; *) die 'Установщик рассчитан на Ubuntu и Debian.' ;; esac
case "$(uname -m)" in
  x86_64) binary=codex-x86_64-unknown-linux-musl; binary_sha=f724403204e9c42ce4d4f7d4a3de15b1d7aadb267cd0dd86e1f8d6e6da54aca1 ;;
  aarch64|arm64) binary=codex-aarch64-unknown-linux-musl; binary_sha=0e9d1672dababe7ff0acdb78126d44faefaba7481805e7f1adad6f96e371275f ;;
  *) die 'Поддерживаются x86_64 и aarch64.' ;;
esac

exec 9>/run/lock/codex-to-max-install.lock
flock -n 9 || die 'Установщик уже запущен.'
if [[ ! -e "$config/owns-x-ui" ]] && { [[ -e /usr/local/x-ui/x-ui || -e /etc/x-ui/x-ui.db || -e /etc/systemd/system/x-ui.service ]]; }; then
  die 'На VPS уже есть отдельная установка 3x-ui. Используй чистый VPS или настрой интеграцию по README.'
fi
if id codex-max >/dev/null 2>&1 && [[ $(getent passwd codex-max | cut -d: -f6) != "$state" ]]; then
  die 'Системное имя codex-max уже используется другим приложением.'
fi

scratch=$(mktemp -d /var/tmp/codex-to-max-install.XXXXXX)
cleanup() { rm -f -- "$scratch/"*; rmdir -- "$scratch"; }
trap cleanup EXIT

read_secret() {
  local prompt=$1 from=$2 to=$3 value
  if [[ -n "$from" ]]; then
    [[ -r "$from" ]] || die 'Не удалось прочитать указанный файл.'
    value=$(<"$from")
  else
    read -r -s -p "$prompt " value </dev/tty || die 'Нужен терминал либо параметр с файлом.'
    printf '\n' >/dev/tty
  fi
  [[ -n "$value" && "$value" != *$'\n'* && "$value" != *$'\r'* ]] || die 'Значение должно быть одной непустой строкой.'
  printf '%s\n' "$value" >"$to"
}

read_secret 'Токен бота MAX' "$token_file" "$scratch/max-token"
read_secret 'HTTPS-ссылка подписки Xray' "$subscription_file" "$scratch/subscription"
if [[ -f "$config/max-token" ]] && ! cmp -s "$config/max-token" "$scratch/max-token"; then
  die 'На VPS уже настроен другой бот MAX. Используй токен установленного бота.'
fi

printf 'Устанавливаю системные зависимости.\n'
apt-get update -qq
DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends ca-certificates curl openssl python3 poppler-utils iproute2

download() { curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' --retry 2 --connect-timeout 12 --max-time 300 "$1" -o "$2"; }
checksum() { printf '%s  %s\n' "$1" "$2" | sha256sum --check --status; }
certificate() {
  local level=$1 fingerprint=$2
  download "https://gu-st.ru/content/lending/russian_trusted_${level}_ca_pem.crt" "$scratch/$level.pem"
  local actual
  actual=$(openssl x509 -in "$scratch/$level.pem" -outform DER | sha256sum | cut -d' ' -f1)
  [[ "$actual" == "$fingerprint" ]] || die 'Сертификат API MAX отличается от проверенного отпечатка.'
  openssl x509 -in "$scratch/$level.pem" -outform PEM >>"$scratch/max-ca.pem"
}
certificate root d26d2d0231b7c39f92cc738512ba54103519e4405d68b5bd703e9788ca8ecf31
certificate sub bbbde2103e790b999ec62bd03cf625a5a2e7c316e10afe6a490eedead8b3fd9b
python3 "$source_dir/maxctl.py" --config-dir "$scratch" check ${webhook_url:+"$webhook_url"}

install -d -m 0755 "$program" "$config"
install -m 0644 "$scratch/max-ca.pem" "$config/max-ca.pem"
install -m 0600 "$scratch/max-token" "$config/max-token"
if [[ ! -s "$config/webhook-secret" ]]; then
  openssl rand -hex 32 >"$config/webhook-secret"
fi
if ! id codex-max >/dev/null 2>&1; then
  useradd --system --user-group --home-dir "$state" --shell /usr/sbin/nologin codex-max
fi
install -d -m 0700 -o codex-max -g codex-max "$state"

if [[ ! -x /usr/local/x-ui/x-ui ]] || ! systemctl is-active --quiet x-ui; then
  printf 'Устанавливаю 3x-ui.\n'
  download "https://raw.githubusercontent.com/MHSanaei/3x-ui/$XUI_COMMIT/install.sh" "$scratch/xui-install.sh"
  checksum "$XUI_INSTALL_SHA" "$scratch/xui-install.sh" || die 'Контрольная сумма установщика 3x-ui не совпала.'
  install -d -m 0755 /etc/systemd/system/x-ui.service.d
  printf '[Service]\nExecStartPre=/usr/local/x-ui/x-ui setting -listenIP 127.0.0.1\n' >/etc/systemd/system/x-ui.service.d/90-codex-to-max-loopback.conf
  touch "$config/owns-x-ui"
  log=$(mktemp /var/tmp/codex-to-max-xui.XXXXXX.log)
  if ! XUI_NONINTERACTIVE=1 XUI_PANEL_PORT=2053 XUI_WEB_BASE_PATH="$(openssl rand -hex 12)" XUI_SSL_MODE=none \
       XUI_DB_TYPE=sqlite bash "$scratch/xui-install.sh" "$XUI_VERSION" >"$log" 2>&1; then
    die "Установщик 3x-ui завершился ошибкой. Локальный журнал root: $log"
  fi
  rm -f -- "$log"
fi

install -m 0644 "$source_dir/xui.py" "$source_dir/bridge.py" "$source_dir/maxctl.py" "$source_dir/wait_for_proxy.py" "$program/"
python3 "$program/xui.py" "$scratch/subscription"

printf 'Устанавливаю официальный бинарный файл Codex CLI.\n'
download "https://github.com/openai/codex/releases/download/rust-v$CODEX_RELEASE/$binary.tar.gz" "$scratch/codex.tar.gz"
checksum "$binary_sha" "$scratch/codex.tar.gz" || die 'Контрольная сумма Codex CLI не совпала.'
tar -xOzf "$scratch/codex.tar.gz" "$binary" >"$scratch/codex"
install -m 0755 "$scratch/codex" "$program/codex"
install -m 0755 "$source_dir/codex-to-max" /usr/local/bin/codex-to-max
/usr/local/bin/codex-to-max --version
if ! /usr/local/bin/codex-to-max login status; then
  printf 'Войди в ChatGPT по ссылке и коду из терминала.\n'
  /usr/local/bin/codex-to-max login --device-auth </dev/tty
  /usr/local/bin/codex-to-max login status
fi

mode=polling
if [[ -n "$webhook_url" ]]; then mode=webhook; fi
printf 'MAX_TRANSPORT=%s\n' "$mode" >"$config/service.env"
python3 "$program/maxctl.py" prepare-pair
install -m 0644 "$source_dir/$unit" "/etc/systemd/system/$unit"
systemctl daemon-reload
systemctl enable "$unit"
systemctl restart "$unit"
sleep 2
systemctl is-active --quiet "$unit" || die 'Сервис не запустился. Проверь journalctl -u codex-to-max -n 50.'
if [[ -n "$webhook_url" ]]; then
  python3 "$program/maxctl.py" register "$webhook_url"
fi
printf 'Codex to MAX запущен. Для списка кнопок отправь боту /menu.\n'
