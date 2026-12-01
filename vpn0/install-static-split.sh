#!/usr/bin/env bash
# install-static-split.sh — постоянный «списочный» split по IP (для сервисов без DNS: Telegram).
#
# Проблема: шлюз dns-vpn-gateway наполняет ipset `vpn_domains` ИЗ DNS-ОТВЕТОВ. Telegram
# подключается к своим DC по «зашитому» IP без DNS-запроса → в список не попадает → идёт
# напрямую через домашнего провайдера, а тот DC Telegram режет. Список доменов тут не поможет.
#
# Решение: отдельный ipset `vpn_static` (из /etc/vpn-static-cidrs.txt) + MARK 0x1 в mangle
# PREROUTING/FORWARD/OUTPUT → ip rule `fwmark 0x1 lookup 100` → таблица 100 → `default dev vpn0`.
# Это тот же путь, которым идут домены, поэтому переключение upstream в UI (vpn0 ⇄ awg1)
# переносит и этот трафик автоматически (меняется только default таблицы 100).
# Правила/набор шлюза (`vpn_domains`) не трогаются вовсе.
#
# Команды:
#   install [--from FILE]   поставить: файл CIDR в /etc, скрипт в /usr/local/sbin, unit, apply+enable
#   apply                   (пере)построить ipset и правила (идемпотентно; вызывает unit при загрузке)
#   status                  что сейчас: элементы набора, правила со счётчиками, таблица 100, живой тест
#   off                     снять наши правила (набор/файлы остаются)
#
# Примеры:
#   sudo ./install-static-split.sh install
#   sudo ./install-static-split.sh install --from ./static-cidrs.txt
#   sudo ./install-static-split.sh status
set -uo pipefail

SET_NAME="${SET_NAME:-vpn_static}"
VPN_MARK="${VPN_MARK:-0x01}"
VPN_MARK_HEX="$(printf '0x%x' "$((VPN_MARK))")"   # ip rule печатает метку без ведущих нулей: 0x1
VPN_TABLE="${VPN_TABLE:-100}"
VPN_IFACE="${VPN_IFACE:-vpn0}"
SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC_CIDRS="$SELF_DIR/static-cidrs.txt"
ETC_CIDRS="${ETC_CIDRS:-/etc/vpn-static-cidrs.txt}"
SBIN_PATH="${SBIN_PATH:-/usr/local/sbin/vpn-static-split.sh}"
UNIT_PATH="/etc/systemd/system/vpn-static-split.service"

log()  { printf '%s vpn-static-split: %s\n' "$(date '+%F %T')" "$*"; }
die()  { printf 'vpn-static-split: ОШИБКА: %s\n' "$*" >&2; exit 1; }
need_root() { [ "$(id -u)" = 0 ] || die "нужен root: sudo $0 $*"; }

cidr_file() { [ -r "$ETC_CIDRS" ] && printf '%s' "$ETC_CIDRS" || printf '%s' "$SRC_CIDRS"; }

# Нормализуем список: убрать комментарии/пустые, оставить только IPv4 CIDR, отсортировать
normalize_cidrs() {   # <in> <out>
  sed 's/#.*//' "$1" | tr -d '\r' | tr -s ' \t' ' ' \
    | sed 's/^ //; s/ $//' | grep -vE '^$' \
    | grep -E '^([0-9]{1,3}\.){3}[0-9]{1,3}(/([0-9]|[12][0-9]|3[0-2]))?$' \
    | sort -u > "$2"
}

# Создать набор и залить его содержимым файла (атомарно, через ipset restore)
build_set() {
  local f="$1" tmp
  tmp="$(mktemp)"
  normalize_cidrs "$f" "$tmp"
  [ -s "$tmp" ] || { rm -f "$tmp"; die "список пустой/битый: $f — правила НЕ применены (fail-safe)"; }
  ipset create "$SET_NAME" hash:net family inet maxelem 65536 -exist || die "не создать ipset $SET_NAME"
  ipset flush "$SET_NAME"
  sed "s|^|add $SET_NAME |" "$tmp" | ipset restore -exist || die "ipset restore не удался"
  local n; n="$(wc -l < "$tmp")"
  rm -f "$tmp"
  log "ipset $SET_NAME: $n подсетей"
}

# Ровно одно наше правило в каждой цепочке (дубли удаляются, чтобы не копились)
set_rules() {
  local chain
  for chain in PREROUTING FORWARD OUTPUT; do
    while iptables -t mangle -D "$chain" -m set --match-set "$SET_NAME" dst \
            -j MARK --set-mark "$VPN_MARK" 2>/dev/null; do :; done
    iptables -t mangle -A "$chain" -m set --match-set "$SET_NAME" dst \
            -j MARK --set-mark "$VPN_MARK" || die "не добавить правило в mangle $chain"
  done
  log "mangle: MARK $VPN_MARK для dst в @$SET_NAME (PREROUTING/FORWARD/OUTPUT)"
}

