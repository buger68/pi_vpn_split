#!/bin/bash
# Проверка гипотезы «IP активного стрима выкидывается ре-резолвингом»
# Запуск на Pi5 (192.168.0.99): bash repro_evict.sh [имя_хоста]
NAME="${1:-rr1---sn-4g5e6nze.googlevideo.com}"
WAIT="${2:-130}"

IP=$(sudo docker exec dns-vpn-gateway python3 -c "
import dns.message,dns.query
q=dns.message.make_query(\"$NAME\",\"A\")
r=dns.query.udp(q,\"127.0.0.1\",port=5354,timeout=8)
for rr in r.answer:
    for a in rr:
        print(a.address)
" | head -1)

echo "[t0] $NAME -> $IP"
echo "[t0] route: $(ip route get "$IP" 2>/dev/null | head -1)"
if sudo docker exec dns-vpn-gateway ipset test vpn_domains "$IP" >/dev/null 2>&1; then
  echo "[t0] ipset: IN_SET"
else
  echo "[t0] ipset: NOT_IN_SET"
fi

sleep "$WAIT"

echo "[t${WAIT}] route: $(ip route get "$IP" 2>/dev/null | head -1)"
if sudo docker exec dns-vpn-gateway ipset test vpn_domains "$IP" >/dev/null 2>&1; then
  echo "[t${WAIT}] ipset: IN_SET"
else
  echo "[t${WAIT}] ipset: NOT_IN_SET"
fi
