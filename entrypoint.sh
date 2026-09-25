#!/bin/bash
set -e

echo "=== DNS-VPN Gateway Entrypoint ==="

# Включаем ip_forward (нужен для NAT)
sysctl -w net.ipv4.ip_forward=1 > /dev/null 2>&1 || true

# Создаём ipset для доменов VPN.
# Контейнер работает в host network namespace, поэтому set создаётся на хосте.
# После перезагрузки ipset пропадает — восстанавливаем его при старте.
ipset create vpn_domains hash:net family inet 2>/dev/null || echo "[entrypoint] ipset vpn_domains уже существует или не создан"

STATE_FILE="${UPSTREAM_STATE_FILE:-/app/upstream.json}"

# Какой upstream поднимать: сохранённый выбор (из веб-интерфейса) важнее переменной окружения
IFACE="${VPN_INTERFACE:-wg0}"
if [ -f "$STATE_FILE" ]; then
    SAVED="$(python3 -c "import json;print(json.load(open('$STATE_FILE')).get('interface',''))" 2>/dev/null || true)"
    [ -n "$SAVED" ] && IFACE="$SAVED"
fi
CONF="/etc/wireguard/${IFACE}.conf"
echo "[entrypoint] upstream: ${IFACE} (${CONF})"

# Если передан WG_CONFIG в переменной окружения — сохраняем его (только для WireGuard)
if [ -n "$WG_CONFIG" ] && [ ! -s "$CONF" ]; then
    mkdir -p /etc/wireguard
    echo "$WG_CONFIG" > "$CONF"
    chmod 600 "$CONF"
    echo "[entrypoint] конфиг сохранён из WG_CONFIG ($CONF)"
fi

if [ -f "$CONF" ]; then
    # AmneziaWG или WireGuard? определяем по имени интерфейса и по параметрам обфускации в конфиге
    if [[ "$IFACE" == awg* ]] || grep -qE '^(Jc|Jmin|Jmax|S[1-4]|H[1-4]|I[1-5])[[:space:]]*=' "$CONF"; then
        TOOL="awg-quick"
    else
        TOOL="wg-quick"
    fi
    echo "[entrypoint] Запуск ${IFACE} через ${TOOL}..."
    if ip link show "$IFACE" >/dev/null 2>&1; then
        echo "[entrypoint] ${IFACE} уже поднят"
    else
        PATH="/usr/local/bin:$PATH" $TOOL up "$CONF" 2>&1 || echo "[entrypoint] предупреждение: $TOOL up не удался"
    fi
    # Чистим правила quick-инструмента, которые весь трафик направляют через туннель
    # (старые версии: 4998/4999, новые: 3998/3999; для IPv6: 32764/32765)
    ip rule del priority 4999 2>/dev/null || true
    ip rule del priority 4998 2>/dev/null || true
    ip rule del priority 3999 2>/dev/null || true
    ip rule del priority 3998 2>/dev/null || true
    ip -6 rule del priority 32765 2>/dev/null || true
    ip -6 rule del priority 32764 2>/dev/null || true
    ip route flush table 51820 2>/dev/null || true
    ip -6 route flush table 51820 2>/dev/null || true
else
    echo "[entrypoint] конфиг ${CONF} не найден — туннель не поднимаем"
fi

echo "[entrypoint] Запуск Python-приложения..."
exec "$@"