# Политика: правило fwmark + default таблицы 100 (его обычно держит сам шлюз — тут страховка)
ensure_policy() {
  if ! ip rule show | grep -qE "fwmark ($VPN_MARK|$VPN_MARK_HEX) lookup $VPN_TABLE"; then
    ip rule add fwmark "$VPN_MARK" table "$VPN_TABLE" priority 4000 \
      || log "ПРЕДУПРЕЖДЕНИЕ: ip rule add не удался (возможно, правило уже есть в другой форме)"
  fi
  ip route show table "$VPN_TABLE" | grep -q '^default' \
    || ip route replace default dev "$VPN_IFACE" table "$VPN_TABLE"
}

do_apply() {
  need_root "$@"
  local f; f="$(cidr_file)"
  [ -r "$f" ] || die "нет файла со списком: $f"
  build_set "$f"
  set_rules
  ensure_policy
  log "готово: dst в @$SET_NAME → mark $VPN_MARK → таблица $VPN_TABLE (dev $VPN_IFACE)"
}

do_off() {
  need_root "$@"
  local chain
  for chain in PREROUTING FORWARD OUTPUT; do
    while iptables -t mangle -D "$chain" -m set --match-set "$SET_NAME" dst \
            -j MARK --set-mark "$VPN_MARK" 2>/dev/null; do :; done
  done
  log "правила сняты (ipset $SET_NAME и файлы оставлены)"
}

do_status() {
  echo "== ipset $SET_NAME:"
  ipset list "$SET_NAME" 2>/dev/null | sed -n '1,5p' || echo "  набора нет ($SET_NAME)"
  echo "  элементы:"; ipset list "$SET_NAME" 2>/dev/null | sed -n '/^Members:/,$p' | tail -n +2 | tr '\n' ' ' | sed 's/  */ /g'; echo
  echo; echo "== mangle (наши правила, со счётчиками):"
  for chain in PREROUTING FORWARD OUTPUT; do
    iptables -t mangle -L "$chain" -v -n 2>/dev/null | grep -F "$SET_NAME" | sed "s|^|  $chain: |"
  done
  echo; echo "== policy:"
  ip rule show | grep -F "lookup $VPN_TABLE" | sed 's|^|  |'
  ip route show table "$VPN_TABLE" | sed "s|^|  table $VPN_TABLE: |"
  echo; echo "== живой путь (Telegram DC 149.154.167.51):"
  echo "  без метки:     $(ip route get 149.154.167.51 2>&1 | head -1)"
  echo "  mark $VPN_MARK: $(ip route get 149.154.167.51 mark "$VPN_MARK" 2>&1 | head -1)"
  echo; echo "== сервис:"; systemctl is-enabled vpn-static-split.service 2>/dev/null | sed 's|^|  enabled: |'
  journalctl -u vpn-static-split.service -n 6 --no-pager 2>/dev/null | sed 's|^|  |'
}

write_unit() {
  cat > "$UNIT_PATH" <<EOF
[Unit]
Description=vpn-static-split — MARK $VPN_MARK для сервисов по IP (Telegram) → таблица $VPN_TABLE
Documentation=file:$SBIN_PATH
After=network-online.target docker.service xray-vless-tun.service
Wants=network-online.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=$SBIN_PATH apply
ExecStop=$SBIN_PATH off

[Install]
WantedBy=multi-user.target
EOF
}

do_install() {
  need_root "$@"
  # по умолчанию берём файл рядом со скриптом; если запускают из /usr/local/sbin — из /etc
  local src; [ -r "$SRC_CIDRS" ] && src="$SRC_CIDRS" || src="$ETC_CIDRS"
  while [ $# -gt 0 ]; do
    case "$1" in
      --from) shift; src="${1:-}"; [ -r "$src" ] || die "нет файла --from $src" ;;
      *) die "неизвестный аргумент: $1" ;;
    esac
    shift
  done
  [ -r "$src" ] || die "нет файла со списком: $src (положите static-cidrs.txt рядом со скриптом или укажите --from)"
  [ "$src" = "$ETC_CIDRS" ] || install -m 0644 "$src" "$ETC_CIDRS"
  local self="$SELF_DIR/$(basename "${BASH_SOURCE[0]}")"
  [ "$self" = "$SBIN_PATH" ] || install -m 0755 "$self" "$SBIN_PATH"
  write_unit
  systemctl daemon-reload
  systemctl enable vpn-static-split.service >/dev/null
  systemctl restart vpn-static-split.service
  sleep 1
  log "установлено: $ETC_CIDRS, $SBIN_PATH, $(basename "$UNIT_PATH") (enabled)"
  do_status
}

case "${1:-}" in
  apply)   do_apply "$@" ;;
  off)     do_off "$@" ;;
  status)  do_status ;;
  install) shift; do_install "$@" ;;
  *) cat >&2 <<EOF
Использование: $0 {install [--from FILE] | apply | status | off}
  install  поставить/обновить (файл списка → /etc, скрипт → /usr/local/sbin, systemd-unit, apply)
  apply    (пере)построить ipset и правила
  status   показать состояние
  off      снять правила
EOF
     exit 2 ;;
esac
