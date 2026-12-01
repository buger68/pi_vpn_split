#!/bin/bash
set -e

echo "=== DNS-VPN Gateway Entrypoint ==="

# AmneziaWG-бинарники с хоста (Pi, aarch64): amneziawg-go, awg, awg-quick
export PATH="/opt/amneziawg:/usr/local/bin:$PATH"

# IP forwarding (нужен для NAT)
sysctl -w net.ipv4.ip_forward=1 > /dev/null 2>&1 || true

# ipset для доменов VPN (контейнер в host network — set создаётся на хосте)
ipset create vpn_domains hash:net family inet 2>/dev/null || true

STATE_FILE="${UPSTREAM_STATE_FILE:-/app/upstream.json}"

# Какой upstream поднимать: сохранённый выбор (из веб-интерфейса) важнее переменной окружения
IFACE="${VPN_INTERFACE:-wg0}"
if [ -f "$STATE_FILE" ]; then
    SAVED="$(python3 -c "import json;print(json.load(open('$STATE_FILE')).get('interface',''))" 2>/dev/null || true)"
    [ -n "$SAVED" ] && IFACE="$SAVED"
fi

CONF="/etc/wireguard/${IFACE}.conf"
echo "[entrypoint] upstream: ${IFACE} (${CONF})"

if [ -f "$CONF" ]; then
    # AmneziaWG или WireGuard? смотрим на имя и на параметры обфускации в конфиге
    if [[ "$IFACE" == awg* ]] || grep -qE '^(Jc|Jmin|Jmax|S[1-4]|H[1-4]|I[1-5])[[:space:]]*=' "$CONF"; then
        TOOL="awg-quick"
    else
        TOOL="wg-quick"
        if [ -n "$WG_CONFIG" ] && [ ! -s "$CONF" ]; then
            echo "$WG_CONFIG" > "$CONF"; chmod 600 "$CONF"
        fi
    fi
    if ip link show "$IFACE" >/dev/null 2>&1; then
        echo "[entrypoint] ${IFACE} уже поднят"
    else
        echo "[entrypoint] $TOOL up $CONF"
        $TOOL up "$CONF" 2>&1 || echo "[entrypoint] предупреждение: $TOOL up не удался"
    fi
    # чистим full-tunnel правила quick-инструмента (весь трафик в туннель нам не нужен)
    for p in 4999 4998 3999 3998; do ip rule del priority "$p" 2>/dev/null || true; done
    ip route flush table 51820 2>/dev/null || true
else
    echo "[entrypoint] конфиг не найден — туннель не поднимаем (можно загрузить через веб-интерфейс)"
fi

echo "[entrypoint] Запуск Python-приложения..."
exec "$@"
