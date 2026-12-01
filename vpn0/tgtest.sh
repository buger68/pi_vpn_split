#!/bin/bash
# tgtest.sh — проверка сквозного TCP/443 до DC Telegram с малинки.
# Запускать: sudo bash tgtest.sh
# Везде новая source-порт-пара (bash /dev/tcp берёт случайный) → conntrack не мешает A/B.
IPS="149.154.167.51 91.108.56.130 91.108.4.1 95.161.76.100 1.1.1.1"
echo "правила vpn-static-split: $(
  iptables -t mangle -S OUTPUT 2>/dev/null | grep -c vpn_static) в OUTPUT, $(
  iptables -t mangle -S FORWARD 2>/dev/null | grep -c vpn_static) в FORWARD"
for ip in $IPS; do
  if timeout 5 bash -c "exec 3<>/dev/tcp/$ip/443" 2>/dev/null; then
    printf '  %-16s TCP:443  OK\n' "$ip"
  else
    printf '  %-16s TCP:443  FAIL\n' "$ip"
  fi
done
