#!/usr/bin/env bash
# VLESS (Xray + Reality) как ВНЕШНИЙ выбираемый upstream шлюза малинки.
#
# Что делает:
#   1) берёт параметры VLESS из ссылки (аргумент или clients-local/pi-vless.txt);
#   2) рендерит /usr/local/etc/xray/vless-tun.json (tun <NAME> + outbound vless+reality);
#   3) ставит systemd-юнит xray-vless-tun.service и запускает его.
# После этого интерфейс виден шлюзу (в docker-compose: VPN_UPSTREAMS=wg0,awg1,vpn0)
# и выбирается в UI http://<pi>:3001 → вкладка 🔐 WireGuard → 🔀 Upstream.
#
# Использование (root на малинке):
#   ./install-vpn0.sh                       # ссылка из ./clients-local/pi-vless.txt
#   ./install-vpn0.sh 'vless://...#name'    # ссылка аргументом
#   NAME=vpn0 MTU=1420 GATEWAY=10.99.0.1/30 ./install-vpn0.sh
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
NAME="${NAME:-vpn0}"
MTU="${MTU:-1420}"
GATEWAY="${GATEWAY:-10.99.0.1/30}"

LINK="${1:-}"
if [ -z "$LINK" ]; then
  LINK="$(grep -m1 '^vless://' "$HERE/clients-local/pi-vless.txt" 2>/dev/null || true)"
fi
[ -n "$LINK" ] || { echo "Нет vless-ссылки (аргумент или $HERE/clients-local/pi-vless.txt)"; exit 1; }

python3 - "$LINK" "$HERE/xray-vless-tun.json.template" "$NAME" "$MTU" "$GATEWAY" > /tmp/vless-tun.json <<'PY'
import json, sys, urllib.parse as up
link, tpl, name, mtu, gateway = sys.argv[1:6]
u = up.urlparse(link); q = dict(up.parse_qsl(u.query))
cfg = json.load(open(tpl))
s = cfg["inbounds"][0]["settings"]
s["name"] = name; s["mtu"] = int(mtu); s["gateway"] = [gateway]
v = cfg["outbounds"][0]["settings"]["vnext"][0]
v["address"] = u.hostname or ""; v["port"] = int(u.port or 443)
v["users"][0]["id"] = (u.username or "")
if q.get("flow"): v["users"][0]["flow"] = q["flow"]
r = cfg["outbounds"][0]["streamSettings"]["realitySettings"]
r["serverName"] = q.get("sni", r.get("serverName", ""))
r["fingerprint"] = q.get("fp", r.get("fingerprint", "chrome"))
r["publicKey"] = q.get("pbk", r.get("publicKey", ""))
r["shortId"] = q.get("sid", r.get("shortId", ""))
print(json.dumps(cfg, indent=2, ensure_ascii=False))
PY
install -m 600 /tmp/vless-tun.json /usr/local/etc/xray/vless-tun.json && rm -f /tmp/vless-tun.json
install -m 644 "$HERE/xray-vless-tun.service" /etc/systemd/system/xray-vless-tun.service
systemctl daemon-reload
systemctl enable xray-vless-tun.service >/dev/null 2>&1 || true
systemctl restart xray-vless-tun.service
sleep 3
ip -br addr show "$NAME" || true

echo "--- проверка трафика через $NAME (ожидаем IP нового VPS) ---"
ip route add 1.1.1.1/32 dev "$NAME"
curl -s --max-time 8 https://1.1.1.1/cdn-cgi/trace | grep -E '^ip=|^loc=' || echo "(трафик не прошёл)"
ip route del 1.1.1.1/32 dev "$NAME"
echo "--- шлюз видит upstream? ---"
curl -s --max-time 5 http://127.0.0.1:3001/api/vpn/upstreams | head -c 400; echo