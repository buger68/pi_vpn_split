#!/bin/sh
# Восстановить маршруты шлюза после пересоздания tun-интерфейса.
# Usage: xray-tun-resync.sh <iface>
iface="$1"
[ -n "$iface" ] || exit 0
sleep 2
cur=$(curl -s --max-time 5 http://127.0.0.1:3001/api/vpn/upstreams 2>/dev/null \
      | sed -n 's/.*"current":"\([^"]*\)".*/\1/p')
if [ "$cur" = "$iface" ]; then
    curl -s --max-time 20 -X POST -H 'Content-Type: application/json' \
         -d "{\"interface\":\"$iface\"}" \
         http://127.0.0.1:3001/api/vpn/resync >/dev/null 2>&1 || true
fi
exit 0
